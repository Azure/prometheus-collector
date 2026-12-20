"""Email rendering, dedup/throttle and delivery through the Logic App (OAuth with an Entra token)."""
from __future__ import annotations

import html
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from . import net
from .tz import fmt_pt, iso, parse_iso

PREFIX = "prometheus-collector release"
# Seconds to wait for the email workflow's answer: longer than its 120-second limit for synchronous requests (its send
# action times out after 90), so a slow send ends with the workflow's own 202, 502 or 504, not a client timeout.
RELAY_TIMEOUT = 130


@dataclass
class Link:
    text: str
    url: str


@dataclass
class Email:
    subject: str
    title: str
    what: str = ""
    steps: list = field(default_factory=list)
    links: list = field(default_factory=list)
    resume: str = ""
    sections: list = field(default_factory=list)  # (heading, str | list | Table)
    importance: str = "Normal"

    def html(self, footer_links=None) -> str:
        parts = [f"<h2>{_esc(self.title)}</h2>"]
        if self.what:
            parts.append(f"<p><b>What happened:</b> {_inline(self.what)}</p>")
        if self.steps:
            parts.append("<p><b>What to do:</b></p><ol>" + "".join(f"<li>{_inline(s)}</li>" for s in self.steps) + "</ol>")
        for heading, content in self.sections:
            parts.append(f"<p><b>{_esc(heading)}</b></p>{_block(content)}")
        if self.links:
            parts.append("<p><b>Evidence and links:</b></p><ul>" + "".join(f"<li>{_inline(l)}</li>" for l in self.links) + "</ul>")
        if self.resume:
            parts.append(f"<p><b>How the train continues:</b> {_inline(self.resume)}</p>")
        if footer_links:
            parts.append("<hr><p style=\"color:#666\">" + " | ".join(_inline(l) for l in footer_links) + "</p>")
        return "\n".join(parts)


@dataclass
class Table:
    headers: list
    rows: list


def _esc(text) -> str:
    return html.escape(str(text), quote=True)


def _inline(item) -> str:
    if isinstance(item, Link):
        return f"<a href=\"{_esc(item.url)}\">{_esc(item.text)}</a>"
    if isinstance(item, (list, tuple)):
        return "".join(_inline(i) for i in item)
    return _esc(item)


def _block(content) -> str:
    if isinstance(content, Table):
        head = "".join(f"<th align=\"left\">{_esc(h)}</th>" for h in content.headers)
        rows = "".join("<tr>" + "".join(f"<td>{_inline(c)}</td>" for c in row) + "</tr>" for row in content.rows)
        return f"<table border=\"1\" cellpadding=\"4\" cellspacing=\"0\"><tr>{head}</tr>{rows}</table>"
    if isinstance(content, list):
        return "<ul>" + "".join(f"<li>{_inline(i)}</li>" for i in content) + "</ul>"
    return f"<p>{_inline(content)}</p>"


def subject(version: str | None, kind: str, text: str) -> str:
    tag = f"[{PREFIX} v{version}]" if version else f"[{PREFIX}]"
    return f"{tag} {kind}: {text}"


