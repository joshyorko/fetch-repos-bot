"""Fetch Repos Bot: shared-queue RCC workers on actions-work-items.

Ladder (see fetchbot/config.py):

    Seed -> fetch_repos_<run> -> Producer -> fetch_repos_<run>_repos
         -> N concurrent Consumers (atomic reservation from the one shared queue)
         -> fetch_repos_<run>_results -> Reporter (reconcile, archive, dashboard)

Workers are interchangeable: a worker id only names its log/scratch dirs, it
never selects records. Every input is released by the SDK context manager:
clean exit = DONE, BusinessException = FAILED/BUSINESS (do not retry),
ApplicationException = FAILED/APPLICATION (retryable).
"""

from __future__ import annotations

import csv
import io
import json
import os
import shutil
import time
import uuid
import zipfile
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import requests
from actions import workitems
from actions.robot_utils import ProgressTracker, Redactor, RobotLog
from actions.robot_utils.work_items import require_payload, translate_errors
from actions.work_items import (
    ApplicationException,
    BusinessException,
    EmptyQueue,
    WorkItemException,
)
from robocorp import log
from robocorp.tasks import setup, task

from fetchbot import artifacts, config, faults, github
from fetchbot.reconcile import reconcile

NETWORK_ERROR_MARKERS = (
    "could not resolve host",
    "failed to connect",
    "connection refused",
    "connection reset",
    "connection timed out",
    "operation timed out",
    "network is unreachable",
    "temporary failure in name resolution",
    "early eof",
)
ALLOWED_SCHEMES = {"https", "http", "file", "ssh", "git"}


# --------------------------------------------------------------------------- helpers


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _github_token() -> str | None:
    return os.getenv("GITHUB_TOKEN") or os.getenv("GH_TOKEN")


def _logger() -> RobotLog:
    token = _github_token()
    return RobotLog(Redactor(literals=[token] if token else []))


@setup
def _protect_secrets(task):
    """Keep the token out of Robocorp's auto-instrumented logs for every task."""
    token = _github_token()
    if token:
        log.hide_from_output(token)
    for name in ("token", "clone_url", "authorization", "headers"):
        log.add_sensitive_variable_name(name)
    yield


def _strip_userinfo(url: str) -> str:
    parts = urlsplit(url)
    if parts.username or parts.password:
        host = parts.hostname or ""
        if parts.port:
            host += f":{parts.port}"
        return urlunsplit((parts.scheme, host, parts.path, parts.query, parts.fragment))
    return url


def _authenticated_url(url: str) -> str:
    token = _github_token()
    if token and url.startswith("https://"):
        scheme, rest = url.split("//", 1)
        return f"{scheme}//x-access-token:{token}@{rest}"
    return url


def _json_safe(value):
    if isinstance(value, float) and value != value:  # NaN
        return None
    return value if isinstance(value, (str, int, float, bool)) or value is None else str(value)


def _inputs(logger: RobotLog) -> Iterator:
    """Input work items; an empty queue ends the loop instead of failing the task."""
    try:
        yield from workitems.inputs
    except EmptyQueue as exc:
        logger.info("No input work items: %s", exc)


@contextmanager
def _guard(logger: RobotLog, code: str, message: str) -> Iterator[None]:
    """Unexpected errors -> retryable APPLICATION failure, logging the (redacted) cause."""
    with translate_errors(Exception, code=code, message=message):
        try:
            yield
        except WorkItemException:
            raise
        except Exception as exc:
            logger.error("%s: %s: %s", message, type(exc).__name__, exc)
            raise


def _write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True, default=str))
    os.replace(tmp, path)


class ItemLog:
    """Sanitized per-attempt log. The header line is flushed first, so an
    interrupted attempt still leaves evidence the reporter can account for."""

    def __init__(self, path: Path, redact, header: dict):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path, self._redact = path, redact
        self._fh = open(path, "w", encoding="utf-8")
        self._fh.write(json.dumps({"type": "header", **header}) + "\n")
        self._fh.flush()

    def line(self, message: str) -> None:
        self._fh.write(f"{_now()} {self._redact(message)}\n")
        self._fh.flush()

    def close(self) -> None:
        if not self._fh.closed:
            self._fh.close()


