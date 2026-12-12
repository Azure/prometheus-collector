"""In-memory GitHub and Azure DevOps fakes for end-to-end tests of the release train.

The fakes answer the HTTP calls of the real GitHub and Ado clients (through their request=/raw= hooks), so the
tests cover the clients' URLs, pagination and payloads as well as the conductor's state machine.
"""
from __future__ import annotations

import base64
import copy
import difflib
import hashlib
import io
import itertools
import json
import os
import re
import zipfile
from datetime import datetime, timedelta
from urllib.parse import parse_qs, unquote, urlsplit

from release_train import releasenotes
from release_train import state as state_mod
from release_train import verdict as verdict_mod
from release_train.ado import Ado
from release_train.github import GitHub
from release_train.guard import Guard
from release_train.machine import Train
from release_train.net import HttpError
from release_train.skills import SkillRunner
from release_train.tz import UTC, as_utc, iso, parse_iso
from tests.test_core import FakeClock, load_cfg

OWNER = "Azure"
REPO = "prometheus-collector"
BOT = "azure-monitor-assistant[bot]"
SKILL_PIPELINE = 9999
VERSION_PATH = "otelcollector/VERSION"
NOTES_PATH = "RELEASENOTES.md"
NOTES_SAMPLE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "releasenotes",
                            "RELEASENOTES.sample.md")
PR_TEMPLATE = (
    "[comment]: # (Note that your PR title should follow the conventional commit format)\n"
    "# PR Description\n\n"
    "# New Feature Checklist\n\n"
    "- [ ] List telemetry added about the feature.\n\n"
    "# Tests Checklist\n\n"
    "- [ ] Have new tests been added?\n"
)
_ROLE_PERMISSION = {"admin": "admin", "maintain": "write", "write": "write", "triage": "read", "read": "read"}
_IMAGE_LABELS = {"": "Linux image", "-win": "Windows image", "-targetallocator": "TA image",
                 "-cfg": "cfg sidecar image"}
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def _digest(*parts) -> str:
    h = hashlib.sha1()
    for part in parts:
        h.update(part if isinstance(part, bytes) else str(part).encode("utf-8"))
        h.update(b"\0")
    return h.hexdigest()


def _json(value):
    """Round-trip through JSON: callers get their own copy, and unserializable payloads fail loudly."""
    return None if value is None else json.loads(json.dumps(value))


def _body(body) -> dict:
    if body is None:
        return {}
    if isinstance(body, (bytes, bytearray)):
        return json.loads(bytes(body).decode("utf-8")) if body else {}
    return _json(body)


def _params(query: str) -> dict:
    return {k: v[-1] for k, v in parse_qs(query, keep_blank_values=True).items()}


def _page(items: list, params: dict) -> list:
    per = int(params.get("per_page") or 30)
    page = int(params.get("page") or 1)
    return items[(page - 1) * per: page * per]


class _GraphQLError(Exception):
    pass


class _Recorder:
    """Call log plus one-shot failure injection shared by the fakes."""

    def __init__(self):
        self.calls: list = []
        self._faults: list = []

    def fail(self, method: str, pattern: str, status: int = 500, times: int = 1):
        """Fail the next `times` calls whose unquoted URL path matches `pattern` (re.search)."""
        self._faults.append([method.upper(), re.compile(pattern), status, times])

    def _check_faults(self, method: str, path: str, url: str):
        for fault in self._faults:
            if fault[3] > 0 and fault[0] in (method, "*") and fault[1].search(path):
                fault[3] -= 1
                raise HttpError(fault[2], method, url, "injected failure")

    def called(self, method: str, pattern: str) -> list:
        rx = re.compile(pattern)
        return [c for c in self.calls if c[0] == method.upper() and rx.search(c[1])]


