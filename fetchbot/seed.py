"""Prepare Producer inputs, also available through the Seed developer task.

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
    raise config.ConfigError("Set FRB_INPUT_FILE or FRB_ORG (or ORG_NAME), or supply queued inputs.")


def prepare(cfg: config.RunConfig, *, force: bool = False):
    """Resolve inputs before creating a manifest. Existing queues take precedence."""
    from actions.work_items import create_adapter

    adapter = create_adapter()
    stats = adapter.get_queue_stats(cfg.seed_queue)
    if stats["total"] and not force:
        if stats["pending"] != stats["total"]:
            raise config.ConfigError("Producer inputs were already claimed or processed. Use a new FRB_RUN_ID.")
        return adapter, []
    payloads = _payloads()
    if not payloads:
        raise config.ConfigError("FRB_INPUT_FILE must contain at least one input payload.")
    return adapter, payloads


def publish(cfg: config.RunConfig, adapter, payloads: list[dict]) -> None:
    for payload in payloads:
        if isinstance(payload, dict):
            payload = {**payload, "run_id": cfg.run_id}
        adapter.seed_input(payload=payload, queue_name=cfg.seed_queue)


def main() -> int:
    cfg = config.apply_role_env("seed")
    adapter, payloads = prepare(cfg, force=os.getenv("FRB_SEED_FORCE") == "1")
    publish(cfg, adapter, payloads)
    print(f"run={cfg.run_id} seeded={len(payloads)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
