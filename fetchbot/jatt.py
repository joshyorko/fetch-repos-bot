"""JATT: pack a reconciled Fetch Repos run into a Josh's All the Things capsule.

    FRB_ORG=<org> rcc run -t JATT --silent              # fetch (shared-queue workers) + capsule
    FRB_RUN_ID=<existing-run> rcc run -t JATT --silent   # capsule an already reconciled run

Flow
  1. Fetch: reuse FRB_RUN_ID if it already has final/report.json, otherwise run
     scripts/run_pipeline.sh (same path as CI). The run must reconcile *complete*;
     with FRB_REQUIRE_SUCCESS=1 it must also be a full success.
  2. Workspace: <run>/jatt/workspace/ with every verified per-repo archive
     extracted under repos/<org>/<repo>/ (digest re-checked first), the evidence
     (report.json, results.csv, manifest.json, dashboard.html) and this robot's
     tracked source under fetch-repos-bot/.
  3. Capsule: JAT runs in *its own* RCC environment from a commit-pinned
     checkout (rcc task script -r <jat>/robot.yaml -- ./jat build ... --json),
     then `jat inspect` verifies the haul. Robot environments are never merged.
  4. Evidence: <run>/final/jatt/receipt.json, report.json["jatt"] and the
     dashboard link to the capsule.

FRB_JATT_RCC_ENVIRONMENT=off|auto|required (default off) is passed to JAT's
--rcc-environment so the capsule can also carry this robot's RCC Environment
Artifact. JAT's adapter currently requires RCC exactly v18.20.0, while this
robot's conda.yaml uses rcc.uv-version (RCC >= v18.20.1), so embedding fails
fast with an explanation until those pins line up.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import zipfile
from datetime import datetime, timezone
from pathlib import Path

from fetchbot import artifacts, config

JAT_REPO = os.getenv("FRB_JATT_REPO", "https://github.com/joshyorko/josh-all-the-things.git")
JAT_COMMIT = os.getenv("FRB_JATT_REF", "240d392c674c17a15daf1347ae0f3195731aabc3")
JAT_RCC_VERSION = "v18.20.0"  # src/jat/rcc_artifacts.py EXPECTED_RCC_VERSION at JAT_COMMIT


NAME_RE = re.compile(r"^(?!\.{1,2}$)[A-Za-z0-9._-]{1,100}$")
ORG_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})$")


class JattError(RuntimeError):
    pass


def _log(msg: str) -> None:
    print(f"[jatt] {msg}", flush=True)


def _rcc() -> str:
    rcc = os.getenv("RCC") or shutil.which("rcc")
    if not rcc:
        raise JattError("rcc not found on PATH")
    return rcc


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def ensure_jat(state_dir: Path) -> Path:
    """Commit-pinned JAT checkout (or FRB_JATT_SOURCE for local development)."""
    if os.getenv("FRB_JATT_SOURCE"):
        src = Path(os.environ["FRB_JATT_SOURCE"]).resolve()
        if not (src / "robot.yaml").is_file():
            raise JattError(f"FRB_JATT_SOURCE has no robot.yaml: {src}")
        return src
    dest = state_dir / "tools" / "josh-all-the-things" / JAT_COMMIT
    if not (dest / "robot.yaml").is_file():
        tmp = dest.with_name(dest.name + ".partial")
        shutil.rmtree(tmp, ignore_errors=True)
        tmp.parent.mkdir(parents=True, exist_ok=True)
        _log(f"fetching JAT {JAT_COMMIT[:12]} from {JAT_REPO}")
        subprocess.run(["git", "init", "-q", str(tmp)], check=True)
        subprocess.run(["git", "-C", str(tmp), "fetch", "-q", "--depth=1", JAT_REPO, JAT_COMMIT], check=True)
        subprocess.run(["git", "-C", str(tmp), "checkout", "-q", "--detach", "FETCH_HEAD"], check=True)
        head = subprocess.run(["git", "-C", str(tmp), "rev-parse", "HEAD"], check=True,
                              capture_output=True, text=True).stdout.strip()
        if head != JAT_COMMIT:
            raise JattError(f"JAT checkout resolved {head}, expected pinned {JAT_COMMIT}")
        os.replace(tmp, dest)
    (dest / "jat").chmod(0o755)
    return dest


def ensure_run(cfg: config.RunConfig) -> dict:
    report_path = cfg.final_dir / "report.json"
    if not report_path.exists():
        if not (os.getenv("FRB_ORG") or os.getenv("ORG_NAME") or os.getenv("FRB_INPUT_FILE")):
            raise JattError("Set FRB_ORG (or FRB_INPUT_FILE), or FRB_RUN_ID of a finished run.")
        _log(f"fetching with shared-queue workers (run {cfg.run_id})")
        env = {k: v for k, v in os.environ.items() if not k.startswith("RC_WORKITEM_")}
        rc = subprocess.call(["bash", str(config.ROBOT_ROOT / "scripts" / "run_pipeline.sh")],
                             cwd=config.ROBOT_ROOT, env=env)
        if not report_path.exists():
            raise JattError(f"pipeline exited {rc} without a report")
    report = json.loads(report_path.read_text())
    if not report["complete"]:
        raise JattError(f"run {cfg.run_id} is {report['verdict']}; recover/resume it before capsuling")
    if os.getenv("FRB_REQUIRE_SUCCESS") == "1" and not report["success"]:
        raise JattError(f"run {cfg.run_id} completed with failures and FRB_REQUIRE_SUCCESS=1")
    return report


def _safe_extract(archive: Path, target: Path, root: Path) -> int:
    """Extract under ``target``; every path must stay inside the trusted ``root``."""
    root = root.resolve()
    target = target.resolve()
    if root not in target.parents:
        raise JattError(f"extraction target escapes the workspace: {target}")
    count = 0
    with zipfile.ZipFile(archive) as zf:
        for member in zf.infolist():
            dest = (target / member.filename).resolve()
            if target not in dest.parents:
                raise JattError(f"unsafe path in {archive.name}: {member.filename}")
            if member.is_dir():
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(member) as src, open(dest, "wb") as out:
                shutil.copyfileobj(src, out)
            mode = (member.external_attr >> 16) & 0o777
            if mode:
                dest.chmod(mode)
            count += 1
    return count


def build_workspace(cfg: config.RunConfig, report: dict) -> tuple[Path, dict]:
    ws = cfg.run_dir / "jatt" / "workspace"
    shutil.rmtree(ws, ignore_errors=True)
    (ws / "repos").mkdir(parents=True)
    included = []
    for ident in report["identities"]:
        if ident["status"] != "succeeded":
            continue
        ref = ident["final"]["artifact"]
        ok, why = artifacts.verify(ref, cfg.run_dir)
        if not ok:
            raise JattError(f"{ident['repo_key']}: artifact no longer verifies ({why})")
        org, _, name = ident["repo_key"].partition("/")
        if not (ORG_RE.match(org) and NAME_RE.match(name)):
            raise JattError(f"refusing unsafe repository identity {ident['repo_key']!r}")
        files = _safe_extract(cfg.run_dir / ref["path"], ws / "repos" / org / name, ws / "repos")
        included.append({"repo_key": ident["repo_key"], "files": files, "sha256": ref["sha256"],
                         "commit": ident["final"].get("commit")})
    evidence = ws / "fetch-repos-report"
    evidence.mkdir()
    for src in (cfg.final_dir / "report.json", cfg.final_dir / "results.csv", cfg.manifest_path,
                cfg.run_dir / "dashboard.html"):
        if src.exists():
            shutil.copy2(src, evidence / src.name)
    tracked = subprocess.run(["git", "-C", str(config.ROBOT_ROOT), "ls-files", "-z"],
                             capture_output=True, text=True)
    robot_dir = ws / "fetch-repos-bot"
    for rel in filter(None, tracked.stdout.split("\0")) if tracked.returncode == 0 else []:
        src = config.ROBOT_ROOT / rel
        if src.is_file():
            (robot_dir / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, robot_dir / rel)
    index = {"run_id": cfg.run_id, "verdict": report["verdict"], "repositories": included,
             "not_included": [{"repo_key": i["repo_key"], "status": i["status"], "reason": i.get("reason")}
                              for i in report["identities"] if i["status"] != "succeeded"]}
    (ws / "CAPSULE.json").write_text(json.dumps(index, indent=2))
    (ws / "README.md").write_text(
        f"# Fetch Repos capsule: run `{cfg.run_id}`\n\n"
        f"- `repos/`: {len(included)} verified repositories (see `CAPSULE.json` for digests)\n"
        f"- `fetch-repos-report/`: reconciliation report, results.csv, manifest, dashboard\n"
        f"- `fetch-repos-bot/`: the robot that produced this capsule\n\n"
        f"Verdict: **{report['verdict']}**. Restore with `jat restore --haul <capsule> --destination <dir>`.\n")
    return ws, index


def _jat(jat_dir: Path, *args: str, timeout: int = 7200) -> dict:
    cmd = [_rcc(), "task", "script", "-r", str(jat_dir / "robot.yaml"), "--silent", "--",
           "./jat", *args, "--json"]
    proc = subprocess.run(cmd, cwd=jat_dir, capture_output=True, text=True, timeout=timeout)
    lines = [ln for ln in proc.stdout.splitlines() if ln.strip().startswith("{")]
    payload = None
    for line in reversed(lines):
        try:
            payload = json.loads(line)
            break
        except ValueError:
            continue
    if payload is None:
        try:
            payload = json.loads(proc.stdout[proc.stdout.index("{"):])
        except ValueError:
            payload = None
    if proc.returncode != 0 or payload is None:
        tail = (proc.stderr or proc.stdout)[-2000:]
        raise JattError(f"jat {args[0]} failed (rc={proc.returncode}): {tail}")
    return payload


def main() -> int:
    if not os.getenv("FRB_RUN_ID"):
        org = os.getenv("FRB_ORG") or os.getenv("ORG_NAME") or "input"
        os.environ["FRB_RUN_ID"] = (f"jatt-{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}-"
                                    f"{re.sub(r'[^A-Za-z0-9-]', '-', org)[:24]}")
        _log(f"new run {os.environ['FRB_RUN_ID']}")
    cfg = config.apply_role_env("helper")
    rcc_env = os.getenv("FRB_JATT_RCC_ENVIRONMENT", "off")
    if rcc_env not in {"off", "auto", "required"}:
        raise JattError("FRB_JATT_RCC_ENVIRONMENT must be off, auto or required")
    if rcc_env != "off":
        version = subprocess.run([_rcc(), "version"], capture_output=True, text=True).stdout.strip()
        if version != JAT_RCC_VERSION:
            raise JattError(
                f"Embedding an RCC Environment Artifact needs RCC {JAT_RCC_VERSION} (pinned by JAT "
                f"{JAT_COMMIT[:12]}), found {version}; this robot's conda.yaml also needs >= v18.20.1 "
                "for rcc.uv-version. Use FRB_JATT_RCC_ENVIRONMENT=off until the pins line up.")

    report = ensure_run(cfg)
    jat_dir = ensure_jat(cfg.state_dir)
    ws, index = build_workspace(cfg, report)
    out_dir = cfg.final_dir / "jatt"
    out_dir.mkdir(parents=True, exist_ok=True)
    org = (index["repositories"][0]["repo_key"].split("/")[0] if index["repositories"] else "empty")
    haul = out_dir / f"{org}-{cfg.run_id}.haul.tar.zst"
    staged = out_dir / f".{haul.name}.partial"
    if staged.exists():
        staged.unlink()  # JAT outputs are create-only; build to a staging name
    _log(f"building capsule from {ws} ({len(index['repositories'])} repos) with JAT {JAT_COMMIT[:12]}")
    build_args = ["build", "--folder", str(ws), "--output", str(staged),
                  "--capture-mode", "full-repository", "--rcc-environment", rcc_env]
    if rcc_env != "off":
        build_args += ["--rcc-robot", str(ws / "fetch-repos-bot" / "robot.yaml")]
    build = _jat(jat_dir, *build_args)
    if not staged.is_file():
        raise JattError(f"JAT reported success but {staged} is missing")
    inspect = _jat(jat_dir, "inspect", "--haul", str(staged))
    os.replace(staged, haul)  # a previous capsule is replaced only after inspection passed
    receipt = {
        "run_id": cfg.run_id,
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "jat": {"repository": JAT_REPO, "commit": JAT_COMMIT, "rcc_environment": rcc_env},
        "haul": cfg.relative(haul), "sha256": _sha256(haul), "bytes": haul.stat().st_size,
        "repositories": len(index["repositories"]), "not_included": index["not_included"],
        "build": build, "inspect": inspect,
    }
    (out_dir / "receipt.json").write_text(json.dumps(receipt, indent=2, default=str))
    report["jatt"] = {k: receipt[k] for k in ("haul", "sha256", "bytes", "repositories")}
    (cfg.final_dir / "report.json").write_text(json.dumps(report, indent=2, sort_keys=True, default=str))
    from dashboard import render

    render.render(report, cfg.run_dir)
    _log(f"capsule {haul} sha256={receipt['sha256']} ({receipt['bytes']} bytes)")
    print(json.dumps({"jatt": report["jatt"], "receipt": str(out_dir / "receipt.json")}))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except JattError as err:
        print(f"[jatt] ERROR: {err}", file=sys.stderr)
        sys.exit(1)
