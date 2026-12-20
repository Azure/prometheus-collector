"""Azure DevOps REST client: runs, timelines, pinned queueing and cancel."""
from __future__ import annotations

import urllib.parse
from datetime import timedelta

from . import net
from .timeline import Timeline
from .tz import iso, parse_iso

API = "7.1"
ACTIVE = "inProgress,notStarted,cancelling,postponed"  # every BuildStatus but completed; statusFilter ORs a list


class NotCancelled(Exception):
    """cancel()'s last check found that the run mustn't be cancelled after all; the message says why."""


class NotQueued(Exception):
    """queue()'s last check found that the run mustn't be queued after all; the message says why."""


class Ado:
    def __init__(self, cfg: dict, token, guard, log, request=None):
        """`token` is the bearer token, or a function that returns it (called for every request). A write gets its
        token before the guard permits it, so the guard's check comes after any wait for the token."""
        a = cfg["ado"]
        self.base = f"{a['organizationUrl'].rstrip('/')}/{urllib.parse.quote(a['project'])}"
        self.alias = a["pipelineResourceAlias"]
        self.names = a.get("pipelineNames") or {}
        self.token = token
        self.guard = guard
        self.log = log
        self._request = request or net.request_json
        self._timelines: dict = {}

    def _headers(self) -> dict:
        token = self.token() if callable(self.token) else self.token
        return {"Authorization": f"Bearer {token}"}

    def url(self, path: str, **params) -> str:
        params = {k: v for k, v in params.items() if v is not None}
        params.setdefault("api-version", API)
        return f"{self.base}/_apis/{path}?{urllib.parse.urlencode(params)}"

    def results_url(self, build_id) -> str:
        return f"{self.base}/_build/results?buildId={build_id}"

    def pipeline_name(self, pipeline_id) -> str:
        return self.names.get(str(pipeline_id), f"pipeline {pipeline_id}")

    def get(self, path: str, retries: int | None = None, **params):
        """`retries` replaces net.request's retry count for this read; None keeps its default."""
        extra = {} if retries is None else {"retries": retries}
        return self._request("GET", self.url(path, **params), self._headers(), **extra)

    # --- reads ---------------------------------------------------------------
    def build(self, build_id: int, retries: int | None = None) -> dict:
        return self.get(f"build/builds/{int(build_id)}", retries=retries)

    def run(self, pipeline_id: int, run_id: int) -> dict:
        return self.get(f"pipelines/{int(pipeline_id)}/runs/{int(run_id)}")

    def pinned(self, pipeline_id: int, run_id: int) -> tuple:
        """(pinned 440 run id, image tag) of a run's pipeline resource, or (None, None).

        Unlike the PipelineReference schema in the REST docs, the resource's `pipeline.id` (also in its `url`) is
        the consumed run's build ID, not the 440 definition's ID; only `name`, `folder` and `revision` describe the
        definition. `version` is that run's build number, the image tag, which two runs of one commit can share."""
        res = ((self.run(pipeline_id, run_id).get("resources") or {}).get("pipelines") or {}).get(self.alias) or {}
        pid = (res.get("pipeline") or {}).get("id")
        return (int(pid) if pid else None), res.get("version")

    def timeline(self, pipeline_id: int, build_id: int, cache: bool = True, retries: int | None = None) -> Timeline:
        key = int(build_id)
        if not cache or key not in self._timelines:
            data = self.get(f"build/builds/{key}/timeline", retries=retries)
            self._timelines[key] = Timeline.from_response(data, pipeline_id, key, self.base)
        return self._timelines[key]

    def builds(self, definition: int, branch: str | None = None, top: int = 50, min_time: str | None = None,
               status: str | None = None, order: str = "queueTimeDescending", max_time: str | None = None) -> list:
        data = self.get("build/builds", definitions=int(definition), branchName=branch, **{"$top": top},
                        minTime=min_time, maxTime=max_time, statusFilter=status, queryOrder=order) or {}
        return data.get("value") or []

    def builds_since(self, definition: int, min_time: str, page: int = 100, pages: int = 5) -> tuple:
        """(runs, complete): the runs of `definition` queued at or after `min_time`, newest first, read `page` at a
        time back through queue time. Each page ends at the end of the second of the previous page's oldest run, so
        runs that share a second aren't missed. `complete` is False when `pages` pages weren't enough, or when a
        page added no new run (`page` or more runs queued within one second)."""
        runs, seen, max_time = [], set(), None
        for _ in range(max(1, pages)):
            rows = self.builds(definition, top=page, min_time=min_time, max_time=max_time)
            new = [b for b in rows if b.get("id") not in seen]
            seen.update(b.get("id") for b in new)
            runs.extend(new)
            if len(rows) < page:
                return runs, True
            times = [parse_iso(b.get("queueTime")) for b in rows]
            if not new or None in times:
                return runs, False
            max_time = iso(min(times).replace(microsecond=0) + timedelta(seconds=1))
        return runs, False

    def active_builds(self, definition: int, page: int = 100) -> tuple:
        """(runs, complete): the runs of `definition` that haven't completed, whenever they were queued, newest first.
        `complete` is False when a full page came back, so some may be missing."""
        rows = self.builds(definition, top=page, status=ACTIVE)
        return rows, len(rows) < page

    def builds_for_commit(self, definition: int, sha: str, branch: str = "refs/heads/main", top: int = 50) -> list:
        return [b for b in self.builds(definition, branch=branch, top=top) if b.get("sourceVersion") == sha]

    # --- writes ----------------------------------------------------------------
    @staticmethod
    def _veto(recheck, refusal):
        """Guard.permit's recheck for a write's `recheck` (a function that returns why the write mustn't be sent after
        all, or None): it raises `refusal` with that reason."""
        if recheck is None:
            return None

        def check():
            why = recheck()
            if why:
                raise refusal(why)
        return check

    def queue(self, pipeline_id: int, desc: str, pin_run: int | None = None, ref: str = "refs/heads/main",
              version: str | None = None, params: dict | None = None, preview: bool = False,
              bypass: bool = False, recheck=None) -> dict | None:
        """Queues a run, or only previews it (`preview`, unguarded). `recheck`, if given, is called after the token and
        the guard's checks: when it returns a reason, nothing is sent or recorded and NotQueued carries the reason;
        otherwise the guard's checks run once more before the request (Guard.permit). A dry run rechecks nothing."""
        self_repo = {"refName": ref}
        if version:
            self_repo["version"] = version
        body = {"resources": {"repositories": {"self": self_repo}}, "templateParameters": params or {}}
        if pin_run:
            body["resources"]["pipelines"] = {self.alias: {"runId": int(pin_run)}}
        headers = self._headers()
        if preview:
            body["previewRun"] = True
            return self._request("POST", self.url(f"pipelines/{int(pipeline_id)}/runs"), headers, body)
        if not self.guard.permit(desc, needs_result=True, bypass=bypass, recheck=self._veto(recheck, NotQueued)):
            return None
        return self._request("POST", self.url(f"pipelines/{int(pipeline_id)}/runs"), headers, body)

    def cancel(self, build_id: int, desc: str, bypass: bool = False, recheck=None):
        """Asks ADO to cancel the run. `recheck`, if given, is called after the token and the guard's checks; when it
        returns a reason, nothing is sent or recorded and NotCancelled carries the reason. It reads ADO, which takes
        time, so the guard's checks then run once more, with the same bypass, before the request (Guard.permit): a
        lease lost meanwhile, or a stop that arrived (unless bypass), still keeps it from being sent. ADO's
        update-build call takes no precondition, so the run can still change during the request itself. A dry run
        rechecks nothing, since it sends nothing."""
        headers = self._headers()
        if not self.guard.permit(desc, bypass=bypass, recheck=self._veto(recheck, NotCancelled)):
            return None
        return self._request("PATCH", self.url(f"build/builds/{int(build_id)}"), headers, {"status": "cancelling"})
