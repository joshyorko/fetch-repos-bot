"""Reconcile expected identities against queue state and durable results.

Pure function: no I/O except the injected ``verify_artifact`` callable, so every
accounting rule is unit-tested (tests/test_reconcile.py).

Completeness and success are separate:

* **complete**: every expected identity is accounted for. The manifest is final,
  no identity is missing, pending or still reserved, no duplicate/unexpected work
  exists and every finished item has its durable result.
* **success**: complete *and* every accepted identity succeeded with a verified
  artifact and the producer rejected nothing.

Ordinary SQLite/Redis/DocDB queues have no claim fencing. An interrupted worker
may publish a result before its input is released, and after orphan recovery the
item is processed again. Results that share a source item are attempts of one
identity: the latest finished attempt is final, earlier ones are reported as
``superseded``. Results for one identity coming from *different* source items
are duplicates, and that makes the run incomplete.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Iterable
from typing import Any

PENDING, IN_PROGRESS, COMPLETED, FAILED = "PENDING", "IN_PROGRESS", "COMPLETED", "FAILED"
STATUS_ORDER = ("succeeded", "failed", "rejected", "unfinished", "missing", "unexpected")


def _key(value: str | None) -> str | None:
    return value.casefold() if isinstance(value, str) else None


def _payload(item: dict) -> dict:
    payload = item.get("payload")
    return payload if isinstance(payload, dict) else {}


def _attempt_brief(result: dict) -> dict:
    p = _payload(result)
    return {
        "attempt_id": p.get("attempt_id"),
        "worker_id": p.get("worker_id"),
        "status": p.get("status"),
        "error_code": p.get("error_code"),
        "started_at": p.get("started_at"),
        "ended_at": p.get("ended_at"),
        "duration_ms": p.get("duration_ms"),
        "log": p.get("log"),
    }


def reconcile(
    manifest: dict | None,
    repo_items: Iterable[dict],
    results: Iterable[dict],
    verify_artifact: Callable[[dict | None], tuple[bool, str]],
    attempt_logs: Iterable[dict] = (),
) -> dict[str, Any]:
    issues: list[dict] = []
    repo_items = list(repo_items)
    results = list(results)
    attempt_logs = list(attempt_logs)

    if manifest is None:
        issues.append({"kind": "manifest_missing", "detail": "producer did not publish a manifest"})
        manifest = {"complete": False, "entries": [], "seed_failures": []}
    if not manifest.get("complete"):
        issues.append({"kind": "manifest_incomplete", "detail": "production did not finish"})
    for failure in manifest.get("seed_failures", []):
        issues.append({"kind": "seed_failed", "detail": failure})

    entries = manifest.get("entries", [])
    accepted = {_key(e["repo_key"]): e for e in entries if e.get("accepted")}
    rejected = [e for e in entries if not e.get("accepted")]

    # Index queue items and results by identity.
    items_by_key: dict[str, list[dict]] = defaultdict(list)
    unexpected_items: list[dict] = []
    for item in repo_items:
        key = _key(_payload(item).get("repo_key"))
        if key in accepted:
            items_by_key[key].append(item)
        else:
            unexpected_items.append(item)

    results_by_key: dict[str, list[dict]] = defaultdict(list)
    unexpected_results: list[dict] = []
    seen_attempts: dict[str, int] = defaultdict(int)
    for result in results:
        p = _payload(result)
        if p.get("attempt_id"):
            seen_attempts[p["attempt_id"]] += 1
        key = _key(p.get("repo_key"))
        if key in accepted:
            results_by_key[key].append(result)
        else:
            unexpected_results.append(result)
    duplicate_attempts = sorted(a for a, n in seen_attempts.items() if n > 1)
    for attempt in duplicate_attempts:
        issues.append({"kind": "duplicate_result", "attempt_id": attempt,
                       "detail": "the same attempt was published more than once"})

    # Every queue item is accounted by id first, so unfinished claims can never hide
    # behind a duplicate or an unexpected identity.
    for item in repo_items:
        state, key = item.get("state"), _payload(item).get("repo_key")
        if state == PENDING:
            issues.append({"kind": "pending", "repo_key": key, "item_id": item["id"],
                           "detail": "never reserved by a worker"})
        elif state == IN_PROGRESS:
            issues.append({"kind": "still_reserved", "repo_key": key, "item_id": item["id"],
                           "detail": "claimed by a worker that did not release it "
                                     "(interrupted?); recover only after workers stop"})
        elif state not in (COMPLETED, FAILED):
            issues.append({"kind": "unknown_state", "repo_key": key, "item_id": item["id"],
                           "detail": str(state)})

    resulted_attempts = set(seen_attempts)
    abandoned_by_key: dict[str, list[dict]] = defaultdict(list)
    for entry in attempt_logs:
        # No result and no finish line: the worker died mid-attempt.
        if entry.get("attempt_id") not in resulted_attempts and not entry.get("finished"):
            abandoned_by_key[_key(entry.get("repo_key")) or ""].append(entry)

    identities: list[dict] = []
    superseded = 0
    for key, entry in accepted.items():
        record: dict[str, Any] = {
            "repo_key": entry["repo_key"],
            "name": entry.get("name"),
            "url": entry.get("url"),
            "manifest_index": entry.get("index"),
            "attempts": [],
            "abandoned_attempts": [
                {k: a.get(k) for k in ("attempt_id", "worker_id", "started_at", "log")}
                for a in abandoned_by_key.get(key, [])
            ],
        }
        items = items_by_key.get(key, [])
        if not items:
            record.update(status="missing", reason="NO_QUEUE_ITEM")
            issues.append({"kind": "missing", "repo_key": entry["repo_key"],
                           "detail": "expected identity was never enqueued"})
            identities.append(record)
            continue
        if len(items) > 1:
            issues.append({"kind": "duplicate_item", "repo_key": entry["repo_key"],
                           "detail": f"{len(items)} queue items share this identity",
                           "item_ids": [i["id"] for i in items]})
        unfinished = [i for i in items if i.get("state") not in (COMPLETED, FAILED)]
        item = unfinished[0] if unfinished else items[0]
        record.update(item_id=item["id"], item_state=item.get("state"),
                      item_ids=[i["id"] for i in items])

        own = [r for r in results_by_key.get(key, []) if _payload(r).get("source_item_id") == item["id"]]
        foreign = [r for r in results_by_key.get(key, []) if r not in own]
        if foreign:
            issues.append({"kind": "duplicate_result", "repo_key": entry["repo_key"],
                           "detail": "results from another queue item for this identity",
                           "result_ids": [r["id"] for r in foreign]})
        own.sort(key=lambda r: (_payload(r).get("ended_at") or "", r.get("id") or ""))
        record["attempts"] = [_attempt_brief(r) for r in own]
        superseded += max(len(own) - 1, 0)
        final = _payload(own[-1]) if own else None

        state = item.get("state")
        if state == PENDING:
            record.update(status="unfinished", reason="PENDING")
        elif state == IN_PROGRESS:
            record.update(status="unfinished", reason="STILL_RESERVED")
        elif state == FAILED:
            record.update(
                status="failed",
                reason=item.get("error_code") or (final or {}).get("error_code") or "FAILED",
                error_category=(item.get("exception_type") or "").lower() or None,
                message=item.get("error_message") or (final or {}).get("message"),
                output="none" if final is None else "result",
            )
        elif state == COMPLETED:
            if final is None:
                record.update(status="unfinished", reason="RESULT_MISSING")
                issues.append({"kind": "missing_result", "repo_key": entry["repo_key"],
                               "item_id": item["id"],
                               "detail": "item released DONE without a durable result"})
            elif final.get("status") != "success":
                record.update(status="failed", reason=final.get("error_code") or "INCONSISTENT",
                              message=final.get("message"))
                issues.append({"kind": "inconsistent", "repo_key": entry["repo_key"],
                               "detail": "item DONE but final result is not success"})
            else:
                ok, why = verify_artifact(final.get("artifact"))
                record["artifact_verified"] = ok
                if ok:
                    record.update(status="succeeded", reason=None)
                else:
                    record.update(status="failed", reason="ARTIFACT_UNVERIFIED", message=why)
        else:
            record.update(status="unfinished", reason=f"STATE_{state}")

        if final is not None:
            record["final"] = {
                k: final.get(k)
                for k in ("attempt_id", "worker_id", "status", "commit", "artifact", "log",
                          "started_at", "ended_at", "duration_ms", "error_code", "message")
            }
        identities.append(record)

    for e in rejected:
        identities.append({
            "repo_key": e.get("repo_key"), "name": e.get("name"), "url": e.get("url"),
            "manifest_index": e.get("index"), "status": "rejected", "reason": e.get("reason"),
            "attempts": [], "abandoned_attempts": [],
        })

    for item in unexpected_items:
        p = _payload(item)
        identity = p.get("repo_key") or f"item:{item['id']}"
        has_output = any(_payload(r).get("source_item_id") == item["id"] for r in unexpected_results)
        identities.append({
            "repo_key": identity, "name": p.get("Name"), "url": p.get("URL"),
            "item_id": item["id"], "item_state": item.get("state"), "status": "unexpected",
            "reason": item.get("error_code") or "NOT_IN_MANIFEST",
            "message": item.get("error_message"), "output": "result" if has_output else "none",
            "attempts": [], "abandoned_attempts": [],
        })
        issues.append({"kind": "unexpected_item", "repo_key": identity, "item_id": item["id"],
                       "detail": f"queue item not in the manifest (state {item.get('state')}, "
                                 f"{'with' if has_output else 'no'} output)"})
    orphan_results = [r for r in unexpected_results
                      if not any(_payload(r).get("source_item_id") == i["id"] for i in unexpected_items)]
    for r in orphan_results:
        issues.append({"kind": "unexpected_result", "result_id": r.get("id"),
                       "repo_key": _payload(r).get("repo_key"),
                       "detail": "result for an identity outside the manifest"})

    counts = {s: sum(1 for i in identities if i["status"] == s) for s in STATUS_ORDER}
    counts.update(
        expected=len(accepted) + len(rejected),
        accepted=len(accepted),
        superseded_attempts=superseded,
        abandoned_attempts=sum(len(i["abandoned_attempts"]) for i in identities),
        duplicates=sum(1 for i in issues if i["kind"] in {"duplicate_item", "duplicate_result"}),
        still_reserved=sum(1 for i in issues if i["kind"] == "still_reserved"),
        pending=sum(1 for i in issues if i["kind"] == "pending"),
        missing_results=sum(1 for i in issues if i["kind"] == "missing_result"),
        results=len(results),
    )
    blocking = {"manifest_missing", "manifest_incomplete", "seed_failed", "missing", "pending",
                "still_reserved", "missing_result", "duplicate_item", "duplicate_result",
                "unexpected_item", "unexpected_result", "unknown_state"}
    complete = not any(i["kind"] in blocking for i in issues)
    success = complete and counts["succeeded"] == len(accepted) and not rejected
    verdict = "success" if success else ("completed_with_failures" if complete else "incomplete")

    return {
        "complete": complete,
        "success": success,
        "verdict": verdict,
        "counts": counts,
        "identities": sorted(identities, key=lambda i: (STATUS_ORDER.index(i["status"]),
                                                       str(i.get("repo_key")).casefold())),
        "issues": issues,
        "workers": _workers(results, attempt_logs, resulted_attempts),
    }


def _workers(results: list[dict], attempt_logs: list[dict], resulted: set[str]) -> list[dict]:
    stats: dict[str, dict] = {}

    def slot(worker: str | None) -> dict:
        return stats.setdefault(worker or "unknown", {
            "worker_id": worker or "unknown", "attempts": 0, "succeeded": 0, "failed": 0,
            "abandoned": 0, "busy_ms": 0, "first_start": None, "last_end": None, "spans": [],
        })

    for r in results:
        p = _payload(r)
        s = slot(p.get("worker_id"))
        s["attempts"] += 1
        s["succeeded" if p.get("status") == "success" else "failed"] += 1
        s["busy_ms"] += int(p.get("duration_ms") or 0)
        start, end = p.get("started_at"), p.get("ended_at")
        if start and (s["first_start"] is None or start < s["first_start"]):
            s["first_start"] = start
        if end and (s["last_end"] is None or end > s["last_end"]):
            s["last_end"] = end
        s["spans"].append({"repo_key": p.get("repo_key"), "status": p.get("status"),
                           "started_at": start, "ended_at": end})
    for a in attempt_logs:
        if a.get("attempt_id") in resulted:
            continue
        s = slot(a.get("worker_id"))
        s["attempts"] += 1
        status = "failed" if a.get("finished") else "abandoned"  # finished = failed without output
        s["failed" if a.get("finished") else "abandoned"] += 1
        s["spans"].append({"repo_key": a.get("repo_key") or f"item:{(a.get('item_id') or '')[:8]}",
                           "status": status, "started_at": a.get("started_at"),
                           "ended_at": a.get("last_seen_at")})
    return sorted(stats.values(), key=lambda s: s["worker_id"])