# --- GitHub ----------------------------------------------------------------------------------------------------
class FakeGitHub(_Recorder):
    API = "https://api.github.com"
    WEB = f"https://github.com/{OWNER}/{REPO}"

    def __init__(self, clock):
        super().__init__()
        self.clock = clock
        self.items: dict = {}  # number -> issue fields (pull requests too, with a pull_request key)
        self.pulls: dict = {}  # number -> pull-request-only fields
        self.comments: dict = {}
        self.events: dict = {}
        self.permissions: dict = {}  # login (lower case) -> role
        self.repo_labels: dict = {}
        self.reactions: list = []
        self.review_requests: dict = {}
        self.pinned: list = []
        self.alerts: list = []
        self.releases: dict = {}
        self.blobs: dict = {}
        self.trees: dict = {}  # sha -> {path: (mode, blob sha)}
        self.subtrees: dict = {}  # synthetic sha -> (root tree sha, directory)
        self.commits: dict = {}
        self.refs: dict = {}
        self._numbers = itertools.count(1900)
        self._comment_ids = itertools.count(9000001)
        self._seq = itertools.count(1)

    def now(self) -> str:
        return iso(self.clock())

    # --- git objects ----------------------------------------------------------------------------------------
    def put_blob(self, content) -> str:
        data = content.encode("utf-8") if isinstance(content, str) else bytes(content)
        sha = _digest("blob", data)
        self.blobs[sha] = data
        return sha

    def put_tree(self, files: dict) -> str:
        sha = _digest("tree", json.dumps(sorted(files.items())))
        self.trees[sha] = dict(files)
        return sha

    def put_commit(self, tree: str, parents: list, message: str, date: str | None = None) -> str:
        sha = _digest("commit", next(self._seq), tree, message)
        self.commits[sha] = {"tree": tree, "parents": list(parents), "message": message, "date": date or self.now()}
        return sha

    def resolve(self, ref: str | None) -> str | None:
        if not ref:
            return None
        if ref.startswith("refs/heads/"):
            ref = ref[len("refs/heads/"):]
        if ref in self.refs:
            return self.refs[ref]
        return ref if ref in self.commits else None

    def files_at(self, ref: str) -> dict:
        sha = self.resolve(ref)
        return dict(self.trees[self.commits[sha]["tree"]]) if sha else {}

    def read_bytes(self, ref: str, path: str) -> bytes | None:
        entry = self.files_at(ref).get(path)
        return self.blobs[entry[1]] if entry else None

    def read(self, ref: str, path: str) -> str | None:
        data = self.read_bytes(ref, path)
        return None if data is None else data.decode("utf-8")

    def commit_on(self, branch: str, changes: dict, message: str, deletions=(), base: str | None = None,
                  date: datetime | None = None) -> str:
        """Commit `changes` (path -> text) on `branch`; a new branch starts from `base`."""
        parent = self.resolve(branch) or self.resolve(base)
        files = dict(self.trees[self.commits[parent]["tree"]]) if parent else {}
        for path, content in changes.items():
            mode = files[path][0] if path in files else "100644"
            files[path] = (mode, self.put_blob(content))
        for path in deletions:
            files.pop(path, None)
        sha = self.put_commit(self.put_tree(files), [parent] if parent else [], message, iso(date) if date else None)
        self.refs[branch] = sha
        return sha

    def push_main(self, changes: dict | None = None, message: str = "fix: an unrelated change") -> str:
        return self.commit_on("main", changes or {f"docs/change-{next(self._seq)}.md": "change\n"}, message)

    def seed(self, version: str = "7.6.0", notes: str | None = None, released: datetime | None = None):
        """main: the previous release commit, then one more change (so the next cycle isn't a no-op)."""
        if notes is None:
            with open(NOTES_SAMPLE, encoding="utf-8", newline="") as fh:
                notes = fh.read()
        when = released or (self.clock() - timedelta(days=28))
        self.commit_on("main", {
            VERSION_PATH: f"{version}\n",
            NOTES_PATH: notes,
            ".github/pull_request_template.md": PR_TEMPLATE,
            "otelcollector/scripts/setup.sh": "#!/bin/bash\necho setup\n",
        }, f"chore: release {version}", date=when)
        self.commit_on("main", {"README.md": "a change since the last release\n"},
                       "fix: a change since the last release (#1899)", date=when + timedelta(days=1))

    def first_parents(self, sha: str | None):
        while sha:
            yield sha
            parents = self.commits[sha]["parents"]
            sha = parents[0] if parents else None

    def ancestors(self, sha: str | None) -> set:
        seen, todo = set(), [sha]
        while todo:
            cur = todo.pop()
            if cur and cur not in seen:
                seen.add(cur)
                todo.extend(self.commits[cur]["parents"])
        return seen

    def merge_base(self, a: str, b: str) -> str | None:
        anc = self.ancestors(self.resolve(b))
        for sha in self.first_parents(self.resolve(a)):
            if sha in anc:
                return sha
        return None

    def changed(self, base_sha: str | None, head_sha: str) -> tuple:
        old = self.trees[self.commits[base_sha]["tree"]] if base_sha else {}
        new = self.trees[self.commits[head_sha]["tree"]]
        return {p: v for p, v in new.items() if old.get(p) != v}, [p for p in old if p not in new]

    # --- issues, labels, comments ---------------------------------------------------------------------------
    def _new_item(self, title: str, body: str, user: str, user_type: str, labels, is_pr: bool,
                  created: datetime | None = None) -> dict:
        n = next(self._numbers)
        when = iso(created) if created else self.now()
        item = {
            "number": n, "id": n, "node_id": f"{'PR' if is_pr else 'I'}_{n}", "title": title, "body": body,
            "state": "open", "state_reason": None, "locked": False, "labels": [], "assignees": [],
            "user": {"login": user, "type": user_type}, "comments": 0,
            "created_at": when, "updated_at": when, "closed_at": None,
            "html_url": f"{self.WEB}/{'pull' if is_pr else 'issues'}/{n}",
            "url": f"{self.API}/repos/{OWNER}/{REPO}/issues/{n}",
        }
        if is_pr:
            item["pull_request"] = {"url": f"{self.API}/repos/{OWNER}/{REPO}/pulls/{n}", "html_url": item["html_url"]}
        self.items[n] = item
        self.events[n] = []
        for name in labels or []:
            self._add_label(n, name, user, user_type)
        return item

    def _add_label(self, n: int, name: str, actor: str = BOT, actor_type: str = "Bot") -> bool:
        item = self.items[n]
        if any(label["name"] == name for label in item["labels"]):
            return False
        color = (self.repo_labels.get(name) or {}).get("color", "ededed")
        item["labels"].append({"name": name, "color": color})
        self.events[n].append({"id": next(self._seq), "event": "labeled", "label": {"name": name},
                               "actor": {"login": actor, "type": actor_type}, "created_at": self.now()})
        item["updated_at"] = self.now()
        return True

    def _remove_label(self, n: int, name: str, actor: str = BOT, actor_type: str = "Bot") -> bool:
        item = self.items[n]
        kept = [label for label in item["labels"] if label["name"] != name]
        if len(kept) == len(item["labels"]):
            return False
        item["labels"] = kept
        self.events[n].append({"id": next(self._seq), "event": "unlabeled", "label": {"name": name},
                               "actor": {"login": actor, "type": actor_type}, "created_at": self.now()})
        item["updated_at"] = self.now()
        return True

    def add_issue(self, title: str, body: str = "", labels=(), user: str = "alice", user_type: str = "User") -> int:
        return self._new_item(title, body, user, user_type, list(labels), False)["number"]

    def human_label(self, n: int, label: str, login: str = "alice", remove: bool = False) -> bool:
        if remove:
            return self._remove_label(n, label, login, "User")
        return self._add_label(n, label, login, "User")

    def add_comment(self, n: int, body: str, login: str = "alice", user_type: str = "User") -> dict:
        item = self.items[n]
        cid = next(self._comment_ids)
        when = self.now()
        comment = {
            "id": cid, "node_id": f"IC_{cid}", "body": body, "user": {"login": login, "type": user_type},
            "created_at": when, "updated_at": when, "html_url": f"{item['html_url']}#issuecomment-{cid}",
            "issue_url": item["url"], "author_association": "MEMBER",
        }
        self.comments[cid] = comment
        item["comments"] += 1
        item["updated_at"] = when
        return comment

    def comments_on(self, n: int, login: str | None = None) -> list:
        suffix = f"/issues/{n}"
        return [c for c in self._sorted_comments()
                if c["issue_url"].endswith(suffix) and (login is None or c["user"]["login"] == login)]

    def _sorted_comments(self) -> list:
        return sorted(self.comments.values(), key=lambda c: (c["updated_at"], c["id"]))

    def _patch_issue(self, item: dict, data: dict):
        n = item["number"]
        for key in ("title", "body", "state_reason"):
            if key in data:
                item[key] = data[key]
        if "labels" in data:
            wanted = [x if isinstance(x, str) else x["name"] for x in data["labels"]]
            for label in [label["name"] for label in item["labels"] if label["name"] not in wanted]:
                self._remove_label(n, label)
            for label in wanted:
                self._add_label(n, label)
        if "assignees" in data:
            item["assignees"] = [{"login": a} for a in data["assignees"]]
        if "state" in data and data["state"] != item["state"]:
            item["state"] = data["state"]
            item["closed_at"] = self.now() if data["state"] == "closed" else None
            if data["state"] == "open":
                item["state_reason"] = data.get("state_reason") or "reopened"
            else:
                item["state_reason"] = data.get("state_reason") or "completed"
        item["updated_at"] = self.now()

    def _list_issues(self, params: dict) -> list:
        state = params.get("state") or "open"
        wanted = [x for x in (params.get("labels") or "").split(",") if x]
        since = parse_iso(params.get("since"))
        rows = []
        for item in self.items.values():
            if state != "all" and item["state"] != state:
                continue
            names = {label["name"] for label in item["labels"]}
            if any(x not in names for x in wanted):
                continue
            if since and parse_iso(item["updated_at"]) < since:
                continue
            rows.append(item)
        key = "updated_at" if params.get("sort") == "updated" else "created_at"
        rows.sort(key=lambda i: (i[key], i["number"]), reverse=(params.get("direction") or "desc") == "desc")
        return rows

    # --- pull requests --------------------------------------------------------------------------------------
    def add_pr(self, title: str, head: str | None = None, base: str = "main", author: str = "alice",
               author_type: str = "User", files: dict | None = None, body: str = "", labels=(),
               draft: bool = False, review: str | None = "REVIEW_REQUIRED", checks: str | None = "SUCCESS",
               mergeable: str = "MERGEABLE", assignees=(), created: datetime | None = None) -> int:
        head = head or f"feature/pr-{next(self._seq)}"
        if head not in self.refs:
            self.commit_on(head, files or {f"docs/{head.replace('/', '-')}.md": "change\n"}, title, base=base)
        item = self._new_item(title, body, author, author_type, list(labels), True, created)
        item["assignees"] = [{"login": a} for a in assignees]
        self.pulls[item["number"]] = {
            "head": head, "base": base, "draft": draft, "merged": False, "merged_at": None,
            "merge_commit_sha": None, "merged_by": None, "review": review, "checks": checks,
            "mergeable": mergeable, "auto_merge": None, "head_sha": self.refs[head],
        }
        return item["number"]

    def head_sha(self, n: int) -> str:
        pr = self.pulls[n]
        return pr["head_sha"] if pr["merged"] else self.refs.get(pr["head"], pr["head_sha"])

    def approve(self, n: int, checks: str = "SUCCESS"):
        self.pulls[n].update(review="APPROVED", checks=checks)

    def merge_pr(self, n: int, by: str = "bob") -> str:
        """Squash-merge like the repo does: one commit on the base with the PR's changes."""
        item, pr = self.items[n], self.pulls[n]
        if item["state"] != "open" or pr["merged"]:
            raise AssertionError(f"PR #{n} is not open")
        head = self.refs.get(pr["head"], pr["head_sha"])
        changes, deletions = self.changed(self.merge_base(head, pr["base"]), head)
        base = self.refs[pr["base"]]
        files = dict(self.trees[self.commits[base]["tree"]])
        files.update(changes)
        for path in deletions:
            files.pop(path, None)
        sha = self.put_commit(self.put_tree(files), [base], f"{item['title']} (#{n})")
        self.refs[pr["base"]] = sha
        pr.update(merged=True, merged_at=self.now(), merge_commit_sha=sha, merged_by=by, head_sha=head)
        item.update(state="closed", state_reason="completed", closed_at=self.now(), updated_at=self.now())
        return sha

    def close_pr(self, n: int):
        self.items[n].update(state="closed", closed_at=self.now(), updated_at=self.now())

    def pr_files(self, n: int) -> list:
        pr = self.pulls[n]
        head = self.head_sha(n)
        changes, deletions = self.changed(self.merge_base(head, pr["base"]), head)
        return sorted(set(changes) | set(deletions))

    def _pull_view(self, n: int) -> dict:
        item, pr = self.items[n], self.pulls[n]
        return {
            "number": n, "id": n, "node_id": item["node_id"], "html_url": item["html_url"],
            "url": item["pull_request"]["url"], "title": item["title"], "body": item["body"],
            "state": item["state"], "draft": pr["draft"], "merged": pr["merged"], "merged_at": pr["merged_at"],
            "merge_commit_sha": pr["merge_commit_sha"],
            "mergeable": None if pr["mergeable"] == "UNKNOWN" else pr["mergeable"] == "MERGEABLE",
            "head": {"ref": pr["head"], "sha": self.head_sha(n), "label": f"{OWNER}:{pr['head']}"},
            "base": {"ref": pr["base"], "sha": self.refs.get(pr["base"]), "label": f"{OWNER}:{pr['base']}"},
            "user": item["user"], "labels": item["labels"], "assignees": item["assignees"],
            "created_at": item["created_at"], "updated_at": item["updated_at"], "closed_at": item["closed_at"],
            "auto_merge": pr["auto_merge"],
        }

    def _list_pulls(self, params: dict) -> list:
        state = params.get("state") or "open"
        rows = []
        for n in sorted(self.pulls, reverse=True):
            item, pr = self.items[n], self.pulls[n]
            if state != "all" and item["state"] != state:
                continue
            if params.get("head") and params["head"] != f"{OWNER}:{pr['head']}":
                continue
            if params.get("base") and params["base"] != pr["base"]:
                continue
            rows.append(self._pull_view(n))
        return rows

    def _create_pull(self, data: dict, url: str) -> dict:
        head = data["head"].split(":", 1)[-1]
        base = data.get("base") or "main"
        if head not in self.refs or base not in self.refs:
            raise HttpError(422, "POST", url, f"head {head} or base {base} doesn't exist")
        for n, pr in self.pulls.items():
            if pr["head"] == head and pr["base"] == base and self.items[n]["state"] == "open":
                raise HttpError(422, "POST", url, f"A pull request already exists for {OWNER}:{head}.")
        if self.refs[head] == self.merge_base(head, base):
            raise HttpError(422, "POST", url, f"No commits between {base} and {head}")
        item = self._new_item(data["title"], data.get("body") or "", BOT, "Bot", [], True)
        n = item["number"]
        self.pulls[n] = {
            "head": head, "base": base, "draft": bool(data.get("draft")), "merged": False, "merged_at": None,
            "merge_commit_sha": None, "merged_by": None, "review": "REVIEW_REQUIRED", "checks": "PENDING",
            "mergeable": "MERGEABLE", "auto_merge": None, "head_sha": self.refs[head],
        }
        return self._pull_view(n)

    def _patch_pull(self, n: int, data: dict):
        item, pr = self.items[n], self.pulls[n]
        for key in ("title", "body"):
            if key in data:
                item[key] = data[key]
        if "base" in data:
            pr["base"] = data["base"]
        if "state" in data and data["state"] != item["state"]:
            if pr["merged"]:
                raise AssertionError(f"PR #{n} is merged")
            item["state"] = data["state"]
            item["closed_at"] = self.now() if data["state"] == "closed" else None
        item["updated_at"] = self.now()

    # --- GraphQL ---------------------------------------------------------------------------------------------
    @staticmethod
    def _graphql_login(user: dict) -> str:
        login = user["login"]
        return login[: -len("[bot]")] if login.endswith("[bot]") else login

    def _pr_node(self, n: int) -> dict:
        item, pr = self.items[n], self.pulls[n]
        files = self.pr_files(n)
        rollup = {"state": pr["checks"]} if pr["checks"] else None
        return {
            "id": item["node_id"], "number": n, "title": item["title"], "body": item["body"],
            "url": item["html_url"], "isDraft": pr["draft"], "createdAt": item["created_at"],
            "author": {"login": self._graphql_login(item["user"]),
                       "__typename": "Bot" if item["user"]["type"] == "Bot" else "User"},
            "headRefName": pr["head"], "baseRefName": pr["base"],
            "labels": {"nodes": [{"name": label["name"]} for label in item["labels"]]},
            "assignees": {"nodes": [{"login": a["login"]} for a in item["assignees"]]},
            "reviewDecision": pr["review"], "mergeable": pr["mergeable"], "autoMergeRequest": pr["auto_merge"],
            "files": {"totalCount": len(files), "nodes": [{"path": p} for p in files]},
            "headRefOid": self.head_sha(n),
            "commits": {"nodes": [{"commit": {"statusCheckRollup": rollup}}]},
        }

    def _pr_status(self, n: int) -> dict:
        node, pr = self._pr_node(n), self.pulls[n]
        if pr["mergeable"] == "CONFLICTING":
            merge_state = "DIRTY"
        elif pr["draft"]:
            merge_state = "DRAFT"
        elif pr["review"] not in (None, "APPROVED"):
            merge_state = "BLOCKED"
        elif pr["checks"] not in (None, "SUCCESS"):
            merge_state = "UNSTABLE"
        else:
            merge_state = "CLEAN"
        out = {k: node[k] for k in ("number", "isDraft", "reviewDecision", "mergeable", "autoMergeRequest",
                                    "commits")}
        out["state"] = "MERGED" if pr["merged"] else self.items[n]["state"].upper()
        out["mergeStateStatus"] = merge_state
        return out

    def _pr_connection(self, variables: dict) -> dict:
        base = variables.get("b")
        numbers = [n for n in sorted(self.pulls) if self.items[n]["state"] == "open" and self.pulls[n]["base"] == base]
        first = int(variables.get("n") or 50)
        start = int(variables.get("c") or 0)
        page = numbers[start:start + first]
        end = start + len(page)
        return {"pageInfo": {"hasNextPage": end < len(numbers), "endCursor": str(end) if page else None},
                "nodes": [self._pr_node(n) for n in page]}

    def _number_for_node(self, node_id) -> int:
        m = re.fullmatch(r"(?:PR|I)_(\d+)", str(node_id or ""))
        if not m or int(m.group(1)) not in self.items:
            raise _GraphQLError(f"Could not resolve to a node with the global id of '{node_id}'")
        return int(m.group(1))

    def _graphql(self, data: dict) -> dict:
        query = data.get("query") or ""
        variables = data.get("variables") or {}
        if "pinIssue" in query:
            n = self._number_for_node(variables.get("id"))
            if n not in self.pinned:
                self.pinned.append(n)
            return {"pinIssue": {"issue": {"number": n}}}
        if "enablePullRequestAutoMerge" in query:
            n = self._number_for_node(variables.get("id"))
            if n not in self.pulls or self.items[n]["state"] != "open":
                raise _GraphQLError("Pull request is not open")
            self.pulls[n]["auto_merge"] = {"enabledAt": self.now(), "mergeMethod": "SQUASH"}
            return {"enablePullRequestAutoMerge": {"pullRequest": {"number": n}}}
        if "markPullRequestReadyForReview" in query:
            n = self._number_for_node(variables.get("id"))
            self.pulls[n]["draft"] = False
            return {"markPullRequestReadyForReview": {"pullRequest": {"number": n, "isDraft": False}}}
        if "pullRequests(" in query:
            return {"repository": {"pullRequests": self._pr_connection(variables)}}
        aliases = re.findall(r"(\w+)\s*:\s*pullRequest\(\s*number\s*:\s*(\d+)\s*\)", query)
        if aliases:
            return {"repository": {alias: (self._pr_status(int(num)) if int(num) in self.pulls else None)
                                   for alias, num in aliases}}
        raise AssertionError(f"unexpected GraphQL query: {query[:300]}")

    # --- transport ---------------------------------------------------------------------------------------------
    def request(self, method: str, url: str, headers: dict | None = None, body=None, **kwargs):
        method = method.upper()
        parts = urlsplit(url)
        params = _params(parts.query)
        data = _body(body)
        path = unquote(parts.path)
        self.calls.append((method, path, params, data))
        self._check_faults(method, path, url)
        if path == "/graphql":
            try:
                return _json({"data": self._graphql(data)})
            except _GraphQLError as exc:
                return {"data": None, "errors": [{"message": str(exc)}]}
        prefix = f"/repos/{OWNER}/{REPO}"
        if not path.startswith(prefix):
            raise AssertionError(f"unexpected GitHub URL {url}")
        return _json(self._route(method, path[len(prefix):] or "/", params, data, url))

    def raw(self, method: str, url: str, headers: dict | None = None, body=None, **kwargs):
        method = method.upper()
        parts = urlsplit(url)
        params = _params(parts.query)
        path = unquote(parts.path)
        self.calls.append((method, path, params, None))
        self._check_faults(method, path, url)
        prefix = f"/repos/{OWNER}/{REPO}/contents/"
        if method == "GET" and path.startswith(prefix):
            data = self.read_bytes(params.get("ref") or "main", path[len(prefix):])
            if data is None:
                raise HttpError(404, method, url, '{"message":"Not Found"}')
            return 200, {"Content-Type": "application/octet-stream"}, data
        raise AssertionError(f"unexpected raw GitHub call {method} {url}")

    def _missing(self, method: str, url: str):
        return HttpError(404, method, url, '{"message":"Not Found"}')

    def _item(self, n: int, method: str, url: str) -> dict:
        if n not in self.items:
            raise self._missing(method, url)
        return self.items[n]

    def _commit_summary(self, sha: str) -> dict:
        c = self.commits[sha]
        return {"sha": sha, "commit": {"message": c["message"], "committer": {"date": c["date"]},
                                       "author": {"date": c["date"]}, "tree": {"sha": c["tree"]}},
                "parents": [{"sha": p} for p in c["parents"]]}

    def _tree_listing(self, root: str, prefix: str) -> list:
        lead = prefix + "/" if prefix else ""
        entries, dirs = [], set()
        for path, (mode, sha) in sorted(self.trees[root].items()):
            if not path.startswith(lead):
                continue
            rest = path[len(lead):]
            if "/" in rest:
                name = rest.split("/", 1)[0]
                if name not in dirs:
                    dirs.add(name)
                    sub = _digest("subtree", root, lead + name)
                    self.subtrees[sub] = (root, lead + name)
                    entries.append({"path": name, "mode": "040000", "type": "tree", "sha": sub})
            else:
                entries.append({"path": rest, "mode": mode, "type": "blob", "sha": sha})
        return entries

    def _route(self, method: str, rel: str, params: dict, data: dict, url: str):
        def match(pattern):
            return re.fullmatch(pattern, rel)

        # issues and comments
        if rel == "/issues" and method == "GET":
            return _page(self._list_issues(params), params)
        if rel == "/issues" and method == "POST":
            return self._new_item(data["title"], data.get("body") or "", BOT, "Bot", data.get("labels") or [], False)
        if rel == "/issues/comments" and method == "GET":
            since = parse_iso(params.get("since"))
            rows = [c for c in self._sorted_comments() if not since or parse_iso(c["updated_at"]) >= since]
            if params.get("direction") == "desc":
                rows.reverse()
            return _page(rows, params)
        m = match(r"/issues/comments/(\d+)/reactions")
        if m and method == "POST":
            if int(m.group(1)) not in self.comments:
                raise self._missing(method, url)
            self.reactions.append((int(m.group(1)), data.get("content")))
            return {"id": next(self._seq), "content": data.get("content")}
        m = match(r"/issues/comments/(\d+)")
        if m and method in ("GET", "PATCH"):
            comment = self.comments.get(int(m.group(1)))
            if comment is None:
                raise self._missing(method, url)
            if method == "PATCH":
                comment.update(body=data.get("body", comment["body"]), updated_at=self.now())
            return comment
        m = match(r"/issues/(\d+)")
        if m and method in ("GET", "PATCH"):
            item = self._item(int(m.group(1)), method, url)
            if method == "PATCH":
                self._patch_issue(item, data)
            return item
        m = match(r"/issues/(\d+)/events")
        if m and method == "GET":
            self._item(int(m.group(1)), method, url)
            return _page(self.events[int(m.group(1))], params)
        m = match(r"/issues/(\d+)/comments")
        if m and method in ("GET", "POST"):
            n = int(m.group(1))
            self._item(n, method, url)
            if method == "POST":
                return self.add_comment(n, data["body"], BOT, "Bot")
            return _page(self.comments_on(n), params)
        m = match(r"/issues/(\d+)/labels")
        if m and method == "POST":
            n = int(m.group(1))
            self._item(n, method, url)
            for name in data.get("labels") or []:
                self._add_label(n, name)
            return self.items[n]["labels"]
        m = match(r"/issues/(\d+)/labels/(.+)")
        if m and method == "DELETE":
            n = int(m.group(1))
            self._item(n, method, url)
            if not self._remove_label(n, m.group(2)):
                raise HttpError(404, method, url, '{"message":"Label does not exist"}')
            return self.items[n]["labels"]

        # permissions and labels
        m = match(r"/collaborators/([^/]+)/permission")
        if m and method == "GET":
            role = self.permissions.get(m.group(1).lower())
            if role is None:
                raise HttpError(404, method, url, '{"message":"is not a user"}')
            return {"permission": _ROLE_PERMISSION.get(role, role), "role_name": role,
                    "user": {"login": m.group(1)}}
        m = match(r"/labels/(.+)")
        if m and method == "GET":
            if m.group(1) not in self.repo_labels:
                raise self._missing(method, url)
            return self.repo_labels[m.group(1)]
        if rel == "/labels" and method == "POST":
            if data["name"] in self.repo_labels:
                raise HttpError(422, method, url, '{"message":"Validation Failed","errors":[{"code":"already_exists"}]}')
            self.repo_labels[data["name"]] = {"name": data["name"], "color": data.get("color", "ededed"),
                                              "description": data.get("description", "")}
            return self.repo_labels[data["name"]]

        # pull requests
        if rel == "/pulls" and method == "GET":
            return _page(self._list_pulls(params), params)
        if rel == "/pulls" and method == "POST":
            return self._create_pull(data, url)
        m = match(r"/pulls/(\d+)")
        if m and method in ("GET", "PATCH"):
            n = int(m.group(1))
            if n not in self.pulls:
                raise self._missing(method, url)
            if method == "PATCH":
                self._patch_pull(n, data)
            return self._pull_view(n)
        m = match(r"/pulls/(\d+)/requested_reviewers")
        if m and method == "POST":
            n = int(m.group(1))
            if n not in self.pulls:
                raise self._missing(method, url)
            self.review_requests.setdefault(n, []).append(data)
            return self._pull_view(n)

        # git data
        m = match(r"/git/ref/heads/(.+)")
        if m and method == "GET":
            sha = self.refs.get(m.group(1))
            if not sha:
                raise self._missing(method, url)
            return {"ref": f"refs/heads/{m.group(1)}", "object": {"sha": sha, "type": "commit"}}
        m = match(r"/git/commits/([0-9a-f]{40})")
        if m and method == "GET":
            sha = m.group(1)
            if sha not in self.commits:
                raise self._missing(method, url)
            c = self.commits[sha]
            return {"sha": sha, "tree": {"sha": c["tree"]}, "message": c["message"],
                    "parents": [{"sha": p} for p in c["parents"]],
                    "committer": {"date": c["date"]}, "author": {"date": c["date"]}}
        if rel == "/git/blobs" and method == "POST":
            content = data["content"]
            raw = base64.b64decode(content) if data.get("encoding") == "base64" else content.encode("utf-8")
            return {"sha": self.put_blob(raw)}
        if rel == "/git/trees" and method == "POST":
            base_tree = data.get("base_tree")
            if base_tree and base_tree not in self.trees:
                raise HttpError(422, method, url, '{"message":"base_tree is invalid"}')
            files = dict(self.trees.get(base_tree) or {})
            for entry in data.get("tree") or []:
                if entry.get("type", "blob") != "blob":
                    raise AssertionError(f"unsupported tree entry {entry}")
                path = entry["path"]
                if "content" in entry:
                    files[path] = (entry.get("mode", "100644"), self.put_blob(entry["content"]))
                elif entry.get("sha") is None:
                    files.pop(path, None)
                elif entry["sha"] not in self.blobs:
                    raise HttpError(422, method, url, '{"message":"tree.sha is not a valid blob"}')
                else:
                    files[path] = (entry.get("mode", "100644"), entry["sha"])
            return {"sha": self.put_tree(files)}
        m = match(r"/git/trees/(.+)")
        if m and method == "GET":
            sha = m.group(1)
            if sha in self.trees:
                root, prefix = sha, ""
            elif sha in self.subtrees:
                root, prefix = self.subtrees[sha]
            else:
                raise self._missing(method, url)
            return {"sha": sha, "tree": self._tree_listing(root, prefix), "truncated": False}
        if rel == "/git/commits" and method == "POST":
            if data["tree"] not in self.trees or any(p not in self.commits for p in data.get("parents") or []):
                raise HttpError(422, method, url, '{"message":"tree or parent is invalid"}')
            sha = self.put_commit(data["tree"], data.get("parents") or [], data["message"])
            return {"sha": sha, "tree": {"sha": data["tree"]}, "message": data["message"],
                    "parents": [{"sha": p} for p in data.get("parents") or []]}
        m = match(r"/git/refs/heads/(.+)")
        if m and method == "PATCH":
            branch, new = m.group(1), data["sha"]
            if branch not in self.refs:
                raise HttpError(422, method, url, '{"message":"Reference does not exist"}')
            if new not in self.commits:
                raise HttpError(422, method, url, '{"message":"Object does not exist"}')
            if not data.get("force") and self.refs[branch] not in self.ancestors(new):
                raise HttpError(422, method, url, '{"message":"Update is not a fast forward"}')
            self.refs[branch] = new
            return {"ref": f"refs/heads/{branch}", "object": {"sha": new, "type": "commit"}}
        if rel == "/git/refs" and method == "POST":
            ref, sha = data["ref"], data["sha"]
            if not ref.startswith("refs/heads/"):
                raise AssertionError(f"unexpected ref {ref}")
            if ref[len("refs/heads/"):] in self.refs:
                raise HttpError(422, method, url, '{"message":"Reference already exists"}')
            if sha not in self.commits:
                raise HttpError(422, method, url, '{"message":"Object does not exist"}')
            self.refs[ref[len("refs/heads/"):]] = sha
            return {"ref": ref, "object": {"sha": sha, "type": "commit"}}

        # history
        if rel == "/commits" and method == "GET":
            start = self.resolve(params.get("sha") or "main")
            if not start:
                raise self._missing(method, url)
            path = params.get("path")
            rows = []
            for sha in self.first_parents(start):
                if path:
                    parents = self.commits[sha]["parents"]
                    mine = self.trees[self.commits[sha]["tree"]].get(path)
                    theirs = self.trees[self.commits[parents[0]]["tree"]].get(path) if parents else None
                    if mine == theirs:
                        continue
                rows.append(self._commit_summary(sha))
            return _page(rows, params)
        m = match(r"/commits/([0-9a-f]{40})/pulls")
        if m and method == "GET":
            sha = m.group(1)
            return [self._pull_view(n) for n, pr in sorted(self.pulls.items())
                    if sha in (pr["merge_commit_sha"], self.head_sha(n))]
        m = match(r"/compare/(.+?)\.\.\.(.+)")
        if m and method == "GET":
            base, head = self.resolve(m.group(1)), self.resolve(m.group(2))
            if not base or not head:
                raise self._missing(method, url)
            if base == head:
                return {"status": "identical", "ahead_by": 0, "behind_by": 0, "total_commits": 0, "commits": []}
            mb = self.merge_base(head, base)
            ahead = list(itertools.takewhile(lambda s: s != mb, self.first_parents(head)))
            behind = list(itertools.takewhile(lambda s: s != mb, self.first_parents(base)))
            status = "ahead" if not behind else "behind" if not ahead else "diverged"
            return {"status": status, "ahead_by": len(ahead), "behind_by": len(behind),
                    "total_commits": len(ahead), "commits": [self._commit_summary(s) for s in reversed(ahead)]}

        # misc
        if rel == "/dependabot/alerts" and method == "GET":
            state = params.get("state") or "open"
            return _page([a for a in self.alerts if a.get("state", "open") == state], params)
        m = match(r"/releases/tags/(.+)")
        if m and method == "GET":
            if m.group(1) not in self.releases:
                raise self._missing(method, url)
            return self.releases[m.group(1)]
        if rel == "/releases" and method == "POST":
            rid = next(self._seq)
            release = dict(data, id=rid, html_url=f"{self.WEB}/releases/tag/{data['tag_name']}",
                           upload_url=f"https://uploads.github.com/repos/{OWNER}/{REPO}/releases/{rid}/assets{{?name,label}}",
                           assets=[])
            self.releases[data["tag_name"]] = release
            return release
        raise AssertionError(f"unexpected GitHub call {method} {rel}")


