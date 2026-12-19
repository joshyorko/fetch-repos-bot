"""UI-agnostic run controller used by the Assistant (and testable without a UI).

It launches scripts/run_pipeline.sh (the same path CI uses), watches the run dir
and the run's SQLite queue read-only, and exposes a JSON-friendly ``snapshot()``.
It never touches business records.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import threading
import time
import traceback
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from fetchbot import config

ROOT = config.ROBOT_ROOT
PIPELINE = ROOT / "scripts" / "run_pipeline.sh"
ORG_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})$")
STAGES = ("seed", "producer", "consumers", "reporter")


def _ts(value: str | None) -> float | None:
    try:
        return datetime.fromisoformat(value).timestamp() if value else None
    except ValueError:
        return None


def state_dir() -> Path:
    return Path(os.getenv("FRB_STATE_DIR") or ROOT / ".fetch-repos").resolve()


def rcc_binary() -> str | None:
    return os.getenv("RCC") or shutil.which("rcc")


def preflight() -> list[dict]:
    """Checks shown before a run: (ok|warn|error, label, detail)."""
    checks = []
    rcc = rcc_binary()
    if rcc:
        try:
            version = subprocess.run([rcc, "version"], capture_output=True, text=True,
                                     timeout=20).stdout.strip()
        except (OSError, subprocess.TimeoutExpired):
            version = "unknown"
        m = re.match(r"v(\d+)\.(\d+)\.(\d+)", version)
        ok = bool(m) and tuple(map(int, m.groups())) >= (18, 20, 1)
        checks.append({"level": "ok" if ok else "warn", "label": f"RCC {version}",
                       "detail": "provider shorthand supported" if ok else "needs v18.20.1 or newer"})
    else:
        checks.append({"level": "error", "label": "RCC not found", "detail": "install rcc and put it on PATH"})
    from fetchbot.secrets import github_token

    source = "env" if (os.getenv("GITHUB_TOKEN") or os.getenv("GH_TOKEN")) else "gh"
    token = github_token()
    checks.append({"level": "ok", "label": f"GitHub token ({source})",
                   "detail": "private repos + 5000 API calls/h"} if token else
                  {"level": "warn", "label": "No GitHub token",
                   "detail": "public repos only; run `gh auth login` or set GITHUB_TOKEN"})
    try:
        state_dir().mkdir(parents=True, exist_ok=True)
        checks.append({"level": "ok", "label": "State dir", "detail": str(state_dir())})
    except OSError as exc:
        checks.append({"level": "error", "label": "State dir not writable", "detail": str(exc)})
    return checks


def recent_runs(limit: int = 6) -> list[dict]:
    root = state_dir() / "runs"
    if not root.exists():
        return []
    runs = []
    for run in sorted(root.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True)[:limit]:
        entry = {"run_id": run.name, "dir": str(run), "verdict": None, "counts": {},
                 "when": datetime.fromtimestamp(run.stat().st_mtime).strftime("%b %d · %H:%M")}
        report = run / "final" / "report.json"
        if report.exists():
            try:
                data = json.loads(report.read_text())
                entry.update(verdict=data.get("verdict"), counts=data.get("counts", {}))
            except ValueError:
                pass
        runs.append(entry)
    return runs


@dataclass
class Run:
    run_id: str
    org: str
    workers: int
    require_success: bool = False
    jatt: bool = False
    started: float = field(default_factory=time.time)
    stage: str = "starting"
    stage_detail: str = ""
    stats: dict = field(default_factory=dict)
    workers_view: list = field(default_factory=list)
    activity: list = field(default_factory=list)
    report: dict | None = None
    error: str | None = None
    cancelled: bool = False
    finished: bool = False
    proc: subprocess.Popen | None = None

    @property
    def run_dir(self) -> Path:
        return state_dir() / "runs" / self.run_id


class Controller:
    def __init__(self) -> None:
        self.run: Run | None = None
        self._lock = threading.Lock()   # guards start/recover
        self._adapter = None

    # ------------------------------------------------------------ lifecycle
    def start(self, org: str, workers: int, require_success: bool = False, jatt: bool = False) -> Run:
        if not ORG_RE.match(org or ""):
            raise ValueError("Use a GitHub organization or user name (letters, digits, hyphens).")
        if self.run and not self.run.finished:
            raise RuntimeError("A run is already in progress.")
        run_id = f"run-{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}-{org.lower()[:24]}"
        self.run = Run(run_id=run_id, org=org, workers=workers,
                       require_success=require_success, jatt=jatt)
        self._adapter = None
        threading.Thread(target=self._drive, args=(dict(os.environ),), daemon=True).start()
        return self.run

    def _env(self, base: dict) -> dict:
        r = self.run
        env = {k: v for k, v in base.items() if not k.startswith(("RC_WORKITEM_", "FRB_INPUT_FILE"))}
        env.update(FRB_RUN_ID=r.run_id, FRB_STATE_DIR=str(state_dir()), FRB_ORG=r.org,
                   FRB_MAX_WORKERS=str(r.workers), FRB_REQUIRE_SUCCESS="1" if r.require_success else "0")
        return env

    def _drive(self, base_env: dict) -> None:
        r = self.run
        try:
            r.run_dir.mkdir(parents=True, exist_ok=True)
            with open(r.run_dir / "assistant-pipeline.log", "a") as console:
                r.proc = subprocess.Popen(["bash", str(PIPELINE)], cwd=ROOT, env=self._env(base_env),
                                          stdout=console, stderr=subprocess.STDOUT, start_new_session=True)
                while r.proc.poll() is None:
                    self.poll()
                    time.sleep(0.8)
            self.poll()
            if r.cancelled:
                self._rcc_task(base_env, "Reporter")  # account for the cancelled run anyway
            self._load_report()
            if r.report and r.jatt and r.report["complete"] and not r.cancelled:
                r.stage, r.stage_detail = "jatt", "Packing the JATT capsule"
                rc = self._rcc_task(base_env, "JATT", timeout=7200)
                if rc != 0:
                    r.error = f"JATT failed (rc={rc}); see logs/console/jatt.log"
                self._load_report()
            if not r.report and not r.error:
                r.error = f"Pipeline exited {r.proc.returncode} without a report (assistant-pipeline.log)."
        except Exception:  # noqa: BLE001
            r.error = traceback.format_exc()[-1500:]
        finally:
            r.stage = "done"
            r.finished = True

    def _rcc_task(self, base_env: dict, task: str, dev: bool = False, extra: dict | None = None,
                  timeout: int = 900) -> int:
        rcc = rcc_binary()
        if not rcc:
            self.run.error = "rcc not found on PATH"
            return 127
        log_dir = self.run.run_dir / "logs" / "console"
        log_dir.mkdir(parents=True, exist_ok=True)
        cmd = [rcc, "run", "-r", str(ROOT / "robot.yaml"), *(["--dev"] if dev else []), "-t", task, "--silent"]
        with open(log_dir / f"{task.lower()}.log", "a") as out:
            return subprocess.run(cmd, cwd=ROOT, env={**self._env(base_env), **(extra or {})},
                                  stdout=out, stderr=subprocess.STDOUT, timeout=timeout).returncode

    def _load_report(self) -> None:
        path = self.run.run_dir / "final" / "report.json"
        if path.exists():
            self.run.report = json.loads(path.read_text())

    @staticmethod
    def _group_alive(pgid: int) -> bool:
        try:
            os.killpg(pgid, 0)
            return True
        except (ProcessLookupError, PermissionError):
            return False

    def cancel(self) -> bool:
        """Stop the pipeline and every process in its group; True once all are gone."""
        r = self.run
        if not r or not r.proc:
            return True
        pgid = r.proc.pid
        if r.proc.poll() is None:
            r.cancelled, r.stage_detail = True, "Cancelling… stopping every worker"
        for sig, wait_s in ((signal.SIGTERM, 10.0), (signal.SIGKILL, 10.0)):
            if not self._group_alive(pgid):
                break
            try:
                os.killpg(pgid, sig)
            except ProcessLookupError:
                break
            deadline = time.time() + wait_s
            while time.time() < deadline and self._group_alive(pgid):
                r.proc.poll()
                time.sleep(0.2)
        return not self._group_alive(pgid)

    def recover_and_resume(self) -> None:
        """Serialized: wait for the old process group, recover orphans, resume the same run."""
        if not self._lock.acquire(blocking=False):
            return
        r = self.run
        # Visible immediately: the run is active again (the UI leaves the results screen).
        r.finished, r.error, r.stage, r.stage_detail = False, None, "recovering", "Returning orphaned claims to the queue"
        resumed = False
        try:
            if not self.cancel():
                r.error = "Workers from the previous attempt are still running; not recovering."
                return
            base = dict(os.environ)
            rc = self._rcc_task(base, "RecoverOrphanedItems", dev=True,
                                extra={"FRB_CONFIRM_WORKERS_STOPPED": "1", "FRB_ORPHAN_MINUTES": "0"})
            if rc != 0:
                r.error = f"Recovery failed (rc={rc}); see logs/console/recoverorphaneditems.log"
                return
            r.report, r.error, r.cancelled = None, None, False
            r.started, r.stage, r.activity = time.time(), "starting", []
            threading.Thread(target=self._drive, args=(base,), daemon=True).start()
            resumed = True
        finally:
            if not resumed:  # failed before resuming: back to the (now annotated) results
                r.stage, r.finished = "done", True
            self._lock.release()

    # ------------------------------------------------------------ monitoring
    def _queue(self):
        db = self.run.run_dir / "workitems.db"
        if self._adapter is None and db.exists():
            from actions.work_items import SQLiteAdapter

            base = "fetch_repos_" + re.sub(r"[^A-Za-z0-9_]", "_", self.run.run_id)
            self._adapter = (SQLiteAdapter(db_path=str(db), queue_name=f"{base}_repos",
                                           output_queue_name=f"{base}_results",
                                           files_dir=str(self.run.run_dir / "work_item_files")),
                             f"{base}_repos")
        return self._adapter

    def poll(self) -> None:
        r = self.run
        stages = r.run_dir / "stages.log"
        if stages.exists() and r.stage not in {"jatt", "done", "recovering"}:
            lines = stages.read_text().strip().splitlines()
            if lines:
                _, _, text = lines[-1].partition(" ")
                stage, _, detail = text.partition(" ")
                r.stage = stage if stage in STAGES else ("reporter" if stage == "done" else r.stage)
                r.stage_detail = detail
        try:
            queue = self._queue()
            if queue:
                adapter, name = queue
                r.stats = adapter.get_queue_stats(name)
        except Exception:  # noqa: BLE001  (DB busy: keep the last value)
            pass
        workers, activity = [], []
        for worker in sorted((r.run_dir / "logs").glob("worker-*")):
            logs = sorted(worker.glob("launch-*/items/*.log"), key=lambda p: p.stat().st_mtime)
            done = failed = 0
            current = None
            for path in logs:
                try:
                    lines = path.read_text(encoding="utf-8").splitlines()
                    header = json.loads(lines[0])
                except (OSError, ValueError, IndexError):
                    continue
                started = _ts(header.get("started_at")) or path.stat().st_mtime
                finish = next((ln for ln in reversed(lines) if "finished status=" in ln), None)
                if finish is None:
                    # Only attempts started by this drive are live; older unfinished ones belong
                    # to a killed or cancelled launch (abandoned, accounted by the reporter).
                    if started >= r.started - 1:
                        current = {"repo": header.get("repo_key") or "malformed item", "since": started}
                    continue
                status = finish.split("finished status=", 1)[1].split()[0]
                done += status == "success"
                failed += status != "success"
                activity.append({"repo": header.get("repo_key") or "malformed item",
                                 "worker": worker.name, "status": status,
                                 "at": path.stat().st_mtime,
                                 "seconds": max(path.stat().st_mtime - started, 0)})
            workers.append({"worker": worker.name, "busy": current is not None,
                            "starting": not logs and not r.finished,
                            "repo": current["repo"] if current else None,
                            "elapsed": time.time() - current["since"] if current else 0,
                            "done": done, "failed": failed})
        r.workers_view = workers
        r.activity = sorted(activity, key=lambda a: a["at"], reverse=True)[:10]

    def snapshot(self) -> dict:
        r = self.run
        if not r:
            return {}
        st = r.stats or {}
        total = st.get("total", 0)
        finished = st.get("done", 0) + st.get("failed", 0)
        return {
            "run_id": r.run_id, "org": r.org, "stage": r.stage, "stage_detail": r.stage_detail,
            "elapsed": time.time() - r.started, "stats": st, "total": total, "finished_items": finished,
            "progress": (finished / total) if total else None, "workers": r.workers_view,
            "activity": r.activity, "report": r.report, "error": r.error, "cancelled": r.cancelled,
            "finished": r.finished, "jatt": r.jatt, "run_dir": str(r.run_dir),
        }
