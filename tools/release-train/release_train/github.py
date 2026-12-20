"""Minimal GitHub REST client, scoped to one repository. Every mutation goes through the guard."""
from __future__ import annotations

import base64
import json
import urllib.parse
from datetime import datetime, timedelta

from . import commands, net
from .guard import Stopped
from .tz import UTC, iso, parse_iso

MAX_PR_FILES = 3000  # GitHub lists at most this many files of a pull request
MAX_COMMENT_REQUESTS = 100  # requests per comments_since() call, 100 comments each: about 10,000 comments
_PASSING = ("success", "neutral", "skipped")
_DECIDING_REVIEWS = ("APPROVED", "CHANGES_REQUESTED", "DISMISSED")
STALE_APPROVAL = "STALE_APPROVAL"  # pr_status review: approved, but only at commits before the current head
# pr_status review/checks: the listing didn't end within 10 pages, so the train can't tell and never merges
REVIEWS_UNREAD = "REVIEWS_UNREAD"
CHECKS_UNREAD = "CHECKS_UNREAD"
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


class ActorMismatch(Stopped):
    """A write's response names another GitHub account than the agent's: nothing more may be written this run."""


class StaleBase(Exception):
    """A branch already contains newer upstream commits than the base of the commit meant for it: committing would
    revert them. Nothing was written."""


class IncompleteListing(Exception):
    """A listing stopped before its end. `items` holds what was read: the start of the listing, in its order."""

    def __init__(self, message: str, items: list):
        super().__init__(message)
        self.items = items


def _stamp(value) -> datetime | None:
    try:
        return parse_iso(value)
    except (TypeError, ValueError):
        return None