# --- Azure DevOps -------------------------------------------------------------------------------------------------
class Timeline:
    """Builds timeline records with the parent chains real runs have:
    Stage <- Phase <- Job <- Task, and Stage <- Checkpoint <- Checkpoint.Approval."""

    def __init__(self):
        self.records: list = []
        self._ids = itertools.count(1)
        self._phases: dict = {}

    def _add(self, rtype: str, identifier, name: str, parent: dict | None, state: str = "completed",
             result: str | None = "succeeded", start: datetime | None = None, finish: datetime | None = None,
             attempt: int = 1) -> dict:
        done = state == "completed"
        rec = {
            "id": f"00000000-0000-0000-0000-{next(self._ids):012d}",
            "parentId": parent["id"] if parent else None,
            "type": rtype, "identifier": identifier, "name": name, "state": state,
            "result": result if done else None,
            "startTime": iso(start) if start and state != "pending" else None,
            "finishTime": iso(finish or start) if done and (finish or start) else None,
            "attempt": attempt, "issues": [],
        }
        self.records.append(rec)
        return rec

    def stage(self, identifier: str, state: str = "completed", result: str | None = "succeeded",
              start: datetime | None = None, finish: datetime | None = None, attempt: int = 1) -> dict:
        return self._add("Stage", identifier, identifier, None, state, result, start, finish, attempt)

    def job(self, identifier: str, stage: dict, state: str = "completed", result: str | None = "succeeded",
            start: datetime | None = None, finish: datetime | None = None, name: str | None = None,
            attempt: int = 1) -> dict:
        phase_id = identifier.rsplit(".", 1)[0]
        phase = self._phases.get((stage["id"], phase_id))
        if phase is None:
            phase = self._phases[(stage["id"], phase_id)] = self._add(
                "Phase", phase_id, phase_id.rsplit(".", 1)[-1], stage, state, result, start, finish, attempt)
        return self._add("Job", identifier, name or identifier.rsplit(".", 1)[-1], phase, state, result, start,
                         finish, attempt)

    def task(self, name: str, job: dict, state: str = "completed", result: str | None = "succeeded",
             start: datetime | None = None, finish: datetime | None = None) -> dict:
        return self._add("Task", None, name, job, state, result, start, finish)

    def env_approval(self, stage: dict, approved: bool = False, at: datetime | None = None,
                     approved_at: datetime | None = None) -> dict:
        """An ADO environment approval (e.g. Prometheus-Manual-Approval) on a stage."""
        state, result = ("completed", "succeeded") if approved else ("inProgress", None)
        checkpoint = self._add("Checkpoint", "Checkpoint", "Checkpoint", stage, state, result, at, approved_at)
        rec = self._add("Checkpoint.Approval", None, "Checkpoint.Approval", checkpoint, state, result, at,
                        approved_at)
        rec["identifier"] = rec["id"]
        return rec

    def ev2_approval(self, stage: dict, approved: bool = False, at: datetime | None = None,
                     approved_at: datetime | None = None) -> dict:
        """An EV2 Approval Service wait: the stage's approval job runs until someone approves."""
        state, result = ("completed", "succeeded") if approved else ("inProgress", None)
        job = self.job(f"{stage['identifier']}.approval.__default", stage, state, result, at, approved_at,
                       name="Approval")
        self.task("Waiting for Approval", job, state, result, at, approved_at)
        if approved:
            self.task("Request Approved", job, "completed", "succeeded", approved_at or at, approved_at or at)
        return job