# --------------------------------------------------------------------------- producer


def _classify_row(org: str, index: int, row, seen: set[str]) -> dict:
    entry = {"index": index, "accepted": False, "reason": None}
    if not isinstance(row, dict):
        entry.update(repo_key=f"{org}/#row-{index}", reason="MALFORMED_ROW")
        return entry
    name, url = row.get("Name"), row.get("URL")
    if not isinstance(name, str) or not name.strip():
        entry.update(repo_key=f"{org}/#row-{index}", url=url if isinstance(url, str) else None,
                     reason="MISSING_NAME")
        return entry
    name = name.strip()
    entry.update(repo_key=f"{org}/{name}", name=name)
    if not isinstance(url, str) or not url.strip():
        entry["reason"] = "MISSING_URL"
        return entry
    url = url.strip()
    entry["url"] = _strip_userinfo(url)
    if urlsplit(url).scheme not in ALLOWED_SCHEMES:
        entry["reason"] = "INVALID_URL"
        return entry
    if entry["repo_key"].casefold() in seen:
        entry["reason"] = "DUPLICATE_IDENTITY"
        return entry
    seen.add(entry["repo_key"].casefold())
    entry["accepted"] = True
    return entry


@task
def producer():
    """Record the expected identities (manifest) and publish one item per repository."""
    cfg = config.apply_role_env("producer")
    logger = _logger()
    if cfg.manifest_path.exists():
        previous = json.loads(cfg.manifest_path.read_text())
        if previous.get("complete"):
            # Resume (same FRB_RUN_ID): production already finished; never rewrite the
            # expected identities, or a drained seed queue would erase them.
            logger.info("Production already complete for %s (%s expected); nothing to do",
                        cfg.run_id, len(previous.get("entries", [])))
            return
    manifest = {"run_id": cfg.run_id, "complete": False, "entries": [], "seed_failures": [],
                "seeds": 0, "enqueued": 0, "started_at": _now()}
    _write_json(cfg.manifest_path, manifest)  # visible as incomplete until production ends
    seen: set[str] = set()

    for item in _inputs(logger):
        manifest["seeds"] += 1
        with item:
            try:
                with _guard(logger, "UNEXPECTED_ERROR", "Unexpected producer failure"):
                    payload = require_payload(item.payload)
                    org = payload.get("org") or os.getenv("ORG_NAME")
                    if not org:
                        raise BusinessException(code="MISSING_ORG_NAME",
                                                message="Seed payload needs 'org' (or ORG_NAME).")
                    if "repos" in payload:
                        rows = payload["repos"]
                        if not isinstance(rows, list):
                            raise BusinessException(code="INVALID_REPOS",
                                                    message="'repos' must be a list")
                    else:
                        with translate_errors(github.GitHubFetchError, requests.RequestException,
                                              code="FETCH_ERROR",
                                              message=f"Failed to list repositories for {org}"):
                            rows = github.list_repositories(org)
                    logger.info("Organization %s: %s candidate repositories", org, len(rows))
                    progress = ProgressTracker(f"Producer {org}", max(len(rows), 1),
                                               interval_percent=25, emit=logger.info)
                    for index, row in enumerate(rows):
                        entry = _classify_row(org, index, row, seen)
                        entry["seed_item_id"] = item.id
                        manifest["entries"].append(entry)
                        if entry["accepted"]:
                            workitems.outputs.create({
                                "run_id": cfg.run_id,
                                "repo_key": entry["repo_key"],
                                "org": org,
                                "Name": entry["name"],
                                "URL": row["URL"].strip(),
                                "manifest_index": index,
                                **{k: _json_safe(row.get(k)) for k in (
                                    "Description", "Language", "Stars", "Is Fork",
                                    "Private", "Last Updated")},
                            })
                            manifest["enqueued"] += 1
                        else:
                            logger.warning("Rejected row %s (%s): %s", index, entry["reason"],
                                           entry["repo_key"])
                        progress.update(index + 1)
            except WorkItemException as err:
                manifest["seed_failures"].append(
                    {"item_id": item.id, "code": err.code, "message": err.message})
                raise

    if manifest["seeds"] == 0:
        manifest["seed_failures"].append({"code": "NO_SEED", "message": "seed queue was empty"})
    manifest["complete"] = not manifest["seed_failures"]
    manifest["ended_at"] = _now()
    _write_json(cfg.manifest_path, manifest)
    accepted = sum(1 for e in manifest["entries"] if e["accepted"])
    logger.info("Manifest: %s expected, %s enqueued, %s rejected, complete=%s",
                len(manifest["entries"]), manifest["enqueued"],
                len(manifest["entries"]) - accepted, manifest["complete"])


