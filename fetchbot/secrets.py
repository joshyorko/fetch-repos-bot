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


def github_token() -> str | None:
    return os.getenv("GITHUB_TOKEN") or os.getenv("GH_TOKEN")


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