class FakeAdo(_Recorder):
    BASE = "https://dev.azure.com/github-private/azure"
    PREFIX = "/github-private/azure/_apis/"

    def __init__(self, clock, git: FakeGitHub | None = None, alias: str = "_Azureprometheus-collector"):
        super().__init__()
        self.clock = clock
        self.git = git
        self.alias = alias
        self.builds: dict = {}
        self.timelines: dict = {}
        self.artifacts: dict = {}  # (build id, artifact name) -> {relative path: bytes or text}
        self.pins: dict = {}  # build id -> resources.pipelines of the run
        self.queued: list = []
        self.cancelled: list = []
        self._ids = itertools.count(136001)

    # --- test helpers ------------------------------------------------------------------------------------------
    def add_build(self, pipeline: int, number: str | None = None, branch: str = "refs/heads/main",
                  sha: str | None = None, reason: str = "individualCI", status: str = "inProgress",
                  result: str | None = None, queued: datetime | None = None, params: dict | None = None,
                  pin: int | None = None, requested_for: str = "Jane Doe") -> dict:
        bid = next(self._ids)
        when = iso(queued or self.clock())
        build = {
            "id": bid, "buildNumber": number or f"{as_utc(parse_iso(when)):%Y%m%d}.{bid % 100}",
            "status": status, "result": None, "definition": {"id": int(pipeline), "name": f"pipeline-{pipeline}"},
            "sourceBranch": branch, "sourceVersion": sha or "0" * 40, "queueTime": when,
            "startTime": when if status != "notStarted" else None, "finishTime": None, "reason": reason,
            "templateParameters": dict(params or {}), "requestedFor": {"displayName": requested_for},
            "_links": {"web": {"href": f"{self.BASE}/_build/results?buildId={bid}"}},
        }
        if status == "completed":
            build.update(result=result or "succeeded", finishTime=when)
        self.builds[bid] = build
        if pin is not None:
            self.pin(bid, pin)
        return build

    def pin(self, build_id: int, run_id: int, alias: str | None = None):
        """Record the run's pipeline resource the way the Runs API reports it (pipeline.id is the 440 run id)."""
        source = self.builds.get(int(run_id))
        self.pins[int(build_id)] = {alias or self.alias: {
            "pipeline": {"id": int(run_id), "name": "Azure.prometheus-collector"},
            "version": source["buildNumber"] if source else str(run_id),
        }}

    def start(self, build_id: int, when: datetime | None = None):
        build = self.builds[build_id]
        build["status"] = "inProgress"
        build["startTime"] = build["startTime"] or iso(when or self.clock())

    def complete(self, build_id: int, result: str = "succeeded", when: datetime | None = None):
        build = self.builds[build_id]
        build.update(status="completed", result=result, finishTime=iso(when or self.clock()))
        build["startTime"] = build["startTime"] or build["queueTime"]

    def set_timeline(self, build_id: int, records):
        self.timelines[build_id] = records.records if isinstance(records, Timeline) else list(records)

    def runs(self, pipeline: int) -> list:
        return [b for _, b in sorted(self.builds.items()) if b["definition"]["id"] == int(pipeline)]

    def last(self, pipeline: int) -> dict | None:
        runs = self.runs(pipeline)
        return runs[-1] if runs else None

    # --- transport ---------------------------------------------------------------------------------------------
    def request(self, method: str, url: str, headers: dict | None = None, body=None, **kwargs):
        method = method.upper()
        parts = urlsplit(url)
        params = _params(parts.query)
        data = _body(body)
        path = unquote(parts.path)
        self.calls.append((method, path, params, data))
        self._check_faults(method, path, url)
        if not path.startswith(self.PREFIX):
            raise AssertionError(f"unexpected ADO URL {url}")
        return _json(self._route(method, path[len(self.PREFIX):], params, data, url))

    def raw(self, method: str, url: str, headers: dict | None = None, body=None, **kwargs):
        method = method.upper()
        parts = urlsplit(url)
        params = _params(parts.query)
        path = unquote(parts.path)
        self.calls.append((method, path, params, None))
        self._check_faults(method, path, url)
        m = re.fullmatch(re.escape(self.PREFIX) + r"build/builds/(\d+)/artifacts", path)
        if method == "GET" and m:
            key = (int(m.group(1)), params.get("artifactName"))
            if key not in self.artifacts:
                raise HttpError(404, method, url, "ArtifactNotFoundException")
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as zf:
                for rel, content in self.artifacts[key].items():
                    zf.writestr(f"{key[1]}/{rel}", content if isinstance(content, bytes) else content.encode("utf-8"))
            return 200, {"Content-Type": "application/zip"}, buf.getvalue()
        raise AssertionError(f"unexpected raw ADO call {method} {url}")

    def _build(self, build_id: int, method: str, url: str) -> dict:
        if build_id not in self.builds:
            raise HttpError(404, method, url, f"The requested build {build_id} could not be found.")
        return self.builds[build_id]

    def _list(self, params: dict) -> list:
        defs = {int(x) for x in params["definitions"].split(",")} if params.get("definitions") else None
        rows = [b for b in self.builds.values() if defs is None or b["definition"]["id"] in defs]
        if params.get("branchName"):
            rows = [b for b in rows if b["sourceBranch"] == params["branchName"]]
        status = params.get("statusFilter")
        if status and status != "all":
            wanted = {s.strip() for s in status.split(",")}
            rows = [b for b in rows if b["status"] in wanted]
        order = params.get("queryOrder") or "queueTimeDescending"
        field = "finishTime" if order.startswith("finishTime") else "startTime" if order.startswith("startTime") \
            else "queueTime"
        floor = parse_iso(params.get("minTime"))
        if floor:
            rows = [b for b in rows if b.get(field) and parse_iso(b[field]) >= floor]
        rows.sort(key=lambda b: (parse_iso(b.get(field)) or _EPOCH, b["id"]), reverse=order.endswith("Descending"))
        return rows[: int(params.get("$top") or 1000)]

    def _queue(self, pipeline: int, data: dict) -> dict:
        if data.get("previewRun"):
            return {"id": -1, "finalYaml": "# preview"}
        res = data.get("resources") or {}
        repo = (res.get("repositories") or {}).get("self") or {}
        branch = repo.get("refName") or "refs/heads/main"
        sha = repo.get("version") or (self.git.resolve(branch) if self.git else None)
        build = self.add_build(pipeline, branch=branch, sha=sha, reason="manual", status="notStarted",
                               params=data.get("templateParameters") or {},
                               requested_for="Project Collection Build Service (github-private)")
        for alias, pin in (res.get("pipelines") or {}).items():
            self.pin(build["id"], int(pin["runId"]), alias)
        self.queued.append({"pipeline": pipeline, "id": build["id"], "body": data})
        return {"id": build["id"], "name": build["buildNumber"], "state": "inProgress",
                "pipeline": {"id": pipeline}, "_links": build["_links"]}

    def _route(self, method: str, rel: str, params: dict, data: dict, url: str):
        m = re.fullmatch(r"build/builds/(\d+)", rel)
        if m and method in ("GET", "PATCH"):
            build = self._build(int(m.group(1)), method, url)
            if method == "PATCH" and data.get("status") == "cancelling" and build["status"] != "completed":
                build["status"] = "cancelling"
                self.cancelled.append(build["id"])
            return build
        m = re.fullmatch(r"build/builds/(\d+)/timeline", rel)
        if m and method == "GET":
            bid = int(m.group(1))
            self._build(bid, method, url)
            return {"id": f"timeline-{bid}", "records": self.timelines.get(bid, [])}
        m = re.fullmatch(r"build/builds/(\d+)/artifacts", rel)
        if m and method == "GET":
            bid, name = int(m.group(1)), params.get("artifactName")
            self._build(bid, method, url)
            if (bid, name) not in self.artifacts:
                raise HttpError(404, method, url, "ArtifactNotFoundException")
            return {"id": 1, "name": name, "resource": {"type": "Container", "downloadUrl": (
                f"{self.BASE}/_apis/build/builds/{bid}/artifacts?artifactName={name}&api-version=7.1&%24format=zip")}}
        if rel == "build/builds" and method == "GET":
            rows = self._list(params)
            return {"count": len(rows), "value": rows}
        m = re.fullmatch(r"pipelines/(\d+)/runs", rel)
        if m and method == "POST":
            return self._queue(int(m.group(1)), data)
        m = re.fullmatch(r"pipelines/(\d+)/runs/(\d+)", rel)
        if m and method == "GET":
            build = self._build(int(m.group(2)), method, url)
            if build["definition"]["id"] != int(m.group(1)):
                raise HttpError(404, method, url, "run not found in this pipeline")
            state = {"completed": "completed", "cancelling": "canceling"}.get(build["status"], "inProgress")
            return {
                "id": build["id"], "name": build["buildNumber"], "state": state, "result": build["result"],
                "pipeline": {"id": build["definition"]["id"], "name": build["definition"]["name"]},
                "createdDate": build["queueTime"], "finishedDate": build["finishTime"],
                "resources": {"repositories": {"self": {"refName": build["sourceBranch"],
                                                        "version": build["sourceVersion"]}},
                              "pipelines": self.pins.get(build["id"], {})},
                "templateParameters": build["templateParameters"], "_links": build["_links"],
            }
        raise AssertionError(f"unexpected ADO call {method} {rel}")


