"""Browser UI for trusted local robots. No network listener outside loopback."""

import asyncio
import json
import os
import secrets
import socket
import tempfile
import threading
import webbrowser
from contextlib import asynccontextmanager
from pathlib import Path

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, Response, StreamingResponse
from pydantic import BaseModel

from runner import HOME, Session, catalog


class Selection(BaseModel):
    path: str
    group: str
    task: str = ""
    org: str = ""
    workers: int = 4


def create_app(origin, key, folder):
    session = Session()
    library = catalog(folder)

    @asynccontextmanager
    async def lifespan(app):
        try:
            yield
        finally:
            session.stop()

    app = FastAPI(lifespan=lifespan, openapi_url=None)

    @app.middleware("http")
    async def local_only(request: Request, call_next):
        if (request.headers.get("host") != origin.removeprefix("http://")
                or request.headers.get("origin", origin) != origin
                or (request.url.path != "/" and not secrets.compare_digest(
                    request.headers.get("x-runner-key", "").encode(), key.encode()))):
            return Response(status_code=403)
        response = await call_next(request)
        response.headers.update({"Cache-Control": "no-store", "Referrer-Policy": "no-referrer",
                                 "Content-Security-Policy": "default-src 'self' 'unsafe-inline'; frame-ancestors 'none'"})
        return response

    @app.get("/")
    async def index():
        root = Path(__file__).parent
        html = (root / "index.html").read_text()
        css = (root / "runner.css").read_text()
        js = (root / "runner.js").read_text()
        return HTMLResponse(html.replace('<link rel="stylesheet" href="/runner.css">', f"<style>{css}</style>")
                            .replace('<script src="/runner.js"></script>', f"<script>{js}</script>"))

    @app.get("/library")
    async def read_library():
        return library

    @app.post("/library")
    async def load(folder: str):
        nonlocal library
        try:
            library = catalog(folder)
        except (OSError, ValueError, RuntimeError) as exc:
            raise HTTPException(400, "Cannot read that folder.") from exc
        return library

    @app.post("/start")
    async def start(selection: Selection):
        robot = next((r for r in library["robots"] if r["path"] == selection.path), None)
        if not robot:
            raise HTTPException(400, "Reload the robot folder.")
        try:
            return session.start(robot, selection.group, selection.task, selection.org, selection.workers)
        except (OSError, RuntimeError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.get("/status")
    async def status():
        return session.status()

    @app.get("/stream")
    async def stream(run: str = "", after: int = 0):
        async def updates():
            console = session.console
            cursor = after if run == console.id else 0
            previous = None
            while console is session.console:
                state = session.status()
                final = not state["active"] and console.closed
                lines = console.after(cursor)
                if lines or state != previous or final:
                    yield json.dumps(dict(run=console.id, state=state, lines=lines, final=final)) + "\n"
                    previous = state
                    if lines:
                        cursor = lines[-1][0]
                if final:
                    break
                await asyncio.sleep(0.1)

        if not session.console:
            return Response(status_code=204)
        return StreamingResponse(updates(), media_type="application/x-ndjson")

    @app.post("/stop")
    async def stop():
        try:
            await asyncio.to_thread(session.stop)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        return session.status()

    return app


def main():
    os.environ["FRB_LIVE_CONSOLE"] = "1"
    os.environ["PYTHONUNBUFFERED"] = "1"
    key = secrets.token_urlsafe(32)
    with socket.socket() as sock, tempfile.TemporaryDirectory(prefix="robot-runner-") as tmp:
        sock.bind(("127.0.0.1", 0))
        origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
        app = create_app(origin, key, os.getenv("ROBOT_FOLDER") or HOME)
        # Keep the session key out of RCC's captured console and HTTP access logs.
        shortcut = Path(tmp) / "open.html"
        shortcut.write_text(f'<meta http-equiv="refresh" content="0;url={origin}/#{key}">')
        print(f"Open {shortcut.as_uri()} on this machine. Press Ctrl+C here to stop.", flush=True)
        server = uvicorn.Server(uvicorn.Config(app, access_log=False))

        sock.listen()
        if os.getenv("DISPLAY") or os.getenv("WAYLAND_DISPLAY"):
            threading.Thread(target=webbrowser.open, args=(shortcut.as_uri(),), daemon=True).start()
        try:
            server.run(sockets=[sock])
        except KeyboardInterrupt:
            pass  # Uvicorn re-raises Ctrl+C after shutting down the app.


if __name__ == "__main__":
    main()
