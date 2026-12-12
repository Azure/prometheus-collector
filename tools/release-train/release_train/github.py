"""Minimal GitHub REST/GraphQL client. Every mutation goes through the guard."""
from __future__ import annotations

import base64
import urllib.parse

from . import net


class GitHub:
    API = "https://api.github.com"

    def __init__(self, token: str, owner: str, repo: str, guard, log, request=None, raw=None):
        self.token = token
        self.owner = owner
        self.repo = repo
        self.guard = guard
        self.log = log
        self._request = request or net.request_json
        self._raw = raw or net.request
        self._permissions: dict = {}
        self._trees: dict = {}

    @property
    def repo_url(self) -> str:
        return f"https://github.com/{self.owner}/{self.repo}"

    def _headers(self, accept: str | None = None) -> dict:
        return {
            "Authorization": f"Bearer {self.token}",
            "Accept": accept or "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }

    def _url(self, path: str, params: dict | None = None) -> str:
        url = path if path.startswith("http") else f"{self.API}{path}"
        if params:
            url += ("&" if "?" in url else "?") + urllib.parse.urlencode(params)
        return url

    def rp(self, path: str = "") -> str:
        return f"/repos/{self.owner}/{self.repo}{path}"

    def get(self, path: str, params: dict | None = None):
        return self._request("GET", self._url(path, params), self._headers())

    def paginate(self, path: str, params: dict | None = None, max_pages: int = 20) -> list:
        params = dict(params or {})
        params.setdefault("per_page", 100)
        out = []
        for page in range(1, max_pages + 1):
            params["page"] = page
            data = self.get(path, params) or []
            if isinstance(data, dict):  # e.g. {"total_count":..., "items": [...]}
                data = data.get("items") or data.get("workflow_runs") or []
            out.extend(data)
            if len(data) < params["per_page"]:
                break
        return out

    def mutate(self, method: str, path: str, body=None, desc: str = "", needs_result: bool = False,
               bypass: bool = False, params: dict | None = None):
        if not self.guard.permit(desc or f"{method} {path}", needs_result=needs_result, bypass=bypass):
            return None
        return self._request(method, self._url(path, params), self._headers(), body)

    def graphql(self, query: str, variables: dict | None = None, desc: str | None = None, bypass: bool = False):
        if desc is not None and not self.guard.permit(desc, bypass=bypass):
            return None
        data = self._request("POST", f"{self.API}/graphql", self._headers(), {"query": query, "variables": variables or {}},
                             retries=None if desc is None else 0)
        if data and data.get("errors"):
            raise net.HttpError(200, "POST", "graphql", str(data["errors"])[:500])
        return (data or {}).get("data")

    # --- issues -------------------------------------------------------------
    def list_issues(self, labels: str, state: str = "open", max_pages: int = 5, since: str | None = None) -> list:
        """Issues (not PRs) carrying all the comma-separated labels, newest first; `since` filters on updated_at."""
        params = {"labels": labels, "state": state, "sort": "created", "direction": "desc"}
        if since:
            params["since"] = since
        items = self.paginate(self.rp("/issues"), params, max_pages=max_pages)
        return [i for i in items if "pull_request" not in i]

    def get_issue(self, number: int) -> dict:
        return self.get(self.rp(f"/issues/{number}"))

    def issue_events(self, number: int, max_pages: int = 10) -> list:
        """Issue events (labeled, unlabeled, closed, ...), oldest first."""
        return self.paginate(self.rp(f"/issues/{number}/events"), max_pages=max_pages)

    def create_issue(self, title: str, body: str, labels: list, bypass: bool = False) -> dict | None:
        return self.mutate("POST", self.rp("/issues"), {"title": title, "body": body, "labels": labels},
                           f"create issue '{title}'", needs_result=True, bypass=bypass)

    def update_issue(self, number: int, bypass: bool = False, **fields):
        what = ", ".join(sorted(fields))
        return self.mutate("PATCH", self.rp(f"/issues/{number}"), fields, f"update issue #{number} ({what})",
                           bypass=bypass)

    def add_labels(self, number: int, labels: list, bypass: bool = False):
        return self.mutate("POST", self.rp(f"/issues/{number}/labels"), {"labels": labels},
                           f"add labels {labels} to #{number}", bypass=bypass)

    def remove_label(self, number: int, label: str, bypass: bool = False):
        try:
            return self.mutate("DELETE", self.rp(f"/issues/{number}/labels/{urllib.parse.quote(label)}"),
                               desc=f"remove label '{label}' from #{number}", bypass=bypass)
        except net.HttpError as exc:
            if exc.status == 404:
                return None
            raise

    def comment(self, number: int, body: str, bypass: bool = False):
        return self.mutate("POST", self.rp(f"/issues/{number}/comments"), {"body": body},
                           f"comment on #{number}: {body.splitlines()[0][:80] if body else ''}", bypass=bypass)

    def issue_comments(self, number: int) -> list:
        return self.paginate(self.rp(f"/issues/{number}/comments"), max_pages=10)

    def comments_since(self, since: str | None) -> list:
        params = {"sort": "updated", "direction": "asc"}
        if since:
            params["since"] = since
        return self.paginate(self.rp("/issues/comments"), params, max_pages=10)

    def react(self, comment_id: int, content: str, bypass: bool = False):
        return self.mutate("POST", self.rp(f"/issues/comments/{comment_id}/reactions"), {"content": content},
                           f"react {content} on comment {comment_id}", bypass=bypass)

    def permission(self, login: str) -> dict | None:
        if login not in self._permissions:
            try:
                self._permissions[login] = self.get(self.rp(f"/collaborators/{urllib.parse.quote(login)}/permission"))
            except net.HttpError as exc:
                if exc.status != 404:
                    raise
                self._permissions[login] = None
        return self._permissions[login]

    def ensure_label(self, name: str, color: str, description: str, bypass: bool = False):
        try:
            self.get(self.rp(f"/labels/{urllib.parse.quote(name)}"))
        except net.HttpError as exc:
            if exc.status != 404:
                raise
            self.mutate("POST", self.rp("/labels"), {"name": name, "color": color, "description": description},
                        f"create label '{name}'", bypass=bypass)

    # --- pulls --------------------------------------------------------------
    # Fields gating.normalize_pr_graphql reads, plus the node id (auto-merge needs it).
    PR_FIELDS = (
        "id number title body url isDraft createdAt author{login __typename} headRefName baseRefName "
        "labels(first:50){nodes{name}} assignees(first:20){nodes{login}} reviewDecision mergeable "
        "autoMergeRequest{enabledAt} files(first:100){totalCount nodes{path}} headRefOid "
        "commits(last:1){nodes{commit{statusCheckRollup{state}}}}"
    )

    def open_pulls(self, base: str) -> list:
        return self.paginate(self.rp("/pulls"), {"state": "open", "base": base, "sort": "created", "direction": "asc"},
                             max_pages=10)

    def open_pulls_detailed(self, base: str, page_size: int = 40, max_pages: int = 10) -> list:
        """Open PRs to `base` as raw GraphQL nodes, oldest first."""
        query = ("query($o:String!,$r:String!,$b:String!,$n:Int!,$c:String){repository(owner:$o,name:$r){"
                 "pullRequests(states:OPEN,baseRefName:$b,first:$n,after:$c,orderBy:{field:CREATED_AT,direction:ASC}){"
                 "pageInfo{hasNextPage endCursor} nodes{" + self.PR_FIELDS + "}}}}")
        nodes, cursor = [], None
        for _ in range(max_pages):
            data = self.graphql(query, {"o": self.owner, "r": self.repo, "b": base, "n": page_size, "c": cursor}) or {}
            conn = (data.get("repository") or {}).get("pullRequests") or {}
            nodes.extend(n for n in conn.get("nodes") or [] if n)
            page = conn.get("pageInfo") or {}
            if not page.get("hasNextPage"):
                break
            cursor = page.get("endCursor")
        return nodes

    def pulls_for_head(self, branch: str, state: str = "open") -> list:
        return self.get(self.rp("/pulls"), {"head": f"{self.owner}:{branch}", "state": state, "per_page": 20}) or []

    def get_pull(self, number: int) -> dict:
        return self.get(self.rp(f"/pulls/{number}"))

    def pull_files(self, number: int) -> list:
        return self.paginate(self.rp(f"/pulls/{number}/files"), max_pages=30)

    def pulls_for_commit(self, sha: str) -> list:
        return self.get(self.rp(f"/commits/{sha}/pulls")) or []

    def create_pull(self, title: str, head: str, base: str, body: str, draft: bool = False) -> dict | None:
        return self.mutate("POST", self.rp("/pulls"), {"title": title, "head": head, "base": base, "body": body,
                                                     "draft": draft, "maintainer_can_modify": True},
                           f"open PR '{title}' ({head} -> {base})", needs_result=True)

    def update_pull(self, number: int, **fields):
        return self.mutate("PATCH", self.rp(f"/pulls/{number}"), fields, f"update PR #{number} ({', '.join(fields)})")

    def request_team_review(self, number: int, team: str):
        return self.mutate("POST", self.rp(f"/pulls/{number}/requested_reviewers"), {"team_reviewers": [team]},
                           f"request review from @{self.owner}/{team} on #{number}")

    def enable_auto_merge(self, node_id: str, number: int):
        query = ("mutation($id:ID!){enablePullRequestAutoMerge(input:{pullRequestId:$id,mergeMethod:SQUASH})"
                 "{pullRequest{number autoMergeRequest{enabledAt}}}}")
        return self.graphql(query, {"id": node_id}, desc=f"enable auto-merge (squash) on #{number}")

    def mark_ready(self, node_id: str, number: int):
        query = "mutation($id:ID!){markPullRequestReadyForReview(input:{pullRequestId:$id}){pullRequest{isDraft}}}"
        return self.graphql(query, {"id": node_id}, desc=f"mark PR #{number} ready for review")

    def pr_status(self, numbers: list) -> dict:
        """number -> {reviewDecision, mergeable, mergeStateStatus, checks, isDraft, autoMerge}."""
        out = {}
        for i in range(0, len(numbers), 20):
            chunk = numbers[i:i + 20]
            fields = " ".join(
                f"p{n}: pullRequest(number:{int(n)}){{number isDraft reviewDecision mergeable mergeStateStatus "
                f"autoMergeRequest{{enabledAt}} commits(last:1){{nodes{{commit{{statusCheckRollup{{state}}}}}}}}}}"
                for n in chunk)
            query = f"query($o:String!,$r:String!){{repository(owner:$o,name:$r){{{fields}}}}}"
            data = self.graphql(query, {"o": self.owner, "r": self.repo}) or {}
            for node in (data.get("repository") or {}).values():
                if not node:
                    continue
                commits = ((node.get("commits") or {}).get("nodes") or [{}])
                rollup = ((commits[0] or {}).get("commit") or {}).get("statusCheckRollup") or {}
                out[node["number"]] = {
                    "isDraft": node.get("isDraft"),
                    "reviewDecision": node.get("reviewDecision"),
                    "mergeable": node.get("mergeable"),
                    "mergeStateStatus": node.get("mergeStateStatus"),
                    "checks": rollup.get("state"),
                    "autoMerge": bool(node.get("autoMergeRequest")),
                }
        return out

    # --- git data -------------------------------------------------------------
    def branch_sha(self, branch: str) -> str:
        return self.get(self.rp(f"/git/ref/heads/{urllib.parse.quote(branch)}"))["object"]["sha"]

    def ref_exists(self, branch: str) -> str | None:
        try:
            return self.branch_sha(branch)
        except net.HttpError as exc:
            if exc.status == 404:
                return None
            raise

    def get_commit(self, sha: str) -> dict:
        return self.get(self.rp(f"/git/commits/{sha}"))

    def get_file(self, path: str, ref: str) -> str | None:
        url = self._url(self.rp(f"/contents/{urllib.parse.quote(path)}"), {"ref": ref})
        try:
            _, _, raw = self._raw("GET", url, self._headers("application/vnd.github.raw+json"))
        except net.HttpError as exc:
            if exc.status == 404:
                return None
            raise
        return raw.decode("utf-8")

    def compare(self, base: str, head: str) -> dict:
        return self.get(self.rp(f"/compare/{base}...{head}"))

    def last_commit_for_path(self, path: str, ref: str) -> str | None:
        commits = self.get(self.rp("/commits"), {"path": path, "sha": ref, "per_page": 1}) or []
        return commits[0]["sha"] if commits else None

    def _tree(self, sha: str) -> list:
        if sha not in self._trees:
            self._trees[sha] = (self.get(self.rp(f"/git/trees/{sha}")) or {}).get("tree") or []
        return self._trees[sha]

    def path_mode(self, root_tree: str, path: str) -> str | None:
        sha = root_tree
        parts = path.split("/")
        for i, part in enumerate(parts):
            entry = next((e for e in self._tree(sha) if e.get("path") == part), None)
            if entry is None:
                return None
            if i == len(parts) - 1:
                return entry.get("mode")
            if entry.get("type") != "tree":
                return None
            sha = entry["sha"]
        return None

    def commit_files(self, branch: str, base_sha: str, files: dict, message: str, deletions=(),
                     modes: dict | None = None) -> str | None:
        """Create a commit on top of base_sha with full-file contents and point `branch` at it.

        Existing files keep their git mode; new files use `modes[path]` or 100644. Every write goes through
        mutate(), so a stop that lands mid-commit leaves the branch as it was. Objects already written stay
        unreferenced, and the next attempt starts again from base_sha.
        """
        what = f"{branch} ({message.splitlines()[0]})"
        base_tree = self.get_commit(base_sha)["tree"]["sha"]
        tree = []
        for path, content in sorted(files.items()):
            data = content if isinstance(content, bytes) else content.encode("utf-8")
            blob = self.mutate("POST", self.rp("/git/blobs"),
                               {"content": base64.b64encode(data).decode("ascii"), "encoding": "base64"},
                               f"upload {path} for {what}", needs_result=True)
            mode = self.path_mode(base_tree, path) or (modes or {}).get(path) or "100644"
            tree.append({"path": path, "mode": mode, "type": "blob", "sha": blob["sha"]})
        for path in deletions:
            tree.append({"path": path, "mode": self.path_mode(base_tree, path) or "100644", "type": "blob", "sha": None})
        new_tree = self.mutate("POST", self.rp("/git/trees"), {"base_tree": base_tree, "tree": tree},
                               f"create the tree for {what}", needs_result=True)
        commit = self.mutate("POST", self.rp("/git/commits"),
                             {"message": message, "tree": new_tree["sha"], "parents": [base_sha]},
                             f"create the commit for {what}", needs_result=True)
        if self.ref_exists(branch):
            self.mutate("PATCH", self.rp(f"/git/refs/heads/{branch}"), {"sha": commit["sha"], "force": True},
                        f"move branch {what} to {commit['sha'][:8]}", needs_result=True)
        else:
            self.mutate("POST", self.rp("/git/refs"), {"ref": f"refs/heads/{branch}", "sha": commit["sha"]},
                        f"create branch {what} at {commit['sha'][:8]}", needs_result=True)
        return commit["sha"]

    # --- misc -------------------------------------------------------------------
    def dependabot_alerts(self) -> list:
        try:
            return self.paginate(self.rp("/dependabot/alerts"), {"state": "open"}, max_pages=10)
        except net.HttpError as exc:
            if exc.status in (403, 404):
                self.log(f"WARN: cannot read Dependabot alerts ({exc.status}); CVE detection uses PR text only")
                return []
            raise

    def release_by_tag(self, tag: str) -> dict | None:
        try:
            return self.get(self.rp(f"/releases/tags/{urllib.parse.quote(tag)}"))
        except net.HttpError as exc:
            if exc.status == 404:
                return None
            raise

    def create_release(self, tag: str, name: str, body: str, target: str, prerelease: bool = True) -> dict | None:
        return self.mutate("POST", self.rp("/releases"), {"tag_name": tag, "name": name, "body": body,
                                                        "target_commitish": target, "prerelease": prerelease},
                           f"create GitHub prerelease {tag}", needs_result=True)

    def upload_asset(self, release: dict, name: str, data: bytes, content_type: str = "application/octet-stream"):
        if not self.guard.permit(f"upload release asset {name} ({len(data)} bytes) to {release.get('tag_name')}"):
            return None
        url = release["upload_url"].split("{", 1)[0] + "?" + urllib.parse.urlencode({"name": name})
        headers = self._headers()
        headers["Content-Type"] = content_type
        return self._request("POST", url, headers, data, timeout=600)