# --- skill runs ---------------------------------------------------------------------------------------------------
def unified_patch(path: str, old: str, new: str) -> str:
    body = "".join(difflib.unified_diff(old.splitlines(keepends=True), new.splitlines(keepends=True),
                                        fromfile=f"a/{path}", tofile=f"b/{path}"))
    return f"diff --git a/{path} b/{path}\n{body}" if body else ""


def release_section(version: str, date: str, entries=None) -> str:
    lines = [f"## Release {date}"]
    for suffix in releasenotes.SUFFIXES:
        lines.append(f"* {_IMAGE_LABELS[suffix]} - `{releasenotes.IMAGE_REPO}:{version}-main-{date}-<TBD>{suffix}`")
    lines.append(releasenotes.IMAGES_BULLET)
    for entry in entries or [f"fix: a change since the last release ({FakeGitHub.WEB}/pull/1899)"]:
        lines.append(f"  + {entry}")
    return "\n".join(lines) + "\n\n"


def add_release_section(notes: str, version: str, date: str, entries=None) -> str:
    idx = notes.index("## Release ")
    return notes[:idx] + release_section(version, date, entries) + notes[idx:]


def _notes_date(value, now: datetime) -> str:
    value = str(value or "")
    if re.fullmatch(r"\d{2}-\d{2}-\d{4}", value):
        return value
    m = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})", value[:10])
    if m:
        return f"{m.group(2)}-{m.group(3)}-{m.group(1)}"
    return f"{as_utc(now):%m-%d-%Y}"


