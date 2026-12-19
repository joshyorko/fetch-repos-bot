"""Secret handling shared by every task (robot tasks and the Assistant).

* ``protect_logs()`` registers the GitHub token with Robocorp's log redaction and
  marks variable names that hold credentials or whole environments as sensitive,
  so auto-instrumented logs never capture them.
* ``git_auth_env(url)`` authenticates HTTPS clones of GitHub only, through
  ephemeral ``GIT_CONFIG_*`` environment entries (git >= 2.31). The token never
  appears in the clone URL, in argv, or in the cloned repo's ``.git/config``,
  which is archived.
"""

from __future__ import annotations

import base64
import os
from urllib.parse import urlsplit

GITHUB_HOSTS = {"github.com", "www.github.com"}
SENSITIVE_NAMES = ("token", "clone_url", "authorization", "headers", "env", "base_env",
                   "environ", "extra_env", "auth_env", "password")


_GH_TOKEN: list = []  # cache: [] = not looked up yet, [None] = unavailable


def github_token() -> str | None:
    """GITHUB_TOKEN / GH_TOKEN, else the GitHub CLI login (`gh auth token`).

    FRB_USE_GH_AUTH=0 disables the gh fallback. The value is never logged: this
    module is excluded from Robocorp log instrumentation (pyproject.toml)."""
    token = os.getenv("GITHUB_TOKEN") or os.getenv("GH_TOKEN")
    if token:
        return token
    if os.getenv("FRB_USE_GH_AUTH", "1") == "0":
        return None
    if not _GH_TOKEN:
        import shutil
        import subprocess

        value = None
        gh = shutil.which("gh")
        if gh:
            try:
                out = subprocess.run([gh, "auth", "token"], capture_output=True, text=True, timeout=10)
                value = out.stdout.strip() or None if out.returncode == 0 else None
            except (OSError, subprocess.TimeoutExpired):
                value = None
        _GH_TOKEN.append(value)
    return _GH_TOKEN[0]


def protect_logs() -> None:
    try:
        from robocorp import log
    except ImportError:  # pragma: no cover
        return
    token = github_token()
    if token:
        log.hide_from_output(token)
        log.hide_from_output(base64.b64encode(f"x-access-token:{token}".encode()).decode())
    for name in SENSITIVE_NAMES:
        log.add_sensitive_variable_name(name)


def git_auth_env(url: str, token: str | None = None) -> dict[str, str]:
    """Extra environment for ``git clone`` of ``url`` (empty unless GitHub over HTTPS)."""
    token = token if token is not None else github_token()
    parts = urlsplit(url)
    if not token or parts.scheme != "https" or (parts.hostname or "").lower() not in GITHUB_HOSTS:
        return {}
    basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    return {
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "http.https://github.com/.extraheader",
        "GIT_CONFIG_VALUE_0": f"AUTHORIZATION: basic {basic}",
        "GIT_TERMINAL_PROMPT": "0",
    }
