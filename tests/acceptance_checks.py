"""Independent assertions over a finished run dir (used by scripts/acceptance.sh).

Re-verifies what the Reporter claims instead of trusting its exit code: unique
identities, readable artifacts after every worker exited (digest recomputed
here), worker overlap, per-attempt logs and absence of the test token.

    python3 -I tests/acceptance_checks.py <scenario> <run_dir> [token]
"""

from __future__ import annotations

import hashlib
import json
import sys
import zipfile
from collections import Counter
from datetime import datetime
from pathlib import Path


def fail(msg: str) -> None:
    print(f"ACCEPTANCE FAIL: {msg}")
    sys.exit(1)


def check(cond: bool, msg: str) -> None:
    if not cond:
        fail(msg)
    print(f"  ok  {msg}")


def ts(v: str) -> float:
    return datetime.fromisoformat(v.replace("Z", "+00:00")).timestamp()


def common(run: Path, report: dict, token: str | None) -> None:
    # Rejected DUPLICATE_IDENTITY rows intentionally repeat a key; final identities must not.
    keys = [i["repo_key"].casefold() for i in report["identities"] if i["status"] != "rejected"]
    dupes = [k for k, n in Counter(keys).items() if n > 1]
    check(not dupes, f"final result identities are unique ({len(keys)} identities)")
    results = [a["attempt_id"] for i in report["identities"] for a in i.get("attempts", [])]
    check(len(results) == len(set(results)), "no attempt published twice")
    for ident in report["identities"]:
        if ident["status"] != "succeeded":
            continue
        ref = ident["final"]["artifact"]
        path = run / ref["path"]
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        if digest != ref["sha256"]:
            fail(f"digest mismatch for {ident['repo_key']}")
        with zipfile.ZipFile(path) as z:
            if z.testzip() is not None or not z.namelist():
                fail(f"unreadable archive for {ident['repo_key']}")
        for attempt in ident["attempts"]:
            if not (run / attempt["log"]["path"]).is_file():
                fail(f"missing attempt log for {ident['repo_key']}")
    check(True, f"{report['counts']['succeeded']} artifacts re-hashed + unzipped after workers exited")
    worker_launches = [l for l in report.get("launches", []) if l["label"].startswith("worker")]
    for launch in worker_launches:
        if not (launch["log_html"] or launch.get("robolog")):
            fail(f"worker launch without any Robocorp log: {launch}")
    early = sum(1 for l in worker_launches if l.get("terminated_early"))
    check(True, f"{len(worker_launches)} worker launches kept Robocorp logs "
                f"({early} killed early kept their streamed output.robolog)")
    if report["counts"]["succeeded"]:
        with zipfile.ZipFile(run / report["final_archive"]["path"]) as z:
            repos = [n for n in z.namelist() if n.startswith("repos/")]
        check(len(repos) == report["counts"]["succeeded"], f"final archive holds {len(repos)} repos")
    if token:
        def zip_hits(blob: bytes, where: str) -> list[str]:
            import io
            found = []
            with zipfile.ZipFile(io.BytesIO(blob)) as z:
                for name in z.namelist():
                    data = z.read(name)
                    if token.encode() in data or b"x-access-token:" in data:
                        found.append(f"{where}!{name}")
                    if name.endswith(".zip"):
                        found += zip_hits(data, f"{where}!{name}")
            return found
        archived = [h for z in run.rglob("*.zip") for h in zip_hits(z.read_bytes(), str(z))]
        check(not archived, f"no credentials inside decompressed archives ({archived[:3]})")
        hits = [p for p in run.rglob("*") if p.is_file() and token.encode() in p.read_bytes()]
        out = Path(__file__).resolve().parent.parent / "output"
        hits += [p for p in out.rglob("*") if p.is_file() and token.encode() in p.read_bytes()] if out.exists() else []
        check(not hits, f"test token absent from run dir and output/ ({hits[:3]})")


