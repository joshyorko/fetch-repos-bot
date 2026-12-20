"""One bounded, read-only output stream per launch, shared by all browser tabs."""

import os
import re
import threading
import time
from collections import deque
from uuid import uuid4

from actions.robot_utils import Redactor

LIMIT = 512
MAX_LINE = 2048
_ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|[\x00-\x08\x0b-\x1f\x7f]")
_SECRET = re.compile(r"token|password|passwd|secret|api_?key|authorization|credential", re.I)


class Console:
    def __init__(self):
        self.id = uuid4().hex
        self.lines = deque(maxlen=LIMIT)
        self.lock = threading.Lock()
        self.closed = False
        self.redactor = Redactor(
            literals=[v for k, v in os.environ.items() if _SECRET.search(k) and len(v) >= 4],
            patterns=[
                r"(?i)\b(?:authorization|cookie|[\w-]*(?:token|secret|password|passwd|api[-_]?key))[\"']?\s*[:=]\s*.+",
                r"(?i)\b(?:bearer|basic)\s+\S+|https?://[^/\s]+@",
                r"\b(?:gh[pousr]_|github_pat_)[\w-]+",
            ],
        )

    def write(self, source, data):
        line = _ANSI.sub("", data.decode(errors="replace")).rstrip()
        if line:
            message = self.redactor.text(line) if len(data) <= MAX_LINE else "[long line omitted]"
            with self.lock:
                seq = self.lines[-1][0] + 1 if self.lines else 1
                self.lines.append((seq, time.strftime("%H:%M:%S"), source, message))

    def after(self, cursor):
        with self.lock:
            if not self.lines or self.lines[-1][0] <= cursor:
                return []
            return [line for line in self.lines if line[0] > cursor]

    def follow(self, target, arg):
        def drain():
            try:
                target(arg)
            except OSError:
                self.write("runner", b"Could not read further output.")
            finally:
                self.closed = True

        threading.Thread(target=drain, daemon=True).start()

    def pipe(self, output):
        with output:
            while line := output.readline(MAX_LINE + 1):
                self.write("rcc", line)
                while line and not line.endswith(b"\n"):
                    line = output.readline(65536)

    def pipeline(self, run):
        # Pipeline files are append-only. Retain partial lines until a newline or exit.
        root = run.run_dir
        offsets = {}
        partial = {}
        while True:
            final = run.finished
            pipeline = root / "assistant-pipeline.log"
            files = [pipeline, *sorted((root / "logs/console").glob("*.log"))]
            for path in files:
                source = "pipeline" if path == pipeline else path.stem
                if not path.is_file() or path.is_symlink():
                    continue
                offset = offsets.get(path, 0)
                if path.stat().st_size == offset and not final:
                    continue
                with path.open("rb") as stream:
                    stream.seek(offset)
                    while chunk := stream.read(65536):
                        parts = chunk.split(b"\n")
                        parts[0] = partial.pop(path, b"") + parts[0]
                        partial[path] = parts.pop()[:MAX_LINE + 1]
                        for line in parts:
                            self.write(source, line)
                    offsets[path] = stream.tell()
                if final:
                    self.write(source, partial.pop(path, b""))
            if final:
                return
            time.sleep(0.12)