class Notifier:
    def __init__(self, cfg: dict, guard, gstate: dict, now: datetime, log, footer_links=None, post=None,
                 token_fn=None):
        self.to = cfg["email"]["to"]
        self.retention = timedelta(days=int(cfg["email"].get("dedupRetentionDays", 14)))
        self.url = cfg["email"].get("logicAppUrl")
        self.guard = guard
        self.state = gstate.setdefault("emails", {})
        self.now = now
        self.log = log
        self.footer_links = footer_links or []
        self.post = post or self._post
        self.token_fn = token_fn  # an Entra token the Logic App's OAuth policy accepts (the agent's managed identity)
        self._token: str | None = None
        self._sending = None  # (what, bypass) while send() posts, for the guard's checks in _post()
        self.sent: list = []

    def _headers(self, fresh: bool = False) -> dict:
        if self.token_fn is None:
            return {}
        if fresh or self._token is None:
            self._token = self.token_fn()
        return {"Authorization": f"Bearer {self._token}"}

    def _post(self, payload: dict):
        """POST the email to the Logic App with a bearer token, fetched on the first send and reused. Getting a token
        can take longer than the guard's stop-check interval, so once a new one is here the guard checks again, as
        send() did (the stop state and the lease, with the same bypass), before anything is sent. A 401 fetches a new
        token and sends once more, if the guard permits that resend. Nothing else is retried: the email then isn't
        marked as sent, so a later tick sends it again."""
        if not self.url:
            raise RuntimeError("email.logicAppUrl isn't set")
        fetching = self.token_fn is not None and self._token is None
        headers = self._headers()
        if fetching and self._sending is not None:
            self.guard.confirm(bypass=self._sending[1])
        try:
            net.request("POST", self.url, headers, body=payload, timeout=RELAY_TIMEOUT)
        except net.HttpError as exc:
            if exc.status != 401 or self.token_fn is None:
                raise
            self.log("email: the Logic App refused the token (HTTP 401); retrying once with a new token")
            headers = self._headers(fresh=True)
            if self._sending is not None:
                what, bypass = self._sending
                if not self.guard.permit(f"resend {what} with a new token", bypass=bypass):
                    raise
            net.request("POST", self.url, headers, body=payload, timeout=RELAY_TIMEOUT)

    def due(self, key: str | None, repeat: timedelta | None) -> bool:
        if not key or key not in self.state:
            return True
        if repeat is None:
            return False
        last = parse_iso(self.state[key].get("lastSent"))
        return last is None or self.now - last >= repeat

    def send(self, email: Email, key: str | None = None, repeat: timedelta | None = None, bypass: bool = False) -> bool:
        """Send unless deduplicated. repeat=None sends once per key; otherwise at most once per `repeat`."""
        if not self.due(key, repeat):
            return False
        what = f"email '{email.subject}' to {', '.join(self.to)}"
        if not self.guard.permit(what, bypass=bypass):
            return False
        payload = {
            "to": ";".join(self.to),
            "subject": email.subject,
            "htmlBody": email.html(self.footer_links),
            "importance": email.importance,
        }
        self._sending = (what, bypass)
        try:
            self.post(payload)
        finally:
            self._sending = None
        self.sent.append(email)
        if key:
            entry = self.state.setdefault(key, {"count": 0})
            entry["lastSent"] = iso(self.now)
            entry["count"] = int(entry.get("count", 0)) + 1
        return True

    def prune(self):
        for key in list(self.state):
            last = parse_iso(self.state[key].get("lastSent"))
            if last is None or self.now - last > self.retention:
                del self.state[key]


# --- approval waits ----------------------------------------------------------------

def approval_email(entry: dict, extra_steps=None, extra_sections=None) -> Email:
    kind = entry["kind"]
    pipeline = entry["pipelineName"]
    stage = entry["stageName"] or entry["stage"]
    since = parse_iso(entry.get("since"))
    run_link = Link(f"{pipeline} run {entry['run']}", entry["runUrl"])
    if kind == "environment":
        what = (f"{pipeline} run {entry['run']} is waiting for the ADO environment approval on stage "
                f"'{stage}' since {fmt_pt(since)}.")
        steps = [["Open ", Link("the run", entry["link"]), f", choose Review on stage '{stage}' and approve it."]]
    else:
        what = (f"{pipeline} run {entry['run']} is waiting for the EV2 Approval Service on stage "
                f"'{stage}' since {fmt_pt(since)}.")
        steps = [["Open ", Link("the waiting approval job", entry["link"]),
                  " and approve the EV2 request (OneBranch Approval Service). The stage continues once it is approved."]]
    steps = (extra_steps or []) + steps
    steps.append("Reminders repeat hourly (Mon-Fri 07:00-19:00 PT) until it is approved, the run ends, or the train is stopped.")
    return Email(
        subject=subject(entry.get("version"), "APPROVAL NEEDED", f"{pipeline} {stage}"),
        title=f"Approval needed: {pipeline} - {stage}",
        what=what,
        steps=steps,
        sections=extra_sections or [],
        links=[run_link] + ([Link("Tracking issue", entry["issueUrl"])] if entry.get("issueUrl") else []),
        importance="High",
    )