# --------------------------------------------------------------------------- consumer


def _clone_and_archive(cfg, payload: dict, attempt_id: str, scratch: Path, item_log: ItemLog,
                       redact) -> dict:
    name, url, key = payload["Name"], payload["URL"], payload["repo_key"]
    faults.sleep_before_clone(name)
    item_log.line(f"cloning {_strip_userinfo(url)}")
    target = scratch / "repo"
    from git import Repo
    from git.exc import GitCommandError

    try:
        with log.suppress_variables():
            repo = Repo.clone_from(_authenticated_url(url), target, depth=1)
    except GitCommandError as git_err:
        stderr = str(getattr(git_err, "stderr", "") or git_err)
        lines = [ln.strip(" '\"") for ln in stderr.splitlines()]
        useful = [ln for ln in lines if ln.lower().startswith(("fatal:", "remote:", "error:"))]
        detail = redact(" | ".join(useful) or lines[-1] if lines else "git clone failed")
        item_log.line(f"clone failed: {detail}")
        lowered = str(git_err).lower()
        if any(marker in lowered for marker in NETWORK_ERROR_MARKERS):
            raise ApplicationException(code="NETWORK_ERROR",
                                       message=redact(f"Network error cloning {key}")) from None
        raise BusinessException(code="GIT_ERROR",
                                message=f"Git error cloning {key}: {detail[-300:]}") from None
    commit = repo.head.commit.hexsha[:12] if repo.head.is_valid() else "empty"
    repo.close()
    item_log.line(f"cloned commit={commit}")

    archive = cfg.artifacts_dir / "repos" / artifacts.safe_name(key) / f"{attempt_id}.zip"
    artifacts.zip_directory(target, archive)
    ref = artifacts.describe(archive, cfg.run_dir)
    ok, why = artifacts.verify(ref, cfg.run_dir)
    if not ok:
        raise ApplicationException(code="ARTIFACT_WRITE_FAILED", message=why)
    item_log.line(f"archived {ref['path']} sha256={ref['sha256']} bytes={ref['bytes']}")
    return {"commit": commit, "artifact": ref}


