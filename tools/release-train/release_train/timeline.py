"""Interpret ADO build timelines: approval waits, failures and job status."""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from .tz import parse_iso

_CONFLICT = re.compile(
    r"conflict|already in progress|another rollout|ongoing rollout|concurrent rollout|in-progress rollout",
    re.IGNORECASE,
)
_FREEZE = re.compile(r"\bCCOA\b|change freeze|freeze window|holiday freeze|blackout|lockdown|no[- ]deploy", re.IGNORECASE)
_EXPIRED = re.compile(r"expired|timed out|timeout", re.IGNORECASE)


@dataclass
class Wait:
    key: str
    kind: str  # "environment" | "ev2"
    pipeline_id: int
    run_id: int
    stage: str
    stage_name: str
    since: str | None
    link: str
    attempt: int


@dataclass
class Failure:
    key: str
    pipeline_id: int
    run_id: int
    stage: str
    stage_name: str
    jobs: list = field(default_factory=list)
    messages: list = field(default_factory=list)
    hints: list = field(default_factory=list)
    link: str = ""
    attempt: int = 1


def _lower(value) -> str:
    return (value or "").lower()


class Timeline:
    def __init__(self, records: list, pipeline_id: int, run_id: int, results_url: str):
        self.records = records or []
        self.pipeline_id = int(pipeline_id)
        self.run_id = int(run_id)
        self.results_url = results_url  # .../_build/results?buildId=<id>
        self.by_id = {r["id"]: r for r in self.records}
        self.children: dict = {}
        for r in self.records:
            self.children.setdefault(r.get("parentId"), []).append(r)

    @classmethod
    def from_response(cls, data: dict | None, pipeline_id: int, run_id: int, base_url: str) -> "Timeline":
        url = f"{base_url}/_build/results?buildId={run_id}"
        return cls((data or {}).get("records") or [], pipeline_id, run_id, url)

    # --- navigation ------------------------------------------------------
    def find(self, rtype: str, identifier: str) -> dict | None:
        for r in self.records:
            if _lower(r.get("type")) == rtype.lower() and r.get("identifier") == identifier:
                return r
        return None

    def stage_of(self, record: dict) -> dict | None:
        cur = record
        while cur is not None:
            if _lower(cur.get("type")) == "stage":
                return cur
            cur = self.by_id.get(cur.get("parentId"))
        return None

    def descendants(self, record: dict) -> list:
        out, stack = [], [record]
        while stack:
            cur = stack.pop()
            for child in self.children.get(cur["id"], []):
                out.append(child)
                stack.append(child)
        return out

    def job(self, identifier: str) -> dict | None:
        return self.find("job", identifier)

    def stage(self, identifier: str) -> dict | None:
        return self.find("stage", identifier)

    @staticmethod
    def succeeded(record: dict | None) -> bool:
        return bool(record) and record.get("state") == "completed" and record.get("result") in (
            "succeeded", "succeededWithIssues")

    @staticmethod
    def failed(record: dict | None) -> bool:
        return bool(record) and record.get("state") == "completed" and record.get("result") in (
            "failed", "canceled", "abandoned")

    def job_link(self, record: dict) -> str:
        return f"{self.results_url}&view=logs&j={record['id']}"

    # --- approvals ---------------------------------------------------------
    def waits(self) -> list:
        waits = []
        for r in self.records:
            rtype = _lower(r.get("type"))
            if rtype == "checkpoint.approval" and r.get("state") != "completed":
                stage = self.stage_of(r)
                if stage is None:
                    continue
                waits.append(Wait(
                    key=f"{self.pipeline_id}:{self.run_id}:{stage.get('identifier')}:env:{r['id']}",
                    kind="environment",
                    pipeline_id=self.pipeline_id,
                    run_id=self.run_id,
                    stage=stage.get("identifier") or "",
                    stage_name=stage.get("name") or "",
                    since=r.get("startTime"),
                    link=f"{self.results_url}&view=results",
                    attempt=int(stage.get("attempt") or 1),
                ))
            elif rtype == "job" and _lower(r.get("identifier")).endswith(".approval.__default"):
                if r.get("state") == "completed":
                    continue
                tasks = {_lower(t.get("name")): t for t in self.children.get(r["id"], [])}
                waiting = tasks.get("waiting for approval")
                if waiting is None or "request approved" in tasks:
                    continue
                stage = self.stage_of(r)
                if stage is None:
                    continue
                attempt = int(r.get("attempt") or 1)
                waits.append(Wait(
                    key=f"{self.pipeline_id}:{self.run_id}:{stage.get('identifier')}:ev2:{attempt}",
                    kind="ev2",
                    pipeline_id=self.pipeline_id,
                    run_id=self.run_id,
                    stage=stage.get("identifier") or "",
                    stage_name=stage.get("name") or "",
                    since=waiting.get("startTime"),
                    link=self.job_link(r),
                    attempt=attempt,
                ))
        waits.sort(key=lambda w: (w.since or "", w.key))
        return waits

    def approval_ever_granted(self) -> bool:
        for r in self.records:
            rtype = _lower(r.get("type"))
            if rtype == "task" and _lower(r.get("name")) == "request approved":
                return True
            if rtype == "checkpoint.approval" and r.get("state") == "completed" and r.get("result") == "succeeded":
                return True
        return False

    # --- failures ------------------------------------------------------------
    def failures(self) -> list:
        failures = []
        for stage in self.records:
            if _lower(stage.get("type")) != "stage":
                continue
            failed_jobs = [d for d in self.descendants(stage)
                           if _lower(d.get("type")) == "job" and d.get("state") == "completed"
                           and d.get("result") == "failed"]
            stage_failed = stage.get("state") == "completed" and stage.get("result") == "failed"
            if not failed_jobs and not stage_failed:
                continue
            messages = []
            for d in [stage] + self.descendants(stage):
                for issue in d.get("issues") or []:
                    if issue.get("type") == "error" and issue.get("message"):
                        messages.append(issue["message"][:300])
            hints = []
            text = "\n".join(messages)
            if _CONFLICT.search(text):
                hints.append("EV2 reports a conflicting rollout: complete or cancel the earlier rollout, then rerun this stage.")
            if _FREEZE.search(text):
                hints.append("EV2 blocked the rollout during a change freeze (CCOA): wait for it to end and rerun the stage, "
                             "get an exception, or `/release skip`.")
            if _EXPIRED.search(text):
                hints.append("The approval request expired or timed out: rerun the stage to request a new approval "
                             "(the run ID, and so the SafeFly draft, stays valid).")
            attempt = int(stage.get("attempt") or 1)
            failures.append(Failure(
                key=f"{self.pipeline_id}:{self.run_id}:{stage.get('identifier')}:fail:{attempt}",
                pipeline_id=self.pipeline_id,
                run_id=self.run_id,
                stage=stage.get("identifier") or "",
                stage_name=stage.get("name") or "",
                jobs=[j.get("name") or j.get("identifier") or "" for j in failed_jobs],
                messages=list(dict.fromkeys(messages))[:5],
                hints=hints,
                link=self.job_link(failed_jobs[0]) if failed_jobs else f"{self.results_url}&view=results",
                attempt=attempt,
            ))
        return failures

    # --- misc ----------------------------------------------------------------
    def finish_time(self, identifier: str):
        rec = self.job(identifier)
        return parse_iso(rec.get("finishTime")) if rec else None

    def start_time(self, identifier: str):
        rec = self.job(identifier)
        return parse_iso(rec.get("startTime")) if rec else None
