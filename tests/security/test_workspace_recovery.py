import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from services.tool_gateway.server import GatewaySession


class WorkspaceRecoveryTests(unittest.TestCase):
    def test_prior_revision_preserved_and_audit_digests(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            workspace = root / "work"
            gate = GatewaySession(workspace=workspace, audit_path=root / "audit", reviewer=lambda _: True)
            try:
                def write(text):
                    preview = gate.request("write_file", {"path": "notes.md", "content": text})
                    return gate.decide(preview["payload"]["request_id"], True)["payload"]
                self.assertEqual(write("first")["status"], "ok")
                self.assertFalse((workspace / ".angela-recovery").exists())
                before = hashlib.sha256(b"first").hexdigest()
                after = hashlib.sha256(b"second").hexdigest()
                result = write("second")
                self.assertEqual(result["status"], "ok")
                self.assertIn(before, result["output"])
                snapshot = workspace / ".angela-recovery" / before
                self.assertEqual(snapshot.read_bytes(), b"first")
                self.assertEqual(snapshot.stat().st_mode & 0o777, 0o600)
                self.assertEqual((workspace / "notes.md").read_text(), "second")
                events = [json.loads(row) for row in (root / "audit").read_text().splitlines()]
                self.assertEqual(events[-1]["before_revision"], before)
                self.assertEqual(events[-1]["after_revision"], after)
                with self.assertRaises(ValueError):
                    gate.request("read_file", {"path": f".angela-recovery/{before}"})
            finally:
                gate.close()

    def test_failed_snapshot_does_not_overwrite_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            workspace = root / "work"
            workspace.mkdir(mode=0o700)
            (workspace / "notes.md").write_text("old")
            (workspace / ".angela-recovery").symlink_to(root, target_is_directory=True)
            gate = GatewaySession(workspace=workspace, audit_path=root / "audit", reviewer=lambda _: True)
            try:
                proposed = gate.request("write_file", {"path": "notes.md", "content": "new"})
                result = gate.decide(proposed["payload"]["request_id"], True)["payload"]
                self.assertEqual(result["status"], "error")
                self.assertEqual((workspace / "notes.md").read_text(), "old")
            finally:
                gate.close()