def reminder_email(entries: list, now: datetime) -> Email:
    rows = []
    for e in sorted(entries, key=lambda x: (x.get("cycle") or "", x.get("since") or "")):
        since = parse_iso(e.get("since"))
        waited = ""
        if since:
            hours = (now - since).total_seconds() / 3600
            waited = f" ({hours:.0f}h)" if hours >= 1 else ""
        rows.append([
            f"v{e.get('version')} ({e.get('cycle')})",
            e["pipelineName"],
            Link(str(e["run"]), e["runUrl"]),
            e.get("stageName") or e["stage"],
            fmt_pt(since, with_utc=False) + waited,
            Link("approve", e["link"]),
        ])
    count = len(entries)
    return Email(
        subject=subject(None, "REMINDER", f"{count} approval{'s' if count != 1 else ''} pending"),
        title=f"{count} release approval{'s' if count != 1 else ''} still pending",
        what="These approvals are still waiting. Each one holds its release step until someone approves it.",
        sections=[("Pending approvals", Table(["Release", "Pipeline", "Run", "Stage", "Waiting since", "Link"], rows))],
        steps=["Approve each request from its link (ADO environment approvals: Review on the stage; EV2: the approval job).",
               "To stop these reminders without approving, cancel the run or comment `/release skip` on the tracking issue."],
        importance="High",
    )


class ApprovalTracker:
    """First email per wait at any hour; one combined hourly reminder in the reminder window."""

    def __init__(self, notifier: Notifier, calendar, gstate: dict, log):
        self.notifier = notifier
        self.cal = calendar
        self.gstate = gstate
        self.state = gstate.setdefault("approvals", {})
        self.log = log

    def process(self, now: datetime, current: dict, checked_runs: set, closed_cycles: set, first_email=None):
        """current: wait key -> entry dict (kind, pipeline, run, stage, stageName, since, link, runUrl,
        pipelineName, cycle, version, issueUrl). checked_runs: {(pipeline, run)} read successfully this tick."""
        for key, entry in sorted(current.items(), key=lambda kv: kv[1].get("since") or ""):
            if key in self.state:
                self.state[key].update({k: entry[k] for k in ("since", "link", "stageName") if entry.get(k)})
                continue
            email = first_email(entry) if first_email else approval_email(entry)
            if self.notifier.send(email, key=f"approval:{key}"):
                self.state[key] = dict(entry, firstSentAt=iso(now))
            elif not self.notifier.due(f"approval:{key}", None):
                self.state[key] = dict(entry, firstSentAt=self.notifier.state[f"approval:{key}"]["lastSent"])
        for key, entry in list(self.state.items()):
            run_key = (int(entry["pipeline"]), int(entry["run"]))
            if (run_key in checked_runs and key not in current) or entry.get("cycle") in closed_cycles:
                del self.state[key]
        if not self.state or not self.cal.in_reminder_window(now):
            return
        last = parse_iso(self.gstate.get("lastReminderAt"))
        if last is not None and now - last < self.cal.reminder_min_gap:
            return
        due = [e for e in self.state.values()
               if parse_iso(e.get("firstSentAt")) and now - parse_iso(e["firstSentAt"]) >= self.cal.reminder_min_gap]
        if due and self.notifier.send(reminder_email(due, now)):
            self.gstate["lastReminderAt"] = iso(now)