class SkillBot:
    """Plays the action=skill pipeline runs: completes each queued run with a skill-output artifact."""

    def __init__(self, world: "World"):
        self.world = world
        self.verdicts: dict = {}  # skill key -> READY / NOT_READY / UNVERIFIED, or a callable(inputs) -> files
        self.handled: list = []  # (key, inputs) per completed run

    def run_pending(self) -> int:
        cfg = self.world.cfg["skills"]
        keys = {name: key for key, name in cfg.items() if key != "artifactName"}
        artifact = cfg.get("artifactName", "skill-output")
        done = 0
        for build in self.world.ado.runs(SKILL_PIPELINE):
            if build["status"] == "completed":
                continue
            params = build["templateParameters"]
            if params.get("action") != "skill":
                raise AssertionError(f"skill run {build['id']} without action=skill: {params}")
            key = keys[params["skillName"]]
            inputs = json.loads(base64.b64decode(params["skillInputsB64"]).decode("utf-8"))
            plan = self.verdicts.get(key, "READY")
            files = plan(inputs) if callable(plan) else self.outputs(key, params["skillName"], inputs, plan)
            self.world.ado.artifacts[(build["id"], artifact)] = files
            self.world.ado.complete(build["id"], "succeeded")
            self.handled.append((key, inputs))
            done += 1
        return done

    def outputs(self, key: str, name: str, inputs: dict, verdict: str = "READY") -> dict:
        echo = dict(inputs)
        if key == "bump":
            echo.setdefault("candidateTag", inputs.get("version"))
        ready = verdict == "READY"
        evidence = f"{FakeAdo.BASE}/_build/results?buildId=1"
        required = (verdict_mod.memdsd_required(inputs.get("targets")) if key == "memdsd"
                    else verdict_mod.REQUIRED[key])
        doc = {
            "schemaVersion": 1, "skill": name, "verdict": verdict, "inputs": echo,
            "summary": f"{key}: {verdict}",
            "checks": ([{"name": check, "status": "pass", "evidence": evidence} for check in required] if ready
                       else [{"name": f"{key} check", "status": "fail", "evidence": evidence}]),
            "blockers": [] if ready else [f"{key} found a problem"],
            "unblockSteps": [] if ready else ["Fix the problem, then comment /release retry"],
        }
        files = {"verdict.json": json.dumps(doc), "transcript.md": f"{name} transcript\n"}
        if key == "bump":
            files.update(self.bump_files(inputs))
        return files

    def bump_files(self, inputs: dict) -> dict:
        gh = self.world.gh
        version = inputs["version"]
        base = inputs.get("baseSha") or "main"
        old_version, old_notes = gh.read(base, VERSION_PATH), gh.read(base, NOTES_PATH)
        new_notes = add_release_section(old_notes, version, _notes_date(inputs.get("releaseDate"), self.world.now))
        patch = unified_patch(VERSION_PATH, old_version, f"{version}\n") + unified_patch(NOTES_PATH, old_notes, new_notes)
        return {"changes.patch": patch, "pr-title.txt": f"chore: release {version}\n",
                "pr-body.md": f"Release {version}: version bump and release notes.\n"}


