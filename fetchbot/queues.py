"""Queue helpers for the current run (FRB_RUN_ID). Run them through RCC:

  rcc run -t QueueStatus --silent                 # writes <run>/queue-status.json + pending-repos.txt
  rcc run --dev -t InspectQueue --silent          # counts + recent items per ladder queue
  FRB_CONFIRM_WORKERS_STOPPED=1 FRB_ORPHAN_MINUTES=0 \\
      rcc run --dev -t RecoverOrphanedItems --silent

Recovery limits (ordinary SQLite/Redis/DocDB queues, no claim fencing):
* It returns reservations older than FRB_ORPHAN_MINUTES (default 30) to PENDING.
  The SQLite DB is per run, so only this run is affected.
* A worker that is slow but alive can still finish after takeover. Its late
  result becomes a superseded attempt in the report, and its external effect
  (here: an archive file) is not undone. Only recover after every worker for
  the run has exited, hence the explicit confirmation.
* Queues that need fenced claims, reviewed retry/replay or delivery receipts
  should enroll in ``actions.work_items.recovery`` instead.
"""

from __future__ import annotations

import json
import os
import sys

from fetchbot import config


def _adapter(role: str = "helper"):
    cfg = config.apply_role_env(role)
    from actions.work_items import create_adapter

    return cfg, create_adapter()


def status() -> int:
    cfg, adapter = _adapter()
    stats = {q: adapter.get_queue_stats(q) for q in (cfg.seed_queue, cfg.repos_queue, cfg.results_queue)}
    (cfg.run_dir / "queue-status.json").write_text(json.dumps(stats, indent=2))
    pending = stats[cfg.repos_queue].get("pending", 0)
    (cfg.run_dir / "pending-repos.txt").write_text(f"{pending}\n")
    print(json.dumps(stats))
    return 0


def inspect(limit: int = 10) -> int:
    cfg, adapter = _adapter()
    for queue in (cfg.seed_queue, cfg.repos_queue, cfg.results_queue):
        print("=" * 72)
        print(f"{queue}: {adapter.get_queue_stats(queue)}")
        for item in adapter.list_items(queue_name=queue, limit=limit):
            payload = item.get("payload") or {}
            key = payload.get("repo_key") if isinstance(payload, dict) else None
            print(f"  {item['id']}  {item['state']:<11}  {key or json.dumps(payload)[:60]}"
                  f"  {item.get('error_code') or ''}")
    return 0


def recover() -> int:
    if os.getenv("FRB_CONFIRM_WORKERS_STOPPED") != "1":
        print("Refusing: set FRB_CONFIRM_WORKERS_STOPPED=1 after every worker of this run has "
              "exited (ordinary queues have no fencing; see fetchbot/queues.py).", file=sys.stderr)
        return 2
    os.environ["RC_WORKITEM_ORPHAN_TIMEOUT_MINUTES"] = os.getenv("FRB_ORPHAN_MINUTES", "30")
    cfg, adapter = _adapter("consumer")
    recover_fn = getattr(adapter, "recover_orphaned_work_items", None)
    if recover_fn is None:
        print(f"{type(adapter).__name__} has no orphan recovery.", file=sys.stderr)
        return 2
    recovered = recover_fn()
    record = {"run_id": cfg.run_id, "recovered": recovered,
              "older_than_minutes": int(os.environ["RC_WORKITEM_ORPHAN_TIMEOUT_MINUTES"])}
    with open(cfg.run_dir / "recoveries.jsonl", "a") as handle:
        handle.write(json.dumps(record) + "\n")
    print(json.dumps(record))
    return 0


def inject_malformed() -> int:
    """Test-only: put an item without identity/URL into the repos queue."""
    if os.getenv("FRB_ALLOW_FAULT_INJECTION") != "1":
        print("Refusing: test-only command (set FRB_ALLOW_FAULT_INJECTION=1).", file=sys.stderr)
        return 2
    cfg, adapter = _adapter()
    item_id = adapter.seed_input(payload={"run_id": cfg.run_id, "oops": "no identity, no URL"},
                                 queue_name=cfg.repos_queue)
    print(json.dumps({"injected": item_id, "queue": cfg.repos_queue}))
    return 0


if __name__ == "__main__":
    command = sys.argv[1] if len(sys.argv) > 1 else ""
    sys.exit({"status": status, "inspect": inspect, "recover": recover,
                      "inject-malformed": inject_malformed}.get(
        command, lambda: (print("usage: python -m fetchbot.queues {status|inspect|recover}"), 2)[1])())
