"""Large transfers through the real two-worker HTTP pipeline (no production data)."""
import argparse
import json
import random
import struct
from pathlib import Path

import numpy as np

from server.transfer import MIB, estimate_stl_bytes

# One task is download-heavy, the other is upload-heavy. The additional binary
# buffer represents GLB-only data (e.g. appearance information omitted in STL).
SHAPES = {"down": (64, 512, 384), "up": (24, 768, 512)}
LIMITS = {
    "down_limited": ((10, 48), (20, 48)),
    "asymmetric": ((48, 8), (12, 20)),
    "fast": ((96, 96), (96, 96)),
}
VARIANTS = [("adaptive", "off"), ("multidim", "off"), ("adaptive", "auto"),
            ("multidim", "auto"), ("multidim", "gzip")]


def synthetic_glb(mib, nx, ny, seed):
    """Closed indexed torus plus an unreferenced GLB buffer view of seeded bytes."""
    rng = np.random.default_rng(seed)
    v, u = np.mgrid[:ny, :nx]
    a, b = 2 * np.pi * u / nx, 2 * np.pi * v / ny
    radius = 1.0 + .06 * np.sin(11*a) * np.cos(5*b)
    ring = 3 + radius * np.cos(b)
    xyz = np.stack((ring * np.cos(a), radius * np.sin(b), ring * np.sin(a)),
                   axis=-1).reshape(-1, 3).astype("<f4")
    i = v * nx + u
    j, k = v * nx + (u+1) % nx, ((v+1) % ny) * nx + u
    m = ((v+1) % ny) * nx + (u+1) % nx
    indices = np.stack((i, k, j, j, k, m), axis=-1).astype("<u4")
    size = mib * MIB
    # Reserve a fixed-size JSON header so each download is exactly the chosen size.
    bin_size = size - 4096
    geometry = xyz.tobytes() + indices.tobytes()
    extra = bin_size - len(geometry)
    if extra < 0:
        raise ValueError("GLB target is smaller than its geometry")
    doc = {
        "asset": {"version": "2.0"}, "scene": 0, "scenes": [{"nodes": [0]}],
        "nodes": [{"mesh": 0}],
        "meshes": [{"primitives": [{"attributes": {"POSITION": 0}, "indices": 1}]}],
        "buffers": [{"byteLength": bin_size}],
        "bufferViews": [
            {"buffer": 0, "byteLength": xyz.nbytes, "target": 34962},
            {"buffer": 0, "byteOffset": xyz.nbytes, "byteLength": indices.nbytes, "target": 34963},
            {"buffer": 0, "byteOffset": len(geometry), "byteLength": extra},
        ],
        "accessors": [
            {"bufferView": 0, "count": len(xyz), "componentType": 5126, "type": "VEC3",
             "min": xyz.min(axis=0).tolist(), "max": xyz.max(axis=0).tolist()},
            {"bufferView": 1, "count": indices.size, "componentType": 5125, "type": "SCALAR"},
        ],
    }
    header = json.dumps(doc).encode().ljust(4096 - 28)
    glb = b"".join([struct.pack("<4sIII4s", b"glTF", 2, size, len(header), b"JSON"),
                    header, struct.pack("<I4s", bin_size, b"BIN\0"), geometry, rng.bytes(extra)])
    if len(glb) != size or estimate_stl_bytes(glb) != 84 + 100 * nx * ny:
        raise ValueError("unexpected payload dimensions")
    return glb


def run_worker():
    """Time actual Node methods. Only the lab launches this instrumented subclass."""
    import os
    import signal
    import threading
    from time import monotonic
    from server.processing_node import Node

    class TracedNode(Node):
        def read(self, path, params=None):
            start = monotonic()
            data = super().read(path, params)
            if path.endswith("/source/glb"):
                self.read_end = monotonic()
                self.get_s = self.read_end - start
                self.download = len(data)
            return data

        def payload_rate(self, name, size, elapsed, **kwargs):
            before = getattr(self.profile, name)
            super().payload_rate(name, size, elapsed, **kwargs)
            if name == "up":
                self.last_upload = dict(size=size, elapsed_s=elapsed, fixed_s=self.profile.fixed_s,
                                        before=before, after=self.profile.up,
                                        send_s=kwargs.get("send_s"), receive_s=kwargs.get("receive_s"))

        def write(self, path, data, params=None, mode="off"):
            rate = self.profile.up or self.metrics.get("write_mbps", 8)
            decision = dict(up_mib_s=rate, ratio=self.profile.ratio,
                            codec_per_mib=self.profile.codec_per_mib,
                            raw_s=self.profile.upload(len(data), rate, "off")[0],
                            gzip_s=self.profile.upload(len(data), rate, "gzip")[0])

            start = monotonic()
            super().write(path, data, params, mode)
            if path == "probe":
                self.last_probe = self.last_upload
            if path.endswith("/result"):
                record = dict(node=self.name, download_bytes=self.download,
                              get_s=self.get_s, compute_s=start - self.read_end,
                              return_s=monotonic() - start, decision=decision,
                              probe=self.last_probe, upload=self.last_upload)
                dest = Path(os.environ["PET_DATA_DIR"]) / (path.split("/")[1] + ".json")
                temp = dest.with_suffix(".part")
                temp.write_text(json.dumps(record))
                temp.replace(dest)

    done = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: done.set())
    TracedNode(done).run()


