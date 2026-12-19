"""Test-only fault injection for the acceptance suite (scripts/acceptance.sh).

Ignored unless FRB_ALLOW_FAULT_INJECTION=1. Never set it for real runs.

FRB_FAULT_SLEEP_BEFORE_CLONE   "name=seconds,name2=seconds"  stall an item (overlap / SIGKILL window)
FRB_FAULT_CRASH_AFTER_RESULT   "name,name2"  os._exit(137) after the result is published,
                                              before the input is released
"""

from __future__ import annotations

import os
import time


def _enabled() -> bool:
    return os.getenv("FRB_ALLOW_FAULT_INJECTION") == "1"


def _names(var: str) -> set[str]:
    return {n.strip() for n in os.getenv(var, "").split(",") if n.strip()}


def sleep_before_clone(name: str) -> None:
    if not _enabled():
        return
    for entry in os.getenv("FRB_FAULT_SLEEP_BEFORE_CLONE", "").split(","):
        key, _, seconds = entry.partition("=")
        if key.strip() == name and seconds:
            time.sleep(float(seconds))


def crash_after_result(name: str) -> None:
    if _enabled() and name in _names("FRB_FAULT_CRASH_AFTER_RESULT"):
        os._exit(137)
