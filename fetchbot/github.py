"""GitHub repository listing. Errors raise instead of returning a partial list.

A partial or empty listing would make the manifest under-count expected
identities and let reconciliation "succeed" on missing work.
"""

from __future__ import annotations

import os

import requests

REQUEST_TIMEOUT = 15
API = "https://api.github.com"


class GitHubFetchError(RuntimeError):
    pass


def _headers() -> dict:
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "fetch-repos-bot",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    token = os.getenv("GITHUB_TOKEN") or os.getenv("GH_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def list_repositories(entity: str) -> list[dict]:
    """All repositories of an org (or user), newest update first."""
    session = requests.Session()
    session.headers.update(_headers())
    probe = session.get(f"{API}/orgs/{entity}", timeout=REQUEST_TIMEOUT)
    if probe.status_code not in (200, 404):
        raise GitHubFetchError(f"GitHub API returned {probe.status_code} for org lookup")
    kind = "orgs" if probe.status_code == 200 else "users"

    repos: list[dict] = []
    page = 1
    while True:
        response = session.get(
            f"{API}/{kind}/{entity}/repos",
            params={"per_page": 100, "page": page, "sort": "updated", "direction": "desc"},
            timeout=REQUEST_TIMEOUT,
        )
        if response.status_code != 200:
            raise GitHubFetchError(
                f"GitHub API returned {response.status_code} on page {page} for {entity}"
            )
        batch = response.json()
        for repo in batch:
            repos.append(
                {
                    "Name": repo.get("name"),
                    "URL": repo.get("clone_url"),
                    "Description": repo.get("description"),
                    "Language": repo.get("language"),
                    "Stars": repo.get("stargazers_count"),
                    "Created": repo.get("created_at"),
                    "Last Updated": repo.get("updated_at"),
                    "Is Fork": repo.get("fork", False),
                    "Private": repo.get("private", False),
                }
            )
        if len(batch) < 100:
            return repos
        page += 1
