"""Run-scoped configuration shared by every role and helper.

One run = one queue ladder in one work item backend plus one run directory:

    <state>/runs/<run_id>/workitems.db       shared SQLite queue DB (default adapter)
    <state>/runs/<run_id>/work_item_files/   SDK attachment root
    <state>/runs/<run_id>/manifest.json  expected identities (written by the producer)
    <state>/runs/<run_id>/artifacts/     verified per-repo archives (one per attempt)
    <state>/runs/<run_id>/logs/<role-or-worker>/attempt-<n>/   Robocorp logs + item logs
    <state>/runs/<run_id>/final/         report.json, results.csv, all-repos.zip
    <state>/runs/<run_id>/dashboard.html

Queue ladder (explicit per role, never adapter-default suffixes):

    fetch_repos_<run>          seed -> Producer
    fetch_repos_<run>_repos    Producer -> Consumers (shared, atomically reserved)
    fetch_repos_<run>_results  Consumers -> Reporter

One DB per run keeps orphan recovery run-scoped: the SDK's SQLite
``recover_orphaned_work_items`` is not filtered by queue. The state dir lives outside ``output/`` on purpose: RCC owns ``output/`` (its
artifacts dir) and may clean it, and several RCC processes share it.
"""

from __future__ import annotations

import os
import re
import uuid
from dataclasses import dataclass
from pathlib import Path

ROBOT_ROOT = Path(__file__).resolve().parent.parent
ROLES = ("seed", "producer", "consumer", "reporter", "dashboard", "helper")
_RUN_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")


class ConfigError(RuntimeError):
    """Invalid or conflicting run configuration."""


@dataclass(frozen=True)
class RunConfig:
    run_id: str
    state_dir: Path
    queue_base: str

    @property
    def run_dir(self) -> Path:
        return self.state_dir / "runs" / self.run_id

    @property
    def manifest_path(self) -> Path:
        return self.run_dir / "manifest.json"

    @property
    def artifacts_dir(self) -> Path:
        return self.run_dir / "artifacts"

    @property
    def logs_dir(self) -> Path:
        return self.run_dir / "logs"

    @property
    def final_dir(self) -> Path:
        return self.run_dir / "final"

    @property
    def seed_queue(self) -> str:
        return self.queue_base

    @property
    def repos_queue(self) -> str:
        return f"{self.queue_base}_repos"

    @property
    def results_queue(self) -> str:
        return f"{self.queue_base}_results"

    @property
    def report_queue(self) -> str:
        return f"{self.queue_base}_report"

    def queues_for(self, role: str) -> tuple[str, str]:
        """(input, output) queue for a role."""
        ladder = {
            "seed": (self.seed_queue, self.repos_queue),
            "producer": (self.seed_queue, self.repos_queue),
            "consumer": (self.repos_queue, self.results_queue),
            "reporter": (self.results_queue, self.report_queue),
            "dashboard": (self.results_queue, self.report_queue),
            "helper": (self.repos_queue, self.results_queue),
        }
        return ladder[role]

    def relative(self, path: Path) -> str:
        """Path relative to the run dir (what reports and the dashboard link to)."""
        return Path(path).resolve().relative_to(self.run_dir.resolve()).as_posix()


def new_run_id() -> str:
    return f"run-{uuid.uuid4().hex}"


def load() -> RunConfig:
    run_id = os.getenv("FRB_RUN_ID", "").strip()
    if not run_id:
        raise ConfigError("FRB_RUN_ID is required (scripts/run_pipeline.sh generates one).")
    if not _RUN_ID.match(run_id):
        raise ConfigError(f"FRB_RUN_ID must match {_RUN_ID.pattern}: {run_id!r}")
    state = Path(os.getenv("FRB_STATE_DIR") or ROBOT_ROOT / ".fetch-repos").expanduser()
    if not state.is_absolute():
        state = ROBOT_ROOT / state
    queue_base = "fetch_repos_" + re.sub(r"[^A-Za-z0-9_]", "_", run_id)
    return RunConfig(run_id=run_id, state_dir=state.resolve(), queue_base=queue_base)


def _set(name: str, value: str) -> None:
    current = os.environ.get(name)
    if current is not None and current != value:
        raise ConfigError(
            f"{name}={current!r} conflicts with the run ladder value {value!r}. "
            "Queue names are derived from FRB_RUN_ID; unset the explicit value."
        )
    os.environ[name] = value


def apply_role_env(role: str, cfg: RunConfig | None = None) -> RunConfig:
    """Pin adapter + explicit input/output queues for ``role`` before the SDK initializes.

    SQLite is the default: every process on the host points at the same absolute
    DB and attachment root. Other adapters (RedisAdapter, DocumentDBAdapter) are
    honored when RC_WORKITEM_ADAPTER is set, but are only safe across hosts with a
    qualified shared service *and* a run dir on storage every worker can reach.
    """
    if role not in ROLES:
        raise ConfigError(f"unknown role {role!r}")
    cfg = cfg or load()
    adapter = os.environ.setdefault("RC_WORKITEM_ADAPTER", "SQLiteAdapter")
    if adapter.lower().replace("-", "_") in {"file", "fileadapter"}:
        raise ConfigError(
            "FileAdapter cannot be shared by concurrent consumers; it is only for "
            "classic compatibility fixtures, not this pipeline."
        )
    if "sqlite" in adapter.lower():
        # Enforced, not defaulted: an inherited RC_WORKITEM_DB_PATH could put several
        # runs in one DB, and the SDK's orphan recovery is not queue-scoped. Relocate
        # runs with FRB_STATE_DIR instead.
        cfg.run_dir.mkdir(parents=True, exist_ok=True)
        _set("RC_WORKITEM_DB_PATH", str(cfg.run_dir / "workitems.db"))
        if ROBOT_ROOT / "output" in cfg.run_dir.resolve().parents:
            raise ConfigError("Keep FRB_STATE_DIR outside output/ (RCC's artifacts dir).")
    _set("RC_WORKITEM_FILES_DIR", str(cfg.run_dir / "work_item_files"))
    inp, out = cfg.queues_for(role)
    _set("RC_WORKITEM_QUEUE_NAME", inp)
    _set("RC_WORKITEM_OUTPUT_QUEUE_NAME", out)
    cfg.run_dir.mkdir(parents=True, exist_ok=True)
    return cfg
