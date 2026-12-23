import gzip
import json
import os
import struct
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

from server.mesh_files import stl_from_glb
from server.processing_node import Node
from server.transfer import LinkProfile, MIB, estimate_stl_bytes


class TransferTest(unittest.TestCase):
    def test_metadata_matches_export_without_conversion(self):
        media = Path(__file__).resolve().parents[1] / "web" / "public" / "media"
        for name in ("sample-cat.glb", "studio-corgi.glb"):
            data = (media / name).read_bytes()
            self.assertEqual(estimate_stl_bytes(data), len(stl_from_glb(data)))

    def test_count_instances_and_fallback(self):
        doc = {
            "nodes": [{"mesh": 0}, {"mesh": 0}],
            "meshes": [{"primitives": [{"attributes": {"POSITION": 0}}]}],
            "accessors": [{"count": 30}],
        }

        def glb():
            body = json.dumps(doc).encode()
            return struct.pack("<4sIII4s", b"glTF", 2, len(body) + 20, len(body), b"JSON") + body

        self.assertEqual(estimate_stl_bytes(glb()), 84 + 50 * 20)
        doc["meshes"][0]["primitives"][0]["mode"] = 5
        for payload in (glb(), glb()[:-3], b"bad"):
            self.assertEqual(estimate_stl_bytes(payload), 2 * len(payload))

    def test_predicted_codec_cost_and_user_override(self):
        link = LinkProfile(fixed_s=0.01, ratio=0.5, codec_per_mib=0.02)
        slow, encode = link.upload(2 * MIB, 2, "auto")
        self.assertTrue(encode)
        self.assertAlmostEqual(slow, 0.55)
        fast, encode = link.upload(2 * MIB, 100, "auto")
        self.assertFalse(encode)
        self.assertAlmostEqual(fast, 0.03)
        self.assertFalse(link.upload(MIB, 2, "off")[1])
        self.assertTrue(link.upload(MIB, 100, "gzip")[1])

    def test_auto_requires_absolute_and_relative_savings(self):
        link = LinkProfile(fixed_s=0.25)
        # At 14 MiB/s the default prior predicts a 3% win. At 10 it predicts 15%.
        self.assertFalse(link.upload(20 * MIB, 14, "auto")[1])
        self.assertTrue(link.upload(20 * MIB, 10, "auto")[1])
        self.assertFalse(link.upload(128 * 1024, 10, "auto")[1])
        self.assertTrue(link.upload(128 * 1024, 10, "gzip")[1])
        self.assertFalse(link.upload(20 * MIB, 1, "off")[1])
        self.assertAlmostEqual(link.upload(20 * MIB, 14, "auto")[0], 0.25 + 20 / 14)

    def test_put_throughput_excludes_fixed_work_and_guards_against_buffering(self):
        with patch.dict(os.environ, PET_NODE_TOKEN="test"):
            worker = Node(threading.Event())
        self.addCleanup(worker.client.close)
        worker.profile.fixed_s = .029
        for send, receive in ((.002, .001), (.001, .002)):
            with self.subTest(send=send):
                worker.profile.up = None
                worker.payload_rate("up", MIB // 8, .050, probe=True,
                                    send_s=send, receive_s=receive)
                self.assertAlmostEqual(worker.profile.up, 62.5)
                self.assertFalse(worker.profile.upload(20 * MIB, worker.profile.up, "auto")[1])
        # An older coordinator does not report a receive span.
        worker.profile.up = None
        worker.payload_rate("up", MIB // 8, .050, probe=True, send_s=.002)
        self.assertAlmostEqual(worker.profile.up, .125 / .021)
        worker.payload_rate("down", MIB, .129)
        self.assertAlmostEqual(worker.profile.down, 10)

    def test_recent_bulk_put_outweighs_a_noisy_probe_but_expires(self):
        with patch.dict(os.environ, PET_NODE_TOKEN="test", PET_NODE_PROBE_SECONDS="1"):
            worker = Node(threading.Event())
        self.addCleanup(worker.client.close)
        with patch("server.processing_node.time.monotonic", side_effect=[0, 1, 2, 3]):
            worker.payload_rate("up", 10 * MIB, .20, send_s=.2, receive_s=.2)
            for expected in (45.5, 19.175, 9.96125):
                worker.payload_rate("up", MIB // 8, .05, probe=True, send_s=.025, receive_s=.02)
                self.assertAlmostEqual(worker.profile.up, expected)
        self.assertTrue(worker.profile.upload(20 * MIB, worker.profile.up, "auto")[1])

    def test_worker_rechecks_rate_before_compressing_and_skips_probe(self):
        with patch.dict(os.environ, PET_NODE_TOKEN="test", PET_WRITE_MIB_S="0", PET_NODE_LIMIT_FILE=""):
            worker = Node(threading.Event())
        worker.client.close()
        requests = []

        def record(request):
            requests.append((request.headers["content-encoding"], request.read()))
            return httpx.Response(200, json={"decode_s": .01})

        payload = b"mesh" * 65536
        with httpx.Client(transport=httpx.MockTransport(record), base_url="http://test/") as client:
            worker.client = client
            worker.profile.up = 2
            worker.write("result", payload, mode="auto")
            self.assertEqual(requests[0][0], "gzip")
            self.assertEqual(gzip.decompress(requests[0][1]), payload)
            self.assertLess(worker.profile.ratio, .55)
            worker.profile.up = 100
            with patch("server.processing_node.gzip.compress") as encode:
                worker.write("result", payload, mode="auto")
                worker.profile.up = 1
                worker.write("probe", payload)
                encode.assert_not_called()
            self.assertEqual(requests[1:], [("identity", payload)] * 2)