class GitHub:
    API = "https://api.github.com"

    def __init__(self, token: str | None, owner: str, repo: str, guard, log, request=None, raw=None,
                 actor: str | None = None):
        self.token = token
        self.owner = owner
        self.repo = repo
        self.guard = guard
        self.log = log
        self.actor = actor
        self.actor_mismatch = False
        self._request = request or net.request_json
        self._raw = raw or net.request
        self._permissions: dict = {}
        self._trees: dict = {}
        self._status: dict = {}  # (number, head sha) -> (review, checks), for one tick

    @property
    def repo_url(self) -> str:
        return f"https://github.com/{self.owner}/{self.repo}"

    def _headers(self, accept: str | None = None) -> dict:
        headers = {"Accept": accept or "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        return headers

    def _url(self, path: str, params: dict | None = None) -> str:
        """The API URL for `path`; refuses anything but this repository's /repos/{owner}/{repo} or below it."""
        url = f"{self.API}{path}"
        parts = urllib.parse.urlsplit(url)
        root = f"/repos/{self.owner}/{self.repo}"
        segments = urllib.parse.unquote(parts.path).split("/")
        if (parts.scheme != "https" or parts.netloc != "api.github.com" or parts.fragment or "\\" in url
                or not (parts.path == root or parts.path.startswith(root + "/"))
                or any(segment in (".", "..") for segment in segments)):
            raise ValueError(f"refusing a GitHub API call outside {self.owner}/{self.repo}: {path[:200]}")
        if params:
            url += ("&" if parts.query else "?") + urllib.parse.urlencode(params)
        return url

    def rp(self, path: str = "") -> str:
        return f"/repos/{self.owner}/{self.repo}{path}"

    def get(self, path: str, params: dict | None = None):
        return self._request("GET", self._url(path, params), self._headers())

    def paginate(self, path: str, params: dict | None = None, max_pages: int = 20, complete: bool = False) -> list:
        """A listing, read up to `max_pages` pages. It ends at a page shorter than `per_page`, or once `total_count`
        items are read when the reply carries one (check runs). A listing that hasn't ended by then is cut: with
        `complete` that raises IncompleteListing with the items read, else they're returned as they are. Without a
        total_count, a listing of exactly `max_pages` full pages can't be told from a longer one, so it counts as
        cut."""
        params = dict(params or {})
        params.setdefault("per_page", 100)
        out = []
        for page in range(1, max_pages + 1):
            params["page"] = page
            data = self.get(path, params) or []
            total = None
            if isinstance(data, dict):  # {"total_count": ..., "check_runs": [...]}
                total = data.get("total_count")
                data = data.get("check_runs") or []
            out.extend(data)
            if len(data) < params["per_page"] or (total is not None and len(out) >= total):
                return out
        if complete:
            raise IncompleteListing(f"{path} didn't end within {max_pages} pages ({len(out)} items read)", out)
        return out

    def mutate(self, method: str, path: str, body=None, desc: str = "", needs_result: bool = False,
               bypass: bool = False, params: dict | None = None):
        url = self._url(path, params)  # before the guard, so a refused path is never logged or recorded as an action
        if self.actor_mismatch:
            raise ActorMismatch("an earlier GitHub write was made as another account: the run writes nothing more")
        if not self.guard.permit(desc or f"{method} {path}", needs_result=needs_result, bypass=bypass):
            return None
        result = self._request(method, url, self._headers(), body)
        if method.upper() == "POST":
            self._check_actor(result)
        return result

    def _check_actor(self, result):
        """A created issue, comment, PR or reaction names its author: it must be the agent's GitHub App. (An updated
        object names its original creator instead, so only creations are checked.)"""
        user = result.get("user") if isinstance(result, dict) else None
        login = user.get("login") if isinstance(user, dict) else None
        if self.actor and isinstance(login, str) and login.lower() != self.actor.lower():
            self.actor_mismatch = True
            raise ActorMismatch(f"a GitHub write was made as {login}, not as {self.actor}: the run writes nothing "
                                "more")

    def rest_raw(self, method: str, path: str, body=None) -> tuple:
        """(status, data, headers) for every HTTP status: `path` is relative to /repos/{owner}/{repo}, data is the
        parsed JSON (None when empty or not JSON) and headers have lower-case names. Unguarded (the lease and the
        startup checks use it); raises net.HttpError only on transport errors."""
        url = self._url(self.rp(path))
        try:
            status, headers, raw = self._raw(method.upper(), url, self._headers(), body)
        except net.HttpError as exc:
            if not exc.status:
                raise
            status, headers, raw = exc.status, exc.headers, (exc.body or "").encode("utf-8")
        try:
            data = json.loads(raw.decode("utf-8")) if raw else None
        except (ValueError, RecursionError):
            data = None
        return int(status), data, {str(k).lower(): v for k, v in (headers or {}).items()}

    # --- issues -------------------------------------------------------------
    def list_issues(self, labels: str, state: str = "open", max_pages: int = 5, since: str | None = None,
                    creator: str | None = None, complete: bool = False) -> list:
        """Issues (not PRs) carrying all the comma-separated labels, newest first; `since` filters on updated_at, and
        `creator` on the login that opened the issue. With `complete`, a listing that doesn't end within `max_pages`
        raises IncompleteListing (see paginate)."""
        params = {"labels": labels, "state": state, "sort": "created", "direction": "desc"}
        if since:
            params["since"] = since
        if creator:
            params["creator"] = creator
        items = self.paginate(self.rp("/issues"), params, max_pages=max_pages, complete=complete)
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
        """Every comment on the repository's issues and PRs updated at or after `since` (all when None), oldest
        update first.

        The listing is ordered by update time. After each full page, the next request starts again at page 1, from
        one second before the last update read, rather than asking for the next page: editing a comment moves it to
        the end of the listing, which shifts the later pages and would skip a comment. Only a full page updated
        within about one second continues with the next page of the same query. A comment read twice is kept once,
        in its latest version. Raises IncompleteListing, with the comments read so far, when the listing doesn't end
        within MAX_COMMENT_REQUESTS requests: a truncated listing is never mistaken for a complete one."""
        per_page = 100
        cursor, page, seen = since, 1, {}
        for _ in range(MAX_COMMENT_REQUESTS):
            params = {"sort": "updated", "direction": "asc", "per_page": per_page, "page": page}
            if cursor:
                params["since"] = cursor
            data = self.get(self.rp("/issues/comments"), params) or []
            if not isinstance(data, list):
                raise ValueError("the comment listing isn't a list")
            for item in data:
                seen[item.get("id")] = item
            if len(data) < per_page:
                return self._by_update(seen.values())
            last = _stamp(data[-1].get("updated_at"))
            nxt = iso(last - timedelta(seconds=1)) if last else None
            if nxt and (_stamp(cursor) is None or _stamp(nxt) > _stamp(cursor)):
                cursor, page = nxt, 1
            else:
                page += 1
        items = self._by_update(seen.values())
        raise IncompleteListing(f"the comment listing didn't end within {MAX_COMMENT_REQUESTS} requests "
                                f"({len(items)} comments read)", items)

    @staticmethod
    def _by_update(comments) -> list:
        def key(comment):
            try:
                number = int(comment.get("id") or 0)
            except (TypeError, ValueError):
                number = 0
            return _stamp(comment.get("updated_at")) or _EPOCH, number
        return sorted(comments, key=key)

    def get_comment(self, comment_id: int) -> dict:
        return self.get(self.rp(f"/issues/comments/{int(comment_id)}"))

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
    def open_pulls(self, base: str) -> list:
        """Open PRs to `base`, oldest first (no mergeable fields: the list endpoint doesn't compute them). Raises
        IncompleteListing at 1,000 or more (10 pages): a cut list could leave out PRs that gate the release."""
        return self.paginate(self.rp("/pulls"), {"state": "open", "base": base, "sort": "created", "direction": "asc"},
                             max_pages=10, complete=True)

    def pulls_for_head(self, branch: str, state: str = "open") -> list:
        return self.get(self.rp("/pulls"), {"head": f"{self.owner}:{branch}", "state": state, "per_page": 20}) or []

    def get_pull(self, number: int) -> dict:
        return self.get(self.rp(f"/pulls/{number}"))

    def pull_files(self, number: int) -> list | None:
        """Changed file names, or None when the PR reaches GitHub's MAX_PR_FILES listing limit (the list is cut)."""
        files = self.paginate(self.rp(f"/pulls/{number}/files"), max_pages=MAX_PR_FILES // 100)
        if len(files) >= MAX_PR_FILES:
            return None
        return [f["filename"] for f in files]

    def pulls_for_commit(self, sha: str) -> list:
        return self.get(self.rp(f"/commits/{sha}/pulls")) or []

    def reviews(self, number: int) -> list:
        """Reviews of a PR, oldest first. Raises IncompleteListing at 1,000 or more (10 pages)."""
        return self.paginate(self.rp(f"/pulls/{number}/reviews"), max_pages=10, complete=True)

    def check_runs(self, sha: str) -> list:
        """The latest check run of each check on a commit (GitHub's default filter=latest drops re-run attempts).
        Raises IncompleteListing when GitHub counts more than 1,000 (10 pages)."""
        return self.paginate(self.rp(f"/commits/{sha}/check-runs"), max_pages=10, complete=True)

    def combined_status(self, sha: str) -> dict:
        return self.get(self.rp(f"/commits/{sha}/status")) or {}

    def pr_status(self, number: int, pull: dict | None = None) -> dict:
        """What merging a PR depends on. `pull` is a `get_pull` response (the list endpoint has no mergeable fields);
        the review and checks are cached by (number, head sha) for the life of this client, i.e. one tick.

        review: per non-bot reviewer the last APPROVED, CHANGES_REQUESTED or DISMISSED review counts, and only from
        reviewers with write access or above (the rule for /release commands; GitHub counts only their reviews
        toward required approvals). Any CHANGES_REQUESTED wins, whichever commit it was made on. Else APPROVED if
        one of those approvals was made on the head commit, else STALE_APPROVAL if one was made on an earlier
        commit (the main ruleset keeps such approvals when commits are pushed), else REVIEW_REQUIRED. A reviewer
        GitHub doesn't know (404) has no access; any other error reading a permission raises, so nothing merges.
        REVIEWS_UNREAD when the PR has more reviews than reviews() reads: a later one could request changes.
        checks: FAILURE, PENDING, SUCCESS, or None when no check run or status exists yet. CHECKS_UNREAD when the
        head commit has more check runs than check_runs() reads: an unread one could fail.
        The train merges only on APPROVED and SUCCESS, so it never merges a PR it can't read in full.
        """
        pull = pull or self.get_pull(number)
        sha = (pull.get("head") or {}).get("sha")
        key = (number, sha)
        if key not in self._status:
            self._status[key] = (self._review(number, sha), self._checks(sha) if sha else None)
        review, checks = self._status[key]
        return {
            "number": number,
            "state": pull.get("state"),
            "merged": bool(pull.get("merged")),
            "draft": bool(pull.get("draft")),
            "base": (pull.get("base") or {}).get("ref"),
            "headSha": sha,
            "mergeableState": pull.get("mergeable_state"),
            "mergeable": pull.get("mergeable"),
            "review": review,
            "checks": checks,
        }

    def _review(self, number: int, head_sha: str | None) -> str:
        try:
            reviews = self.reviews(number)
        except IncompleteListing as exc:
            self.log(f"WARN: {exc}: the review of #{number} counts as {REVIEWS_UNREAD}")
            return REVIEWS_UNREAD
        last: dict = {}
        for review in reviews:
            user = review.get("user") or {}
            if not user.get("login") or user.get("type") == "Bot" or review.get("state") not in _DECIDING_REVIEWS:
                continue
            last[user["login"].lower()] = (user["login"], review["state"], review.get("commit_id"))
        states = set()
        for login, state, commit in last.values():
            if state == "DISMISSED" or not commands.authorized(self.permission(login)):
                continue
            if state == "APPROVED" and (not head_sha or commit != head_sha):
                state = STALE_APPROVAL
            states.add(state)
        for state in ("CHANGES_REQUESTED", "APPROVED", STALE_APPROVAL):
            if state in states:
                return state
        return "REVIEW_REQUIRED"

    def _checks(self, sha: str) -> str | None:
        try:
            runs = self.check_runs(sha)
        except IncompleteListing as exc:
            self.log(f"WARN: {exc}: the checks of {sha[:8]} count as {CHECKS_UNREAD}")
            return CHECKS_UNREAD
        combined = self.combined_status(sha)
        state, statuses = combined.get("state"), combined.get("total_count") or 0
        if state in ("failure", "error") or any(
                run.get("status") == "completed" and run.get("conclusion") not in _PASSING for run in runs):
            return "FAILURE"
        if (state == "pending" and statuses > 0) or any(run.get("status") != "completed" for run in runs):
            return "PENDING"
        if runs or statuses:
            return "SUCCESS"
        return None

    def create_pull(self, title: str, head: str, base: str, body: str) -> dict | None:
        return self.mutate("POST", self.rp("/pulls"), {"title": title, "head": head, "base": base, "body": body,
                                                     "maintainer_can_modify": True},
                           f"open PR '{title}' ({head} -> {base})", needs_result=True)

    def update_pull(self, number: int, **fields):
        return self.mutate("PATCH", self.rp(f"/pulls/{number}"), fields, f"update PR #{number} ({', '.join(fields)})")

    def merge_pull(self, number: int, head_sha: str, title: str) -> dict | None:
        """Squash-merge at `head_sha`. 405 (not mergeable yet) and 409 (the head moved) return
        {"merged": False, "status": <code>}: the caller tries again next tick. A dry run logs the merge it would make
        and returns None, so the tick goes on to list every other merge."""
        try:
            return self.mutate("PUT", self.rp(f"/pulls/{number}/merge"),
                               {"merge_method": "squash", "sha": head_sha, "commit_title": f"{title} (#{number})"},
                               f"squash-merge PR #{number} at {head_sha[:8]}")
        except net.HttpError as exc:
            if exc.status in (405, 409):
                return {"merged": False, "status": exc.status}
            raise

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
                     modes: dict | None = None, *, upstream: str) -> str:
        """Commit "the tree of base_sha + files - deletions" to `branch` and return the branch's new head.

        Existing files keep their git mode; new files use `modes[path]` or 100644. The branch is never forced: a new
        branch starts at base_sha; an existing one gets the commit on top of its head when it already contains
        base_sha (nothing is written when its tree is already the new tree), on base_sha when it is behind it, and
        as a merge commit [head, base_sha] when they diverged. The new tree replaces whatever the head adds to
        base_sha, so StaleBase is raised, before anything is written, when the head already contains a commit of
        `upstream` (the branch its PR merges into, e.g. from "Update branch" or an earlier write on a newer base)
        that base_sha doesn't: the PR would otherwise revert that commit's changes. A 422 from the fast-forward ref
        update (someone else moved the branch) propagates and the caller retries next tick. Every write goes through
        mutate(), so a stop that lands mid-commit leaves the branch as it was; objects already written stay
        unreferenced.
        """
        what = f"{branch} ({message.splitlines()[0]})"
        head = self.ref_exists(branch)
        parents = [base_sha]
        if head:
            status = self.compare(base_sha, head).get("status")
            if status in ("ahead", "diverged"):
                newest = (self.compare(upstream, head).get("merge_base_commit") or {}).get("sha")
                if (newest and newest != base_sha
                        and self.compare(base_sha, newest).get("status") in ("ahead", "diverged")):
                    raise StaleBase(f"{branch} already contains {upstream} commit {newest[:8]}, which the new "
                                    f"commit's base {base_sha[:8]} lacks: committing would revert the changes "
                                    "in between")
            if status in ("ahead", "identical"):
                parents = [head]
            elif status != "behind":
                parents = [head, base_sha]
        head_tree = self.get_commit(head)["tree"]["sha"] if parents == [head] else None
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
        if head_tree == new_tree["sha"]:
            return head
        commit = self.mutate("POST", self.rp("/git/commits"),
                             {"message": message, "tree": new_tree["sha"], "parents": parents},
                             f"create the commit for {what}", needs_result=True)
        if head:
            self.mutate("PATCH", self.rp(f"/git/refs/heads/{branch}"), {"sha": commit["sha"], "force": False},
                        f"move branch {what} to {commit['sha'][:8]}", needs_result=True)
        else:
            self.mutate("POST", self.rp("/git/refs"), {"ref": f"refs/heads/{branch}", "sha": commit["sha"]},
                        f"create branch {what} at {commit['sha'][:8]}", needs_result=True)
        return commit["sha"]

    # --- releases -------------------------------------------------------------
    def release_by_tag(self, tag: str) -> dict | None:
        """The published release with this tag (GitHub hides drafts from this endpoint), or None."""
        try:
            return self.get(self.rp(f"/releases/tags/{urllib.parse.quote(tag)}"))
        except net.HttpError as exc:
            if exc.status == 404:
                return None
            raise

    def releases(self) -> list:
        """Releases, newest first, drafts included."""
        return self.paginate(self.rp("/releases"), max_pages=5)

    def create_release(self, tag: str, name: str, body: str, target: str) -> dict | None:
        return self.mutate("POST", self.rp("/releases"), {"tag_name": tag, "name": name, "body": body,
                                                        "target_commitish": target, "draft": True, "prerelease": True},
                           f"create draft GitHub prerelease {tag}", needs_result=True)
