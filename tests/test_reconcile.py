"""Accounting rules of fetchbot.reconcile (pure, no queue or filesystem)."""

import unittest

from fetchbot.reconcile import reconcile

OK = lambda ref: (True, "verified") if ref else (False, "no artifact reference")  # noqa: E731


def manifest(*keys, rejected=(), complete=True):
    entries = [{"index": i, "repo_key": k, "name": k.split("/")[1], "accepted": True}
               for i, k in enumerate(keys)]
    entries += [{"index": 100 + i, "repo_key": k, "accepted": False, "reason": r}
                for i, (k, r) in enumerate(rejected)]
    return {"complete": complete, "entries": entries, "seed_failures": []}


def item(item_id, key, state="COMPLETED", **extra):
    return {"id": item_id, "state": state, "payload": {"repo_key": key, "Name": key}, **extra}


def result(rid, key, source, status="success", attempt=None, ended="2026-01-01T00:00:01",
           worker="w1"):
    return {"id": rid, "state": "COMPLETED", "payload": {
        "repo_key": key, "source_item_id": source, "attempt_id": attempt or rid, "status": status,
        "worker_id": worker, "started_at": "2026-01-01T00:00:00", "ended_at": ended,
        "duration_ms": 1000, "artifact": {"path": f"a/{rid}.zip", "sha256": "x"} if status == "success" else None,
        "error_code": None if status == "success" else "GIT_ERROR"}}


