"""Fetch Repos Bot: producer -> consumer -> reporter on actions-work-items.

Queue ladder (adapter selected by ``RC_WORKITEM_ADAPTER``):

    seed {org} -> Producer -> one item per repo -> Consumer (sharded clone + zip)
               -> one result item per repo -> Reporter -> final_report_*.json

Every input is released through the SDK context manager (``with item:``):
a clean exit marks it DONE, ``BusinessException`` marks it FAILED/BUSINESS
(do not retry) and ``ApplicationException`` marks it FAILED/APPLICATION
(retryable). Failures are recorded and the loop moves on to the next item.
"""

import json
import math
import os
import shutil
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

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
from git import Repo
from git.exc import GitCommandError
from robocorp.tasks import get_output_dir, task

# Import utility functions and fixtures from tools module
from scripts.tools import get_org_name, repos, task_context

NETWORK_ERROR_MARKERS = (
    "could not resolve host",
    "network",
    "timed out",
    "connection reset",
    "connection refused",
)


def _github_token() -> str | None:
    return os.getenv("GITHUB_TOKEN") or os.getenv("GH_TOKEN")


def _logger() -> RobotLog:
    """Logger that scrubs the GitHub token (and default secret/PII keys)."""
    token = _github_token()
    return RobotLog(Redactor(literals=[token] if token else []))


def _json_safe(value):
    """pandas emits NaN for missing cells; work item payloads must be valid JSON."""
    if isinstance(value, float) and math.isnan(value):
        return None
    if hasattr(value, "item"):  # numpy scalar -> python scalar
        return value.item()
    return value


def _authenticated_url(url: str) -> str:
    """Inject the token into HTTPS clone URLs so private repositories clone."""
    token = _github_token()
    if token and url.startswith("https://"):
        scheme, rest = url.split("//", 1)
        return f"{scheme}//{token}@{rest}"
    return url


def _inputs(logger: RobotLog) -> Iterator:
    """Iterate input work items; an empty queue is a no-op instead of a task failure."""
    try:
        yield from workitems.inputs
    except EmptyQueue as exc:
        logger.info("No input work items: %s", exc)


@contextmanager
def _guard(logger: RobotLog, code: str, message: str) -> Iterator[None]:
    """Turn unexpected errors into a retryable APPLICATION failure, logging the cause.

    SDK exceptions (Business/Application) pass through untouched so their codes survive.
    """
    with translate_errors(Exception, code=code, message=message):
        try:
            yield
        except WorkItemException:
            raise
        except Exception as exc:
            logger.error("%s: %s: %s", message, type(exc).__name__, exc)
            raise


@task
def producer():
    """Fetch the repositories of a GitHub org and create one work item per repo."""
    logger = _logger()

    for item in _inputs(logger):
        with item:
            with _guard(logger, "UNEXPECTED_ERROR", "Unexpected producer failure"):
                payload = require_payload(item.payload)
                org_name = payload.get("org") or get_org_name()
                if not org_name:
                    raise BusinessException(
                        code="MISSING_ORG_NAME",
                        message=(
                            "Organization name is required in work item payload "
                            "'org' field or ORG_NAME environment variable."
                        ),
                    )

                logger.info("Processing organization: %s", org_name)
                with translate_errors(
                    requests.RequestException,
                    code="FETCH_ERROR",
                    message=f"Failed to fetch repositories for {org_name}",
                ):
                    df = repos(org_name)

                if df is None or df.empty:
                    raise BusinessException(
                        code="NO_DATA",
                        message=f"No repositories found for organization {org_name}",
                    )

                rows = df.to_dict(orient="records")
                progress = ProgressTracker(
                    f"Producer {org_name}", len(rows), interval_percent=25, emit=logger.info
                )
                created = skipped = 0
                for n, row in enumerate(rows, 1):
                    repo_payload = {
                        key: _json_safe(row.get(key))
                        for key in (
                            "Name",
                            "URL",
                            "Description",
                            "Created",
                            "Last Updated",
                            "Language",
                            "Stars",
                            "Is Fork",
                        )
                    }
                    repo_payload["org"] = org_name

                    if not repo_payload["URL"] or not repo_payload["Name"]:
                        logger.warning("Skipping repository with missing URL or Name: %s", repo_payload)
                        skipped += 1
                    else:
                        workitems.outputs.create(repo_payload)
                        created += 1
                    progress.update(n)

                logger.info(
                    "Created %s work items out of %s repositories (%s skipped)",
                    created,
                    len(rows),
                    skipped,
                )