def collect(lab, tasks):
    from scripts.network_lab import wait_for

    traces = []
    for task in tasks:
        path = lab.directory / "data" / (task["job_id"] + ".json")
        wait_for(path.exists, "节点计时", timeout=10)
        trace = json.loads(path.read_text())
        name = task["job_id"].rsplit("-", 1)[1]
        if trace["download_bytes"] != lab.meshes[name].size or trace["node"] != task["node_id"]:
            raise ValueError("下载数据或执行节点不一致")
        traces.append({**trace, "upload_bytes": task["wire_bytes"], "job": task["job_id"]})
    return {"traces": traces, "download_bytes": sum(t["download_bytes"] for t in traces)}


def schedule(seed, repeats):
    rng = random.Random(seed)
    for r in range(1, repeats+1):
        order = ["up", "down", "up", "down"]
        rng.shuffle(order)
        for scenario, limits in LIMITS.items():
            variants = list(VARIANTS)
            rng.shuffle(variants)
            for policy, compression in variants:
                yield dict(round=r, scenario=scenario, limits_mib_s=limits,
                           policy=policy, compression=compression, order=order)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--diagnose-fast", action="store_true",
                        help="only run multidim/auto on the fast link with decision traces")
    args = parser.parse_args()
    if args.repeats < 1:
        parser.error("repeats must be positive")
    from scripts.network_lab import INTERVAL, batch
    from server.mesh_files import inspect_stl, stl_from_glb

    report = dict(measurement="body-timing-v2", seed=args.seed, interval_s=INTERVAL, shapes=SHAPES, ablation=[])
    runs = list(schedule(args.seed, args.repeats))
    if args.diagnose_fast:
        report["diagnose_fast"] = True
        runs = [r for r in runs if r["scenario"] == "fast"
                and (r["policy"], r["compression"]) == ("multidim", "auto")]
    if args.output.exists():
        if not args.resume:
            parser.error("output already exists, choose another path or --resume")
        prior = json.loads(args.output.read_text())
        if {k: v for k, v in prior.items() if k != "ablation"} != {
            k: v for k, v in json.loads(json.dumps(report)).items() if k != "ablation"
        }:
            parser.error("incompatible settings")
        if len(prior["ablation"]) > len(runs):
            parser.error("output has more batches than requested")
        for row, spec in zip(prior["ablation"], json.loads(json.dumps(runs)), strict=False):
            if any(row[k] != v for k,v in spec.items()):
                parser.error("schedule mismatch")
        report = prior
    if len(report["ablation"]) == len(runs):
        return
    payloads = {}
    for name, shape in SHAPES.items():
        data = synthetic_glb(*shape, args.seed)
        reference = stl_from_glb(data)
        if len(reference) != estimate_stl_bytes(data) or not inspect_stl(reference)["passed"]:
            raise ValueError("invalid reference mesh")
        payloads[name] = (data, reference)
    args.output.parent.mkdir(exist_ok=True, parents=True)
    for spec in runs[len(report["ablation"]):]:
        row = batch(spec["policy"], spec["limits_mib_s"], spec["compression"], spec["order"],
                    payloads=payloads, worker_args=["scripts.large_transfer", "--worker"],
                    collect=collect)
        report["ablation"].append({**spec, **row})
        tmp = args.output.with_name(args.output.name + ".partial")
        tmp.write_text(json.dumps(report, indent=2) + "\n")
        tmp.replace(args.output)
        print(len(report["ablation"]), spec["scenario"], spec["policy"], spec["compression"],
              row["batch_s"], row["gzip_jobs"], row["assignments"], flush=True)


if __name__ == "__main__":
    import sys
    if sys.argv[1:] == ["--worker"]:
        run_worker()
    else:
        main()
