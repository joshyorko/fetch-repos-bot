"""Artifact verification and dashboard rendering against a temp run dir."""

import json
import tempfile
import unittest
from pathlib import Path

from dashboard import render
from fetchbot import artifacts
from fetchbot.reconcile import reconcile


class ArtifactTest(unittest.TestCase):
    def test_zip_describe_verify_and_tamper(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp)
            src = run / "src"
            (src / "sub").mkdir(parents=True)
            (src / "sub" / "f.txt").write_text("hello")
            out = run / "artifacts" / "a.zip"
            artifacts.zip_directory(src, out)
            ref = artifacts.describe(out, run)
            self.assertEqual(artifacts.verify(ref, run), (True, "verified"))
            first = ref["sha256"]
            artifacts.zip_directory(src, out)  # deterministic bytes
            self.assertEqual(artifacts.sha256_file(out), first)
            out.write_bytes(out.read_bytes() + b"x")
            self.assertFalse(artifacts.verify(ref, run)[0])
            self.assertFalse(artifacts.verify({"path": "../x.zip", "sha256": "0"}, run)[0])
            self.assertFalse(artifacts.verify(None, run)[0])


class DashboardTest(unittest.TestCase):
    def test_renders_all_states(self):
        manifest = {"complete": True, "seed_failures": [], "entries": [
            {"index": 0, "repo_key": "o/a", "accepted": True},
            {"index": 1, "repo_key": "o/b", "accepted": True},
            {"index": 2, "repo_key": "o/#row-2", "accepted": False, "reason": "MISSING_URL"}]}
        items = [{"id": "1", "state": "COMPLETED", "payload": {"repo_key": "o/a"}},
                 {"id": "2", "state": "IN_PROGRESS", "payload": {"repo_key": "o/b"}}]
        results = [{"id": "r", "payload": {"repo_key": "o/a", "source_item_id": "1", "attempt_id": "A",
                                           "status": "success", "worker_id": "worker-1",
                                           "started_at": "2026-01-01T00:00:00+00:00",
                                           "ended_at": "2026-01-01T00:00:02+00:00", "duration_ms": 2000,
                                           "artifact": {"path": "a.zip", "sha256": "x", "bytes": 10}}}]
        report = reconcile(manifest, items, results, lambda ref: (True, "ok"))
        report.update(run_id="t", generated_at="2026-01-01T00:00:05+00:00", adapter="SQLiteAdapter",
                      queues={"seed": "s", "repos": "r", "results": "x"}, manifest=None,
                      launches=[], recoveries=[], final_archive={})
        with tempfile.TemporaryDirectory() as tmp:
            html = render.render(report, Path(tmp)).read_text()
        self.assertIn("Incomplete", html)
        self.assertIn("still_reserved", html)
        self.assertIn("o/#row-2", html)
        self.assertIn("worker-1", html)
        json.dumps(report)  # report stays JSON-serializable


if __name__ == "__main__":
    unittest.main()
