"""V3 envelopes, measured events and real service-stop recovery."""
import json
import socket
import tempfile
import unittest
from pathlib import Path

from socketlab.core import recv_frame, send_frame
from socketlab.transfer import Catalog, FileService, TransferError, digest, partial_info, pull, rpc


class V3TransferTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.source = self.root / "真实文件.bin"
        self.source.write_bytes(bytes(range(256)) * 4096)
        self.catalog = Catalog(self.root / "shared")
        self.meta = self.catalog.import_file(self.source)
        self.token = "v3-test-secret"
        self.service = FileService(self.catalog, port=0, token=self.token)
        self.host, self.port = self.service.address

    def tearDown(self):
        self.service.close()
        self.tmp.cleanup()

    def test_envelope_echo_version_auth_and_offset(self):
        reply = rpc(self.host, self.port, self.token, {"op": "list", "request_id": "protocol-check"})
        self.assertEqual(reply["version"], 1)
        self.assertEqual(reply["request_id"], "protocol-check")
        with self.assertRaises(TransferError) as ctx:
            rpc(self.host, self.port, self.token, {"op": "list", "version": 99, "request_id": "old-version"})
        self.assertEqual(ctx.exception.code, "VERSION_UNSUPPORTED")
        self.assertFalse(ctx.exception.retryable)
        with self.assertRaises(TransferError) as ctx:
            rpc(self.host, self.port, "wrong-token", {"op": "list"})
        self.assertEqual(ctx.exception.code, "AUTH_FAILED")
        self.assertFalse(ctx.exception.retryable)
        with socket.create_connection((self.host, self.port)) as sock:
            send_frame(sock, json.dumps({"op": "get", "id": self.meta["id"], "offset": -1,
                       "token": self.token, "version": 1, "request_id": "offset-check"}).encode())
            reply = json.loads(recv_frame(sock))
        self.assertEqual(reply["code"], "INVALID_OFFSET")
        self.assertEqual(reply["request_id"], "offset-check")
        self.assertEqual(reply["stage"], "request")

    def test_measured_events_and_stable_partial_info(self):
        events = []
        result = pull(self.host, self.port, self.token, self.meta["id"], self.root / "received",
                      on_event=events.append, request_id="measured-transfer", namespace="test-space")
        self.assertTrue(result["verified"])
        self.assertEqual(result["request_id"], "measured-transfer")
        for name in ["connect_ms", "metadata_ms", "first_byte_ms", "receive_ms", "verify_ms"]:
            self.assertGreaterEqual(result["metrics"][name], 0)
        self.assertEqual(result["metrics"]["bytes_received"], self.meta["size"])
        stages = [e["type"] for e in events]
        self.assertLess(stages.index("connected"), stages.index("metadata"))
        self.assertLess(stages.index("receive_complete"), stages.index("verified"))
        self.assertLess(stages.index("verified"), stages.index("published"))
        self.assertNotIn(self.token, json.dumps(events))
        info = partial_info(self.root / "received", self.meta["id"], self.meta["sha256"], "test-space")
        self.assertEqual(info["bytes"], 0)
        self.assertTrue(info["path"].endswith(".part"))
        self.assertEqual(digest(self.root / "received" / result["saved_as"]), digest(self.source))

    def test_corrupt_stream_rejected_and_source_unchanged(self):
        events = []
        dest = self.root / "bad"
        with self.assertRaises(TransferError) as ctx:
            pull(self.host, self.port, self.token, self.meta["id"], dest,
                 on_event=events.append, fault="corrupt")
        self.assertEqual(ctx.exception.code, "INTEGRITY_FAILED")
        self.assertEqual(ctx.exception.stage, "verify")
        self.assertFalse(ctx.exception.retryable)
        self.assertFalse(list(dest.iterdir()))
        self.assertEqual(digest(self.catalog.get(self.meta["id"])[1]), self.meta["sha256"])
        self.assertTrue(any(e["type"] == "fault" for e in events))
        self.assertEqual(events[-1]["code"], "INTEGRITY_FAILED")
        empty = self.root / "empty.txt"
        empty.write_bytes(b"")
        meta = self.catalog.import_file(empty)
        with self.assertRaises(TransferError) as ctx:
            pull(self.host, self.port, self.token, meta["id"], dest, fault="corrupt")
        self.assertEqual(ctx.exception.code, "FAULT_NOT_APPLICABLE")

    def test_service_stop_interrupts_and_restart_resumes(self):
        # Exceed the TCP send buffer: stopping the service must interrupt an
        # accepted stream, rather than merely prevent the next connection.
        large = self.root / "large.bin"
        large.write_bytes(bytes(range(256)) * 65536)
        meta = self.catalog.import_file(large)
        stopped = []
        dest = self.root / "resumed"

        def progress(done, total, offset):
            if done >= 65536 and not stopped:
                stopped.append(True)
                self.service.close()

        with self.assertRaises(TransferError) as ctx:
            pull(self.host, self.port, self.token, meta["id"], dest,
                 progress=progress, rate_mib=4, namespace="restart-test")
        self.assertTrue(stopped)
        self.assertTrue(ctx.exception.retryable)
        self.assertIn(ctx.exception.code, {"CONNECTION_CLOSED", "TIMEOUT"})
        info = partial_info(dest, meta["id"], meta["sha256"], "restart-test")
        self.assertGreater(info["bytes"], 0)
        self.assertLess(info["bytes"], meta["size"])
        self.service = FileService(self.catalog, port=self.port, token=self.token)
        result = pull(self.host, self.port, self.token, meta["id"], dest, namespace="restart-test")
        self.assertEqual(result["resumed_bytes"], info["bytes"])
        self.assertTrue(result["verified"])
        self.assertEqual(digest(dest / result["saved_as"]), meta["sha256"])

    def test_stopped_listener_reports_connection_stage(self):
        self.service.close()
        with self.assertRaises(TransferError) as ctx:
            pull(self.host, self.port, self.token, self.meta["id"], self.root / "unavailable")
        self.assertEqual(ctx.exception.code, "CONNECT_FAILED")
        self.assertEqual(ctx.exception.stage, "connect")
        self.assertTrue(ctx.exception.retryable)


if __name__ == "__main__":
    unittest.main()
