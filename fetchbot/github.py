"""GitHub repository listing. Errors raise instead of returning a partial list.

A partial or empty listing would make the manifest under-count expected
identities and let reconciliation "succeed" on missing work.
"""

from __future__ import annotations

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
    from fetchbot.secrets import github_token

    token = github_token()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _repos_url(session: requests.Session, entity: str) -> tuple[str, dict]:
    """Pick the listing endpoint that can see private repositories.

    * the authenticated user themself -> /user/repos (owner, public + private);
      /users/<name>/repos only ever returns public repositories
    * an organization -> /orgs/<org>/repos?type=all (private when the token can see them)
    * any other user -> /users/<name>/repos (public only, by GitHub's design)
    """
    if "Authorization" in session.headers:
        me = session.get(f"{API}/user", timeout=REQUEST_TIMEOUT)
        if me.status_code == 200 and me.json().get("login", "").casefold() == entity.casefold():
            return f"{API}/user/repos", {"affiliation": "owner", "visibility": "all"}
    probe = session.get(f"{API}/orgs/{entity}", timeout=REQUEST_TIMEOUT)
    if probe.status_code == 200:
        return f"{API}/orgs/{entity}/repos", {"type": "all"}
    if probe.status_code != 404:
        raise GitHubFetchError(f"GitHub API returned {probe.status_code} for org lookup")
    return f"{API}/users/{entity}/repos", {"type": "owner"}


def list_repositories(entity: str) -> list[dict]:
    """All repositories of an org (or user), newest update first."""
    session = requests.Session()
    session.headers.update(_headers())
    url, scope = _repos_url(session, entity)

    repos: list[dict] = []
    page = 1
    while True:
        response = session.get(
            url,
            params={"per_page": 100, "page": page, "sort": "updated", "direction": "desc", **scope},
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
