"""Render the run dashboard (``<run>/dashboard.html``) from the reconciled report.

The page is self-contained (no CDN), links are relative to the run dir so the
whole run directory can be uploaded/zipped and browsed offline.
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, select_autoescape

TEMPLATES = Path(__file__).parent / "templates"

STATUS = {  # label, icon, css class (status colors are paired with icon + label)
    "succeeded": ("Succeeded", "✓", "good"),
    "failed": ("Failed", "✕", "critical"),
    "rejected": ("Rejected", "⊘", "serious"),
    "unfinished": ("Unfinished", "◷", "warning"),
    "missing": ("Missing", "?", "critical"),
    "unexpected": ("Unexpected", "!", "critical"),
}
SPAN = {"success": ("Succeeded", "good"), "failed": ("Failed", "critical"),
        "abandoned": ("Abandoned (interrupted)", "warning")}
VERDICT = {
    "success": ("Success", "Every expected repository was archived and verified.", "good", "✓"),
    "completed_with_failures": ("Completed with failures",
                                "Every repository is accounted for; some failed or were rejected.",
                                "serious", "!"),
    "incomplete": ("Incomplete",
                   "Some work is unaccounted for. Do not treat this run as finished.",
                   "critical", "✕"),
}


def _ts(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _duration(ms: float | None) -> str:
    if ms is None:
        return "—"
    seconds = ms / 1000
    if seconds < 60:
        return f"{seconds:.1f}s"
    minutes, seconds = divmod(int(seconds), 60)
    return f"{minutes}m {seconds:02d}s" if minutes < 60 else f"{minutes // 60}h {minutes % 60:02d}m"


def _size(num: int | None) -> str:
    if not num:
        return "—"
    for unit in ("B", "KB", "MB", "GB"):
        if num < 1024 or unit == "GB":
            return f"{num:.0f} {unit}" if unit == "B" else f"{num:.1f} {unit}"
        num /= 1024
    return "—"


def _timeline(workers: list[dict]) -> dict:
    points = [t for w in workers for s in w["spans"]
              for t in (_ts(s.get("started_at")), _ts(s.get("ended_at"))) if t]
    if not points:
        return {"lanes": [], "start": None, "span_s": 0}
    start, end = min(points), max(points)
    total = max(end - start, 0.001)
    lanes = []
    for w in workers:
        bars = []
        for s in w["spans"]:
            a = _ts(s.get("started_at"))
            b = _ts(s.get("ended_at")) or a
            if a is None:
                continue
            label, css = SPAN.get(s.get("status"), ("Unknown", "neutral"))
            bars.append({
                "left": (a - start) / total * 100,
                "width": max((b - a) / total * 100, 0.8),
                "css": css,
                "tip": f"{s.get('repo_key')} · {label} · {_duration((b - a) * 1000)}",
            })
        lanes.append({"worker_id": w["worker_id"], "bars": bars})
    ticks = [{"left": p * 25, "label": _duration(total * 1000 * p / 4)} for p in range(5)]
    return {"lanes": lanes, "ticks": ticks, "span_s": total}


def build_view(report: dict) -> dict:
    counts = report["counts"]
    expected = counts.get("expected", 0)
    title, blurb, verdict_css, verdict_icon = VERDICT[report["verdict"]]
    rows = []
    for ident in report["identities"]:
        label, icon, css = STATUS[ident["status"]]
        final = ident.get("final") or {}
        artifact = final.get("artifact") if ident["status"] == "succeeded" else None
        attempt_logs = [a["log"]["path"] for a in ident.get("attempts", []) if a.get("log")]
        attempt_logs += [a["log"]["path"] for a in ident.get("abandoned_attempts", []) if a.get("log")]
        rows.append({
            "status": ident["status"], "label": label, "icon": icon, "css": css,
            "repo_key": ident.get("repo_key") or "—", "url": ident.get("url"),
            "reason": ident.get("reason") or "", "message": ident.get("message") or "",
            "worker": final.get("worker_id") or "—",
            "attempts": len(ident.get("attempts", [])) + len(ident.get("abandoned_attempts", [])),
            "duration_ms": final.get("duration_ms"), "duration": _duration(final.get("duration_ms")),
            "commit": final.get("commit") or "",
            "artifact": artifact, "artifact_size": _size((artifact or {}).get("bytes")),
            "logs": attempt_logs,
        })
    meters = [{"status": s, "label": STATUS[s][0], "icon": STATUS[s][1], "css": STATUS[s][2],
               "count": counts.get(s, 0), "pct": (counts.get(s, 0) / expected * 100) if expected else 0}
              for s in STATUS if s != "unexpected" or counts.get(s)]
    launches: dict[str, list] = {}
    for launch in report.get("launches", []):
        launches.setdefault(launch["label"], []).append(launch)
    workers = [{**w, "busy": _duration(w["busy_ms"]), "launches": launches.get(w["worker_id"], [])}
               for w in report.get("workers", [])]
    known = {w["worker_id"] for w in workers}
    for label, ls in launches.items():  # workers that died before recording any attempt
        if label.startswith("worker") and label not in known:
            workers.append({"worker_id": label, "attempts": 0, "succeeded": 0, "failed": 0,
                            "abandoned": 0, "busy_ms": 0, "busy": "—", "spans": [], "launches": ls})
    role_launches = {k: v for k, v in launches.items() if not k.startswith("worker") and
                     k not in {w["worker_id"] for w in workers}}
    m = report.get("manifest") or {}
    wall = None
    if _ts(m.get("started_at")) and _ts(report.get("generated_at")):
        wall = (_ts(report["generated_at"]) - _ts(m["started_at"])) * 1000
    final_archive = report.get("final_archive") or {}
    kpis = [
        ("Expected", expected, "identities in the manifest"),
        ("Succeeded", counts.get("succeeded", 0), "archived + verified"),
        ("Failed", counts.get("failed", 0), "accounted failures"),
        ("Rejected", counts.get("rejected", 0), "malformed / duplicate rows"),
        ("Unfinished", counts.get("unfinished", 0), "pending or still reserved"),
        ("Workers", len(workers), "concurrent consumers"),
        ("Attempts", sum(w["attempts"] for w in workers),
         f"{counts.get('superseded_attempts', 0)} superseded · {counts.get('abandoned_attempts', 0)} abandoned"),
        ("Wall time", _duration(wall), "producer start → report"),
    ]
    return {
        "report": report, "title": title, "blurb": blurb, "verdict_css": verdict_css,
        "verdict_icon": verdict_icon, "kpis": kpis, "meters": meters, "rows": rows,
        "workers": workers, "timeline": _timeline(report.get("workers", [])),
        "role_launches": role_launches, "issues": report.get("issues", []),
        "final_archive": final_archive, "final_archive_size": _size(final_archive.get("bytes")),
        "statuses": [{"key": k, "label": v[0], "icon": v[1], "css": v[2]} for k, v in STATUS.items()],
        "rows_json": json.dumps([{k: r[k] for k in ("status", "repo_key", "reason", "worker")}
                                 for r in rows]),
    }


def render(report: dict, run_dir: Path) -> Path:
    env = Environment(loader=FileSystemLoader(TEMPLATES), autoescape=select_autoescape(["html"]))
    html = env.get_template("dashboard.html").render(**build_view(report))
    path = Path(run_dir) / "dashboard.html"
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(html, encoding="utf-8")
    tmp.replace(path)
    return path
