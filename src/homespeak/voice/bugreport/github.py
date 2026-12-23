# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Opening an issue on GitHub (#160): POST /repos/{owner}/{repo}/issues with a fine-grained token that may only
create issues on that one repository (`GITHUB_ISSUES_TOKEN`). The token goes only to `api` (https://api.github.com
unless a test points it at a fake), and never into a log, an error or the turn log."""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

import aiohttp

API = "https://api.github.com"
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
TIMEOUT_S = 15.0


class IssueError(Exception):
    """GitHub said no, or didn't answer. The message is safe to log: a status and GitHub's own short message."""


@dataclass
class Issue:
    number: int
    url: str


class GitHubIssues:
    def __init__(self, token: str, repo: str, api: str = API, timeout_s: float = TIMEOUT_S):
        if not REPO_RE.match(repo or ""):
            raise ValueError(f"not a GitHub repository: {repo!r} (owner/name)")
        self._token = token
        self.repo = repo
        self.api = api.rstrip("/")
        self.timeout_s = timeout_s

    def __repr__(self) -> str:                      # no token in reprs or logs
        return f"GitHubIssues({self.repo!r}, api={self.api!r})"

    async def create(self, title: str, body: str, labels: list[str]) -> Issue:
        headers = {"Authorization": f"Bearer {self._token}", "Accept": "application/vnd.github+json",
                   "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "homespeak-bug-reports"}
        payload: dict[str, Any] = {"title": title[:250], "body": body[:65000], "labels": labels}
        url = f"{self.api}/repos/{self.repo}/issues"
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=self.timeout_s)) as s:
                async with s.post(url, json=payload, headers=headers) as r:
                    data = await r.json(content_type=None) if r.content_length != 0 else {}
                    if r.status == 422 and labels:
                        # a label the repository doesn't have (and the token can't create): file it without labels
                        payload["labels"] = []
                        async with s.post(url, json=payload, headers=headers) as r2:
                            data = await r2.json(content_type=None)
                            status = r2.status
                    else:
                        status = r.status
        except (aiohttp.ClientError, TimeoutError) as e:
            raise IssueError(f"GitHub didn't answer ({type(e).__name__})") from None
        except ValueError:
            raise IssueError("GitHub's answer wasn't JSON") from None
        if status != 201 or not isinstance(data, dict) or not data.get("number"):
            msg = str((data or {}).get("message") or "")[:120] if isinstance(data, dict) else ""
            raise IssueError(f"GitHub said {status}" + (f": {msg}" if msg else ""))
        return Issue(number=int(data["number"]), url=str(data.get("html_url") or ""))