@task
def consumer():
    """Reserve repos from the shared queue until it is empty; clone + archive each."""
    cfg = config.apply_role_env("consumer")
    logger = _logger()
    redact = logger.redactor.text
    worker_id = os.environ.get("FRB_WORKER_ID", "unknown")
    launch_dir = Path(os.environ.get("FRB_LAUNCH_DIR") or cfg.logs_dir / worker_id / "launch-0")
    processed = 0

    for item in _inputs(logger):
        attempt_id = uuid.uuid4().hex
        started, t0 = _now(), time.monotonic()
        raw = item.payload if isinstance(item.payload, dict) else {}
        key = raw.get("repo_key") if isinstance(raw.get("repo_key"), str) else None
        item_log = ItemLog(launch_dir / "items" / f"{attempt_id}.log", redact, {
            "attempt_id": attempt_id, "worker_id": worker_id, "item_id": item.id,
            "repo_key": key, "run_id": cfg.run_id, "started_at": started})
        scratch = launch_dir / "scratch" / attempt_id
        result = {"run_id": cfg.run_id, "repo_key": key, "name": raw.get("Name"),
                  "url": _strip_userinfo(raw["URL"]) if isinstance(raw.get("URL"), str) else None,
                  "source_item_id": item.id, "attempt_id": attempt_id, "worker_id": worker_id,
                  "started_at": started}

        def finish(status: str, **extra) -> None:
            result.update(status=status, ended_at=_now(),
                          duration_ms=int((time.monotonic() - t0) * 1000), **extra)
            item_log.line(f"finished status={status} {extra.get('error_code') or ''}".rstrip())
            item_log.close()
            result["log"] = artifacts.describe(item_log.path, cfg.run_dir)

        with item:
            try:
                with _guard(logger, "UNEXPECTED_ERROR", "Unexpected consumer failure"):
                    payload = require_payload(item.payload, "repo_key", "Name", "URL", "run_id")
                    if payload["run_id"] != cfg.run_id:
                        raise BusinessException(code="WRONG_RUN",
                                                message="item belongs to another run")
                    logger.info("[%s] %s - processing", worker_id, key)
                    outcome = _clone_and_archive(cfg, payload, attempt_id, scratch, item_log, redact)
            except WorkItemException as err:
                category = "business" if isinstance(err, BusinessException) else "application"
                finish("failed", error_code=err.code, error_category=category,
                       retryable=category == "application", message=redact(err.message or ""))
                logger.error("[%s] %s - failed %s: %s", worker_id, key or item.id, err.code,
                             err.message)
                if key:  # malformed items without an identity emit no output on purpose
                    workitems.outputs.create(result)
                raise
            finally:
                shutil.rmtree(scratch, ignore_errors=True)
            finish("success", **outcome)
            workitems.outputs.create(result)
            faults.crash_after_result(payload["Name"])
            processed += 1
            logger.info("[%s] %s - archived (%s)", worker_id, key, outcome["commit"])

    logger.info("[%s] queue drained after %s successful item(s)", worker_id, processed)


# --------------------------------------------------------------------------- reporter


def _attempt_logs(cfg) -> list[dict]:
    entries = []
    for path in sorted(cfg.logs_dir.glob("*/launch-*/items/*.log")):
        try:
            with open(path, encoding="utf-8") as handle:
                header = json.loads(handle.readline())
        except (OSError, ValueError):
            continue
        header["log"] = {"path": cfg.relative(path)}
        header["last_seen_at"] = datetime.fromtimestamp(
            path.stat().st_mtime, timezone.utc).isoformat(timespec="milliseconds")
        entries.append(header)
    return entries


def _launches(cfg) -> list[dict]:
    launches = []
    for launch in sorted(cfg.logs_dir.glob("*/launch-*")):
        html = launch / "log.html"
        robolog = launch / "output.robolog"  # streamed; survives a killed process
        launches.append({
            "label": launch.parent.name,
            "launch": launch.name,
            "log_html": cfg.relative(html) if html.exists() else None,
            "robolog": cfg.relative(robolog) if robolog.exists() else None,
            "terminated_early": not html.exists(),
            "items": len(list((launch / "items").glob("*.log"))),
        })
    return launches


def _write_csv(path: Path, identities: list[dict]) -> None:
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(["repo_key", "status", "reason", "worker_id", "attempts", "commit",
                     "artifact", "artifact_sha256", "duration_ms", "url"])
    for i in identities:
        final = i.get("final") or {}
        art = final.get("artifact") or {}
        writer.writerow([i.get("repo_key"), i["status"], i.get("reason") or "",
                         final.get("worker_id") or "", len(i.get("attempts", [])),
                         final.get("commit") or "", art.get("path") or "", art.get("sha256") or "",
                         final.get("duration_ms") or "", i.get("url") or ""])
    path.write_text(buffer.getvalue())