@task
def consumer():
    """Clone every repository from the input work items, then zip them per shard."""
    logger = _logger()
    redact = logger.redactor.text
    output = get_output_dir() or Path("output")

    repos_dir = task_context.get("repos_dir")
    if not repos_dir:
        raise RuntimeError("Consumer directory not set up by fixture.")

    shard_id = os.getenv("SHARD_ID", "0")
    output_path = output / f"repos-shard-{shard_id}.zip"
    report_path = output / f"report-shard-{shard_id}.json"

    processed_repos: list[dict] = []
    git_repos: list[Path] = []
    org_name = get_org_name()

    def record(result: dict) -> None:
        """Track a result locally and hand it to the reporter as an output item."""
        processed_repos.append(result)
        workitems.outputs.create({**result, "org": org_name, "shard_id": shard_id})

    for item in _inputs(logger):
        with item:
            with _guard(logger, "UNEXPECTED_ERROR", "Unexpected consumer failure"):
                payload = require_payload(item.payload, "URL")
                org_name = org_name or payload.get("org")
                url = payload["URL"]
                repo_name = payload.get("Name") or url.split("/")[-1].removesuffix(".git")
                repo_path = repos_dir / repo_name
                label = f"[Shard {shard_id}] {org_name}/{repo_name}"

                # Idempotency: a repo already on disk counts as handled.
                if repo_path.exists():
                    logger.info("%s - already exists, skipping", label)
                    record({"name": repo_name, "url": url, "status": "already_exists"})
                    continue

                logger.info("%s - cloning...", label)
                try:
                    repo = Repo.clone_from(_authenticated_url(url), repo_path, depth=1)
                except GitCommandError as git_err:
                    # Git echoes the clone URL, which may carry the token: redact it.
                    error_msg = redact(
                        f"Git error while cloning {repo_name} from org {org_name}: {git_err}"
                    )
                    logger.error("%s - clone failed: %s", label, error_msg)
                    if repo_path.exists():
                        shutil.rmtree(repo_path, ignore_errors=True)

                    if any(marker in str(git_err).lower() for marker in NETWORK_ERROR_MARKERS):
                        record(
                            {"name": repo_name, "url": url, "status": "released", "error": error_msg}
                        )
                        raise ApplicationException(code="NETWORK_ERROR", message=error_msg)

                    record({"name": repo_name, "url": url, "status": "failed", "error": error_msg})
                    raise BusinessException(code="GIT_ERROR", message=error_msg)

                commit_hash = repo.head.commit.hexsha[:8] if repo.head.is_valid() else "unknown"
                logger.info("%s - cloned (%s)", label, commit_hash)
                git_repos.append(repo_path)
                record(
                    {"name": repo_name, "url": url, "status": "success", "commit_hash": commit_hash}
                )

    statuses = [r["status"] for r in processed_repos]
    report = {
        "shard_id": shard_id,
        "org_name": org_name,
        "total_processed": len(processed_repos),
        "successful_clones": statuses.count("success"),
        "failed_clones": statuses.count("failed"),
        "released_items": statuses.count("released"),
        "already_existing": statuses.count("already_exists"),
        "repositories": processed_repos,
        "timestamp": time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime()),
    }
    try:
        report_path.write_text(json.dumps(report, indent=4))
        logger.info("[Shard %s] Consumer task finished. Report at: %s", shard_id, report_path)
    except OSError as e:
        logger.warning("Could not write report to %s: %s", report_path, e)

    if not git_repos:
        logger.info("[Shard %s] No repositories to zip", shard_id)
        return
    try:
        output_path.unlink(missing_ok=True)
        logger.info("[Shard %s] Zipping %s cloned repositories...", shard_id, len(git_repos))
        shutil.make_archive(str(output_path.with_suffix("")), "zip", root_dir=repos_dir)
        logger.info("[Shard %s] Zipped repositories to: %s", shard_id, output_path)
    except OSError as e:
        logger.error("Error creating zip archive: %s", e)
    # Cleanup of repos_dir is handled by the manage_consumer_directory fixture.


@task
def reporter():
    """Summarize consumer results into a final report."""
    logger = _logger()
    counts = {"success": 0, "failed": 0, "released": 0, "already_exists": 0}
    organizations: set[str] = set()
    repositories: list[dict] = []

    for item in _inputs(logger):
        with item:
            payload = require_payload(item.payload)
            org_name = payload.get("org") or get_org_name()
            if not org_name:
                raise BusinessException(
                    code="MISSING_ORG_NAME", message="Organization name is missing."
                )

            status = payload.get("status", "unknown")
            if status in counts:
                counts[status] += 1
            organizations.add(org_name)
            repositories.append(
                {
                    "name": payload.get("name") or payload.get("Name", "unknown"),
                    "org": org_name,
                    "status": status,
                    "url": payload.get("url") or payload.get("URL"),
                    "error": payload.get("error"),
                    "shard_id": payload.get("shard_id"),
                }
            )

    total = len(repositories)
    success_rate = counts["success"] / total * 100 if total else 0
    summary = {
        "total_items_processed": total,
        "successful_items": counts["success"],
        "failed_items": counts["failed"],
        "released_items": counts["released"],
        "already_existing_items": counts["already_exists"],
        "organizations": sorted(organizations),
        "repositories": repositories,
    }

    logger.html("FINAL PROCESSING REPORT")
    logger.info("Organizations processed: %s", len(organizations))
    logger.info("Total repositories: %s", total)
    logger.info("✅ Successful: %s", counts["success"])
    logger.info("❌ Failed: %s", counts["failed"])
    logger.info("🔄 Released (for retry): %s", counts["released"])
    logger.info("📦 Already existing: %s", counts["already_exists"])
    logger.info("📊 Success rate: %.1f%%", success_rate)

    output_dir = get_output_dir() or Path("output")
    report_file = output_dir / f"final_report_{time.strftime('%Y%m%d-%H%M%S', time.gmtime())}.json"
    try:
        report_file.write_text(
            json.dumps(
                {
                    "timestamp": time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime()),
                    "summary": summary,
                    "success_rate_percent": success_rate,
                },
                indent=4,
            )
        )
        logger.info("📄 Detailed report saved to: %s", report_file)
    except OSError as e:
        logger.warning("Could not save detailed report: %s", e)
