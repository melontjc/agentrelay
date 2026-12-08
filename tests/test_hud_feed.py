import json
import os
from pathlib import Path
import tempfile
import unittest

from agentrelay.hud_feed import public_status, write_status
from agentrelay.protocol import Rejected


class HudFeedTests(unittest.TestCase):
    def task(self):
        return {
            "project_id": "DEMO",
            "id": "DEMO-001",
            "status": "REVIEW",
            "owner": "neon",
            "next_action": "start_owner_manually",
            "context": "example task body",
            "head_sha": "0" * 40,
        }

    def test_only_exports_display_fields(self):
        self.assertEqual(public_status(self.task(), now=123), {
            "version": 1, "project_id": "DEMO", "task_id": "DEMO-001",
            "status": "REVIEW", "owner": "neon", "observed_at": 123,
        })
        stale = public_status(dict(self.task(), next_action="rebind_head_manually"), now=124)
        self.assertEqual((stale["status"], stale["owner"]), ("STALE", None))

    def test_replaces_atomically_without_following_output_symlink(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            output = root / "status.json"
            write_status(output, self.task())
            self.assertEqual(json.loads(output.read_text())["owner"], "neon")
            write_status(output, dict(self.task(), status="FINALIZE", owner="sol"))
            self.assertEqual(json.loads(output.read_text())["owner"], "sol")
            self.assertEqual([p.name for p in root.iterdir()], [output.name])
            target = root / "leave-alone"
            target.write_text("untouched")
            output.unlink()
            try:
                output.symlink_to(target)
            except OSError as exc:
                if os.name == "nt" and getattr(exc, "winerror", None) == 1314:
                    self.skipTest("creating symlinks on Windows requires Developer Mode or elevation")
                raise
            with self.assertRaises(Rejected):
                write_status(output, self.task())
            self.assertEqual(target.read_text(), "untouched")
