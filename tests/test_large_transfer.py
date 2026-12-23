import unittest
from collections import Counter

from scripts.large_transfer import LIMITS, SHAPES, VARIANTS, schedule, synthetic_glb
from server.mesh_files import inspect_stl, stl_from_glb
from server.transfer import MIB, estimate_stl_bytes


class LargeTransferTest(unittest.TestCase):
    def test_seeded_download_data_does_not_change_geometry(self):
        data = synthetic_glb(1, 48, 32, 7)
        other = synthetic_glb(2, 48, 32, 8)
        self.assertEqual(len(data), MIB)
        self.assertEqual(len(other), 2 * MIB)
        self.assertEqual(data, synthetic_glb(1, 48, 32, 7))
        stl = stl_from_glb(data)
        self.assertEqual(len(stl), 84 + 50 * 2 * 48 * 32)
        self.assertEqual(estimate_stl_bytes(data), len(stl))
        self.assertEqual(stl, stl_from_glb(other))
        self.assertTrue(inspect_stl(stl)["passed"])

    def test_exact_paired_schedule(self):
        runs = list(schedule(42, 3))
        self.assertEqual(runs, list(schedule(42, 3)))
        self.assertEqual(len(runs), 45)
        for r in range(1, 4):
            matching = [s for s in runs if s["round"] == r]
            self.assertEqual(len({tuple(s["order"]) for s in matching}), 1)
            order = matching[0]["order"]
            self.assertEqual(Counter(order), {"up": 2, "down": 2})
            self.assertEqual(sum(SHAPES[name][0] for name in order), 176)
            for link in LIMITS:
                variants = [(s["policy"], s["compression"]) for s in matching if s["scenario"] == link]
                self.assertCountEqual(variants, VARIANTS)

    def test_too_small_payload(self):
        with self.assertRaises(ValueError):
            synthetic_glb(1, 512, 384, 42)


class TransferSummaryTest(unittest.TestCase):
    def test_decision_replay_separates_guard_from_rate_estimate(self):
        from scripts.compare_network import replay
        from server.transfer import LinkProfile

        profile = LinkProfile()
        traces = []
        size = 84 + 100 * SHAPES["up"][1] * SHAPES["up"][2]
        for rate in (8, 14, 75):
            d = dict(up_mib_s=rate, ratio=profile.ratio, codec_per_mib=profile.codec_per_mib,
                     raw_s=profile.upload(size, rate, "off")[0],
                     gzip_s=profile.upload(size, rate, "gzip")[0])
            traces.append({"decision": d, "job": "example"})
        row = dict(round=1, order=["up"] * 3, traces=traces, encodings=["gzip", "gzip", "identity"])
        self.assertEqual(replay([row], SHAPES, False), (2, 1))
        with self.assertRaises(ValueError):
            replay([row], SHAPES, True)
        row["encodings"][1] = "identity"
        self.assertEqual(replay([row], SHAPES, True), (2, 1))

    def test_receive_window_and_payload_must_agree_with_trace(self):
        from scripts.summarize_network import validate_timing

        span = dict(size=MIB, elapsed_s=.05, send_s=.02, receive_s=.021, after=48)
        d = dict(up_mib_s=45, ratio=.55, raw_s=.02, gzip_s=.04)
        record = dict(probe=span.copy(), upload=span.copy(), decision=d, upload_bytes=MIB)
        validate_timing(record, "fast")
        record["probe"]["receive_s"] = float("nan")
        with self.assertRaises(ValueError):
            validate_timing(record, "fast")
        record["probe"]["receive_s"] = .01
        record["upload"]["size"] += 1
        with self.assertRaises(ValueError):
            validate_timing(record, "fast")

    def test_validation_checks_all_transfer_stages(self):
        import io
        from contextlib import redirect_stdout
        from scripts.summarize_network import summarize
        from scripts.compare_network import aligned

        rows = []
        for spec in schedule(42, 1):
            sizes = [SHAPES[k] for k in spec["order"]]
            raw = [84 + 100 * nx * ny for _, nx, ny in sizes]
            node = "worker-a"
            encoding = "gzip" if spec["compression"] == "gzip" else "identity"
            wire = [n // 2 if encoding == "gzip" else n for n in raw]
            traces = [dict(job=f"lab-{i+1:03d}-{name}", node=node, get_s=1.0,
                           compute_s=2.0, return_s=0.5, download_bytes=sizes[i][0] * MIB,
                           upload_bytes=wire[i]) for i, name in enumerate(spec["order"])]
            rows.append(dict(**spec, jobs=4, verified=4, assignments=[node]*4, traces=traces,
                             encodings=[encoding]*4, raw_bytes=sum(raw), upload_bytes=sum(wire),
                             gzip_jobs=4 if encoding == "gzip" else 0, latencies_s=[4.0]*4,
                             download_bytes=176*MIB, batch_s=16.0))
        data = dict(shapes=SHAPES, ablation=rows, seed=42, interval_s=0.18)
        aligned(data, data)
        with self.assertRaises(ValueError):
            aligned(data, {**data, "seed": 43})
        with redirect_stdout(io.StringIO()) as stdout:
            summarize(data)
        self.assertIn("worker-a", stdout.getvalue())
        t = rows[0]["traces"][0]
        for key, value in [("get_s", 0), ("compute_s", -1), ("return_s", float("nan")),
                           ("node", "worker-b"), ("job", "misordered"), ("download_bytes", 1),
                           ("upload_bytes", 0)]:
            with self.subTest(key=key):
                original = t[key]
                t[key] = value
                with self.assertRaises(ValueError):
                    summarize(data)
                t[key] = original
