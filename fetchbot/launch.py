"""Start a robocorp task with an isolated, per-launch Robocorp log directory.

    python -m fetchbot.launch consumer      (robot.yaml: Consumer)

Logs land in ``<run>/logs/<label>/launch-<n>/`` where ``label`` is the worker
id for consumers and the role name otherwise. ``n`` is allocated atomically, so
a relaunched or recovered worker never overwrites an earlier launch's logs.
Item attempt logs go to ``.../launch-<n>/items/<attempt_id>.log``.
"""

from __future__ import annotations

import os
import re
import socket
import sys

from fetchbot import config

TASKS = {"producer": "producer", "consumer": "consumer", "reporter": "reporter",
         "dashboard": "dashboard"}
_WORKER_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")


def main(argv: list[str]) -> int:
    if len(argv) != 1 or argv[0] not in TASKS:
        print(f"usage: python -m fetchbot.launch {{{','.join(TASKS)}}}", file=sys.stderr)
        return 2
    role = argv[0]
    if role == "producer" and not os.getenv("FRB_RUN_ID", "").strip():
        os.environ["FRB_RUN_ID"] = config.new_run_id()
    cfg = config.apply_role_env(role)
    label = role
    if role == "consumer":
        worker = os.environ.setdefault("FRB_WORKER_ID", f"{socket.gethostname()}-{os.getpid()}")
        if not _WORKER_ID.match(worker):
            raise config.ConfigError(f"FRB_WORKER_ID must match {_WORKER_ID.pattern}: {worker!r}")
        label = worker
    base = cfg.logs_dir / label
    base.mkdir(parents=True, exist_ok=True)
    n = 1
    while True:
        launch_dir = base / f"launch-{n}"
        try:
            launch_dir.mkdir()
            break
        except FileExistsError:
            n += 1
    os.environ["FRB_LAUNCH_DIR"] = str(launch_dir)
    os.environ["GIT_TERMINAL_PROMPT"] = "0"
    cmd = [sys.executable, "-m", "robocorp.tasks", "run", str(config.ROBOT_ROOT / "tasks.py"),
           "-t", TASKS[role], "--output-dir", str(launch_dir)]
    print(f"[fetchbot] run={cfg.run_id} role={role} label={label} logs={launch_dir}", flush=True)
    os.execv(sys.executable, cmd)  # same PID: signals reach the worker directly
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
