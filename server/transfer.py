"""Shared cost model. All rates use payload MiB/s and times use seconds."""

import json
import struct

from pydantic import BaseModel, ConfigDict, Field

MIB = 1024 * 1024
MAX_MODEL_BYTES = 200 * MIB
MODES = ("off", "gzip", "auto")
# Require a material win over raw transfer before allocating a gzip buffer.
MIN_SAVING_S = 0.005
MIN_SAVING_FRACTION = 0.10


def estimate_stl_bytes(glb: bytes) -> int:
    """Read only GLB metadata. Unsupported layouts fall back to a size prior."""
    fallback = min(2 * len(glb), MAX_MODEL_BYTES)
    try:
        magic, version, total, length, kind = struct.unpack_from("<4sIII4s", glb)
        if (magic, version, total, kind) != (b"glTF", 2, len(glb), b"JSON"):
            return fallback
        if length > 4 * MIB or length + 20 > total:
            return fallback
        doc = json.loads(glb[20:20 + length])
        # Count instances, including multiple nodes referencing the same mesh.
        mesh_faces = []
        for mesh in doc["meshes"]:
            faces = 0
            for primitive in mesh["primitives"]:
                if primitive.get("mode", 4) != 4:
                    return fallback
                index = primitive.get("indices")
                if index is None:
                    index = primitive["attributes"]["POSITION"]
                count = doc["accessors"][index]["count"]
                if type(count) is not int or count <= 0 or count % 3:
                    return fallback
                faces += count // 3
            mesh_faces.append(faces)
        faces = sum(mesh_faces[node["mesh"]] for node in doc["nodes"] if "mesh" in node)
        return 84 + 50 * faces if 0 < faces <= 1_000_000 else fallback
    except (struct.error, ValueError, KeyError, IndexError, TypeError, AttributeError, RecursionError):
        return fallback


class LinkProfile(BaseModel):
    """Smoothed HTTP timings and gzip priors updated from successful uploads."""

    model_config = ConfigDict(allow_inf_nan=False)
    fixed_s: float = Field(default=0, ge=0, le=3600)
    down: float | None = Field(default=None, gt=0, le=1_000_000)
    up: float | None = Field(default=None, gt=0, le=1_000_000)
    compute_per_mib: float | None = Field(default=None, gt=0)
    ratio: float = Field(default=0.55, gt=0, le=2)
    codec_per_mib: float = Field(default=0.03, ge=0, le=3600)

    def upload(self, size: int, rate: float, mode: str) -> tuple[float, bool]:
        """Choose by predicted time, before paying the cost of compression."""
        mib = size / MIB
        raw = mib / rate
        encoded = mib * (self.codec_per_mib + self.ratio / rate)
        margin = max(MIN_SAVING_S, MIN_SAVING_FRACTION * raw)
        gzip = mode == "gzip" or (mode == "auto" and raw - encoded > margin)
        return self.fixed_s + (encoded if gzip else raw), gzip