def _final_archive(cfg, report: dict) -> dict:
    """Bundle verified successful archives; content depends on identities, not on workers."""
    path = cfg.final_dir / "all-repos.zip"
    tmp = path.with_name(path.name + ".partial")
    count = 0
    with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_STORED) as bundle:
        for ident in sorted(report["identities"], key=lambda i: str(i["repo_key"]).casefold()):
            if ident["status"] != "succeeded":
                continue
            ref = ident["final"]["artifact"]
            info = zipfile.ZipInfo(f"repos/{artifacts.safe_name(ident['repo_key'])}.zip",
                                   date_time=(1980, 1, 1, 0, 0, 0))
            bundle.writestr(info, (cfg.run_dir / ref["path"]).read_bytes())
            count += 1
        for extra in (cfg.manifest_path, cfg.final_dir / "results.csv"):
            if extra.exists():
                info = zipfile.ZipInfo(extra.name, date_time=(1980, 1, 1, 0, 0, 0))
                bundle.writestr(info, extra.read_bytes())
    os.replace(tmp, path)
    ref = artifacts.describe(path, cfg.run_dir)
    ref["repositories"] = count
    return ref


@task
def reporter():
    """Reconcile the run, then publish report.json, results.csv, all-repos.zip and the dashboard."""
    cfg = config.apply_role_env("reporter")
    logger = _logger()
    for item in _inputs(logger):  # drain: marks each result as reported
        with item:
            pass

    from actions.work_items import create_adapter

    adapter = create_adapter()
    big = 10_000_000
    repo_items = adapter.list_items(queue_name=cfg.repos_queue, limit=big)
    results = adapter.list_items(queue_name=cfg.results_queue, limit=big)
    manifest = json.loads(cfg.manifest_path.read_text()) if cfg.manifest_path.exists() else None

    report = reconcile(manifest, repo_items, results,
                       lambda ref: artifacts.verify(ref, cfg.run_dir), _attempt_logs(cfg))
    report.update(
        run_id=cfg.run_id,
        generated_at=_now(),
        adapter=os.environ.get("RC_WORKITEM_ADAPTER"),
        queues={"seed": cfg.seed_queue, "repos": cfg.repos_queue, "results": cfg.results_queue},
        manifest={"path": cfg.relative(cfg.manifest_path), "started_at": (manifest or {}).get("started_at"),
                  "ended_at": (manifest or {}).get("ended_at")} if manifest else None,
        launches=_launches(cfg),
        recoveries=[json.loads(line) for line in (cfg.run_dir / "recoveries.jsonl").read_text().splitlines()]
        if (cfg.run_dir / "recoveries.jsonl").exists() else [],
    )
    cfg.final_dir.mkdir(parents=True, exist_ok=True)
    _write_csv(cfg.final_dir / "results.csv", report["identities"])
    report["final_archive"] = _final_archive(cfg, report)
    _write_json(cfg.final_dir / "report.json", report)

    from dashboard import render

    dashboard_path = render.render(report, cfg.run_dir)
    c = report["counts"]
    logger.html(f"Run {cfg.run_id}: {report['verdict'].upper()}")
    logger.info("complete=%s success=%s expected=%s succeeded=%s failed=%s rejected=%s "
                "unfinished=%s missing=%s unexpected=%s duplicates=%s superseded=%s abandoned=%s",
                report["complete"], report["success"], c["expected"], c["succeeded"], c["failed"],
                c["rejected"], c["unfinished"], c["missing"], c["unexpected"], c["duplicates"],
                c["superseded_attempts"], c["abandoned_attempts"])
    logger.info("Report: %s", cfg.final_dir / "report.json")
    logger.info("Dashboard: %s", dashboard_path)
    print(json.dumps({"verdict": report["verdict"], "complete": report["complete"],
                      "success": report["success"], "counts": c,
                      "report": str(cfg.final_dir / "report.json"),
                      "dashboard": str(dashboard_path)}))
    if not report["complete"]:
        kinds = sorted({i["kind"] for i in report["issues"]})
        raise RuntimeError(f"Run {cfg.run_id} is INCOMPLETE: {', '.join(kinds)}")
    if os.getenv("FRB_REQUIRE_SUCCESS") == "1" and not report["success"]:
        raise RuntimeError(f"Run {cfg.run_id} completed with failures (FRB_REQUIRE_SUCCESS=1)")


@task
def dashboard():
    """Re-render the dashboard from an existing final/report.json."""
    cfg = config.apply_role_env("dashboard")
    from dashboard import render

    report = json.loads((cfg.final_dir / "report.json").read_text())
    print(render.render(report, cfg.run_dir))