# --- SafeFly ----------------------------------------------------------------------------------------------------
class FakeSafeFlyApi:
    """SafeFly V2 `POST /requests/save`: a save without requestId creates a draft and returns its form questions; a
    save with requestId stores the answers. `fail` maps save numbers (1-based) to the HTTP status they fail with."""

    def __init__(self, questions=(), fail: dict | None = None):
        self.questions = [{"name": name, "id": f"q{i}"} for i, name in enumerate(questions, 1)]
        self._names = {q["id"]: q["name"] for q in self.questions}
        self.fail = dict(fail or {})
        self.saves: list = []
        self.drafts: dict = {}

    def __call__(self, method: str, url: str, headers: dict | None = None, body=None):
        self.saves.append({"method": method, "url": url, "headers": dict(headers or {}), "body": _json(body)})
        status = self.fail.get(len(self.saves))
        if status:
            raise HttpError(status, method, url, "the request failed")
        if body.get("requestId"):
            draft = self.drafts[body["requestId"]]
            draft["answers"] = {self._names[a["questionId"]]: a["value"] for a in body.get("answers") or []}
            return {"id": body["requestId"], "displayId": draft["displayId"]}
        req_id = f"0b0f{len(self.drafts) + 1:04d}-5afe-4f1e-9d00-000000000000"
        self.drafts[req_id] = {"displayId": f"SF-{1001 + len(self.drafts)}", "answers": {}}
        return {"id": req_id, "displayId": self.drafts[req_id]["displayId"], "questions": _json(self.questions)}


