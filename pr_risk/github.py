"""Minimal GitHub REST/GraphQL client (stdlib only)."""

from __future__ import annotations

import base64
import http.client
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request


MAX_COMMIT_PAGES = 50
MAX_PR_PAGES = 50
RETRY_AFTER_SECONDS = (1, 3)   # a read that fails on GitHub's side or the network is tried again


class GitHubError(RuntimeError):
    def __init__(self, status: int, message: str):
        super().__init__(f"GitHub API {status}: {message}")
        self.status = status
        # Trying again won't fix a refusal, unless it was for asking too often.
        self.temporary = not 400 <= status < 500 or status == 429 or "rate limit" in message.lower()


class GitHub:
    def __init__(self, token: str, repo: str, api_url: str = "https://api.github.com"):
        self.token = token
        self.repo = repo
        self.api = api_url.rstrip("/")

    # -------------------------------------------------------------- transport
    def _request(self, method: str, url: str, body: dict | None = None):
        return self._send(method, url, body, retry=method == "GET")[0]

    def _send(self, method: str, url: str, body: dict | None = None, retry: bool = True) -> tuple:
        """The decoded response and its Link header. Only retry reads: a write that failed might have worked."""
        for wait in RETRY_AFTER_SECONDS if retry else ():
            try:
                return self._send_once(method, url, body)
            except GitHubError as exc:
                if exc.status and exc.status < 500:
                    raise
                time.sleep(wait)
        return self._send_once(method, url, body)

    def _send_once(self, method: str, url: str, body: dict | None) -> tuple:
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method, headers={
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "argo-pr-risk-index",
            **({"Content-Type": "application/json"} if data else {}),
        })
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read()
                return (json.loads(raw) if raw else None), resp.headers.get("Link") or ""
        except urllib.error.HTTPError as exc:
            try:
                detail = exc.read().decode(errors="replace")[:500]
            except (OSError, http.client.HTTPException):
                detail = "(no details)"
            raise GitHubError(exc.code, detail) from exc
        except (OSError, http.client.HTTPException, ValueError) as exc:   # timed out, dropped, cut short or not JSON
            raise GitHubError(0, f"no usable answer: {exc}") from exc

    def rest(self, method: str, path: str, body: dict | None = None):
        return self._request(method, f"{self.api}/{path.lstrip('/')}", body)

    def paged(self, path: str) -> list:
        out, page = [], 1
        sep = "&" if "?" in path else "?"
        while True:
            batch = self.rest("GET", f"{path}{sep}per_page=100&page={page}") or []
            out.extend(batch)
            if len(batch) < 100:
                return out
            page += 1

    def graphql(self, query: str, variables: dict) -> dict:
        read = not query.lstrip().startswith("mutation")
        result = self._send("POST", f"{self.api}/graphql", {"query": query, "variables": variables}, retry=read)[0]
        if result.get("errors"):
            raise GitHubError(200, json.dumps(result["errors"])[:500])
        return result["data"]

    # -------------------------------------------------------------- reads
    def pull(self, number: int) -> dict:
        return self.rest("GET", f"repos/{self.repo}/pulls/{number}")

    def files(self, number: int) -> list[dict]:
        return self.paged(f"repos/{self.repo}/pulls/{number}/files")

    def reviews(self, number: int) -> list[dict]:
        return self.paged(f"repos/{self.repo}/pulls/{number}/reviews")

    def branch_sha(self, branch: str) -> str:
        """The commit at the tip of a branch (never of a tag with the same name)."""
        return self.rest("GET", f"repos/{self.repo}/git/ref/heads/{urllib.parse.quote(branch)}")["object"]["sha"]

    def compare(self, base_sha: str, head_sha: str) -> dict:
        """What merging one commit into another would change: `files` (at most 300), `commits` (at
        most 250), `total_commits`, `merge_base_commit` and `status`. Commits never change, so neither does the answer."""
        return self.rest("GET", f"repos/{self.repo}/compare/{base_sha}...{head_sha}")

    def compared_commits(self, base_sha: str, head_sha: str) -> list[dict]:
        """Every commit in a comparison, for when `compare` didn't list them all."""
        out, page = [], 1
        while True:
            batch = self.rest("GET", f"repos/{self.repo}/compare/{base_sha}...{head_sha}?per_page=100&page={page}")
            out.extend(batch["commits"])
            if len(out) >= batch["total_commits"]:
                return out
            if not batch["commits"] or page >= MAX_COMMIT_PAGES:
                raise GitHubError(0, f"only {len(out)} of {batch['total_commits']} commits could be listed")
            page += 1

    def retargeted_at(self, number: int) -> str:
        """When the PR's target branch last changed, or "" if it never has. GitHub changes it itself
        when the target is another PR's branch and that is deleted."""
        return max((e["created_at"] for e in self.paged(f"repos/{self.repo}/issues/{number}/events")
                    if e.get("event") in ("base_ref_changed", "automatic_base_change_succeeded")), default="")

    def branch_activity(self, repo: str, branch: str) -> list[dict]:
        """Every push to a branch, newest first, with who made it (`actor`) and its new tip (`after`)."""
        ref = urllib.parse.quote(f"refs/heads/{branch}", safe="")
        url, out = f"{self.api}/repos/{repo}/activity?ref={ref}&per_page=100", []
        while url:   # this endpoint pages by cursor, not by page number
            batch, link = self._send("GET", url)
            out.extend(batch or [])
            following = re.search(r'<([^>]+)>;\s*rel="next"', link)
            url = following.group(1) if following else None
            if url and not url.startswith(f"{self.api}/"):   # the token goes with the request
                raise GitHubError(0, "the next page is not on the GitHub API")
        return out

    def file_text(self, path: str, ref: str) -> str | None:
        try:
            data = self.rest("GET", f"repos/{self.repo}/contents/{path}?ref={ref}")
        except GitHubError as exc:
            if exc.status == 404:
                return None
            raise
        return base64.b64decode(data["content"]).decode()

    def permission(self, login: str) -> str:
        """The user's permission on the repo: admin, write, read or none."""
        try:
            data = self.rest("GET", f"repos/{self.repo}/collaborators/{urllib.parse.quote(login)}/permission")
        except GitHubError as exc:
            if exc.status == 404:
                return "none"
            raise
        return data.get("permission") or "none"

    def required_approvals(self, branch: str) -> int:
        """The most approving reviews any ruleset on this branch requires (0 if none)."""
        rules = self.rest("GET", f"repos/{self.repo}/rules/branches/{urllib.parse.quote(branch, safe='')}") or []
        return max((r.get("parameters", {}).get("required_approving_review_count") or 0
                    for r in rules if r.get("type") == "pull_request"), default=0)

    def viewer_login(self) -> str:
        return self.graphql("query { viewer { login } }", {})["viewer"]["login"]

    def recent_merged_prs(self, author: str, since: str) -> list[dict]:
        """The author's PRs merged since an ISO time, most recently updated first.

        Lists PRs rather than searching: GitHub's search refuses some authors, such as Copilot's
        coding agent, can return part of the results, and is limited to a few requests a minute.
        """
        found, page = {}, 1
        while True:
            batch = self.rest("GET", f"repos/{self.repo}/pulls?state=closed&sort=updated&direction=desc"
                                     f"&per_page=100&page={page}") or []
            for p in batch:   # by number, as a PR updated meanwhile can move between pages
                if (p.get("user") or {}).get("login") == author and (p.get("merged_at") or "") >= since:
                    found[p["number"]] = p
            if len(batch) < 100 or batch[-1]["updated_at"] < since:   # merging a PR updates it
                return list(found.values())
            if page >= MAX_PR_PAGES:
                raise GitHubError(0, "too many recently updated PRs to list")
            page += 1

    def workflow_runs(self, workflow_file: str, head_sha: str, event: str) -> list[dict]:
        """Runs of a workflow for a commit and event, newest first."""
        path = (f"repos/{self.repo}/actions/workflows/{urllib.parse.quote(workflow_file)}/runs"
                f"?event={event}&head_sha={head_sha}&per_page=20")
        return (self.rest("GET", path) or {}).get("workflow_runs") or []

    def workflow_run(self, run_id: int) -> dict:
        return self.rest("GET", f"repos/{self.repo}/actions/runs/{run_id}")

    def rerun(self, run_id: int) -> None:
        self.rest("POST", f"repos/{self.repo}/actions/runs/{run_id}/rerun")

    def review_threads(self, number: int) -> list[dict]:
        owner, name = self.repo.split("/", 1)
        query = """
        query($owner: String!, $name: String!, $number: Int!, $after: String) {
          repository(owner: $owner, name: $name) {
            pullRequest(number: $number) {
              reviewThreads(first: 100, after: $after) {
                pageInfo { hasNextPage endCursor }
                nodes { isResolved isOutdated comments(first: 1) { nodes { author { login } } } }
              }
            }
          }
        }"""
        out, after = [], None
        while True:
            data = self.graphql(query, {"owner": owner, "name": name, "number": number, "after": after})
            threads = data["repository"]["pullRequest"]["reviewThreads"]
            for node in threads["nodes"]:
                first = (node["comments"]["nodes"] or [{}])[0]
                out.append({"is_resolved": node["isResolved"], "is_outdated": node["isOutdated"],
                            "author": ((first or {}).get("author") or {}).get("login")})
            if not threads["pageInfo"]["hasNextPage"]:
                return out
            after = threads["pageInfo"]["endCursor"]

    # -------------------------------------------------------------- writes
    def upsert_comment(self, number: int, marker: str, body: str) -> None:
        for c in self.paged(f"repos/{self.repo}/issues/{number}/comments"):
            if marker in (c.get("body") or ""):
                if c["body"] != body:
                    self.rest("PATCH", f"repos/{self.repo}/issues/comments/{c['id']}", {"body": body})
                return
        self.rest("POST", f"repos/{self.repo}/issues/{number}/comments", {"body": body})

    def ensure_label(self, name: str, color: str, description: str) -> None:
        """Create the label with this colour, or recolour it if it still has GitHub's default grey.

        A colour someone chose on purpose is left alone.
        """
        path = f"repos/{self.repo}/labels/{urllib.parse.quote(name, safe='')}"
        try:
            label = self.rest("GET", path)
        except GitHubError as exc:
            if exc.status != 404:
                raise
            try:
                self.rest("POST", f"repos/{self.repo}/labels",
                          {"name": name, "color": color, "description": description})
            except GitHubError as exc2:
                if exc2.status != 422:   # created meanwhile by a parallel run
                    raise
            return
        if (label.get("color") or "").lower() == "ededed":
            self.rest("PATCH", path, {"color": color, "description": description})

    def set_risk_label(self, number: int, current: list[str], wanted: str, all_risk_labels: list[str]) -> None:
        for label in current:
            if label in all_risk_labels and label != wanted:
                try:
                    self.rest("DELETE", f"repos/{self.repo}/issues/{number}/labels/{label}")
                except GitHubError as exc:
                    if exc.status != 404:
                        raise
        if wanted not in current:
            self.rest("POST", f"repos/{self.repo}/issues/{number}/labels", {"labels": [wanted]})

    def enable_auto_merge(self, node_id: str, method: str, head_sha: str) -> None:
        """Switch on auto-merge, unless the PR has moved on from this commit."""
        self.graphql(
            """mutation($id: ID!, $method: PullRequestMergeMethod!, $head: GitObjectID!) {
                 enablePullRequestAutoMerge(input: {pullRequestId: $id, mergeMethod: $method, expectedHeadOid: $head}) {
                   clientMutationId
                 }
               }""",
            {"id": node_id, "method": method.upper(), "head": head_sha},
        )

    def disable_auto_merge(self, node_id: str) -> None:
        self.graphql(
            """mutation($id: ID!) {
                 disablePullRequestAutoMerge(input: {pullRequestId: $id}) { clientMutationId }
               }""",
            {"id": node_id},
        )
