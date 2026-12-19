"""Fetch Repos Bot Assistant: a guided launcher + live monitor (RPA.Assistant on flet).

Screens
  1. Setup     org, worker count, options, preflight checks, recent runs
  2. Running   stage stepper, live queue progress, per-worker activity, cancel
  3. Results   verdict, accounting tiles, top failures, open dashboard / archive,
               recover + resume when a run is incomplete

The pipeline itself is scripts/run_pipeline.sh (the same path CI uses); the UI
never touches business records. It only reads queue counts from the run's
SQLite DB through the SDK and the per-attempt log headers.

Headless: ASSISTANT_HEADLESS=1 (or CI=true) runs the pipeline for FRB_ORG /
FRB_INPUT_FILE without a window. Linux sessions without DISPLAY open in the
browser (flet web mode; flet-web and FastAPI are pinned in conda.yaml).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import traceback
import webbrowser
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from robocorp.tasks import task

try:  # optional at import time so headless runs and tests need no UI stack
    from RPA.Assistant.types import Size
except ImportError:  # pragma: no cover
    from enum import Enum

    class Size(Enum):
        Small, Medium, Large = "small", "medium", "large"

ROOT = Path(__file__).resolve().parent
PIPELINE = ROOT / "scripts" / "run_pipeline.sh"
STATE_DIR = Path(os.getenv("FRB_STATE_DIR") or ROOT / ".fetch-repos").resolve()
ORG_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})$")
STAGES = [("seed", "Seed"), ("producer", "Produce"), ("consumers", "Consume"), ("reporter", "Reconcile")]
JATT_STAGE = ("jatt", "JATT capsule")
GREEN, RED, AMBER, ORANGE, BLUE, GREY = "#0aac23", "#dc3c3d", "#f2a600", "#f18a59", "#257de0", "#9aa0a6"
VERDICT_UI = {
    "success": ("check_circle", GREEN, "Success", "Every repository was archived and verified."),
    "completed_with_failures": ("warning_amber", ORANGE, "Completed with failures",
                                "Every repository is accounted for; some failed or were rejected."),
    "incomplete": ("report_problem", RED, "Incomplete",
                   "Some work is unaccounted for (interrupted or cancelled)."),
}


def _headless() -> bool:
    flag = (os.getenv("ASSISTANT_HEADLESS") or os.getenv("RC_ASSISTANT_HEADLESS") or "").lower()
    return flag in {"1", "true", "yes", "on"} or os.getenv("CI", "").lower() in {"1", "true"}


def choose_view() -> str | None:
    """Pick flet's presentation before opening the window.

    The flet desktop client on Linux is a native binary that dynamically links
    libmpv.so.2 (and a GTK stack). Hosts without it (e.g. immutable/minimal
    desktops) fail with "Flet app failed to start within 30 seconds". In that
    case serve the same UI in the browser (flet web mode; flet-web + FastAPI are
    pinned in conda.yaml). FRB_ASSISTANT_VIEW=web|desktop overrides detection.
    Returns a human-readable reason when falling back, else None.
    """
    choice = os.getenv("FRB_ASSISTANT_VIEW", "auto").lower()
    if choice == "web":
        os.environ["FLET_FORCE_WEB_SERVER"] = "1"
        return "FRB_ASSISTANT_VIEW=web"
    if choice == "desktop" or os.name == "nt" or sys.platform == "darwin":
        return None
    import ctypes.util

    reason = None
    lib = ctypes.util.find_library("mpv") or ""
    if ".so.2" not in lib:
        reason = f"desktop client needs libmpv.so.2 (found: {lib or 'none'})"
    elif not (os.getenv("DISPLAY") or os.getenv("WAYLAND_DISPLAY")):
        reason = "no DISPLAY/WAYLAND_DISPLAY"
    if reason:
        os.environ["FLET_FORCE_WEB_SERVER"] = "1"
    return reason


def _open(path: Path) -> None:
    if path.exists():
        webbrowser.open(path.resolve().as_uri())


def _duration(seconds: float) -> str:
    seconds = int(seconds)
    return f"{seconds // 60}m {seconds % 60:02d}s" if seconds >= 60 else f"{seconds}s"


def _rcc() -> str | None:
    return os.getenv("RCC") or shutil.which("rcc")


def recent_runs(limit: int = 5) -> list[dict]:
    runs = []
    root = STATE_DIR / "runs"
    if not root.exists():
        return runs
    for run in sorted(root.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True)[:limit]:
        report = run / "final" / "report.json"
        verdict = None
        if report.exists():
            try:
                verdict = json.loads(report.read_text()).get("verdict")
            except ValueError:
                verdict = None
        runs.append({"run_id": run.name, "verdict": verdict, "dir": run,
                     "when": datetime.fromtimestamp(run.stat().st_mtime).strftime("%b %d %H:%M")})
    return runs


@dataclass
class RunState:
    run_id: str = ""
    org: str = ""
    workers: int = 4
    started: float = 0.0
    stage: str = "idle"
    stage_detail: str = ""
    stats: dict = field(default_factory=dict)
    activity: list = field(default_factory=list)
    report: dict | None = None
    error: str | None = None
    cancelled: bool = False
    proc: subprocess.Popen | None = None

    @property
    def run_dir(self) -> Path:
        return STATE_DIR / "runs" / self.run_id


class Monitor:
    """Read-only view of a running pipeline (queue counts + worker activity)."""

    def __init__(self, state: RunState):
        self.state = state
        self._adapter = None

    def _queue(self):
        db = self.state.run_dir / "workitems.db"
        if self._adapter is None and db.exists():
            from actions.work_items import SQLiteAdapter
            from fetchbot.config import load  # noqa: F401  (import check only)

            base = "fetch_repos_" + re.sub(r"[^A-Za-z0-9_]", "_", self.state.run_id)
            self._adapter = (SQLiteAdapter(db_path=str(db), queue_name=f"{base}_repos",
                                           output_queue_name=f"{base}_results",
                                           files_dir=str(self.state.run_dir / "work_item_files")),
                             f"{base}_repos")
        return self._adapter

    def poll(self) -> None:
        stages = self.state.run_dir / "stages.log"
        if stages.exists():
            lines = stages.read_text().strip().splitlines()
            if lines:
                _, _, text = lines[-1].partition(" ")
                self.state.stage, _, self.state.stage_detail = text.partition(" ")
        try:
            queue = self._queue()
            if queue:
                adapter, name = queue
                self.state.stats = adapter.get_queue_stats(name)
        except Exception:  # noqa: BLE001  (DB busy/locked: keep last value)
            pass
        activity = []
        for worker in sorted((self.state.run_dir / "logs").glob("worker-*")):
            logs = sorted(worker.glob("launch-*/items/*.log"), key=lambda p: p.stat().st_mtime)
            if not logs:
                activity.append((worker.name, "starting…", None))
                continue
            latest = logs[-1]
            try:
                with open(latest, encoding="utf-8") as fh:
                    header = json.loads(fh.readline())
                    finished = any("finished status=" in line for line in fh)
            except (OSError, ValueError):
                continue
            label = header.get("repo_key") or "?"
            age = time.time() - latest.stat().st_mtime
            activity.append((worker.name, label if not finished else f"idle after {label}",
                             None if finished else age))
        self.state.activity = activity


class FetchReposAssistant:
    def __init__(self):
        from RPA.Assistant import Assistant

        self.ui = Assistant()
        self.lock = threading.RLock()
        self.state = RunState()
        self.dialog_open = False  # refresh_dialog() only works once run_dialog() opened a page
        self.busy = threading.Lock()  # serializes recover/resume
        self.form = {"org": os.getenv("FRB_ORG") or os.getenv("ORG_NAME") or "",
                     "workers": int(os.getenv("FRB_MAX_WORKERS", "4")),
                     "require_success": False, "open_dashboard": True, "jatt": False}

    # ----------------------------------------------------------------- shared bits
    def _render(self, build) -> None:
        with self.lock:
            try:
                self.ui.clear_dialog()
                build()
            except Exception:  # noqa: BLE001  (never leave a blank window)
                self.ui.clear_dialog()
                self.ui.add_heading("Something went wrong")
                self.ui.add_text(traceback.format_exc()[-1500:], size=Size.Small)
                self.ui.add_button("Back to start", lambda: self.show_setup())
            if self.dialog_open:
                self.ui.refresh_dialog()

    def _status_line(self, icon: str, color: str, text: str, size=None) -> None:
        self.ui.open_row()
        self.ui.add_flet_icon(icon, color=color, size=22)
        self.ui.add_text(text, size=size or Size.Medium)
        self.ui.close_row()

    def _tile(self, label: str, value, color: str) -> None:
        self.ui.open_container(padding=10, margin=4, width=128, background_color=f"{color}22")
        self.ui.open_column()
        self.ui.add_text(str(value), size=Size.Large)
        self.ui.add_text(label, size=Size.Small)
        self.ui.close_column()
        self.ui.close_container()

    # ----------------------------------------------------------------- setup
    def preflight(self) -> list[tuple[str, str, str]]:
        checks = []
        rcc = _rcc()
        if rcc:
            try:
                version = subprocess.run([rcc, "version"], capture_output=True, text=True,
                                         timeout=20).stdout.strip()
            except (OSError, subprocess.TimeoutExpired):
                version = "unknown"
            m = re.match(r"v(\d+)\.(\d+)\.(\d+)", version)
            ok = bool(m) and tuple(map(int, m.groups())) >= (18, 20, 1)
            checks.append(("check_circle" if ok else "warning_amber", GREEN if ok else AMBER,
                           f"RCC {version}" + ("" if ok else " (need ≥ v18.20.1)")))
        else:
            checks.append(("error", RED, "rcc not found on PATH"))
        token = os.getenv("GITHUB_TOKEN") or os.getenv("GH_TOKEN")
        checks.append(("key", GREEN, "GitHub token found (private repos + higher rate limit)")
                      if token else ("key_off", AMBER, "No GITHUB_TOKEN: public repos only, 60 API calls/hour"))
        try:
            STATE_DIR.mkdir(parents=True, exist_ok=True)
            checks.append(("storage", GREEN, f"State dir {STATE_DIR}"))
        except OSError as exc:
            checks.append(("error", RED, f"State dir not writable: {exc}"))
        cpus = os.cpu_count() or 2
        checks.append(("speed", BLUE, f"{cpus} CPUs · workers clone concurrently from one shared queue"))
        return checks

    def show_setup(self) -> None:
        def build():
            ui = self.ui
            ui.open_navbar(title="Fetch Repos Bot")
            ui.add_flet_icon("hub", color="white", size=26)
            ui.close_navbar()
            ui.add_heading("Archive a GitHub organization", size=Size.Large)
            ui.add_text("Workers reserve repositories from one shared queue, so a slow repo never "
                        "blocks the others. Every repo is reconciled before the run counts as done.",
                        size=Size.Small)
            ui.add_text_input("org", label="Organization or user", placeholder="e.g. robocorp",
                              default=self.form["org"], required=True,
                              validation=lambda v: None if ORG_RE.match(v or "") else
                              "Use a GitHub org/user name (letters, digits, hyphens)")
            cap = max(2, min(16, (os.cpu_count() or 2) * 2))
            ui.add_text("Parallel workers", size=Size.Small)
            ui.add_slider("workers", slider_min=1, slider_max=cap, steps=cap - 1,
                          default=min(self.form["workers"], cap), decimals=0,
                          thumb_text="{value} workers")
            ui.add_checkbox("require_success", "Treat any failed repository as a failed run",
                            default=self.form["require_success"])
            ui.add_checkbox("open_dashboard", "Open the dashboard when the run finishes",
                            default=self.form["open_dashboard"])
            ui.add_checkbox("jatt", "Pack the result into a JATT capsule (Josh's All the Things)",
                            default=self.form["jatt"])
            ui.add_heading("Preflight", size=Size.Small)
            for icon, color, text in self.preflight():
                self._status_line(icon, color, text, size=Size.Small)
            runs = recent_runs()
            if runs:
                ui.add_heading("Recent runs", size=Size.Small)
                for run in runs:
                    icon, color, label, _ = VERDICT_UI.get(run["verdict"],
                                                           ("pending", GREY, "No report", ""))
                    ui.open_row()
                    ui.add_flet_icon(icon, color=color, size=20)
                    ui.add_text(f"{run['run_id']} · {label} · {run['when']}", size=Size.Small)
                    if (run["dir"] / "dashboard.html").exists():
                        ui.add_button("Dashboard", lambda d=run["dir"]: _open(d / "dashboard.html"))
                    ui.close_row()
            ui.open_row()
            ui.add_next_ui_button("Start run", self.start)
            ui.add_button("Close", self.close)
            ui.close_row()

        self._render(build)

    # ----------------------------------------------------------------- running
    def start(self, form: dict) -> None:
        org = (form.get("org") or "").strip()
        if not ORG_RE.match(org):
            self.form["org"] = org
            self.show_setup()
            return
        self.form.update(org=org, workers=int(float(form.get("workers") or 4)),
                         require_success=bool(form.get("require_success")),
                         open_dashboard=bool(form.get("open_dashboard")),
                         jatt=bool(form.get("jatt")))
        self.state = RunState(run_id=f"run-{datetime.utcnow():%Y%m%dT%H%M%SZ}-{org.lower()[:20]}",
                              org=org, workers=self.form["workers"], started=time.time())
        threading.Thread(target=self._run, args=(dict(os.environ),), daemon=True).start()
        self.show_running()

    def _pipeline_env(self, base: dict) -> dict:
        env = {k: v for k, v in base.items()
               if not k.startswith(("RC_WORKITEM_", "FRB_INPUT_FILE"))}
        env.update(FRB_RUN_ID=self.state.run_id, FRB_STATE_DIR=str(STATE_DIR), FRB_ORG=self.state.org,
                   FRB_MAX_WORKERS=str(self.state.workers),
                   FRB_REQUIRE_SUCCESS="1" if self.form["require_success"] else "0")
        return env

    def _run(self, base_env: dict, resume: bool = False) -> None:
        state = self.state
        monitor = Monitor(state)
        try:
            state.run_dir.mkdir(parents=True, exist_ok=True)
            console = open(state.run_dir / "assistant-pipeline.log", "a")
            state.proc = subprocess.Popen(["bash", str(PIPELINE)], cwd=ROOT, env=self._pipeline_env(base_env),
                                          stdout=console, stderr=subprocess.STDOUT, start_new_session=True)
            while state.proc.poll() is None:
                monitor.poll()
                self.show_running()
                time.sleep(1.0)
            monitor.poll()
            if state.cancelled:
                self._reconcile_after_cancel(base_env)
            report = state.run_dir / "final" / "report.json"
            if report.exists():
                state.report = json.loads(report.read_text())
                if self.form["jatt"] and state.report["complete"] and not state.cancelled:
                    self._pack_jatt(base_env)
                    state.report = json.loads(report.read_text())
            else:
                state.error = f"Pipeline exited {state.proc.returncode} without a report. " \
                              f"See {state.run_dir / 'assistant-pipeline.log'}"
        except Exception:  # noqa: BLE001
            state.error = traceback.format_exc()[-1200:]
        self.show_results()
        if state.report and self.form["open_dashboard"]:
            _open(state.run_dir / "dashboard.html")

    def _pack_jatt(self, base_env: dict) -> None:
        """Run the JATT task for this (reconciled) run in its own RCC process."""
        state = self.state
        state.stage, state.stage_detail = "jatt", "building capsule with JAT (first run builds JAT's environment)…"
        self.show_running()
        rcc = _rcc()
        log = open(state.run_dir / "logs" / "console" / "jatt.log", "w")
        proc = subprocess.Popen([rcc, "run", "-r", str(ROOT / "robot.yaml"), "-t", "JATT", "--silent"],
                                cwd=ROOT, env=self._pipeline_env(base_env), stdout=log,
                                stderr=subprocess.STDOUT, start_new_session=True)
        state.proc = proc
        while proc.poll() is None:
            self.show_running()
            time.sleep(1.0)
        if proc.returncode != 0:
            state.error = f"JATT failed (rc={proc.returncode}); see {state.run_dir / 'logs/console/jatt.log'}"

    def close(self) -> None:
        """Close the window. rpaframework-assistant 7.0.0 has no public close keyword;
        its submit buttons close through the same flet view, without form validation here."""
        threading.Thread(target=self.cancel, daemon=True).start()
        client = getattr(self.ui, "_client", None)
        closer = getattr(getattr(client, "_background_flet", None), "close_flet_view", None)
        if closer:
            closer()

    @staticmethod
    def _group_alive(pgid: int) -> bool:
        try:
            os.killpg(pgid, 0)
            return True
        except (ProcessLookupError, PermissionError):
            return False

    def cancel(self) -> bool:
        """Stop the pipeline and *every* process in its group (workers included).

        Returns True only once the whole group is gone, so recovery can never race a
        live worker."""
        proc = self.state.proc
        if not proc:
            return True
        pgid = proc.pid  # start_new_session=True: the pipeline leads its own group
        if proc.poll() is None:
            self.state.cancelled = True
            self.state.stage_detail = "cancelling…"
        for sig, wait_s in ((signal.SIGTERM, 10.0), (signal.SIGKILL, 10.0)):
            if not self._group_alive(pgid):
                break
            try:
                os.killpg(pgid, sig)
            except ProcessLookupError:
                break
            deadline = time.time() + wait_s
            while time.time() < deadline and self._group_alive(pgid):
                proc.poll()
                time.sleep(0.2)
        proc.poll()
        return not self._group_alive(pgid)

    def _reconcile_after_cancel(self, base_env: dict) -> None:
        """Run the Reporter anyway so the cancelled run is explicitly accounted for."""
        rcc = _rcc()
        if rcc:
            subprocess.run([rcc, "run", "-r", str(ROOT / "robot.yaml"), "-t", "Reporter", "--silent"],
                           cwd=ROOT, env=self._pipeline_env(base_env), capture_output=True, timeout=900)

    def show_running(self) -> None:
        s = self.state

        def build():
            ui = self.ui
            ui.open_navbar(title=f"Fetch Repos Bot · {s.org}")
            ui.add_flet_icon("sync", color="white", size=26)
            ui.close_navbar()
            ui.add_heading(f"Archiving {s.org}", size=Size.Large)
            ui.add_text(f"Run {s.run_id} · {_duration(time.time() - s.started)} elapsed", size=Size.Small)
            stages = STAGES + ([JATT_STAGE] if self.form.get("jatt") else [])
            order = [k for k, _ in stages]
            current = s.stage if s.stage in order else ("reporter" if s.stage == "done" else "seed")
            ui.open_row()
            for key, label in stages:
                idx, cur = order.index(key), order.index(current)
                done = idx < cur or (s.stage == "done" and key != "jatt")
                icon, color = (("check_circle", GREEN) if done else
                               ("hourglass_top", BLUE) if idx == cur else ("radio_button_unchecked", GREY))
                ui.open_container(padding=6, margin=2)
                ui.open_row()
                ui.add_flet_icon(icon, color=color, size=20)
                ui.add_text(label, size=Size.Small)
                ui.close_row()
                ui.close_container()
            ui.close_row()
            st = s.stats or {}
            total = st.get("total", 0)
            finished = st.get("done", 0) + st.get("failed", 0)
            ui.add_loading_bar("progress", width=560, bar_height=14, color=BLUE,
                               value=(finished / total) if total else None,
                               tooltip=f"{finished}/{total} repositories")
            ui.open_row()
            self._tile("Queued", st.get("pending", "—"), GREY)
            self._tile("In progress", st.get("in_progress", "—"), BLUE)
            self._tile("Done", st.get("done", "—"), GREEN)
            self._tile("Failed", st.get("failed", "—"), RED)
            ui.close_row()
            if s.activity:
                ui.add_heading("Workers", size=Size.Small)
                for worker, what, age in s.activity:
                    busy = age is not None
                    self._status_line("hourglass_top" if busy else "pending", BLUE if busy else GREY,
                                      f"{worker}: {what}" + (f" ({_duration(age)})" if busy else ""),
                                      size=Size.Small)
            elif s.stage in {"seed", "producer"}:
                ui.add_text("Listing repositories and recording the expected set…", size=Size.Small)
            if s.stage_detail:
                ui.add_text(s.stage_detail, size=Size.Small)
            ui.open_row()
            ui.add_button("Cancel run", lambda: threading.Thread(target=self.cancel, daemon=True).start())
            if (s.run_dir / "logs").exists():
                ui.add_button("Open logs folder", lambda: _open(s.run_dir / "logs"))
            ui.close_row()

        self._render(build)

    # ----------------------------------------------------------------- results
    def recover_and_resume(self) -> None:
        """Return orphaned reservations to the queue, then continue the same run.

        Serialized, and only after the previous pipeline's whole process group is gone;
        a failed recovery is shown instead of restarting workers."""
        if not self.busy.acquire(blocking=False):
            return
        try:
            if not self.cancel():
                self.state.error = "Workers from the previous attempt are still running; not recovering."
                self.show_results()
                return
            base_env = dict(os.environ)
            env = self._pipeline_env(base_env)
            env.update(FRB_CONFIRM_WORKERS_STOPPED="1", FRB_ORPHAN_MINUTES="0")
            rcc = _rcc()
            if not rcc:
                self.state.error = "rcc not found on PATH"
                self.show_results()
                return
            rec = subprocess.run([rcc, "run", "-r", str(ROOT / "robot.yaml"), "--dev", "-t",
                                  "RecoverOrphanedItems", "--silent"], cwd=ROOT, env=env,
                                 capture_output=True, text=True, timeout=600)
            if rec.returncode != 0:
                self.state.error = f"Recovery failed (rc={rec.returncode}): {(rec.stderr or rec.stdout)[-400:]}"
                self.show_results()
                return
        finally:
            self.busy.release()
        self.state.report, self.state.error, self.state.cancelled = None, None, False
        self.state.started = time.time()
        threading.Thread(target=self._run, args=(base_env, True), daemon=True).start()
        self.show_running()

    def show_results(self) -> None:
        s = self.state

        def build():
            ui = self.ui
            ui.open_navbar(title=f"Fetch Repos Bot · {s.org}")
            ui.add_flet_icon("inventory_2", color="white", size=26)
            ui.close_navbar()
            if s.error and not s.report:
                self._status_line("error", RED, "The run did not produce a report", size=Size.Large)
                ui.add_text(s.error, size=Size.Small)
            else:
                r = s.report
                icon, color, title, blurb = VERDICT_UI[r["verdict"]]
                ui.open_container(padding=14, margin=4, background_color=f"{color}22")
                ui.open_row()
                ui.add_flet_icon(icon, color=color, size=48)
                ui.open_column()
                ui.add_heading(title, size=Size.Large)
                ui.add_text(blurb + (" (cancelled)" if s.cancelled else ""), size=Size.Small)
                ui.close_column()
                ui.close_row()
                ui.close_container()
                c = r["counts"]
                ui.open_row()
                self._tile("Expected", c["expected"], GREY)
                self._tile("Succeeded", c["succeeded"], GREEN)
                self._tile("Failed", c["failed"], RED)
                self._tile("Rejected", c["rejected"], ORANGE)
                ui.close_row()
                ui.open_row()
                self._tile("Unfinished", c["unfinished"], AMBER)
                self._tile("Missing", c["missing"] + c["unexpected"], RED)
                self._tile("Workers", len(r.get("workers", [])), BLUE)
                self._tile("Archive", f"{(r.get('final_archive') or {}).get('repositories', 0)} repos", BLUE)
                ui.close_row()
                if r.get("jatt"):
                    self._status_line("luggage", BLUE, f"JATT capsule: {r['jatt']['repositories']} repos · "
                                      f"sha256 {r['jatt']['sha256'][:16]}…", size=Size.Small)
                elif s.error:
                    self._status_line("warning_amber", AMBER, s.error, size=Size.Small)
                problems = [i for i in r["identities"] if i["status"] not in {"succeeded"}][:6]
                if problems:
                    ui.add_heading("Needs attention", size=Size.Small)
                    for p in problems:
                        self._status_line("error" if p["status"] in {"failed", "missing", "unexpected"}
                                          else "warning_amber", RED if p["status"] == "failed" else AMBER,
                                          f"{p['repo_key']}: {p['status']} {p.get('reason') or ''}",
                                          size=Size.Small)
                ui.open_row()
                ui.add_button("Open dashboard", lambda: _open(s.run_dir / "dashboard.html"))
                ui.add_button("Open archive folder", lambda: _open(s.run_dir / "final"))
                if r.get("jatt"):
                    ui.add_button("Open JATT capsule", lambda: _open(s.run_dir / "final" / "jatt"))
                if r["verdict"] == "incomplete":
                    ui.add_button("Recover + resume",
                                  lambda: threading.Thread(target=self.recover_and_resume, daemon=True).start())
                ui.close_row()
            ui.open_row()
            ui.add_button("New run", lambda: self.show_setup())
            ui.add_button("Close", self.close)
            ui.close_row()

        self._render(build)

    def run(self) -> None:
        self.show_setup()
        self.dialog_open = True
        self.ui.run_dialog(title="Fetch Repos Bot", width=720, height=860, timeout=24 * 3600,
                           theme="SYSTEM")
        self.cancel()  # closing the window stops a running pipeline


def run_headless() -> None:
    env = dict(os.environ)
    env.setdefault("FRB_STATE_DIR", str(STATE_DIR))
    if not (env.get("FRB_ORG") or env.get("ORG_NAME") or env.get("FRB_INPUT_FILE")):
        raise SystemExit("Headless mode needs FRB_ORG (or ORG_NAME / FRB_INPUT_FILE).")
    print("[assistant] headless: running scripts/run_pipeline.sh")
    rc = subprocess.call(["bash", str(PIPELINE)], cwd=ROOT, env=env)
    if rc:
        raise SystemExit(rc)


@task
def assistant_org():
    """Guided launcher and live monitor for a Fetch Repos Bot run."""
    from fetchbot import secrets

    secrets.protect_logs()  # this task does not load tasks.py, so register redaction here
    if _headless():
        run_headless()
        return
    reason = choose_view()
    if reason:
        port = os.environ.setdefault("FLET_SERVER_PORT", "8550")
        print(f"[assistant] opening in your browser at http://127.0.0.1:{port} ({reason}). "
              "Install libmpv2 for the desktop window, or set FRB_ASSISTANT_VIEW=desktop.", flush=True)
    FetchReposAssistant().run()
