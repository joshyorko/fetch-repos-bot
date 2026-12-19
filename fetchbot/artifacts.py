"""Per-repo archive creation and verification (the artifact evidence contract)."""

from __future__ import annotations

import hashlib
import os
import shutil
import zipfile
from pathlib import Path


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def safe_name(value: str) -> str:
    """Filesystem-safe, collision-resistant name for an identity like ``org/repo``."""
    cleaned = "".join(c if c.isalnum() or c in "-_." else "_" for c in value)[:80]
    return f"{cleaned}-{hashlib.sha256(value.encode()).hexdigest()[:8]}"


def add_file(archive: zipfile.ZipFile, path: Path, arcname: str, mode: int | None = None) -> None:
    """Stream one file into ``archive`` with a fixed timestamp (deterministic, low memory)."""
    info = zipfile.ZipInfo(arcname, date_time=(1980, 1, 1, 0, 0, 0))
    info.compress_type = archive.compression
    info.external_attr = ((mode if mode is not None else path.stat().st_mode) & 0o777) << 16
    with open(path, "rb") as src, archive.open(info, "w", force_zip64=True) as dest:
        shutil.copyfileobj(src, dest, 1 << 20)


def zip_directory(source: Path, destination: Path) -> None:
    """Deterministic zip of ``source`` (sorted entries, fixed timestamps), written atomically."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    tmp = destination.with_name(destination.name + ".partial")
    with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_DEFLATED, allowZip64=True) as archive:
        for path in sorted(source.rglob("*")):
            if path.is_symlink() or not path.is_file():
                continue
            add_file(archive, path, path.relative_to(source).as_posix())
    os.replace(tmp, destination)


def describe(path: Path, run_dir: Path) -> dict:
    """Artifact reference stored in result payloads."""
    return {
        "path": path.resolve().relative_to(run_dir.resolve()).as_posix(),
        "sha256": sha256_file(path),
        "bytes": path.stat().st_size,
    }


def verify(ref: dict | None, run_dir: Path) -> tuple[bool, str]:
    """Check a reference: inside the run dir, present, digest + size match, zip readable."""
    if not ref or not ref.get("path") or not ref.get("sha256"):
        return False, "no artifact reference"
    path = (run_dir / ref["path"]).resolve()
    if run_dir.resolve() not in path.parents:
        return False, "artifact path escapes the run dir"
    if not path.is_file():
        return False, "artifact file missing"
    if ref.get("bytes") is not None and path.stat().st_size != ref["bytes"]:
        return False, "artifact size mismatch"
    if sha256_file(path) != ref["sha256"]:
        return False, "artifact digest mismatch"
    if path.suffix == ".zip":
        try:
            with zipfile.ZipFile(path) as archive:
                bad = archive.testzip()
        except zipfile.BadZipFile:
            return False, "artifact is not a readable zip"
        if bad is not None:
            return False, f"corrupt zip member {bad}"
    return True, "verified"
