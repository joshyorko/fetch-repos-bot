"""Seed the run's producer queue (robot.yaml: Seed).

Input, in priority order:
  FRB_INPUT_FILE   JSON: a payload object, a list of payloads, or Control Room
                   style [{"payload": {...}}]. A payload is {"org": "...",
                   optional "repos": [{"Name": ..., "URL": ...}, ...]} — an explicit
                   repo list skips the GitHub API (used by offline fixtures).
  FRB_ORG / ORG_NAME   a GitHub org or user to list through the API.

Refuses to seed a queue that already has items, so a re-run cannot double
the expected identities.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

from fetchbot import config


def _payloads() -> list[dict]:
    path = os.getenv("FRB_INPUT_FILE")
    if path:
        data = json.loads(Path(path).read_text())
        items = data if isinstance(data, list) else [data]
        return [i["payload"] if isinstance(i, dict) and "payload" in i else i for i in items]
    org = os.getenv("FRB_ORG") or os.getenv("ORG_NAME")
    if org:
        return [{"org": org}]
    raise SystemExit("Set FRB_INPUT_FILE or FRB_ORG (or ORG_NAME).")


def main() -> int:
    cfg = config.apply_role_env("seed")
    from actions.work_items import create_adapter

    adapter = create_adapter()
    existing = adapter.get_queue_stats(cfg.seed_queue).get("total", 0)
    if existing and os.getenv("FRB_SEED_FORCE") != "1":
        print(f"Seed queue {cfg.seed_queue} already has {existing} item(s); not reseeding.")
        return 0
    payloads = _payloads()
    for payload in payloads:
        if isinstance(payload, dict):
            payload = {**payload, "run_id": cfg.run_id}
        item_id = adapter.seed_input(payload=payload, queue_name=cfg.seed_queue)
        print(f"seeded {item_id} -> {cfg.seed_queue}")
    print(f"run={cfg.run_id} seeded={len(payloads)} db={os.environ.get('RC_WORKITEM_DB_PATH')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