# --- the world ------------------------------------------------------------------------------------------------
class World:
    """A simulated repository and ADO project, with a fresh conductor per tick (like the scheduled pipeline)."""

    def __init__(self, start: datetime, cfg: dict | None = None, seed: bool = True):
        self.cfg = copy.deepcopy(cfg) if cfg is not None else load_cfg()
        self.cfg.setdefault("memdsd", {})["enabled"] = False
        self.now = as_utc(start)
        self.gh = FakeGitHub(lambda: self.now)
        self.ado = FakeAdo(lambda: self.now, git=self.gh, alias=self.cfg["ado"]["pipelineResourceAlias"])
        self.skills = SkillBot(self)
        self.emails: list = []
        self._email_faults: list = []
        self.logs: list = []
        self.mcr: set = set()
        self.env: dict = {}
        self.safefly_factory = None  # guard -> SafeFly client for each tick; None leaves SafeFly drafting off
        self.last_train: Train | None = None
        self.gh.permissions.update({"alice": "write", "bob": "admin", "mallory": "read"})
        if seed:
            self.gh.seed()

    def log(self, msg):
        self.logs.append(str(msg))

    def post(self, payload: dict):
        for i, text in enumerate(self._email_faults):
            if text in payload.get("subject", ""):
                del self._email_faults[i]
                raise HttpError(502, "POST", "https://logic.example/x", "the relay failed")
        self.emails.append(_json(payload))

    def fail_email(self, text: str = "", times: int = 1):
        """The relay rejects the next `times` emails whose subject contains `text`."""
        self._email_faults += [text] * times

    def fetch(self, url: str, headers: dict | None = None) -> bytes:
        base = self.cfg["releaseNotes"]["mcrManifestBase"]
        if url.startswith(base) and url[len(base):] in self.mcr:
            return b"{}"
        raise HttpError(404, "GET", url, "MANIFEST_UNKNOWN")

    def publish_images(self, tag: str):
        for suffix in releasenotes.SUFFIXES:
            self.mcr.add(tag + suffix)

    def train(self, dry_run: bool = False, force_step: str | None = None, env: dict | None = None) -> Train:
        guard = Guard(dry_run, self.log, recheck_seconds=0, clock=FakeClock())
        gh = GitHub("token", OWNER, REPO, guard, self.log, request=self.gh.request, raw=self.gh.raw)
        ado = Ado(self.cfg, "token", guard, self.log, request=self.ado.request, raw=self.ado.raw)
        merged_env = dict(self.env)
        merged_env.update(env or {})
        train = Train(self.cfg, gh, ado, guard, self.now, self.log, env=merged_env,
                      skills=SkillRunner(self.cfg, ado, SKILL_PIPELINE, self.log),
                      safefly=self.safefly_factory(guard) if self.safefly_factory else None,
                      email_url="https://logic.example/x", post=self.post, feed_headers=None,
                      force_step=force_step, run_url=f"{FakeAdo.BASE}/_build/results?buildId=1")
        train.fetch = self.fetch
        self.last_train = train
        return train

    def tick(self, **kwargs) -> int:
        return self.train(**kwargs).tick()

    def control(self, action: str, reason: str = "", cancel_pending: bool = False, requester: str = "Jane Doe",
                dry_run: bool = False) -> int:
        return self.train(dry_run=dry_run).control(action, reason, cancel_pending, requester)

    def advance(self, **delta) -> datetime:
        self.now += timedelta(**delta)
        return self.now

    def at(self, when: datetime) -> datetime:
        self.now = as_utc(when)
        return self.now

    # --- queries ---------------------------------------------------------------------------------------------
    def issues(self, label: str | None = None, state: str = "open") -> list:
        rows = [i for _, i in sorted(self.gh.items.items()) if "pull_request" not in i
                and (state == "all" or i["state"] == state)
                and (label is None or label in {x["name"] for x in i["labels"]})]
        return rows

    def control_issue(self) -> dict | None:
        rows = [i for i in self.issues(state="all") if (state_mod.extract(i["body"]) or {}).get("control")]
        return rows[0] if rows else None

    def control_state(self) -> dict:
        issue = self.control_issue()
        return (state_mod.extract(issue["body"]) or {}) if issue else {}

    def cycle_issue(self, cycle_id: str) -> dict | None:
        for issue in self.issues(state="all"):
            if (state_mod.extract(issue["body"]) or {}).get("cycle") == cycle_id:
                return issue
        return None

    def cycle_state(self, cycle_id: str) -> dict:
        issue = self.cycle_issue(cycle_id)
        return (state_mod.extract(issue["body"]) or {}) if issue else {}

    def subjects(self, text: str = "") -> list:
        return [e.get("subject", "") for e in self.emails if text in e.get("subject", "")]

    def bot_comments(self, n: int) -> list:
        return [c["body"] for c in self.gh.comments_on(n, BOT)]

    def open_bot_pulls(self) -> list:
        return [n for n, pr in sorted(self.gh.pulls.items())
                if self.gh.items[n]["state"] == "open" and self.gh.items[n]["user"]["login"] == BOT]