def overlap(report: dict) -> bool:
    spans = [(w["worker_id"], ts(s["started_at"]), ts(s["ended_at"]))
             for w in report["workers"] for s in w["spans"] if s.get("started_at") and s.get("ended_at")]
    return any(a[0] != b[0] and a[1] < b[2] and b[1] < a[2] for a in spans for b in spans)


def main() -> None:
    scenario, run = sys.argv[1], Path(sys.argv[2])
    token = sys.argv[3] if len(sys.argv) > 3 else None
    report = json.loads((run / "final" / "report.json").read_text())
    c = report["counts"]
    print(f"[{scenario}] verdict={report['verdict']} counts={ {k: v for k, v in c.items() if v} }")
    if scenario == "mixed":
        check(report["complete"] and not report["success"], "complete, not success (failures accounted)")
        check((c["expected"], c["succeeded"], c["failed"], c["rejected"]) == (14, 9, 2, 3),
              "14 expected = 9 succeeded + 2 failed + 3 rejected")
        check(c["unfinished"] == c["missing"] == c["unexpected"] == c["duplicates"] == 0,
              "no unfinished/missing/unexpected/duplicates")
        workers = [w for w in report["workers"] if w["attempts"]]
        check(len(workers) >= 2, f"{len(workers)} workers took items from the shared queue")
        check(overlap(report), "consumer attempts overlapped in time")
        by = {i["repo_key"]: i for i in report["identities"]}
        check(by["fixture/no-such-repo"]["reason"] == "GIT_ERROR", "missing repo -> GIT_ERROR (business)")
        check(by["fixture/unreachable"]["reason"] == "NETWORK_ERROR", "unreachable -> NETWORK_ERROR (retryable)")
        check({by[k]["reason"] for k in ("fixture/missing-url", "fixture/#row-12")} == {"MISSING_URL", "MALFORMED_ROW"},
              "malformed rows rejected with reasons")
        check(sum(1 for i in report["identities"] if i["repo_key"] == "fixture/repo-01") == 2
              and any(i.get("reason") == "DUPLICATE_IDENTITY" for i in report["identities"]),
              "duplicate input row rejected, original processed once")
    elif scenario == "empty":
        check(report["verdict"] == "success" and c["expected"] == 0, "empty input reconciles as complete success")
        stages = (run / "stages.log").read_text()
        check("consumers skipped pending=0" in stages, "zero pending -> consumers skipped, still reconciled")
    elif scenario == "interrupted-before":
        check(not report["complete"], "interrupted run is reported INCOMPLETE")
        check(c["still_reserved"] >= 2, f"{c['still_reserved']} unfinished claims accounted as still_reserved")
        check(c["abandoned_attempts"] >= 1, "killed attempt left an abandoned attempt log")
        return
    elif scenario == "interrupted-after":
        check(report["verdict"] == "success", "after recovery + resume: complete success")
        check(c["succeeded"] == c["expected"] == 6, "all 6 identities succeeded exactly once (final)")
        check(c["duplicates"] == 0, "no duplicate results")
        check(c["superseded_attempts"] >= 1, f"{c['superseded_attempts']} crash-after-result attempt superseded")
        check(c["abandoned_attempts"] >= 1, f"{c['abandoned_attempts']} SIGKILLed attempt kept as abandoned evidence")
        check(len(report["recoveries"]) == 1 and len(report["recoveries"][0]["recovered"]) >= 2,
              "orphan recovery recorded")
    elif scenario == "assistant":
        check(report["verdict"] == "success" and c["succeeded"] == 2, "headless Assistant ran the pipeline")
    elif scenario == "malformed":
        check(not report["complete"], "injected malformed item makes the run incomplete")
        bad = [i for i in report["identities"] if i["status"] == "unexpected"]
        check(len(bad) == 1 and bad[0]["output"] == "none" and bad[0]["item_state"] == "FAILED",
              "malformed item: FAILED, no output, still accounted")
        check(c["succeeded"] == c["expected"], "valid identities unaffected")
        return
    common(run, report, token)


if __name__ == "__main__":
    main()
