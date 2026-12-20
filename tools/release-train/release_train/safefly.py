"""SafeFly V2 request (R2D) for an AKS extension rollout (1196) run.

The train drafts the request (save, then save with answers) and, when `safefly.submit` is on in the config, submits
it. It never reads the request's status, so SafeFly never gates the EV2 approval. Without submit, a human submits the
draft from the portal. Every POST needs the guard's permission, and the guard checks again once the POST's token is
here. Payload shape follows safefly-helpers submit_sf_v2_request.ps1.
"""
from __future__ import annotations

import re
from datetime import timedelta

from . import net, tz
from .guard import DryRunStop, Stopped

_PLACEHOLDER = re.compile(r"\{(\w+)\}")


class SafeFlyError(Exception):
    def __init__(self, message: str, draft: dict | None = None):
        super().__init__(message)
        self.draft = draft


def window(queued_at, hours: float) -> tuple:
    """Anticipated window: queue time rounded up to the next whole hour, for `hours`."""
    start = tz.as_utc(queued_at)
    rounded = start.replace(minute=0, second=0, microsecond=0)
    if rounded < start:
        rounded += timedelta(hours=1)
    return rounded, rounded + timedelta(hours=hours)


def fmt_time(dt) -> str:
    """SafeFly wants YYYY-MM-DDTHH:MM:SS in UTC without a Z suffix."""
    return tz.as_utc(dt).strftime("%Y-%m-%dT%H:%M:%S")


def _fill(template, values: dict) -> str:
    return _PLACEHOLDER.sub(lambda m: str(values.get(m.group(1), m.group(0))), str(template))


class SafeFly:
    def __init__(self, cfg: dict, token_fn, guard, log, request=None):
        self.sf = cfg["safefly"]
        self.token_fn = token_fn
        self.guard = guard
        self.log = log
        self._request = request or net.request_json
        self._saved: dict = {}

    def portal_url(self, display_id: str) -> str:
        return self.sf["portalUrl"].format(displayId=display_id)

    def _auth(self) -> dict:
        """The bearer header for a POST the guard permitted. Getting the token can take longer than the guard's
        stop-check interval, so the guard checks again (the stop state and the lease) once it is here."""
        headers = {"Authorization": f"Bearer {self.token_fn()}"}
        self.guard.confirm()
        return headers

    def answers(self, run_id: int, run_url: str, values: dict) -> dict:
        wanted = {k: str(v) for k, v in (self.sf.get("fixedAnswers") or {}).items()}
        wanted.update({
            "core.team_assessed_risk": self.sf.get("teamRisk") or "Low",
            "core.team_risk.justification": self.sf.get("riskJustification") or "",
            "ev2.build": str(run_id),
            "ado.build": run_url,
        })
        for key, template in (self.sf.get("extraAnswers") or {}).items():
            wanted[key] = _fill(template, values)
        return {k: v for k, v in wanted.items() if v}

    def payload(self, title: str, description: str) -> dict:
        return {
            "changeTitle": title,
            "changeDescription": description,
            "franchiseId": self.sf["franchiseId"],
            "changeTypeId": self.sf["changeTypeId"],
            "serviceId": self.sf["serviceId"],
            "answers": [],
            "requestExceptions": [{"requestExceptionId": lid, "exceptionType": 1}
                                  for lid in (self.sf.get("leaseIds") or []) if str(lid).strip()],
        }

    def draft(self, run_id: int, run_url: str, title: str, description: str, values: dict | None = None,
              created: dict | None = None) -> dict | None:
        """Create the draft, then save its answers; returns {id, displayId, url, answered, missing}. In a dry run the
        guard raises DryRunStop before anything is sent.

        Both saves re-check the stop, and again once a new token is here. Once the draft exists, the exception carries
        it as `.draft`, so the caller records it instead of creating a duplicate on the next tick: SafeFlyError when
        saving the answers failed, and Stopped (or DryRunStop) when the train was stopped, or the lease lost, before
        they were saved. The latter keeps the form's `questions`; pass it back as `created` to save just the answers.
        """
        url = self.sf["baseUrl"].rstrip("/") + "/requests/save"
        body = self.payload(title, description)
        headers = None
        if created:
            draft = {key: created[key] for key in ("id", "displayId", "url", "questions")}
        else:
            if not self.guard.permit(f"save a SafeFly V2 draft for AKS rollout run {run_id}", needs_result=True):
                return None
            headers = self._auth()
            try:
                first = self._request("POST", url, headers, body) or {}
            except net.HttpError as exc:
                raise SafeFlyError(f"SafeFly draft creation failed: HTTP {exc.status}: {exc.body[:300]}") from None
            req_id, display_id = first.get("id"), first.get("displayId")
            if not req_id or not display_id:
                raise SafeFlyError("SafeFly did not return a request id and displayId")
            draft = {"id": req_id, "displayId": display_id, "url": self.portal_url(display_id),
                     "questions": {q.get("name"): q.get("id") for q in first.get("questions") or []
                                   if q.get("name") and q.get("id")}}
        questions = draft["questions"]
        wanted = self.answers(run_id, run_url, values or {})
        answers = [{"questionId": questions[name], "value": value} for name, value in wanted.items() if name in questions]
        draft["answered"] = len(answers)
        draft["missing"] = sorted(name for name in wanted if name not in questions)
        try:
            self.guard.permit(f"save the answers of SafeFly draft {draft['displayId']} for AKS rollout run {run_id}",
                              needs_result=True)
        except (Stopped, DryRunStop) as exc:
            exc.draft = dict(draft)
            raise
        del draft["questions"]
        saved = dict(body, requestId=draft["id"], answers=answers)
        try:
            headers = headers or self._auth()
            self._request("POST", url, headers, saved)
        except Stopped as exc:  # stopped while the token was fetched: nothing was sent, so keep what resuming needs
            exc.draft = dict(draft, questions=questions)
            raise
        except Exception as exc:  # the draft exists: hand it back whatever failed, so no duplicate is created
            why = (f"HTTP {exc.status}: {exc.body[:300]}" if isinstance(exc, net.HttpError)
                   else f"{type(exc).__name__}: {str(exc)[:300]}")
            raise SafeFlyError(f"SafeFly draft {draft['displayId']} was created but saving its answers failed: {why}",
                               draft) from None
        self._saved[draft["id"]] = saved
        if draft["missing"]:
            self.log(f"SafeFly form has no question(s) {', '.join(draft['missing'])}; left unanswered")
        return draft

    def submit(self, draft: dict, run_id: int) -> bool | None:
        """Submit a draft that draft() saved in this run, with the body its answers were saved with. Returns True once
        SafeFly took it, and None when the guard didn't permit it; the guard's exceptions propagate, including from its
        check once the token is here. Raises SafeFlyError when SafeFly rejects it; the caller doesn't retry."""
        body = self._saved.get(draft["id"])
        if body is None:
            raise SafeFlyError(f"SafeFly draft {draft['displayId']} wasn't saved in this run, so it can't be submitted")
        if not self.guard.permit(f"submit SafeFly request {draft['displayId']} for AKS rollout run {run_id}",
                                 needs_result=True):
            return None
        headers = self._auth()
        try:
            self._request("POST", self.sf["baseUrl"].rstrip("/") + "/requests/submit", headers, body)
        except net.HttpError as exc:
            raise SafeFlyError(f"SafeFly submit failed: HTTP {exc.status}") from None
        return True