class ReconcileTest(unittest.TestCase):
    def test_clean_success(self):
        r = reconcile(manifest("o/a", "o/b"), [item("1", "o/a"), item("2", "o/b")],
                      [result("r1", "o/a", "1"), result("r2", "o/b", "2", worker="w2")], OK)
        self.assertEqual(r["verdict"], "success")
        self.assertTrue(r["complete"] and r["success"])
        self.assertEqual(r["counts"]["succeeded"], 2)
        self.assertEqual({w["worker_id"] for w in r["workers"]}, {"w1", "w2"})

    def test_empty_input_is_complete_success(self):
        r = reconcile(manifest(), [], [], OK)
        self.assertEqual((r["complete"], r["success"], r["counts"]["expected"]), (True, True, 0))

    def test_rejected_rows_are_complete_but_not_success(self):
        r = reconcile(manifest("o/a", rejected=[("o/#row-3", "MISSING_URL")]),
                      [item("1", "o/a")], [result("r1", "o/a", "1")], OK)
        self.assertEqual(r["verdict"], "completed_with_failures")
        self.assertEqual(r["counts"]["rejected"], 1)

    def test_failed_with_and_without_output(self):
        r = reconcile(manifest("o/a", "o/b"),
                      [item("1", "o/a", "FAILED", error_code="GIT_ERROR", exception_type="BUSINESS"),
                       item("2", "o/b", "FAILED", error_code="UNEXPECTED_ERROR")],
                      [result("r1", "o/a", "1", status="failed")], OK)
        self.assertTrue(r["complete"])
        by = {i["repo_key"]: i for i in r["identities"]}
        self.assertEqual(by["o/a"]["output"], "result")
        self.assertEqual(by["o/b"]["output"], "none")
        self.assertEqual(by["o/b"]["reason"], "UNEXPECTED_ERROR")

    def test_still_reserved_blocks_completeness(self):
        r = reconcile(manifest("o/a"), [item("1", "o/a", "IN_PROGRESS")], [], OK,
                      attempt_logs=[{"attempt_id": "x", "repo_key": "o/a", "worker_id": "w9"}])
        self.assertFalse(r["complete"])
        self.assertEqual(r["counts"]["still_reserved"], 1)
        self.assertEqual(r["counts"]["abandoned_attempts"], 1)

    def test_duplicate_items_both_reserved_are_all_counted(self):
        r = reconcile(manifest("o/a"), [item("1", "o/a", "IN_PROGRESS"), item("2", "o/a", "IN_PROGRESS")],
                      [], OK)
        self.assertFalse(r["complete"])
        self.assertEqual(r["counts"]["still_reserved"], 2)
        self.assertEqual(r["counts"]["unfinished"], 1)
        self.assertGreaterEqual(r["counts"]["duplicates"], 1)

    def test_unexpected_reserved_item_is_still_reserved(self):
        bad = {"id": "9", "state": "IN_PROGRESS", "payload": {"oops": True}}
        r = reconcile(manifest("o/a"), [item("1", "o/a"), bad], [result("r1", "o/a", "1")], OK)
        self.assertEqual(r["counts"]["still_reserved"], 1)
        self.assertFalse(r["complete"])

    def test_finished_attempt_without_result_is_not_abandoned(self):
        bad = {"id": "9", "state": "FAILED", "payload": {"oops": True}, "error_code": "MISSING_FIELDS"}
        r = reconcile(manifest("o/a"), [item("1", "o/a"), bad], [result("r1", "o/a", "1")], OK,
                      attempt_logs=[{"attempt_id": "z", "item_id": "9", "worker_id": "w1",
                                     "finished": True}])
        self.assertEqual(r["counts"]["abandoned_attempts"], 0)
        self.assertEqual(sum(w["abandoned"] for w in r["workers"]), 0)

    def test_pending_blocks_completeness(self):
        r = reconcile(manifest("o/a"), [item("1", "o/a", "PENDING")], [], OK)
        self.assertEqual((r["complete"], r["counts"]["pending"]), (False, 1))

    def test_crash_after_result_then_retry_is_superseded_not_duplicate(self):
        r = reconcile(manifest("o/a"), [item("1", "o/a")],
                      [result("r1", "o/a", "1", ended="2026-01-01T00:00:01", worker="w1"),
                       result("r2", "o/a", "1", ended="2026-01-01T00:00:09", worker="w2")], OK)
        self.assertTrue(r["complete"])
        self.assertEqual(r["counts"]["superseded_attempts"], 1)
        self.assertEqual(r["counts"]["duplicates"], 0)
        self.assertEqual(r["identities"][0]["final"]["worker_id"], "w2")

    def test_duplicate_queue_items_and_foreign_results(self):
        r = reconcile(manifest("o/a"), [item("1", "o/a"), item("2", "o/a")],
                      [result("r1", "o/a", "1"), result("r2", "o/a", "2")], OK)
        self.assertFalse(r["complete"])
        self.assertGreaterEqual(r["counts"]["duplicates"], 2)

    def test_same_attempt_published_twice(self):
        r = reconcile(manifest("o/a"), [item("1", "o/a")],
                      [result("r1", "o/a", "1", attempt="A"), result("r2", "o/a", "1", attempt="A")], OK)
        self.assertFalse(r["complete"])

    def test_missing_identity(self):
        r = reconcile(manifest("o/a", "o/b"), [item("1", "o/a")], [result("r1", "o/a", "1")], OK)
        self.assertEqual((r["complete"], r["counts"]["missing"]), (False, 1))

    def test_done_without_result(self):
        r = reconcile(manifest("o/a"), [item("1", "o/a")], [], OK)
        self.assertEqual((r["complete"], r["counts"]["missing_results"]), (False, 1))

    def test_malformed_unexpected_item_without_output(self):
        bad = {"id": "9", "state": "FAILED", "payload": {"oops": True}, "error_code": "MISSING_FIELDS"}
        r = reconcile(manifest("o/a"), [item("1", "o/a"), bad], [result("r1", "o/a", "1")], OK)
        self.assertFalse(r["complete"])
        unexpected = [i for i in r["identities"] if i["status"] == "unexpected"]
        self.assertEqual(unexpected[0]["output"], "none")
        self.assertEqual(unexpected[0]["reason"], "MISSING_FIELDS")

    def test_unverified_artifact_is_failure(self):
        r = reconcile(manifest("o/a"), [item("1", "o/a")], [result("r1", "o/a", "1")],
                      lambda ref: (False, "artifact digest mismatch"))
        self.assertEqual(r["verdict"], "completed_with_failures")
        self.assertEqual(r["identities"][0]["reason"], "ARTIFACT_UNVERIFIED")

    def test_incomplete_or_missing_manifest(self):
        self.assertFalse(reconcile(manifest("o/a", complete=False), [item("1", "o/a")],
                                   [result("r1", "o/a", "1")], OK)["complete"])
        self.assertEqual(reconcile(None, [], [], OK)["verdict"], "incomplete")


if __name__ == "__main__":
    unittest.main()
