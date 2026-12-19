"""Fetch Repos Bot Assistant: a flet (Material 3) launcher and live run monitor.

    rcc run -t AssistantOrg

Screens: Setup (org, workers, options, preflight, recent runs) -> Live run (stage
stepper, progress, queue tiles, one card per worker, activity feed, cancel) ->
Results (verdict, accounting, needs-attention list, dashboard / archive / JATT,
recover + resume). The backend is fetchbot.control, which drives
scripts/run_pipeline.sh exactly like CI and only *reads* queue state.

Window: the flet desktop client (flet-desktop-light, GTK only). Without a display
it serves the same UI in your browser on 127.0.0.1 and a free port.
FRB_ASSISTANT_VIEW=web|desktop overrides; ASSISTANT_HEADLESS=1 (or CI=true) runs
the pipeline with no UI at all.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import threading
import webbrowser
from pathlib import Path

from robocorp.tasks import task

from fetchbot import control

ROOT = Path(__file__).resolve().parent
GREEN, RED, AMBER, ORANGE, BLUE, GREY = "#16a34a", "#dc2626", "#d97706", "#ea580c", "#2563eb", "#64748b"
VERDICT = {
    "success": ("CHECK_CIRCLE", GREEN, "All repositories archived",
                "Every expected repository was cloned, archived and its digest verified."),
    "completed_with_failures": ("WARNING_AMBER", ORANGE, "Finished with failures",
                                "Every repository is accounted for, but some failed or were rejected."),
    "incomplete": ("REPORT_PROBLEM", RED, "Run incomplete",
                   "Some work is unaccounted for. Recover and resume before relying on this run."),
}
STEPS = [("seed", "Seed"), ("producer", "Plan"), ("consumers", "Clone"), ("reporter", "Reconcile")]


# --------------------------------------------------------------------------- window choice


def _headless() -> bool:
    flag = (os.getenv("ASSISTANT_HEADLESS") or os.getenv("RC_ASSISTANT_HEADLESS") or "").lower()
    return flag in {"1", "true", "yes", "on"} or os.getenv("CI", "").lower() in {"1", "true"}


def choose_view() -> str | None:
    """Return a reason to use browser mode, or None for the desktop window."""
    choice = os.getenv("FRB_ASSISTANT_VIEW", "auto").lower()
    if choice in {"web", "desktop"}:
        return "FRB_ASSISTANT_VIEW=web" if choice == "web" else None
    if os.name == "nt" or sys.platform == "darwin":
        return None
    if not (os.getenv("DISPLAY") or os.getenv("WAYLAND_DISPLAY")):
        return "no DISPLAY/WAYLAND_DISPLAY"
    return None


def web_endpoint(preferred: int = 8550) -> tuple[str, int]:
    """Loopback only (flet defaults to 0.0.0.0) on a free port; FLET_SERVER_* win."""
    host = os.environ.setdefault("FLET_SERVER_IP", "127.0.0.1")
    if os.getenv("FLET_SERVER_PORT"):
        return host, int(os.environ["FLET_SERVER_PORT"])
    import socket

    port = preferred
    for candidate in (preferred, 0):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            try:
                probe.bind((host, candidate))
            except OSError:
                continue
            port = probe.getsockname()[1]
            break
    os.environ["FLET_SERVER_PORT"] = str(port)
    return host, port


def _open(path: Path) -> None:
    if path.exists():
        webbrowser.open(path.resolve().as_uri())


def _dur(seconds: float) -> str:
    s = int(seconds or 0)
    return f"{s // 60}m {s % 60:02d}s" if s >= 60 else f"{s}s"


# --------------------------------------------------------------------------- UI


def build(page):  # noqa: C901  (one factory per screen keeps the flow readable)
    import flet as ft

    ctl = control.Controller()
    I = ft.Icons  # noqa: E741

    page.title = "Fetch Repos Bot"
    page.theme = ft.Theme(color_scheme_seed=BLUE, use_material3=True)
    page.dark_theme = ft.Theme(color_scheme_seed=BLUE, use_material3=True)
    page.theme_mode = ft.ThemeMode.SYSTEM
    page.padding = 0
    page.scroll = ft.ScrollMode.AUTO
    page.bgcolor = ft.Colors.SURFACE_CONTAINER_LOWEST

    def tint(color, a=0.12):
        return ft.Colors.with_opacity(a, color)

    def card(content, padding=20, bg=None, border=None):
        return ft.Container(content=content, padding=padding, border_radius=ft.BorderRadius.all(16),
                            bgcolor=bg or ft.Colors.SURFACE,
                            border=border or ft.Border.all(1, ft.Colors.OUTLINE_VARIANT))

    def muted(text, size=13):
        return ft.Text(text, size=size, color=ft.Colors.ON_SURFACE_VARIANT)

    def section(title, icon=None):
        return ft.Row(([ft.Icon(icon, size=18, color=ft.Colors.PRIMARY)] if icon else [])
                      + [ft.Text(title, size=15, weight=ft.FontWeight.W_600)], spacing=8)

    def pill(text, icon, color):
        return ft.Container(
            content=ft.Row([ft.Icon(icon, size=14, color=color),
                            ft.Text(text, size=12, color=color, weight=ft.FontWeight.W_500)],
                           spacing=6, tight=True),
            padding=ft.Padding.symmetric(horizontal=10, vertical=5),
            border_radius=ft.BorderRadius.all(999), bgcolor=tint(color))

    def stat(label, value, icon, color, sub=None):
        return ft.Container(
            col={"xs": 6, "md": 3},
            content=card(ft.Row([
                ft.Container(ft.Icon(icon, color=color, size=22), width=44, height=44,
                             border_radius=ft.BorderRadius.all(12), bgcolor=tint(color),
                             alignment=ft.Alignment.CENTER),
                ft.Column([ft.Text(str(value), size=26, weight=ft.FontWeight.W_700),
                           muted(label if not sub else f"{label} · {sub}", 12)], spacing=0, tight=True),
            ], spacing=14), padding=16))

    root = ft.Column(spacing=20, width=1080)
    header_chips = ft.Row(spacing=8, wrap=True)
    header = ft.Container(
        padding=ft.Padding.symmetric(horizontal=24, vertical=16), bgcolor=ft.Colors.SURFACE,
        border=ft.Border.only(bottom=ft.BorderSide(1, ft.Colors.OUTLINE_VARIANT)),
        content=ft.Row([
            ft.Row([
                ft.Container(ft.Icon(I.HUB, color=ft.Colors.ON_PRIMARY, size=22), width=40, height=40,
                             border_radius=ft.BorderRadius.all(12), bgcolor=ft.Colors.PRIMARY,
                             alignment=ft.Alignment.CENTER),
                ft.Column([ft.Text("Fetch Repos Bot", size=18, weight=ft.FontWeight.W_700),
                           muted("Shared-queue RCC workers · reconciled archives", 12)], spacing=0),
            ], spacing=12),
            header_chips,
        ], alignment=ft.MainAxisAlignment.SPACE_BETWEEN, vertical_alignment=ft.CrossAxisAlignment.CENTER))
    page.add(header, ft.Container(content=ft.Row([root], alignment=ft.MainAxisAlignment.CENTER),
                                  padding=ft.Padding.symmetric(horizontal=24, vertical=24)))

    def show(*controls):
        root.controls = list(controls)
        page.update()

    def refresh_preflight():
        checks = control.preflight()
        icons = {"ok": (I.CHECK_CIRCLE, GREEN), "warn": (I.WARNING_AMBER, AMBER), "error": (I.ERROR, RED)}
        header_chips.controls = [pill(c["label"], *icons[c["level"]]) for c in checks]
        return checks

    # ------------------------------------------------------------- setup
    form = {"org": os.getenv("FRB_ORG") or os.getenv("ORG_NAME") or "",
            "workers": int(os.getenv("FRB_MAX_WORKERS", "4")), "require_success": False, "jatt": False}

    def setup_view():
        live.clear()
        checks = refresh_preflight()
        blocked = any(c["level"] == "error" for c in checks)
        cap = max(2, min(16, (os.cpu_count() or 2) * 2))
        org = ft.TextField(label="GitHub organization or user", hint_text="e.g. robocorp",
                           value=form["org"], prefix_icon=I.CORPORATE_FARE, autofocus=True,
                           border_radius=12, expand=True, text_size=16)
        workers_label = ft.Text(f"{min(form['workers'], cap)} workers", weight=ft.FontWeight.W_600)
        slider = ft.Slider(min=1, max=cap, divisions=cap - 1, value=min(form["workers"], cap),
                           label="{value}", expand=True)

        def on_slide(e):
            workers_label.value = f"{int(e.control.value)} workers"
            page.update()

        slider.on_change = on_slide
        strict = ft.Switch(label="Fail the run if any repository fails", value=form["require_success"])
        jatt = ft.Switch(label="Pack the result into a JATT capsule (Josh's All the Things)",
                         value=form["jatt"])

        def start(_=None):
            value = (org.value or "").strip()
            form.update(org=value, workers=int(slider.value), require_success=strict.value, jatt=jatt.value)
            try:
                ctl.start(value, int(slider.value), strict.value, jatt.value)
            except (ValueError, RuntimeError) as exc:
                org.error = str(exc)
                page.update()
                return
            live_view()

        org.on_submit = start
        start_btn = ft.FilledButton("Archive organization", icon=I.ROCKET_LAUNCH, on_click=start,
                                    disabled=blocked, height=52,
                                    style=ft.ButtonStyle(shape=ft.RoundedRectangleBorder(radius=12)))
        main = card(ft.Column([
            ft.Text("Archive a GitHub organization", size=24, weight=ft.FontWeight.W_700),
            muted("Workers reserve repositories from one shared queue, so a slow repository never "
                  "blocks the rest. Nothing counts as done until every repository is reconciled."),
            ft.Container(height=4),
            ft.Row([org, start_btn], spacing=12, vertical_alignment=ft.CrossAxisAlignment.START),
            ft.Container(height=4),
            ft.Row([ft.Icon(I.SPEED, size=18, color=ft.Colors.PRIMARY), ft.Text("Parallel workers"),
                    ft.Container(expand=True), workers_label]),
            slider,
            muted(f"Up to {cap} on this machine. A run uses min(workers, repositories) slots.", 12),
            ft.Divider(height=24),
            strict, jatt,
        ], spacing=10), padding=28)

        rows = []
        for r in control.recent_runs():
            icon, color, title, _ = VERDICT.get(r["verdict"], ("PENDING", GREY, "No report", ""))
            c = r["counts"]
            detail = f"{c.get('succeeded', 0)}/{c.get('expected', 0)} archived" if c else "running or aborted"
            dash = Path(r["dir"]) / "dashboard.html"
            rows.append(ft.ListTile(
                leading=ft.Icon(getattr(I, icon), color=color),
                title=ft.Text(r["run_id"], size=14, weight=ft.FontWeight.W_500),
                subtitle=muted(f"{title} · {detail} · {r['when']}", 12),
                trailing=ft.TextButton("Dashboard", icon=I.DASHBOARD, disabled=not dash.exists(),
                                       on_click=lambda e, d=dash: _open(d)),
                content_padding=ft.Padding.symmetric(horizontal=4)))
        recent = card(ft.Column([section("Recent runs", I.HISTORY)] +
                                (rows or [muted("No runs yet. Your first run shows up here.")]), spacing=4))
        problems = [c for c in checks if c["level"] != "ok"]
        notes = card(ft.Column([section("Before you start", I.INFO_OUTLINE)] + [
            ft.Row([ft.Icon(I.WARNING_AMBER if c["level"] == "warn" else I.ERROR,
                            color=AMBER if c["level"] == "warn" else RED, size=18),
                    ft.Text(f"{c['label']}: {c['detail']}", size=13)]) for c in problems], spacing=8)
        ) if problems else None
        show(*[x for x in (main, notes, recent) if x])

    # ------------------------------------------------------------- live run
    live: dict = {}

    def stepper(stage):
        order = [k for k, _ in STEPS]
        stage = "consumers" if stage == "recovering" else stage
        cur = order.index(stage) if stage in order else (len(order) if stage in {"done", "jatt"} else 0)
        items = []
        for i, (_, label) in enumerate(STEPS):
            if i < cur:
                dot = ft.Container(ft.Icon(I.CHECK, size=16, color="#ffffff"), width=28, height=28,
                                   border_radius=ft.BorderRadius.all(14), bgcolor=GREEN,
                                   alignment=ft.Alignment.CENTER)
            elif i == cur:
                dot = ft.Container(ft.ProgressRing(width=16, height=16, stroke_width=2.5, color=BLUE),
                                   width=28, height=28, border_radius=ft.BorderRadius.all(14),
                                   bgcolor=tint(BLUE), alignment=ft.Alignment.CENTER)
            else:
                dot = ft.Container(width=28, height=28, border_radius=ft.BorderRadius.all(14),
                                   border=ft.Border.all(2, ft.Colors.OUTLINE_VARIANT))
            items.append(ft.Column([dot, ft.Text(label, size=12, weight=ft.FontWeight.W_600 if i == cur
                                                 else ft.FontWeight.W_400)],
                                   horizontal_alignment=ft.CrossAxisAlignment.CENTER, spacing=6))
            if i < len(STEPS) - 1:
                items.append(ft.Container(height=2, expand=True, margin=ft.Margin.only(bottom=18),
                                          bgcolor=GREEN if i < cur else ft.Colors.OUTLINE_VARIANT))
        return ft.Row(items, vertical_alignment=ft.CrossAxisAlignment.CENTER)

    def worker_card(w):
        busy, starting = w["busy"], w.get("starting")
        lead = (ft.ProgressRing(width=18, height=18, stroke_width=2.5, color=BLUE if busy else GREY)
                if busy or starting else ft.Icon(I.CHECK_CIRCLE_OUTLINE, color=GREEN, size=20))
        return ft.Container(col={"xs": 12, "sm": 6, "md": 3}, content=card(ft.Column([
            ft.Row([lead, ft.Text(w["worker"], weight=ft.FontWeight.W_600)], spacing=10),
            ft.Text(w["repo"] if busy else ("Starting RCC worker…" if starting else "Idle · queue drained"),
                    size=13, max_lines=1,
                    overflow=ft.TextOverflow.ELLIPSIS),
            muted(f"{_dur(w['elapsed'])} on this repository" if busy else " ", 12),
            ft.Row([pill(f"{w['done']} done", I.CHECK, GREEN)] +
                   ([pill(f"{w['failed']} failed", I.CLOSE, RED)] if w["failed"] else []), spacing=6),
        ], spacing=6), padding=16))

    def live_view():
        title = ft.Text(f"Archiving {ctl.run.org}", size=24, weight=ft.FontWeight.W_700)
        sub = muted("")
        step_holder = ft.Container()
        bar = ft.ProgressBar(value=None, bar_height=10, border_radius=ft.BorderRadius.all(5))
        bar_text = muted("Listing repositories…")
        tiles = ft.ResponsiveRow(spacing=12, run_spacing=12)
        workers = ft.ResponsiveRow(spacing=12, run_spacing=12)
        feed = ft.Column(spacing=6)
        cancel_btn = ft.OutlinedButton("Cancel run", icon=I.STOP_CIRCLE, style=ft.ButtonStyle(color=RED),
                                       on_click=lambda e: threading.Thread(target=ctl.cancel, daemon=True).start())
        live.update(title=title, sub=sub, step=step_holder, bar=bar, bar_text=bar_text, tiles=tiles,
                    workers=workers, feed=feed, results=False)
        show(
            card(ft.Column([
                ft.Row([ft.Column([title, sub], spacing=2), ft.Row([
                    ft.TextButton("Open logs", icon=I.FOLDER_OPEN,
                                  on_click=lambda e: _open(ctl.run.run_dir / "logs")), cancel_btn])],
                       alignment=ft.MainAxisAlignment.SPACE_BETWEEN),
                ft.Container(height=8), step_holder, ft.Container(height=8), bar, bar_text,
            ], spacing=8), padding=28),
            tiles,
            ft.Column([section("Workers", I.ENGINEERING), workers], spacing=10),
            card(ft.Column([section("Activity", I.BOLT), feed], spacing=8)),
        )
        render_live()

    def render_live():
        snap = ctl.snapshot()
        if not snap or "bar" not in live:
            return
        stage = snap["stage"]
        live["sub"].value = f"{snap['run_id']} · {_dur(snap['elapsed'])} elapsed" + \
            (" · cancelling" if snap["cancelled"] else "")
        live["step"].content = stepper(stage)
        st, total, fin = snap["stats"], snap["total"], snap["finished_items"]
        live["bar"].value = snap["progress"]
        live["bar_text"].value = (
            f"{fin} of {total} repositories finished · {int((snap['progress'] or 0) * 100)}%" if total
            else ("Packing the JATT capsule…" if stage == "jatt"
                  else "Returning orphaned claims to the queue…" if stage == "recovering"
                  else "Listing repositories and recording the expected set…"))
        live["tiles"].controls = [
            stat("Queued", st.get("pending", 0), I.SCHEDULE, GREY),
            stat("Cloning", st.get("in_progress", 0), I.SYNC, BLUE),
            stat("Archived", st.get("done", 0), I.INVENTORY_2, GREEN),
            stat("Failed", st.get("failed", 0), I.ERROR_OUTLINE, RED),
        ]
        live["workers"].controls = ([worker_card(w) for w in snap["workers"]] or
                                    [ft.Container(col=12, content=muted("Workers start once the plan is ready."))])
        rows = []
        for a in snap["activity"]:
            ok = a["status"] == "success"
            rows.append(ft.Row([
                ft.Icon(I.CHECK_CIRCLE if ok else I.CANCEL, color=GREEN if ok else RED, size=18),
                ft.Text(a["repo"], size=13, expand=True, max_lines=1, overflow=ft.TextOverflow.ELLIPSIS),
                muted(a["worker"], 12), muted(_dur(a["seconds"]), 12)], spacing=10))
        live["feed"].controls = rows or [muted("Finished repositories appear here.")]
        page.update()

    # ------------------------------------------------------------- results
    def results_view():
        snap = ctl.snapshot()
        report, run_dir = snap.get("report"), Path(snap["run_dir"])
        live["results"] = True
        if not report:
            show(card(ft.Column([
                ft.Row([ft.Icon(I.ERROR, color=RED, size=40),
                        ft.Text("The run did not produce a report", size=22, weight=ft.FontWeight.W_700)]),
                ft.Text(snap.get("error") or "Unknown error", selectable=True, size=13),
                ft.Row([ft.FilledButton("Back to start", icon=I.ARROW_BACK, on_click=lambda e: setup_view()),
                        ft.TextButton("Open logs", icon=I.FOLDER_OPEN,
                                      on_click=lambda e: _open(run_dir / "logs"))]),
            ], spacing=12), padding=28))
            return
        icon, color, title, blurb = VERDICT[report["verdict"]]
        c = report["counts"]
        archive = report.get("final_archive") or {}
        hero = card(ft.Row([
            ft.Container(ft.Icon(getattr(I, icon), color=color, size=40), width=72, height=72,
                         border_radius=ft.BorderRadius.all(20), bgcolor=tint(color, 0.18),
                         alignment=ft.Alignment.CENTER),
            ft.Column([
                ft.Text(title, size=26, weight=ft.FontWeight.W_700),
                muted(blurb + (" The run was cancelled." if snap["cancelled"] else ""), 14),
                ft.Row([pill("Complete" if report["complete"] else "Incomplete",
                             I.TASK_ALT if report["complete"] else I.REPORT_PROBLEM,
                             GREEN if report["complete"] else RED),
                        pill(f"{c['succeeded']}/{c['expected']} archived", I.INVENTORY_2, BLUE),
                        pill(f"{len(report.get('workers', []))} workers", I.ENGINEERING, GREY),
                        pill(_dur(snap["elapsed"]), I.TIMER, GREY)], spacing=8, wrap=True),
            ], spacing=6, expand=True),
        ], spacing=20, vertical_alignment=ft.CrossAxisAlignment.CENTER), padding=28,
            bg=tint(color, 0.06), border=ft.Border.all(1, tint(color, 0.35)))
        tiles = ft.ResponsiveRow([
            stat("Archived", c["succeeded"], I.INVENTORY_2, GREEN),
            stat("Failed", c["failed"], I.ERROR_OUTLINE, RED),
            stat("Rejected", c["rejected"], I.BLOCK, ORANGE, "bad rows"),
            stat("Unfinished", c["unfinished"] + c["missing"] + c["unexpected"], I.HOURGLASS_EMPTY, AMBER),
        ], spacing=12, run_spacing=12)
        actions = [ft.FilledButton("Open dashboard", icon=I.DASHBOARD, height=46,
                                   on_click=lambda e: _open(run_dir / "dashboard.html")),
                   ft.OutlinedButton(f"Archive folder · {archive.get('repositories', 0)} repos",
                                     icon=I.FOLDER_ZIP, height=46, on_click=lambda e: _open(run_dir / "final"))]
        if report.get("jatt"):
            actions.append(ft.OutlinedButton("JATT capsule", icon=I.LUGGAGE, height=46,
                                             on_click=lambda e: _open(run_dir / "final" / "jatt")))
        if report["verdict"] == "incomplete":
            def resume(_):
                threading.Thread(target=ctl.recover_and_resume, daemon=True).start()
            actions.append(ft.FilledButton("Recover + resume", icon=I.REPLAY, height=46, on_click=resume,
                                           style=ft.ButtonStyle(bgcolor=AMBER)))
        actions.append(ft.TextButton("New run", icon=I.ADD, on_click=lambda e: setup_view()))
        attention = [i for i in report["identities"] if i["status"] != "succeeded"]
        rows = [ft.Row([
            ft.Icon(I.CANCEL if i["status"] in {"failed", "missing", "unexpected"} else I.WARNING_AMBER,
                    color=RED if i["status"] in {"failed", "missing", "unexpected"} else AMBER, size=18),
            ft.Text(i["repo_key"], size=13, weight=ft.FontWeight.W_500, width=300, max_lines=1,
                    overflow=ft.TextOverflow.ELLIPSIS),
            pill(i["status"], I.LABEL_OUTLINE, GREY),
            muted(i.get("reason") or "", 12),
        ], spacing=12) for i in attention[:12]]
        extra = [card(ft.Column([section(f"Needs attention ({len(attention)})", I.FLAG)] + rows +
                                ([muted(f"…and {len(attention) - 12} more in the dashboard", 12)]
                                 if len(attention) > 12 else []), spacing=8))] if attention else []
        archived = [i for i in report["identities"] if i["status"] == "succeeded"]
        if archived:
            def size(n):
                return f"{n / 1048576:.1f} MB" if n and n >= 1048576 else f"{(n or 0) / 1024:.0f} KB"
            repo_rows = [ft.Row([
                ft.Icon(I.CHECK_CIRCLE, color=GREEN, size=18),
                ft.Text(i["repo_key"], size=13, weight=ft.FontWeight.W_500, expand=True, max_lines=1,
                        overflow=ft.TextOverflow.ELLIPSIS),
                muted((i.get("final") or {}).get("worker_id") or "", 12),
                ft.Text((i.get("final") or {}).get("commit") or "", size=12, font_family="monospace",
                        width=110),
                muted(_dur(((i.get("final") or {}).get("duration_ms") or 0) / 1000), 12),
                muted(size(((i.get("final") or {}).get("artifact") or {}).get("bytes")), 12),
            ], spacing=14) for i in archived[:25]]
            extra.append(card(ft.Column([section(f"Archived repositories ({len(archived)})", I.INVENTORY_2)]
                                        + repo_rows + ([muted(f"…and {len(archived) - 25} more in the dashboard", 12)]
                                                       if len(archived) > 25 else []), spacing=8)))
        if snap.get("error"):
            extra.insert(0, card(ft.Row([ft.Icon(I.WARNING_AMBER, color=AMBER),
                                         ft.Text(snap["error"], size=13, expand=True, selectable=True)])))
        show(hero, tiles, ft.Row(actions, spacing=10, wrap=True), *extra)

    async def ticker():
        while True:
            run = ctl.run
            if run and live.get("results") and not run.finished:
                live_view()  # a finished run became active again (recover + resume)
            elif run and "bar" in live and not live.get("results"):
                if run.finished:
                    results_view()
                else:
                    render_live()
            await asyncio.sleep(1.0)

    setup_view()
    page.run_task(ticker)
    page.on_close = lambda e: threading.Thread(target=ctl.cancel, daemon=True).start()
    return ctl


def run_headless() -> None:
    env = dict(os.environ)
    if not (env.get("FRB_ORG") or env.get("ORG_NAME") or env.get("FRB_INPUT_FILE")):
        raise SystemExit("Headless mode needs FRB_ORG (or ORG_NAME / FRB_INPUT_FILE).")
    print("[assistant] headless: running scripts/run_pipeline.sh", flush=True)
    rc = subprocess.call(["bash", str(control.PIPELINE)], cwd=ROOT, env=env)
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
    import flet as ft

    reason = choose_view()
    kwargs = {}
    if reason:
        host, port = web_endpoint()
        kwargs = {"view": ft.AppView.WEB_BROWSER, "host": host, "port": port}
        os.environ["FLET_FORCE_WEB_SERVER"] = "1"
        print(f"[assistant] opening in your browser at http://{host}:{port} ({reason})", flush=True)
    controllers = []
    try:
        ft.run(lambda page: controllers.append(build(page)), **kwargs)
    finally:
        for ctl in controllers:  # closing the window stops a running pipeline
            ctl.cancel()
