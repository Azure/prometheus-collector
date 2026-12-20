"""The release train: loads every cycle from GitHub, applies commands and the stop state, advances the cycles.

One `Train.tick()` per conductor `tick` (the agent's scheduled task, every 30 minutes) or `skill-result` run:
  load issues -> runs queued outside the train -> commands -> stop/resume -> (while running) supersede, start
  the current cycle, close missed cycles, advance each open cycle, approval emails -> issue open/closed sync ->
  expire skill requests no step waits for -> checkpoint every cycle -> save the control state.

The control issue ("Release train control", label release-train) holds the train-wide state: the stop record,
email dedup, approval waits, processed comments, commands waiting to be retried, runs queued outside the train and
recurring errors. When it outgrows the issue body, the records the train can do without go first (_shed_control).
Each cycle's tracking issue holds that cycle's state (cycle.py). Both are public: no raw errors, secrets or ADO
identities.
"""
from __future__ import annotations

import functools
import hashlib
import json
import re
import traceback
from datetime import date, datetime, timedelta

from . import agentwork as agentwork_mod
from . import commands as commands_mod
from . import net
from . import state as state_mod
from .ado import NotCancelled
from .cycle import _CONTROL, _OK, DAILY, SLOTS, CycleRunner, issue_title, new_state, version_key
from .github import IncompleteListing
from .guard import DryRunStop, Stopped, StopUnknown
from .net import HttpError
from .notifier import ApprovalTracker, Email, Link, Notifier, Table, approval_email, subject
from .releasenotes import parse_image_tag
from .schedule import Calendar
from .tz import UTC, fmt_pt, iso, parse_iso

ROLLOUT_SLOTS = ("release", "aksRollout", "arcRollout")
# Why --cancel-pending leaves a run alone, as found when the run is first read (a finished run is left out of the
# report), and as found when it is read again right before the cancel would be sent.
CANCEL_SKIPS = {"deploying": "already deploying", "not waiting": "isn't waiting for an approval"}
CANCEL_VETOES = {"finished": "finished", "deploying": "started deploying",
                 "not waiting": "stopped waiting for an approval"}
FORCE_STEPS = ("PREP", "GATE", "RELEASE_HOLD", "SOAK", "CANARY_HOLD")
FOREIGN_WINDOW = timedelta(days=21)
FOREIGN_PAGE, FOREIGN_PAGES = 100, 5  # runs per page and pages per pipeline when listing runs queued outside the train
FOREIGN_RETENTION = timedelta(days=30)
FOREIGN_NOTE_DAYS = timedelta(days=14)
ACTIVE_REFRESH = timedelta(days=1)  # how often a known run still in progress has its activeRuns record renewed
CLOSED_WINDOW = timedelta(days=30)
COMMENT_OVERLAP = timedelta(minutes=10)
COMMAND_RETRY = timedelta(days=1)
COMMAND_MAX_AGE = timedelta(days=7)  # comments posted this long before the comment cursor aren't commands, even edited
CURSOR_SAVE_STEP = timedelta(hours=1)
QUIET_SAVE = timedelta(hours=1)
CONTROL_FILL = 0.9  # a control state over the body limit is cut to this share of it, so it doesn't refill at once
SHED_WHERE = "save control state"
SHED_LABELS = {"foreign": "run records", "emails": "email records", "errors": "error records",
               "activeRuns": "known-run entries"}
ERROR_RETENTION = timedelta(days=1)
ERROR_RESET = timedelta(hours=1)
VOLATILE = ("lastTickAt", "lastCommentAt")
_TERMINAL = state_mod.TERMINAL
LABEL_INFO = {
    "gating": ("d93f0b", "Must be merged, closed or waived before the release-train cutoff"),
    "train": ("1d76db", "Release-train tracking and control issues"),
    "stopped": ("b60205", "Stops the release train while on one of its issues; remove it to resume"),
}
FOREIGN_TEXT = {
    "noted": "not tracked by the train",
    "paused": "queued outside the train; it paused the train",
    "seen-while-stopped": "queued while the train was stopped",
    "held": "queued for a cycle's release candidate before the cycle's checks passed; the cycle follows it once they "
            "pass",
}
RERUN_NOTE = " It had been cancelled or had failed, and the train had only noted it; a stage of it was rerun since."
TRAIN_BY = "the release train"
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def _ts(value) -> datetime | None:
    try:
        return parse_iso(value)
    except (TypeError, ValueError):
        return None


def _int(value) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _too_old(comment: dict, oldest: datetime) -> bool:
    """A comment posted before `oldest`, or whose post time can't be read: it isn't a command, even once edited."""
    created = _ts(comment.get("created_at"))
    return created is None or created < oldest


def _http_what(exc: HttpError) -> str:
    return f"HTTP {exc.status}" if exc.status else "a network error"


def _error_key(where: str, exc: BaseException) -> str:
    """An error's key in the errors records and its email's dedup key: an HTTP error by its status, any other by
    its first line with the numbers masked."""
    if isinstance(exc, HttpError):
        sig = f"{where}|{type(exc).__name__}|HTTP {exc.status}"
    else:
        first_line = (str(exc).strip().splitlines() or [""])[0]
        sig = f"{where}|{type(exc).__name__}|{re.sub(r'[0-9]+', 'N', first_line)[:200]}"
    return hashlib.sha1(sig.encode("utf-8")).hexdigest()[:12]


def _ended_badly(b: dict) -> bool:
    """A run that was cancelled or failed, or that is being cancelled."""
    return b.get("status") == "cancelling" or (b.get("status") == "completed" and b.get("result") not in _OK)


def _sha8(tag) -> str | None:
    """The commit prefix in a release image tag, or None if it isn't one."""
    try:
        return parse_image_tag(tag)["sha8"]
    except ValueError:
        return None


def _label_names(issue: dict | None) -> set:
    return {(lb.get("name") if isinstance(lb, dict) else str(lb)) for lb in (issue or {}).get("labels") or []}


def _neutralize(text: str) -> str:
    """Quote user text without pinging anyone it mentions."""
    return re.sub(r"@(?=[A-Za-z0-9])", "@\u200b", text)


def json_where(where: str) -> str:
    """An error location for the JSON document and the heartbeat: engine words only, never command text."""
    where = re.sub(r"unknown:\S*", "unknown", str(where or ""))
    return re.sub(r"[^A-Za-z0-9 _.:#()/-]", "", where)[:100] or "unknown"


def scrub(text: str, limit: int = 500) -> str:
    """Error text safe for email: no URL query strings (SAS signatures) and no bearer tokens."""
    text = re.sub(r"(https?://[^\s?#\"'<>]+)\?[^\s\"'<>]*", r"\1?(query removed)", str(text or ""))
    text = re.sub(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]+", "Bearer (removed)", text)
    return text[:limit]


def state_runs(st: dict, pipelines: dict) -> set:
    """Keys "pipelineId:runId" of every run a cycle state knows about (retired runs and earlier slot runs too)."""
    out = set()
    for r in st.get("runs") or []:
        try:
            out.add(f"{int(r['pipelineId'])}:{int(r['runId'])}")
        except (KeyError, TypeError, ValueError):
            continue
    for name, slot_name in SLOTS.items():
        slot = st.get(slot_name) or {}
        if not isinstance(slot, dict):
            continue
        for rid in [slot.get("runId")] + list(slot.get("previousRuns") or []):
            try:
                if rid:
                    out.add(f"{int(pipelines[name])}:{int(rid)}")
            except (KeyError, TypeError, ValueError):
                continue
    return out


class Train:
    def __init__(self, cfg: dict, gh, ado, guard, now: datetime, log, safefly=None, post=None, feed_headers=None,
                 force_step: str | None = None, token_fn=None, injected: dict | None = None, lease=None, clock=None):
        """`injected` maps a skill request id to its request directory (skill-result); `lease` is the run's Lease
        (None in tests), checked before each cycle advances; `token_fn` gives the email relay's bearer token; `clock`
        gives the current time for the checks made right before a write (default: the tick's time, `now`)."""
        self.cfg = cfg
        self.gh = gh
        self.ado = ado
        self.guard = guard
        self.now = now
        self.clock = clock or (lambda: self.now)
        self._log = log
        self.safefly = safefly
        self.post = post
        self.token_fn = token_fn
        self.lease = lease
        self.agentwork = agentwork_mod.AgentWork(cfg, guard, now, log, injected)
        self._feed_headers = feed_headers
        self.force_step = (force_step or "").strip().upper() or None
        self.cal = Calendar(cfg["calendar"])
        self.labels = cfg["labels"]
        self.limits = cfg.get("limits") or {}
        self.bots = {b.lower() for b in cfg.get("botLogins") or []}
        self.actor = cfg["agent"]["githubActor"].strip().lower()
        guard.stop_check = self._stop_check
        self.runners: dict = {}
        self.cycle_states: dict = {}
        self.issues: dict = {}
        self.control_issue: dict | None = None
        self.gstate: dict = {}
        self.notifier: Notifier | None = None
        self.extra_runs: set = set()
        self.duplicates: list = []
        self.errors_this_tick = 0
        self.errors: list = []  # [{"where", "class"}] for the JSON document: locations and classes, never messages
        self.foreign_notes: list = []
        self.foreign_gaps: list | None = None  # what scan_foreign couldn't check this tick; None until it finishes
        self._snapshot = None
        self._pending_stop: dict | None = None
        self._resume_by: str | None = None
        self._label_override: bool | None = None
        self._label_by: str | None = None
        self._labelled: list | None = None
        self._stopped_mid_tick = False
        self._comment_cursor: str | None = None
        self._cursor_behind = False  # the comment listing stopped early: save the cursor whenever it moves
        self._requesters: dict = {}
        self._error_keys: set = set()
        self._cache: dict = {}
        self._pending_read: dict = {}  # {comment id: comment, or None once deleted}: pending commands read this tick
        self.control_unsaved = False  # save() began writing the control state and didn't finish: no heartbeat

    # --- services the cycles use --------------------------------------------------------
    def log(self, msg: str):
        self._log(msg)

    def cached(self, key: str, fn):
        """Memoize a read for the rest of this tick."""
        if key not in self._cache:
            self._cache[key] = fn()
        return self._cache[key]

    def forget(self, key: str):
        """Drop a memoized read that a write in this tick made stale (main's head after a merge)."""
        self._cache.pop(key, None)

    def fetch(self, url: str, headers: dict | None = None) -> bytes:
        return net.request("GET", url, headers)[2]

    def feed_headers(self) -> dict:
        if callable(self._feed_headers):
            return dict(self.cached("feed_headers", self._feed_headers) or {})
        return dict(self._feed_headers or {})

    def checkpoint(self, runner):
        """Write a cycle's state and title to its tracking issue when they changed."""
        issue = runner.issue
        if not issue or not issue.get("number"):
            return
        body = state_mod.render(runner.markdown(), runner.st, int(self.limits.get("issueBodyMaxChars", 65000)))
        fields = {}
        if (issue.get("body") or "").replace("\r\n", "\n") != body:
            fields["body"] = body
        title = issue_title(runner.cyc, runner.version)
        if issue.get("title") != title:
            fields["title"] = title
        if fields:
            self.gh.update_issue(issue["number"], bypass=True, **fields)
            issue.update(fields)

    def pid(self, name: str) -> int:
        return int(self.cfg["ado"]["pipelines"][name])

    def open_runners(self) -> list:
        return sorted((r for r in self.runners.values() if r.phase not in _TERMINAL), key=lambda r: r.cyc.id)

    def held_runs(self, runner: CycleRunner, pipeline: str) -> list:
        """[(key, record)] of the runs of `pipeline` that scan_foreign held: queued outside the train for `runner`'s
        release candidate before the cycle got to the step that would queue them. Oldest first. A run the cycle
        tracks by now is marked "adopted", and one that was cancelled or failed since is marked "noted" (scan_foreign
        classifies it again if a stage of it is rerun); neither is returned. Reading a run's status can raise
        HttpError."""
        build_id = _int((runner.st.get("candidate") or {}).get("buildId"))
        if not build_id:
            return []
        pid, tracked = self.pid(pipeline), state_runs(runner.st, self.cfg["ado"]["pipelines"])
        records = sorted(((key, rec) for key, rec in (self.gstate.get("foreign") or {}).items()
                          if rec.get("action") in ("held", "adopted") and _int(rec.get("pipelineId")) == pid
                          and _int(rec.get("pinned")) == build_id),
                         key=lambda kv: kv[1].get("queuedAt") or "")
        out = []
        for key, rec in records:
            if key in tracked:
                rec["action"] = "adopted"
            elif _ended_badly(runner.build(rec["runId"])):
                rec.update(action="noted", endedBadly=True, at=iso(self.now))
            else:
                out.append((key, rec))
        return out

    def runner_for_issue(self, number) -> CycleRunner | None:
        for runner in self.runners.values():
            if runner.issue_number == number:
                return runner
        return None

    def _control_link(self) -> Link | None:
        ci = self.control_issue
        if ci and ci.get("html_url"):
            return Link(f"Release train control #{ci['number']}", ci["html_url"])
        return None

    def _control_ref(self) -> str:
        return f"control issue #{self.control_issue['number']}" if self.control_issue else "the control issue"

    def _agent_link(self) -> Link | None:
        url = (self.cfg.get("agent") or {}).get("portalUrl")
        return Link("Release-train agent", url) if url else None

    @property
    def halted(self) -> bool:
        """This run may write nothing more: it lost the lease, or a write answered as an unexpected actor."""
        return bool((self.lease is not None and getattr(self.lease, "lost", False))
                    or getattr(self.gh, "actor_mismatch", False))

    # --- errors -------------------------------------------------------------------------
    def _error(self, where: str, exc: BaseException):
        """Log an unexpected error; email when the same error recurs on consecutive ticks (then daily)."""
        self.errors_this_tick += 1
        entry = {"where": json_where(where), "class": type(exc).__name__}
        if entry not in self.errors:
            self.errors.append(entry)
        first_line = (str(exc).strip().splitlines() or [""])[0]
        key = _error_key(where, exc)
        trace = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
        self.log(f"ERROR in {where}: {type(exc).__name__}: {exc}\n{trace}")
        if key in self._error_keys:
            return
        self._error_keys.add(key)
        errors = self.gstate.setdefault("errors", {})
        rec = errors.get(key) or {}
        last = _ts(rec.get("last"))
        if last is None or self.now - last > ERROR_RESET:
            rec = {"count": 0, "first": iso(self.now)}
        rec.update(count=int(rec.get("count") or 0) + 1, last=iso(self.now), where=where[:100])
        rec["class"] = type(exc).__name__
        errors[key] = rec
        if rec["count"] < 2 or self.notifier is None or self.halted:
            return
        links = [link for link in (self._agent_link(),) if link]
        mail = Email(
            subject=subject(None, "ERROR", f"conductor error in {where}"[:150]),
            title=f"Release train conductor error: {where}",
            what=(f"The conductor hit the same error on consecutive ticks since {fmt_pt(_ts(rec['first']))}: "
                  f"{type(exc).__name__}: {scrub(first_line)}"),
            steps=["Open the conductor log for the traceback: in the release-train agent's terminal, the newest "
                   "files under `~/release-train/logs/` (named by time, command and run id).",
                   "Fix the cause: missing permissions, an expired credential, an API change, or a hand-edited "
                   "state block on a tracking issue.",
                   "Other cycles and steps keep running; to halt everything meanwhile, comment `/release stop "
                   "<reason>` on the control issue."],
            links=links,
            resume="The conductor retries on every tick (every 30 minutes); this email repeats daily while the "
                   "error persists.")
        try:
            try:
                self.notifier.send(mail, key=f"error:{key}", repeat=DAILY)
            except StopUnknown:
                # The stop state can't be read (often the same outage): the alias still needs to hear about it.
                self.notifier.send(mail, key=f"error:{key}", repeat=DAILY, bypass=True)
        except _CONTROL:
            pass
        except Exception as exc2:  # noqa: BLE001 - never let the error email hide the error
            self.log(f"WARN: couldn't send the error email: {exc2}")

    # --- load ---------------------------------------------------------------------------
    def _max_chars(self) -> int:
        return int(self.limits.get("issueBodyMaxChars", 65000))

    def _control_title(self) -> str:
        return self.cfg.get("controlIssueTitle") or "Release train control"

    def _bot_login(self, login: str | None) -> bool:
        login = (login or "").lower()
        return login.endswith("[bot]") or login in self.bots or login.replace("[bot]", "") in self.bots

    def _opened_by_train(self, issue: dict) -> bool:
        return ((issue.get("user") or {}).get("login") or "").lower() == self.actor

    def _train_issue(self, issue: dict, what: str = "a release-train state block") -> bool:
        """True when the train opened the issue (as agent.githubActor). Only those issues hold its state, take its
        commands and stop it with the stop label: the `release-train` label alone (triage access) never gives control
        of the train. For any other issue, logs that its `what` is ignored."""
        if self._opened_by_train(issue):
            return True
        login = ((issue.get("user") or {}).get("login") or "").lower()
        self.log(f"WARN: #{issue['number']} has {what}, but the train didn't open it (@{login or 'unknown'} did); "
                 "ignored")
        return False

    def _own_issues(self) -> dict:
        """{number: issue} of the `release-train` issues the train opened: the open ones, and the closed ones updated
        within CLOSED_WINDOW. GitHub filters on the creator, so issues others label can't push the train's own out of
        the listing. Raises IncompleteListing when a listing doesn't end: an issue beyond it could hold the control
        state or a cycle's, and a run that missed it would start that state again."""
        label = self.labels["train"]
        found: dict = {}
        for state, pages, since in (("open", 5, None), ("closed", 3, iso(self.now - CLOSED_WINDOW))):
            try:
                issues = self.gh.list_issues(label, state=state, max_pages=pages, since=since, creator=self.actor,
                                             complete=True)
            except IncompleteListing as exc:
                window = f" updated in the last {CLOSED_WINDOW.days} days" if since else ""
                raise IncompleteListing(
                    f"the train opened {len(exc.items)} or more {state} `{label}` issues{window}, as many as it reads, "
                    "so it can't tell whether one more holds its control or cycle state, and the run stops here. "
                    f"Remove the `{label}` label from the ones it no longer needs", exc.items) from exc
            for issue in issues:
                found.setdefault(int(issue["number"]), issue)
        return found

    def load(self) -> list:
        """Read the control issue and every cycle's tracking issue. Returns (where, error) problems to report."""
        found = self._own_issues()
        controls, cycles, problems = [], {}, []
        for number in sorted(found):
            issue = found[number]
            st = state_mod.extract(issue.get("body"))
            if not isinstance(st, dict) or not self._train_issue(issue):
                continue
            if st.get("control"):
                controls.append((issue, st))
            elif isinstance(st.get("cycle"), str):
                cycles.setdefault(st["cycle"], []).append((issue, st))
            else:
                self.log(f"WARN: #{number} has a release-train state block without a cycle; ignored")
                continue
            self.issues[number] = issue
        self._load_control(controls)
        pipelines = self.cfg["ado"]["pipelines"]
        for cid, entries in sorted(cycles.items()):
            (issue, st), dups = entries[0], entries[1:]
            for dup, dup_st in dups:
                self.duplicates.append((dup, issue))
                self.extra_runs |= state_runs(dup_st, pipelines)
            try:
                cyc = self.cal.cycle(date.fromisoformat(cid))
            except (TypeError, ValueError) as exc:
                self.extra_runs |= state_runs(st, pipelines)
                text = (f"tracking issue #{issue['number']} is for cycle {cid}, which isn't on the release grid "
                        f"({exc}). Restore calendar.anchorTarget/cadenceDays in config.json, or close the issue.")
                if issue.get("state") == "open":
                    problems.append((f"load #{issue['number']}", ValueError(text)))
                else:
                    self.log(f"WARN: {text}")
                continue
            self.runners[cid] = CycleRunner(self, cyc, issue, st)
            self.cycle_states[cid] = st
        return problems

    def peek(self) -> dict:
        """A read-only load (claim-skill): the control state, and {cycle id: (issue, state)} of the tracking issue
        load() would use for each cycle. Writes nothing: no control issue is created or reopened."""
        found = self._own_issues()
        controls, cycles = [], {}
        for number in sorted(found):
            issue = found[number]
            st = state_mod.extract(issue.get("body"))
            if not isinstance(st, dict) or not self._train_issue(issue):
                continue
            if st.get("control"):
                controls.append((issue, st))
            elif isinstance(st.get("cycle"), str):
                try:
                    self.cal.cycle(date.fromisoformat(st["cycle"]))
                except (TypeError, ValueError):
                    continue
                cycles.setdefault(st["cycle"], (issue, st))
            else:
                continue
            self.issues[number] = issue
        controls.sort(key=lambda e: (e[0].get("state") != "open", int(e[0]["number"])))
        if controls:
            self.control_issue, self.gstate = controls[0]
            for dup, dup_st in controls[1:]:
                if dup.get("state") == "open" and dup_st.get("stopped") and not self.gstate.get("stopped"):
                    self.gstate["stopped"] = dup_st["stopped"]
        return cycles

    def _load_control(self, controls: list):
        """The lowest-numbered open control issue wins; open duplicates hand over their stop record."""
        controls.sort(key=lambda e: (e[0].get("state") != "open", int(e[0]["number"])))
        if controls:
            self.control_issue, self.gstate = controls[0]
        self._snapshot = self._stable()
        self.gstate.setdefault("schemaVersion", 1)
        self.gstate["control"] = True
        self.gstate.setdefault("since", iso(self.now))
        for dup, dup_st in controls[1:]:
            self.duplicates.append((dup, self.control_issue))
            if dup.get("state") == "open" and dup_st.get("stopped") and not self.gstate.get("stopped"):
                self.gstate["stopped"] = dup_st["stopped"]
                self.log(f"took the stop record of duplicate control issue #{dup['number']}")
        if self.control_issue is None:
            self.control_issue = self._create_control()
        elif self.control_issue.get("state") != "open":
            self.gh.update_issue(int(self.control_issue["number"]), bypass=True, state="open")
            self.control_issue["state"] = "open"
            self.log(f"reopened control issue #{self.control_issue['number']}")

    def _create_control(self) -> dict | None:
        for key, (color, desc) in LABEL_INFO.items():
            try:
                self.gh.ensure_label(self.labels[key], color, desc, bypass=True)
            except _CONTROL:
                pass
            except HttpError as exc:
                self.log(f"WARN: couldn't create label '{self.labels[key]}': {exc}")
        body = state_mod.render(state_mod.control_markdown(self.gstate), self.gstate, self._max_chars())
        try:
            issue = self.gh.create_issue(self._control_title(), body, [self.labels["train"]], bypass=True)
        except DryRunStop:
            self.log("DRY-RUN: there is no control issue; the train state stays in memory for this run")
            return None
        if not issue:
            return None
        self.issues[int(issue["number"])] = issue
        self.log(f"created control issue #{issue['number']}")
        return issue

    def _stable(self) -> str:
        """The control state without the fields every tick touches (decides whether a save is needed)."""
        return json.dumps({k: v for k, v in self.gstate.items() if k not in VOLATILE}, sort_keys=True, default=str)

    def _make_notifier(self):
        footer = [self._control_link(), self._agent_link()]
        self.notifier = Notifier(self.cfg, self.guard, self.gstate, self.now, self.log,
                                 footer_links=[link for link in footer if link], post=self.post, token_fn=self.token_fn)

    # --- stop and resume ----------------------------------------------------------------
    def _stop_label_hits(self, warn: bool = False) -> list:
        """The open issues the train opened that carry both its label and the stop label, newest first. The stop label
        on any other issue, even one labelled `release-train`, is ignored (logged with `warn`). Raises
        IncompleteListing when a full page of issues carries both labels: one of the train's own could be beyond it."""
        stop_label = self.labels["stopped"]
        try:
            hits = self.gh.list_issues(f"{self.labels['train']},{stop_label}", state="open", max_pages=1,
                                       complete=True)
        except IncompleteListing as exc:
            raise IncompleteListing(
                f"{len(exc.items)} or more open issues carry both the `{self.labels['train']}` and the `{stop_label}` "
                f"label, and the train reads only the newest {len(exc.items)}, so it could miss one of its own; "
                "remove the stop label from the issues it didn't open", exc.items) from exc
        if warn:
            return [h for h in hits if self._train_issue(h, f"the `{stop_label}` label")]
        return [h for h in hits if self._opened_by_train(h)]

    def _labelled_issues(self) -> list:
        """The train's open issues carrying the stop label, each re-read to confirm (cached for the tick). The label on
        an issue the train didn't open is ignored, and nothing is written to that issue."""
        if self._labelled is not None:
            return self._labelled
        stop_label = self.labels["stopped"]
        found = {int(i["number"]): i for i in self._stop_label_hits(warn=True)}
        ci = self.control_issue
        if ci and stop_label in _label_names(ci):
            found.setdefault(int(ci["number"]), ci)
        out = []
        for number in sorted(found):
            fresh = self._still_labelled(number, stop_label)
            if fresh:
                out.append(fresh)
        self._labelled = out
        return out

    def _still_labelled(self, number: int, stop_label: str) -> dict | None:
        """The issue re-read when it's open and still carries the stop label (label listings can lag), else None."""
        fresh = self.gh.get_issue(number)
        return fresh if fresh.get("state") == "open" and stop_label in _label_names(fresh) else None

    def _label_actor(self, number, event: str, bot: str | None = None) -> str | None:
        """`@login` of whoever last added (event="labeled") or removed ("unlabeled") the stop label on an issue;
        `bot` when that was a bot (the train itself), None when unknown."""
        stop_label = self.labels["stopped"]
        try:
            events = self.gh.issue_events(int(number))
        except HttpError as exc:
            self.log(f"WARN: can't read the events of #{number}: {exc}")
            return None
        for ev in reversed(events or []):
            if ev.get("event") != event or (ev.get("label") or {}).get("name") != stop_label:
                continue
            actor = ev.get("actor") or {}
            login = actor.get("login")
            if not login:
                return None
            if actor.get("type") == "Bot" or self._bot_login(login):
                return bot
            return f"@{login}"
        return None

    def _normalize_labels(self, labelled: list) -> list:
        """The stop label lives on the control issue only: move it there from cycle issues."""
        ci = self.control_issue
        if not ci:
            return labelled
        stop_label, cnum = self.labels["stopped"], int(ci["number"])
        others = [i for i in labelled if int(i["number"]) != cnum]
        if not others:
            return labelled
        if self._label_by is None:
            self._label_by = self._label_actor(others[0]["number"], "labeled")
        if len(others) == len(labelled):
            self.gh.add_labels(cnum, [stop_label], bypass=True)
        for issue in others:
            number = int(issue["number"])
            self.gh.remove_label(number, stop_label, bypass=True)
            self.gh.comment(number, f"Moved the `{stop_label}` label to {self._control_ref()}: a stop applies to the "
                                    "whole train and is managed there. Remove the label there, or comment "
                                    "`/release resume` there, to resume.", bypass=True)
        if stop_label not in _label_names(ci):
            ci["labels"] = list(ci.get("labels") or []) + [{"name": stop_label}]
        self._labelled = [ci]
        return self._labelled

    def evaluate_stop(self):
        """Stop or resume the train from the stop label, stop/resume commands and auto-pause."""
        label_on = self._label_override
        if label_on is None and self._retry_stop_label():
            label_on = True
        if label_on is None:
            try:
                label_on = bool(self._normalize_labels(self._labelled_issues()))
            except (HttpError, IncompleteListing) as exc:
                self._error("stop label check", exc)
        was = bool(self.gstate.get("stopped"))
        # An unreadable label never resumes the train.
        want = bool(label_on) or bool(self._pending_stop) or (label_on is None and was)
        if want != was:
            self._adopt_remote()
            was = bool(self.gstate.get("stopped"))
        if want == was:
            if was:
                rec = self.gstate["stopped"]
                self.guard.mark_stopped(rec.get("reason") or "stopped")
                if rec.get("noticePending"):
                    self._stop_notice(rec, None, comment=False)
            else:
                self.guard.clear_stopped()
                notice = self.gstate.get("resumeNotice")
                if notice:
                    self._resume_notice(notice, notice.get("by") or "a maintainer", [], comment=False)
        elif want:
            self._do_stop()
        else:
            self._do_resume()
        self._pending_stop = None

    def _add_stop_label(self) -> bool:
        if not self.control_issue or not self.control_issue.get("number"):
            return False
        try:
            self.gh.add_labels(int(self.control_issue["number"]), [self.labels["stopped"]], bypass=True)
        except HttpError as exc:
            self.log(f"WARN: can't add the stop label to {self._control_ref()}: {exc}")
            return False
        return True

    def _retry_stop_label(self) -> bool:
        """A stop whose label couldn't be added stays in force (never fail open); retry adding the label."""
        if not (self.gstate.get("stopped") or {}).get("labelPending"):
            return False
        self._adopt_remote()
        rec = self.gstate.get("stopped") or {}
        if not rec.get("labelPending"):
            return False
        if self._add_stop_label():
            rec.pop("labelPending", None)
        return True

    def _stop_meta(self) -> dict:
        pending = self._pending_stop or {}
        if pending.get("source") in ("command", "auto"):
            return dict(pending)
        by = self._label_by
        if by is None and self.control_issue:
            by = self._label_actor(self.control_issue["number"], "labeled", bot=TRAIN_BY)
        return {"source": "label", "by": by or "a maintainer",
                "reason": f"the `{self.labels['stopped']}` label was added to {self._control_ref()}"}

    def _adopt_remote(self) -> dict | None:
        """Re-read the control issue (its body and labels) and merge its email dedup records, so a save never drops
        a record written since this tick loaded the issue."""
        ci = self.control_issue
        if not ci or not ci.get("number"):
            return None
        try:
            fresh = self.gh.get_issue(int(ci["number"]))
        except HttpError as exc:
            self.log(f"WARN: can't re-read {self._control_ref()}: {exc}")
            return None
        rst = state_mod.extract(fresh.get("body")) or {}
        ci.update(body=fresh.get("body"), title=fresh.get("title"), labels=fresh.get("labels") or [])
        emails = self.gstate.setdefault("emails", {})
        for key, rec in (rst.get("emails") or {}).items():
            mine = emails.get(key)
            if isinstance(rec, dict) and (mine is None or (_ts(rec.get("lastSent")) or _EPOCH)
                                          > (_ts(mine.get("lastSent")) or _EPOCH)):
                emails[key] = rec
        return rst

    def _do_stop(self):
        meta = self._stop_meta()
        rec = {"since": iso(self.now), "by": meta.get("by") or "a maintainer",
               "reason": str(meta.get("reason") or "no reason given")[:500], "source": meta.get("source") or "label"}
        if meta.get("url"):
            rec["url"] = meta["url"]
        for flag in ("cancelPending", "labelPending"):
            if meta.get(flag):
                rec[flag] = True
        self.gstate["stopped"] = rec
        self.gstate.pop("resumeNotice", None)
        self.guard.mark_stopped(rec["reason"])
        self.log(f"train STOPPED by {rec['by']}: {rec['reason']}")
        cancel = self.cancel_pending() if rec.get("cancelPending") else None
        self._stop_notice(rec, cancel, meta.get("requester"), meta.get("note"))

    def _resume_how(self) -> str:
        return (f"Resume with `/release resume` on {self._control_ref()}, or by removing the "
                f"`{self.labels['stopped']}` label from it.")

    def _stop_notice(self, rec: dict, cancel: dict | None, requester: str | None = None, note: str | None = None,
                     comment: bool = True):
        """The stop confirmation: one email listing everything in flight, and a control-issue comment.
        `requester` and `note` go to the email only (they may name people), so they aren't kept for a retry: a failed
        email sets `noticePending` on the stop record, and later ticks resend it (without the comment)."""
        when, by, reason = fmt_pt(_ts(rec.get("since"))), rec.get("by") or "a maintainer", rec.get("reason") or ""
        inflight, prs = [], []
        for runner in self.open_runners():
            try:
                inflight += [r for r in runner.inflight_runs() if not r.get("retired")]
                prs += runner.open_bot_prs()
            except HttpError as exc:
                self.log(f"WARN: [{runner.cyc.id}] can't list what is in flight: {exc}")
        approvals = sorted((self.gstate.get("approvals") or {}).values(),
                           key=lambda e: (e.get("cycle") or "", e.get("since") or ""))
        sections = [("Why the train paused", note)] if note else []
        if inflight:
            sections.append(("Runs still in flight", Table(
                ["Cycle", "Pipeline", "Run", "Status"],
                [[r["cycle"], r["label"], Link(str(r["runId"]), r["url"]), r.get("status") or ""] for r in inflight])))
        if approvals:
            sections.append(("Approvals still pending (no reminders while the train is stopped)", Table(
                ["Cycle", "Pipeline", "Run", "Stage", "Waiting since", "Link"],
                [[e.get("cycle") or "", e.get("pipelineName") or "", Link(str(e.get("run")), e.get("runUrl") or ""),
                  e.get("stageName") or e.get("stage") or "", fmt_pt(_ts(e.get("since")), with_utc=False),
                  Link("open", e.get("link") or "")] for e in approvals])))
        if prs:
            sections.append(("Open release-train PRs", Table(
                ["Cycle", "PR", "Kind"], [[p["cycle"], Link(f"#{p['number']}", p["url"]), p["kind"]] for p in prs])))
        if cancel is not None:
            rows = ([[c["cycle"], c["label"], Link(str(c["runId"]), c["url"]), "cancelled"]
                     for c in cancel["cancelled"]]
                    + [[s["cycle"], s["label"], Link(str(s["runId"]), s["url"]), f"not cancelled: {s['why']}"]
                       for s in cancel["skipped"]])
            sections.append(("--cancel-pending", Table(["Cycle", "Pipeline", "Run", "Result"], rows) if rows else
                             "No train-queued run was waiting for an approval; nothing was cancelled."))
        elif rec.get("cancelPending"):
            sections.append(("--cancel-pending", f"The stop comment on {self._control_ref()} lists the runs that "
                                                 "were cancelled."))
        steps = ["Ship the emergency release by hand as usual (release 978, then the AKS and Arc rollouts). A 978 run "
                 "queued while the train is stopped is recorded; on resume, any cycle it supersedes is closed, even one "
                 "whose rollout is already queued (its SUPERSEDED email lists the rollout runs to cancel).",
                 "To cancel an EV2 rollout that is already deploying: open the run's 'Ev2 RA - Deploy' log for the EV2 "
                 "portal link, cancel the rollout in the portal, then cancel the ADO run."]
        if not rec.get("cancelPending"):
            steps.append(f"To also cancel the train's runs that are only waiting for an approval, comment `/release "
                         f"stop --cancel-pending <reason>` on {self._control_ref()}. Runs that are already deploying "
                         "are never cancelled automatically.")
        steps.append(self._resume_how())
        auto = rec.get("source") == "auto"
        links = [Link("Run queued outside the train" if auto else "Stop request", rec["url"])] \
            if rec.get("url") else []
        who = f"{by} (requested by {requester})" if requester else by
        mail = Email(
            subject=subject(None, "STOPPED", f"release train stopped by {by}"[:150]),
            title="Release train stopped",
            what=(f"The release train was stopped at {when} by {who}: {reason}. Every automated action is halted for "
                  "all open cycles, including approval emails and hourly reminders. The conductor keeps reading state, "
                  "so the tracking issues stay current."),
            steps=steps, sections=sections, links=links, importance="High",
            resume=("Nothing runs until the train is resumed. On resume the conductor re-syncs from main and the ADO "
                    "run history: cycles an emergency release superseded are closed; the others continue."))
        try:
            self.notifier.send(mail, key=f"control:stopped:{rec.get('since')}", bypass=True)
            rec.pop("noticePending", None)
        except Exception as exc:  # noqa: BLE001 - the stop itself already happened
            rec["noticePending"] = True
            self._error("stop email", exc)
        if not comment:
            return
        lines = [f"**Release train stopped** at {when} by {_neutralize(by)}: {_neutralize(reason)}", "",
                 "Every automated action is halted for all open cycles, including approval emails and reminders. "
                 "The tracking issues keep updating."]
        if cancel is not None:
            lines += ["", self._cancel_text(cancel)]
        lines += ["", self._resume_how()]
        self._control_comment("\n".join(lines))

    def _control_comment(self, body: str):
        if not self.control_issue:
            return
        try:
            self.gh.comment(int(self.control_issue["number"]), body, bypass=True)
        except HttpError as exc:
            self.log(f"WARN: can't comment on {self._control_ref()}: {exc}")

    def _do_resume(self):
        rec = self.gstate.pop("stopped", None) or {}
        self.guard.clear_stopped()
        by = self._resume_by
        if by is None and self.control_issue:
            by = self._label_actor(self.control_issue["number"], "unlabeled", bot=TRAIN_BY)
        if by is None:
            by = "a maintainer"
        self.log(f"train RESUMED by {by}")
        superseded = []
        try:
            superseded = self.supersede()
        except StopUnknown as exc:
            self._stopped_mid_tick = True
            self._error("stop check", exc)
        except Stopped as exc:
            self._stopped_mid_tick = True
            self.log(f"stopped again while re-syncing: {exc}")
        except DryRunStop as exc:
            self.log(f"DRY-RUN: re-sync stopped at: {exc}")
        except Exception as exc:  # noqa: BLE001
            self._error("re-sync on resume", exc)
        self._resume_notice(rec, by, superseded)
        for runner in self.open_runners():
            runner.event(f"train resumed by {by}")
            runner.st.pop("stopNoted", None)

    def _resume_notice(self, rec: dict, by: str, superseded: list, requester: str | None = None,
                       comment: bool = True):
        """The resume confirmation email and control-issue comment. A failed email is kept as `resumeNotice` in the
        control state (without the requester or the superseded list, which get their own emails), and later ticks
        resend it (without the comment) until it goes out or the train stops again."""
        resumed = _ts(rec.get("resumedAt")) or self.now
        open_runners = self.open_runners()
        sections = []
        if superseded:
            sections.append(("Closed as superseded by a release made while the train was stopped", Table(
                ["Cycle", "Version", "Superseded by", "Tracking issue"],
                [[r.cyc.id, f"v{r.version}", f"v{f.get('version')} (release run {f.get('runId')})", self._issue_cell(r)]
                 for r, f in superseded])))
        if open_runners:
            sections.append(("Continuing", Table(
                ["Cycle", "Version", "Step", "Tracking issue"],
                [[r.cyc.id, f"v{r.version}" if r.version else "-", r.phase, self._issue_cell(r)]
                 for r in open_runners])))
        steps = []
        if any((r.st.get("aks") or {}).get("runId") for r, _f in superseded):
            steps.append("For a superseded cycle whose rollout was already queued, cancel any rollout runs its "
                         "SUPERSEDED email lists: they roll out the cycle's release candidate after the release that "
                         "superseded it.")
        if superseded:
            steps.append("To ship a superseded cycle anyway, comment `/release restart` on its tracking issue: it "
                         "re-runs the cycle from the version bump. Otherwise the next cycle starts on schedule.")
        rollouts = [r for r in open_runners if r.phase in ("ROLLOUT_AKS", "ROLLOUT_ARC")]
        if rollouts:
            refs = ", ".join(r.issue_ref() for r in rollouts)
            steps.append(f"If a rollout run was cancelled during the stop, comment `/release skip` on that cycle's "
                         f"tracking issue ({refs}) to close the cycle; otherwise the train keeps following the run.")
        steps.append("Nothing else is needed: approval emails and reminders restart on the next tick.")
        since = rec.get("since") or iso(self.now)
        who = f"{by} (requested by {requester})" if requester else by
        mail = Email(
            subject=subject(None, "RESUMED", f"release train resumed by {by}"[:150]),
            title="Release train resumed",
            what=f"The release train was resumed at {fmt_pt(resumed)} by {who}; it was stopped since "
                 f"{fmt_pt(_ts(rec.get('since')))} ({rec.get('reason') or 'no reason recorded'}).",
            steps=steps, sections=sections, importance="Normal", resume="")
        try:
            self.notifier.send(mail, key=f"control:resumed:{since}", bypass=True)
            self.gstate.pop("resumeNotice", None)
        except Exception as exc:  # noqa: BLE001
            self.gstate["resumeNotice"] = {"since": since, "reason": rec.get("reason"), "by": by,
                                           "resumedAt": iso(resumed)}
            self._error("resume email", exc)
        if not comment:
            return
        lines = [f"**Release train resumed** by {_neutralize(by)} (stopped since {fmt_pt(_ts(rec.get('since')))})."]
        if superseded:
            lines += ["", "Closed as superseded: " + ", ".join(
                f"{r.issue_ref()} (v{r.version}, superseded by v{f.get('version')})" for r, f in superseded)
                + ". Comment `/release restart` on a superseded cycle's issue to ship it anyway."
                + (" Cancel any rollout runs that a superseded cycle's issue lists."
                   if any((r.st.get("aks") or {}).get("runId") for r, _f in superseded) else "")]
        self._control_comment("\n".join(lines))

    @staticmethod
    def _issue_cell(runner):
        return Link(f"#{runner.issue_number}", runner.issue_url) if runner.issue_url else ""

    def _cursor_base(self) -> str:
        base = _ts(self.gstate.get("lastCommentAt")) or _ts(self.gstate.get("since")) or self.now
        return iso(base - COMMENT_OVERLAP)

    def _oldest_command(self) -> datetime:
        """Comments posted before this aren't commands, for process_commands and the stop check alike. An edit bumps
        updated_at, so the listing returns an old comment again once it's edited: that doesn't make it a new command."""
        return (_ts(self._cursor_base()) or self.now) - COMMAND_MAX_AGE

    def _processed(self) -> set:
        return {int(c) for c in self.gstate.get("processedComments") or [] if str(c).isdigit()}

    def _pending_ids(self) -> list:
        """The comment IDs of the commands waiting to be retried (process_commands keeps them)."""
        out = []
        for c in self.gstate.get("pendingCommands") or []:
            cid = int(c) if str(c).isdigit() else 0
            if cid and cid not in out:
                out.append(cid)
        return out

    def _pending_comment(self, comment_id: int) -> dict | None:
        """A pending command's comment, read by ID at most once per tick; None once it was deleted. Raises HttpError
        or ValueError when it can't be read."""
        if comment_id not in self._pending_read:
            try:
                comment = self.gh.get_comment(comment_id)
            except HttpError as exc:
                if exc.status not in (404, 410):
                    raise
                comment = None
            if comment is not None and not isinstance(comment, dict):
                raise ValueError(f"comment {comment_id} isn't an object")
            self._pending_read[comment_id] = comment
        return self._pending_read[comment_id]

    def _command_from(self, comment: dict, processed: set):
        """The `/release` command in a comment on a loaded issue that still needs handling, or None."""
        if commands_mod.issue_number(comment) not in self.issues or int(comment.get("id") or 0) in processed:
            return None
        if commands_mod.is_bot(comment) or self._bot_login((comment.get("user") or {}).get("login")):
            return None
        return commands_mod.parse(comment)

    def _stop_check(self) -> str | None:
        """Guard hook run before mutations (throttled): the reason the train must stop right now, else None.
        The stop label counts only on the train's own issues, as in _labelled_issues. It reads the comments the way
        process_commands does: an old comment edited into a command isn't one (see _oldest_command), while a pending
        command counts whatever its age.
        Raises StopUnknown when the stop label or commands can't be read, or only in part (a label or comment listing
        that didn't end, or a pending command whose comment can't be read): an unreadable stop never permits a write."""
        try:
            stop_label = self.labels["stopped"]
            hits = self._stop_label_hits()
            if self._label_override is False:
                # `/release resume` removed the label this tick and the listing can lag: trust only a fresh read.
                hits = [h for h in hits if self._still_labelled(int(h["number"]), stop_label)]
            if hits:
                return f"the `{stop_label}` label is on #{hits[0]['number']}"
            processed, latest = self._processed(), None
            pending, oldest = self._pending_ids(), self._oldest_command()
            comments = list(self.gh.comments_since(self._comment_cursor or self._cursor_base()))
            listed = {_int(c.get("id")) for c in comments}
            comments = [c for c in comments if _int(c.get("id")) in pending or not _too_old(c, oldest)]
            # The cursor moves on past the commands waiting to be retried: read those by ID.
            comments += [self._pending_comment(cid) for cid in pending if cid not in processed and cid not in listed]
            for comment in comments:
                cmd = self._command_from(comment, processed) if comment is not None else None
                if cmd is None or cmd.name not in commands_mod.CONTROL_COMMANDS:
                    continue
                if not commands_mod.authorized(self.gh.permission(cmd.author)):
                    continue
                if latest is None or (cmd.created_at, cmd.comment_id) > (latest.created_at, latest.comment_id):
                    latest = cmd
            if latest is not None and latest.name == "stop":
                return f"/release stop by @{latest.author}: {latest.reason or 'no reason given'}"
        except Exception as exc:  # noqa: BLE001 - HTTP, network or malformed responses all fail closed
            what = f"HTTP {exc.status}" if isinstance(exc, HttpError) else type(exc).__name__
            raise StopUnknown(f"the stop label and commands can't be read ({what}); no automated change is made "
                              "until they can") from exc
        return None

    def stop_reason(self) -> str | None:
        """After peek(): why the train must stop right now (the stop label or a pending `/release stop`), else None.
        Raises StopUnknown when that can't be read. claim-skill claims nothing while the train is stopping."""
        return self._stop_check()

    def cancel_pending(self) -> dict:
        """Cancel the train's release and rollout runs that are only waiting for an approval. A run with any job
        running other than an EV2 approval job (it is deploying) isn't cancelled.

        Each run is read to decide, then read again after the token and the guard's checks, which can be slow; the
        guard's lease check then runs once more, right before the cancel is sent. A run that started deploying,
        stopped waiting or finished in between, or that can't be read again, isn't cancelled. ADO can't make a cancel
        conditional on the run's state, so a job that starts while the cancel request itself is on its way is still
        cancelled with the run."""
        out = {"cancelled": [], "skipped": []}
        wanted = {self.pid(name) for name in ROLLOUT_SLOTS}
        for runner in self.open_runners():
            for r in runner.st.get("runs") or []:
                pid, rid = int(r["pipelineId"]), int(r["runId"])
                if pid not in wanted or r.get("retired"):
                    continue
                label = r.get("label") or self.ado.pipeline_name(pid)
                item = {"cycle": runner.cyc.id, "label": label, "runId": rid, "url": self.ado.results_url(rid)}
                try:
                    blocker = self._cancel_blocker(pid, rid)
                except HttpError as exc:
                    self.log(f"WARN: can't read {label} run {rid}: {exc}")
                    out["skipped"].append(dict(item, why="couldn't be read"))
                    continue
                if blocker == "finished":
                    continue
                if blocker:
                    out["skipped"].append(dict(item, why=CANCEL_SKIPS[blocker]))
                    continue
                try:
                    self.ado.cancel(rid, f"cancel {label} run {rid} (/release stop --cancel-pending)", bypass=True,
                                    recheck=functools.partial(self._cancel_recheck, label, pid, rid))
                except NotCancelled as exc:
                    self.log(f"WARN: not cancelling {label} run {rid}: it {exc}")
                    out["skipped"].append(dict(item, why=str(exc)))
                    continue
                except HttpError as exc:
                    self.log(f"WARN: can't cancel {label} run {rid}: {exc}")
                    out["skipped"].append(dict(item, why=f"the cancel failed (HTTP {exc.status})"))
                    continue
                out["cancelled"].append(item)
                runner.event(f"cancelled {label} run {rid}: the train was stopped with --cancel-pending")
        return out

    def _cancel_blocker(self, pid: int, rid: int, retries: int | None = None) -> str | None:
        """Why --cancel-pending must leave the run alone now ("finished", "deploying" or "not waiting"), or None.
        Reads the run and its timeline afresh; raises HttpError when either can't be read."""
        if self.ado.build(rid, retries=retries).get("status") == "completed":
            return "finished"
        tl = self.ado.timeline(pid, rid, cache=False, retries=retries)
        if any((x.get("type") or "").lower() == "job" and x.get("state") == "inProgress"
               and not (x.get("identifier") or "").endswith(".approval.__default") for x in tl.records):
            return "deploying"
        return None if tl.waits() else "not waiting"

    def _cancel_recheck(self, label: str, pid: int, rid: int) -> str | None:
        """Ado.cancel's last read, after the token and the guard's checks: why the run mustn't be cancelled after all,
        or None. The reads aren't retried, so they stay short, and the guard checks the lease again after them
        (Guard.permit). A run that can't be read again isn't cancelled."""
        try:
            blocker = self._cancel_blocker(pid, rid, retries=0)
        except HttpError as exc:
            self.log(f"WARN: can't read {label} run {rid} again right before cancelling it: {exc}")
            return "couldn't be read again right before the cancel"
        return f"{CANCEL_VETOES[blocker]} before the cancel could be sent" if blocker else None

    @staticmethod
    def _cancel_text(cancel: dict) -> str:
        parts = []
        if cancel["cancelled"]:
            parts.append("Cancelled (they were only waiting for an approval): " + ", ".join(
                f"[{c['label']} run {c['runId']}]({c['url']})" for c in cancel["cancelled"]) + ".")
        if cancel["skipped"]:
            parts.append("Not cancelled: " + "; ".join(
                f"[{s['label']} run {s['runId']}]({s['url']}) {s['why']}" for s in cancel["skipped"]) + ".")
        return " ".join(parts) or "No train-queued run was waiting for an approval; nothing was cancelled."

    # --- commands -----------------------------------------------------------------------
    def process_commands(self):
        """Handle new `/release` comments on the train's issues, oldest first. Every command gets a reply.

        An edit brings a comment back into the listing, but a comment posted more than a week before the comment
        cursor isn't a command, even once edited into one: it's ignored here and by the guard's stop check alike.

        A command that can't be handled yet (its author's permission or the stop state can't be read, an API call fails,
        or a listing it needs doesn't end) stays unprocessed: its comment ID is kept in `pendingCommands`, and later
        ticks read the comment again by ID and retry it, while the comment cursor moves on past it. The guard's stop
        check reads the pending commands by ID too: a pending `/release stop` that can't be authorized, or a pending
        comment that can't be read, blocks every write. A stop is retried until it's handled; any other command is
        dropped with a reply once it's a day old, and one whose comment was deleted, or edited so it no longer holds a
        command, is dropped quietly. A stop or resume waits for an earlier pending one, or for a pending comment that
        can't be read, so they apply in order. Beyond `limits.maxPendingCommands`, the newest commands that can't be
        handled aren't kept by ID: the cursor stays behind them instead.

        When the comment listing doesn't end (more comments than one listing reads), the commands among the comments
        read are handled now and the cursor stops one second before the last of them, so later ticks read the rest.
        Until they do, the guard's stop check can't read every comment either and blocks every write."""
        base = self._cursor_base()
        try:
            comments, complete = self.gh.comments_since(base), True
        except IncompleteListing as exc:
            self.log(f"WARN: {exc}: the commands among them are handled now, the rest on later ticks")
            comments, complete = exc.items, False
        stamps = [t for t in (_ts(c.get("updated_at")) for c in comments) if t]
        if complete:
            top = max(stamps) if stamps else self.now - COMMENT_OVERLAP
        else:  # the comments not read yet may share the last second read
            top = max(stamps) - timedelta(seconds=1) if stamps else (_ts(base) or self.now - COMMENT_OVERLAP)
        self._cursor_behind = not complete
        prev = _ts(self.gstate.get("lastCommentAt"))
        top = max(top, prev) if prev else top
        oldest = self._oldest_command()
        processed, found = self._processed(), {}
        pending = [cid for cid in self._pending_ids() if cid not in processed]
        for comment in comments:
            if _int(comment.get("id")) in pending:
                self._pending_read[_int(comment.get("id"))] = comment  # retried below, in this latest version
                continue
            if _too_old(comment, oldest):
                continue
            cmd = self._command_from(comment, processed)
            if cmd is not None:
                # `since` keeps a comment updated at that very second; one second earlier is safe either way.
                at = (_ts(comment.get("updated_at")) or _ts(comment.get("created_at"))) - timedelta(seconds=1)
                found[_int(cmd.comment_id)] = (cmd, at, False)
        unread = []
        for cid in pending:
            try:
                comment = self._pending_comment(cid)
            except (HttpError, ValueError) as exc:
                self._error("pending command read", exc)
                unread.append(cid)
                continue
            cmd = self._command_from(comment, processed) if comment is not None else None
            if cmd is None:
                self.log(f"comment {cid} no longer holds a pending `/release` command: dropped")
                continue
            found[cid] = (cmd, None, True)
        # The guard's stop check reads comments from the cursor and the pending commands by ID: until handled, every
        # command stays in its view.
        self._comment_cursor = iso(min([top] + [at for _, at, carried in found.values() if not carried]))
        if found or unread:
            self.guard.recheck()
        held = []
        waiting = "it waits for a command from an earlier tick that couldn't be read yet" if unread else None
        for cmd, at, carried in sorted(found.values(), key=lambda f: (f[0].created_at, f[0].comment_id)):
            control = cmd.name in commands_mod.CONTROL_COMMANDS
            why = waiting if control and waiting else self._handle(cmd, processed)
            if why is None:
                continue
            if cmd.name != "stop" and self.now - (_ts(cmd.created_at) or self.now) >= COMMAND_RETRY:
                self._reply(cmd, f"This command is more than a day old and still couldn't be handled: {why}. The "
                                 "train stopped retrying it; comment it again if it's still needed.", "confused")
                self._mark_processed(cmd.comment_id, processed)
                continue
            self.log(f"`/release {cmd.name}` (comment {cmd.comment_id}) is retried on the next tick: {why}")
            held.append((cmd, at, carried))
            if control and not waiting:
                waiting = "it waits for an earlier `/release stop` or `/release resume` that couldn't be handled yet"
        self._settle(unread, held, top)

    def _settle(self, unread: list, held: list, top: datetime):
        """Keep the commands that can't be handled yet in `pendingCommands` and move the comment cursor past them.
        The ones kept already always stay; beyond the cap, the newest ones keep the cursor behind them instead."""
        cap = int(self.limits.get("maxPendingCommands", 50))
        ids = list(unread) + [_int(cmd.comment_id) for cmd, _, carried in held if carried]
        behind = []
        for cmd, at, carried in held:
            if carried:
                continue
            if len(ids) < cap:
                ids.append(_int(cmd.comment_id))
            else:
                behind.append(at)
        if ids:
            self.gstate["pendingCommands"] = ids
        else:
            self.gstate.pop("pendingCommands", None)
        self._comment_cursor = iso(min([top] + behind))

    def _handle(self, cmd, processed: set) -> str | None:
        """Handle a command and mark it processed: None. Otherwise it stays unprocessed, and this says why."""
        self.log(f"command `/release {cmd.name}` by @{cmd.author} on #{cmd.issue_number}")
        try:
            allowed = commands_mod.authorized(self.gh.permission(cmd.author))
        except HttpError as exc:
            self._error("command permission check", exc)
            return f"the permission check failed ({_http_what(exc)})"
        try:
            if not allowed:
                self._reply(cmd, "Only maintainers (write access or above) can run release-train commands, so this "
                                 "one was ignored.", "confused")
            elif cmd.name == "stop":
                self.cmd_stop(cmd)
            elif cmd.name == "resume":
                self.cmd_resume(cmd)
            else:
                self._cycle_command(cmd)
        except StopUnknown as exc:
            self._error(f"/release {cmd.name}", exc)
            return "the stop state couldn't be read"
        except HttpError as exc:
            self._error(f"/release {cmd.name}", exc)
            return f"a GitHub or ADO call failed ({_http_what(exc)})"
        except IncompleteListing as exc:
            self._error(f"/release {cmd.name}", exc)
            return "a GitHub listing it needs couldn't be read in full"
        self._mark_processed(cmd.comment_id, processed)
        return None

    def _mark_processed(self, comment_id, processed: set):
        processed.add(int(comment_id))
        done = self.gstate.setdefault("processedComments", [])
        done.append(int(comment_id))
        del done[:-int(self.limits.get("maxProcessedComments", 500))]

    def cmd_stop(self, cmd):
        self._label_override = True
        labelled = self._add_stop_label()
        rec, pending = self.gstate.get("stopped"), self._pending_stop or {}
        if rec:
            if not labelled:
                rec["labelPending"] = True
            if self._resume_by:
                text = (f"Cancelled the resume {self._resume_by} requested earlier in this tick: the train stays "
                        "stopped.")
                self._resume_by = None
            else:
                text = (f"The train is already stopped (since {fmt_pt(_ts(rec.get('since')))}, by "
                        f"{_neutralize(rec.get('by') or 'a maintainer')}: {_neutralize(rec.get('reason') or '')}).")
            if cmd.cancel_pending:
                text += " " + self._cancel_text(self.cancel_pending())
            self._reply(cmd, text)
            return
        if pending.get("source") == "command":
            for flag, on in (("cancelPending", cmd.cancel_pending), ("labelPending", not labelled)):
                if on:
                    pending[flag] = True
            also = " Runs that are only waiting for an approval are cancelled too." if cmd.cancel_pending else ""
            self._reply(cmd, f"The train is already stopping (requested by {_neutralize(pending.get('by') or '')} "
                             f"earlier in this tick).{also}")
            return
        meta = {"source": "command", "by": f"@{cmd.author}", "reason": cmd.reason or "no reason given",
                "url": cmd.url}
        if pending.get("source") == "auto":
            meta["reason"] = f"{meta['reason']}; also: {pending.get('reason')}"
            if pending.get("note"):
                meta["note"] = pending["note"]
        for flag, on in (("cancelPending", cmd.cancel_pending), ("labelPending", not labelled)):
            if on:
                meta[flag] = True
        self._pending_stop = meta
        text = ("Stopping the release train: every automated action halts on this tick, including approval emails and "
                f"reminders. A confirmation listing everything in flight follows on {self._control_ref()} and by "
                "email.")
        if cmd.cancel_pending:
            text += (" The train's runs that are only waiting for an approval are cancelled; runs that are already "
                     "deploying are not.")
        if not labelled:
            text += (f" The `{self.labels['stopped']}` label couldn't be added to {self._control_ref()}; the train "
                     "stays stopped and retries.")
        self._reply(cmd, text)

    def cmd_resume(self, cmd):
        pending = self._pending_stop or {}
        if pending.get("source") == "auto":
            why = _neutralize(pending.get("reason") or "a release run was queued outside the train")
            self._reply(cmd, f"Not resumed: {why} (found on this tick), so the train paused itself. Check that run, "
                             "then comment `/release resume` again.", "confused")
            return
        stop_label = self.labels["stopped"]
        for issue in self._labelled_issues():
            self.gh.remove_label(int(issue["number"]), stop_label, bypass=True)
        if self.control_issue and self.control_issue.get("number"):
            self.gh.remove_label(int(self.control_issue["number"]), stop_label, bypass=True)
        self._labelled, self._label_override, self._pending_stop = [], False, None
        rec = self.gstate.get("stopped")
        if rec:
            rec.pop("labelPending", None)
        if rec:
            self._resume_by = f"@{cmd.author}"
            text = ("Resuming the release train: the conductor re-syncs from main and the ADO run history, then "
                    f"continues. A confirmation follows on {self._control_ref()} and by email.")
        elif pending.get("source") == "command":
            text = (f"Cancelled the stop {_neutralize(pending.get('by') or '')} requested earlier in this tick: the "
                    "train keeps running.")
        else:
            text = "The train isn't stopped; nothing to resume."
        self._reply(cmd, text)

    def _cycle_command(self, cmd):
        number = int(cmd.issue_number)
        if cmd.name.startswith("unknown:"):
            self._reply(cmd, f"Unknown command `/release {cmd.name.split(':', 1)[1]}`. {state_mod.COMMANDS_HELP}",
                        "confused")
            return
        runner = self.runner_for_issue(number)
        if runner is None:
            self._reply(cmd, self._not_a_cycle(number, cmd.name), "confused")
            return
        reaction = "+1"
        try:
            text = runner.apply_command(cmd)
        except StopUnknown:
            raise  # the stop state couldn't be read: _handle retries the command on a later tick
        except HttpError:
            raise  # a GitHub or ADO call failed: _handle retries the command later (it still applies only once)
        except Stopped:
            if not self.gstate.get("stopped"):
                self._stopped_mid_tick = True
            text = (f"The train is stopped: comment `/release resume` on {self._control_ref()} first, then repeat "
                    "this command.")
            reaction = "confused"
        except DryRunStop as exc:
            text = f"(dry run) the command stopped at: {exc}"
        except Exception as exc:  # noqa: BLE001 - reply instead of failing the tick
            self._error(f"/release {cmd.name} on #{number}", exc)
            text = ("The command failed with an internal error; the conductor log has the details, and the alias is "
                    "emailed if it recurs. Check the cycle's status above, then try again.")
            reaction = "confused"
        self._reply(cmd, text, reaction)

    def _not_a_cycle(self, number: int, name: str) -> str:
        for dup, orig in self.duplicates:
            if int(dup["number"]) == number and orig:
                return f"This issue duplicates #{orig['number']}; comment there."
        if self.control_issue and _int(self.control_issue.get("number")) == number:
            refs = ", ".join(r.issue_ref() for r in self.open_runners() if r.issue_number)
            return (f"`/release {name}` applies to one release cycle: comment it on that cycle's tracking issue"
                    + (f" ({refs})." if refs else ". No cycle is open right now."))
        return "This issue isn't an open release cycle."

    def _reply(self, cmd, text: str, reaction: str = "+1"):
        """Answer a command on its issue (quoting it, mentioning its author) and react to the comment."""
        name = cmd.name.split(":", 1)[-1]
        args = ("--cancel-pending " if cmd.cancel_pending else "") + (cmd.args or "")
        quoted = _neutralize(f"/release {name} {args}".strip())[:300]
        body = f"> {quoted}\n\n" + (f"@{cmd.author}: " if cmd.author else "") + text
        try:
            self.gh.comment(int(cmd.issue_number), body, bypass=True)
        except HttpError as exc:
            self.log(f"WARN: can't reply to comment {cmd.comment_id}: {exc}")
        try:
            self.gh.react(int(cmd.comment_id), reaction, bypass=True)
        except HttpError as exc:
            self.log(f"WARN: can't react to comment {cmd.comment_id}: {exc}")

    # --- runs queued outside the train ----------------------------------------------------
    def scan_foreign(self):
        """Classify release and rollout runs the train doesn't know yet. A run pinned to an open cycle's candidate is
        adopted once the cycle has reached the step that would queue it (cycle.ADOPT_FROM: 978 after dev validation,
        1196 and 1205 after prod validation). Found earlier, it's held: the train pauses (unless it's already
        stopped), and the cycle follows the run from that step unless it was cancelled or failed by then
        (CycleRunner.follow_held). One that had already been cancelled or had failed when the scan found it is only
        noted, at any step. Any other release run, including one pinned to a closed cycle's candidate, pauses the
        train (unless it failed or the train is already stopped); other rollout runs are only noted. Each pipeline's
        runs since the scan window opened are read a page at a time, and so is every run still in progress, whenever
        it was queued: one queued before the train went live, or before the window, counts too. A run the train only
        noted because it had been cancelled or had failed ("endedBadly", including a held run that was cancelled) is
        classified again once a stage of it is rerun (it's in progress, or it succeeded since), so a rerun release
        can't race the cycles unnoticed; such a run queued before the window is read on its own. `activeRuns` keeps
        each known run known while it's in progress and for about FOREIGN_RETENTION after it was last seen in
        progress, even once its record is pruned or its cycle's issue is no longer loaded. `foreign_gaps` lists what
        couldn't be checked, including a list that didn't reach the start of the window: the cycles queue no release
        or rollout run on a tick whose scan has gaps or didn't finish."""
        start = self._scan_start()
        min_time = iso(start)
        pipelines = self.cfg["ado"]["pipelines"]
        foreign = self.gstate.setdefault("foreign", {})
        active = self.gstate.setdefault("activeRuns", {})
        tracked = set(self.extra_runs)
        for st in self.cycle_states.values():
            tracked |= state_runs(st, pipelines)
        known = tracked | set(foreign) | set(active)
        saved = frozenset(known)  # runs adopted on this tick join activeRuns once their cycle state is saved
        by_candidate = {}
        for runner in self.runners.values():
            build_id = _int((runner.st.get("candidate") or {}).get("buildId"))
            if build_id:
                by_candidate[build_id] = runner
        release_pid = self.pid("release")
        gaps = []
        for name in ROLLOUT_SLOTS:
            pid = self.pid(name)
            label = self.ado.pipeline_name(pid)
            try:
                runs, complete = self.ado.builds_since(pid, min_time, FOREIGN_PAGE, FOREIGN_PAGES)
            except HttpError as exc:
                self._error(f"list {label} runs", exc)
                gaps.append(f"couldn't list the {label} runs")
                runs, complete = [], True
            if not complete:
                # The runs not read could include a release made by hand: hold queueing, and email if it lasts.
                gaps.append(f"couldn't list every {label} run queued since {fmt_pt(start)}, "
                            f"only the newest {len(runs)}")
                self._error(f"list {label} runs", RuntimeError(
                    f"couldn't list every {label} run queued since {min_time}, only the newest {len(runs)}"))
            try:
                live, live_complete = self.ado.active_builds(pid, FOREIGN_PAGE)
            except HttpError as exc:
                self._error(f"list {label} runs in progress", exc)
                gaps.append(f"couldn't list the {label} runs in progress")
                live, live_complete = [], True
            if not live_complete:
                gaps.append(f"couldn't list every {label} run in progress, only {len(live)}")
                self._error(f"list {label} runs in progress", RuntimeError(
                    f"couldn't list every {label} run in progress, only {len(live)}"))
            listed = {_int(b.get("id")): b for b in runs}
            # The in-progress list is read second, so a run in both lists is taken from it: a stage of a run that had
            # ended may have been rerun in between.
            listed.update((_int(b.get("id")), b) for b in live)
            for key, rec in list(foreign.items()):
                # A noted run queued before the window is in neither list once a rerun of it has finished.
                rid = _int(rec.get("runId"))
                if (not rec.get("endedBadly") or _int(rec.get("pipelineId")) != pid or not rid or rid in listed
                        or key in tracked or (_ts(rec.get("queuedAt")) or _EPOCH) >= start):
                    continue
                try:
                    listed[rid] = self.cached(f"build:{rid}", lambda rid=rid: self.ado.build(rid))
                except HttpError as exc:
                    if exc.status == 404:  # deleted: it can't be rerun
                        rec.pop("endedBadly", None)
                        continue
                    self._error(f"read {label} run {rid}", exc)
                    gaps.append(f"couldn't read {label} run {rid}")
            for b in sorted(listed.values(), key=lambda x: x.get("queueTime") or ""):
                rid = _int(b.get("id"))
                key = f"{pid}:{rid}"
                requester = (b.get("requestedFor") or {}).get("displayName")
                if requester:
                    self._requesters[key] = requester
                old = foreign.get(key) or {}
                rerun = bool(old.get("endedBadly")) and key not in tracked and not _ended_badly(b)
                if not rid or (key in known and not rerun):
                    continue
                if rerun:
                    self.log(f"{label} run {rid} had been cancelled or had failed, and a stage of it was rerun since: "
                             "classifying it again")
                try:
                    pinned, tag = self.ado.pinned(pid, rid)
                except HttpError as exc:
                    self._error(f"read {label} run {rid}", exc)
                    gaps.append(f"couldn't read {label} run {rid}")
                    continue
                known.add(key)
                runner = by_candidate.get(pinned) if pinned else None
                open_cycle = runner is not None and runner.phase not in _TERMINAL
                bad = _ended_badly(b)
                if open_cycle and runner.adoptable(pid) and not bad:
                    try:
                        runner.adopt(pid, rid, b.get("queueTime"))
                    except HttpError as exc:
                        self._error(f"adopt {label} run {rid}", exc)
                        gaps.append(f"couldn't adopt {label} run {rid}")
                        continue
                    if rerun:  # as follow_held leaves a held run: adopted again if the cycle's state loses it
                        old.update(action="adopted", at=iso(self.now))
                        old.pop("endedBadly", None)
                    try:
                        self.checkpoint(runner)
                    except HttpError as exc:
                        self.log(f"WARN: [{runner.cyc.id}] can't save the adopted run yet: {exc}")
                    continue
                ended_badly = False
                if open_cycle and not bad:
                    action = "held"
                    self._hold(runner, label, pid, rid, tag, b, key, rerun)
                elif open_cycle or (pid == release_pid and b.get("status") == "completed"
                                    and b.get("result") not in _OK):
                    action, ended_badly = "noted", bad  # classified again if a stage of it is rerun
                    if open_cycle:
                        how = ("was being cancelled" if b.get("status") == "cancelling"
                               else f"had already finished with result {b.get('result')}")
                        runner.event(f"noted {label} run {rid} ({tag or 'unknown build'}), queued outside the train "
                                     f"for the release candidate: it {how}, so the cycle doesn't follow it unless a "
                                     "stage of it is rerun")
                        try:
                            self.checkpoint(runner)
                        except HttpError as exc:
                            self.log(f"WARN: [{runner.cyc.id}] can't save the noted run yet: {exc}")
                elif pid != release_pid:
                    action = "noted"
                    newest = self.open_runners()[-1:]
                    for r in newest:
                        r.event(f"noted {label} run {rid} ({tag or 'unknown build'}), queued outside the train; the "
                                "train doesn't follow it")
                elif self.gstate.get("stopped"):
                    action = "seen-while-stopped"
                else:
                    action = "paused"
                    self._pause_release(label, rid, tag, b, key, rerun)
                version = None
                if tag:
                    try:
                        version = parse_image_tag(tag)["version"]
                    except ValueError:
                        version = None
                foreign[key] = {"action": action, "version": version, "tag": tag, "at": iso(self.now),
                                "queuedAt": b.get("queueTime"), "pipelineId": pid, "runId": rid, "pinned": pinned}
                if ended_badly:
                    foreign[key]["endedBadly"] = True
                self.log(f"{label} run {rid} ({tag}) queued outside the train: {action}")
            for b in live:
                rid = _int(b.get("id"))
                key = f"{pid}:{rid}"
                if not rid or (key not in saved and key not in foreign):
                    continue
                seen = _ts((active.get(key) or {}).get("at"))
                if seen is None or self.now - seen >= ACTIVE_REFRESH:
                    active[key] = {"at": iso(self.now)}
        self.foreign_gaps = gaps

    def _queued_by(self, label: str, rid: int, b: dict, key: str) -> str:
        who = self._requesters.get(key)
        return (f"{label} run {rid} was queued" + (f" by {who}" if who else "")
                + f" at {fmt_pt(_ts(b.get('queueTime')))}")

    def _pause_release(self, label: str, rid: int, tag, b: dict, key: str, rerun: bool = False):
        """A release run the train didn't queue: stop the train so it can't race a release made by hand."""
        try:
            version = parse_image_tag(tag)["version"]
        except ValueError:
            version = None
        if version:
            after = (f"If this run is that release, let it finish: when the train resumes, it closes the open cycles "
                     f"at v{version} or older as superseded, even one whose rollout is already queued (unless its "
                     "release candidate is a build of the same commit as this run's); the cycle's SUPERSEDED email "
                     "lists the rollout runs to cancel.")
            newer = [r for r in self.open_runners() if r.version and version_key(r.version) > version_key(version)]
            if newer:
                after += (" Open cycles at a newer version ("
                          + ", ".join(f"cycle {r.cyc.id}, v{r.version}" + (f", #{r.issue_number}" if r.issue_number
                                                                           else "") for r in newer)
                          + ") continue and ship their own release candidate after it. If one of them lacks this "
                          "release's fixes, merge the fixes to main before its cutoff; once it's past its cutoff, "
                          "comment `/release restart` on its tracking issue after they're merged, or `/release skip` "
                          "to close it and then cancel its runs in ADO.")
        else:
            after = ("The train can't tell which version this run ships, so the open cycles continue when the train "
                     "resumes. If this run is a release that replaces one of them, let it finish and comment "
                     "`/release skip` on that cycle's tracking issue (this works while the train is stopped): the "
                     "reply lists the cycle's runs still in flight, to cancel in ADO.")
        self._auto_pause(rid, f"{label} run {rid} ({tag or 'unknown build'}) was queued outside the train",
                         f"{self._queued_by(label, rid, b, key)}, pinned to "
                         f"{tag or 'a build the train could not read'}, which isn't the release candidate of an open "
                         "cycle." + (RERUN_NOTE if rerun else "") + " The train paused itself so it doesn't race a "
                         f"release made by hand, such as an emergency release. {after} If it was queued by mistake, "
                         "cancel it. Then resume the train.")

    def _hold(self, runner: CycleRunner, label: str, pid: int, rid: int, tag, b: dict, key: str, rerun: bool = False):
        """A run queued for an open cycle's candidate before the cycle got to the step that would queue it: the cycle
        follows it from that step (CycleRunner.follow_held), and until then the train pauses, so the run doesn't go
        ahead of the cycle's checks unnoticed."""
        gate = runner.adopt_gate(pid)
        runner.event(f"held {label} run {rid} ({tag or 'unknown build'}), queued outside the train for the release "
                     f"candidate before {gate} passed" + (", rerun after it had been cancelled or had failed"
                                                          if rerun else ""))
        try:
            self.checkpoint(runner)
        except HttpError as exc:
            self.log(f"WARN: [{runner.cyc.id}] can't save the held run yet: {exc}")
        if self.gstate.get("stopped"):
            return
        cand = runner.st.get("candidate") or {}
        version = f" (v{runner.version})" if runner.version else ""
        self._auto_pause(
            rid, f"{label} run {rid} ({tag or 'unknown build'}) was queued outside the train before cycle "
                 f"{runner.cyc.id}'s {gate} passed",
            f"{self._queued_by(label, rid, b, key)}, pinned to {tag or cand.get('tag') or 'the release candidate'}, "
            f"the release candidate of cycle {runner.cyc.id}{version}, before the cycle's {gate} passed."
            + (RERUN_NOTE if rerun else "") + " The train paused itself; it doesn't follow this run or email its "
            "approvals yet. To have the train check the candidate first, cancel the run in ADO, then resume the train: "
            "the cycle queues its own run when it gets to that step. To keep the run, resume the train without "
            f"cancelling it: once {gate} has passed, the cycle follows this run instead of queueing another.")

    def _auto_pause(self, rid: int, reason: str, note: str):
        """Stop the train because of a run queued outside it; several on one tick share one stop."""
        pending = self._pending_stop
        if pending:
            pending["reason"] = f"{pending.get('reason')}; {reason}"[:500]
            pending["note"] = "\n\n".join(x for x in (pending.get("note"), note) if x)
        else:
            self._pending_stop = {"source": "auto", "by": "auto-pause", "reason": reason,
                                  "url": self.ado.results_url(rid), "note": note}
            if not self._add_stop_label():
                self._pending_stop["labelPending"] = True
        self._label_override = True

    def _build_foreign_notes(self):
        """Runs queued outside the train in the last 14 days, for the prep digest email (never for the issues)."""
        notes = []
        for key, rec in sorted((self.gstate.get("foreign") or {}).items(), key=lambda kv: kv[1].get("at") or ""):
            at, text = _ts(rec.get("at")), FOREIGN_TEXT.get(rec.get("action"))
            if not text or at is None or self.now - at > FOREIGN_NOTE_DAYS:
                continue
            pid, rid = _int(rec.get("pipelineId")), _int(rec.get("runId"))
            what = f"v{rec['version']}" if rec.get("version") else (rec.get("tag") or "unknown build")
            who = self._requesters.get(key)
            notes.append([Link(f"{self.ado.pipeline_name(pid)} run {rid}", self.ado.results_url(rid)),
                          f" ({what}" + (f", queued by {who}" if who else "") + f"): {text}"])
        self.foreign_notes = notes

    def supersede(self) -> list:
        """Close open cycles that a release made outside the train shipped past (same or higher version), at any
        step, including one whose AKS or Arc rollout is queued: that rollout would put the cycle's release candidate
        back over the release wherever it deploys after it. The exception is a cycle whose AKS rollout was queued
        when the release ships a build of the same commit as its candidate (a rebuild): it rolls out the same code,
        so the cycle continues. Once closed, the train stops following the cycle's runs: no approval emails or
        reminders, and none of its remaining runs is queued (_supersede lists the rollout runs to cancel).
        Returns [(runner, foreign record)]."""
        out = []
        release_pid = self.pid("release")
        records = sorted(((key, rec) for key, rec in (self.gstate.get("foreign") or {}).items()
                          if rec.get("action") in ("paused", "seen-while-stopped") and rec.get("version")
                          and _int(rec.get("pipelineId")) == release_pid),
                         key=lambda kv: version_key(kv[1]["version"]), reverse=True)
        for runner in self.open_runners():
            if not runner.version:
                continue
            cand = runner.st.get("candidate") or {}
            rolling = bool((runner.st.get("aks") or {}).get("runId"))
            cand_sha8 = _sha8(cand.get("tag")) or str(cand.get("sha") or "")[:8].lower() or None
            restarted = _ts(runner.st.get("restartedAt"))
            for _key, rec in records:
                if version_key(rec["version"]) < version_key(runner.version):
                    continue
                if restarted and (_ts(rec.get("at")) or _EPOCH) < restarted:
                    continue
                if rolling and cand_sha8 and _sha8(rec.get("tag")) == cand_sha8:
                    continue
                try:
                    b = runner.build(rec["runId"])
                except HttpError as exc:
                    self.log(f"WARN: can't read release run {rec['runId']}: {exc}")
                    continue
                if b.get("status") == "completed" and b.get("result") not in _OK:
                    continue
                self._supersede(runner, rec)
                out.append((runner, rec))
                break
        return out

    def _rollout_runs(self, runner) -> list:
        """The AKS and Arc rollout runs a cycle queued or adopted that haven't finished, including any the train
        can't read (status "unknown"). Runs that `/release restart` retired aren't listed: its reply handed them back
        to people, to cancel if they shouldn't finish."""
        pids = {self.pid("aksRollout"), self.pid("arcRollout")}
        out = []
        for r in runner.st.get("runs") or []:
            pid, rid = _int(r.get("pipelineId")), _int(r.get("runId"))
            if pid not in pids or not rid or r.get("retired"):
                continue
            try:
                status = runner.build(rid).get("status")
            except HttpError as exc:
                self.log(f"WARN: [{runner.cyc.id}] can't read rollout run {rid}: {exc}")
                status = "unknown"
            if status == "completed":
                continue
            out.append({"cycle": runner.cyc.id, "pipelineId": pid, "runId": rid,
                        "label": r.get("label") or self.ado.pipeline_name(pid), "url": self.ado.results_url(rid),
                        "status": status or "unknown"})
        return out

    def _supersede(self, runner, rec: dict):
        rid, label = _int(rec.get("runId")), self.ado.pipeline_name(self.pid("release"))
        by = f"v{rec['version']} ({label} run {rid}, `{rec.get('tag')}`)"
        rollouts = self._rollout_runs(runner)
        tag = (runner.st.get("candidate") or {}).get("tag")
        cand = f"its release candidate `{tag}`" if tag else "its release candidate"
        harm = f"which could replace v{rec['version']} wherever they deploy after that release"
        steps = []
        if rollouts:
            steps.append(f"Cancel this cycle's rollout runs listed below: they roll out {cand}, {harm}. For a stage "
                         "that is already deploying, open the run's 'Ev2 RA - Deploy' log for the EV2 portal link, "
                         "cancel the rollout in the portal, then cancel the ADO run.")
        steps += [("Nothing else is needed" if rollouts else "Nothing is needed") + " if that release replaces this "
                  "cycle: the next cycle starts on schedule and bumps from the version on main.",
                  f"To ship this cycle anyway, comment `/release restart` on {runner.issue_ref()}: it re-runs the "
                  "cycle from the version bump with the next version."]
        sections = [("Rollout runs to cancel", Table(
            ["Cycle", "Pipeline", "Run", "Status"],
            [[r["cycle"], r["label"], Link(str(r["runId"]), r["url"]), r["status"]] for r in rollouts]))] \
            if rollouts else []
        runner.email("SUPERSEDED", f"cycle {runner.cyc.id} superseded by {by}"[:150], key="superseded",
                     importance="High" if rollouts else "Normal", resume="",
                     what=(f"Release {by} was queued outside the train while this cycle (v{runner.version}) was at "
                           f"{runner.phase}. It ships the same or a newer version, so the train closed this cycle as "
                           "superseded. The train stops working on this cycle: it queues none of its remaining runs "
                           "and sends no approval emails or reminders for the runs already queued."),
                     steps=steps, sections=sections,
                     links=[Link(f"{label} run {rid}", self.ado.results_url(rid))])
        bump = runner.st.get("bump") or {}
        reply = ""
        if bump.get("pr") and not bump.get("mergedSha"):
            try:
                reply += runner._close_pr(bump["pr"], f"Closing: release cycle {runner.cyc.id} was superseded by "
                                                      f"{by} ({runner.issue_ref()}).")
            except HttpError as exc:
                self.log(f"WARN: [{runner.cyc.id}] can't close PR #{bump['pr']}: {exc}")
                reply += f" Version bump PR #{bump['pr']} couldn't be closed; close it by hand."
        reply += runner._notes_pr_note()
        if rollouts:
            reply += (" Cancel this cycle's rollout runs in ADO: "
                      + ", ".join(f"[{r['label']} {r['runId']}]({r['url']})" for r in rollouts)
                      + f". They roll out {cand}, {harm}. For a stage that is already deploying, cancel the rollout "
                      "in the EV2 portal first; the run's 'Ev2 RA - Deploy' log has the link.")
        cancel = {r["runId"] for r in rollouts}
        reply += runner._runs_note([r for r in runner.inflight_runs() if r["runId"] not in cancel],
                                   "keep going; cancel them in ADO if they shouldn't finish")
        runner.goto("SUPERSEDED", f"superseded by {by}")
        try:
            self.checkpoint(runner)
        except HttpError as exc:
            self.log(f"WARN: [{runner.cyc.id}] can't save the superseded state yet (retried this tick): {exc}")
        if runner.issue_number:
            try:
                self.gh.comment(int(runner.issue_number), f"**Superseded** by {by}, which was queued outside the "
                                f"train.{reply} Comment `/release restart` to ship this cycle anyway.", bypass=True)
            except HttpError as exc:
                self.log(f"WARN: can't comment on {runner.issue_ref()}: {exc}")

    # --- cycles -----------------------------------------------------------------------------
    def ensure_current(self):
        """Start the current cycle once its prep time passed (never one whose prep was before the train went live).
        With --force-step PREP, start the next cycle that has no tracking issue now."""
        cyc = self.cal.current_cycle(self.now)
        since = _ts(self.gstate.get("since")) or self.now
        if cyc is not None and cyc.id not in self.runners and cyc.prep >= since:
            self.create_cycle(cyc)
            return
        if self.force_step != "PREP":
            return
        if cyc is None:
            want = self.cal.cycle(self.cal.anchor)
        elif cyc.id not in self.runners:
            want = cyc
        else:
            want = self.cal.cycle(self.cal.target(self.cal.index_of(cyc.target) + 1))
        if want.id not in self.runners:
            self.log(f"--force-step PREP: starting cycle {want.id} before its prep ({fmt_pt(want.prep)})")
            self.create_cycle(want)

    def create_cycle(self, cyc):
        st = new_state(cyc, self.now)
        runner = CycleRunner(self, cyc, None, st)
        runner.event(f"cycle started: prep {fmt_pt(cyc.prep)}, cutoff {fmt_pt(cyc.cutoff)}, target canary "
                     f"{cyc.canary_date.isoformat()}")
        body = state_mod.render(runner.markdown(), st, self._max_chars())
        try:
            issue = self.gh.create_issue(issue_title(cyc, None), body, [self.labels["train"]])
        except DryRunStop:
            issue = None
            self.log(f"DRY-RUN: cycle {cyc.id} runs in memory only")
        runner.issue = issue
        self.runners[cyc.id] = runner
        self.cycle_states[cyc.id] = st
        if issue:
            self.issues[int(issue["number"])] = issue
            self.log(f"created tracking issue #{issue['number']} for cycle {cyc.id}")
        return runner

    def mark_missed(self):
        """Close cycles that hadn't reached their version bump when the next cycle's prep started."""
        for runner in self.open_runners():
            if not runner.between("PREP", "GATE"):
                continue
            nxt = self.cal.cycle(self.cal.target(self.cal.index_of(runner.cyc.target) + 1))
            restarted = _ts(runner.st.get("restartedAt"))
            if nxt.prep > self.now or (restarted and restarted >= nxt.prep):
                continue
            runner.email("MISSED", f"cycle {runner.cyc.id} closed before its version bump", key="missed",
                         importance="Normal", resume="",
                         what=(f"Cycle {runner.cyc.id} (v{runner.version or '?'}) was still at {runner.phase} when "
                               f"the next cycle's prep started ({fmt_pt(nxt.prep)}), so the train closed it."),
                         steps=[f"Nothing is needed: cycle {nxt.id} takes over and ships everything merged to main, "
                                "including this cycle's changes. Its prep email lists what still gates it."])
            runner.goto("MISSED", f"the next cycle's prep ({fmt_pt(nxt.prep)}) started before the version bump")
            self.checkpoint(runner)

    def close_duplicates(self):
        """Close extra tracking or control issues for the same cycle (the lowest-numbered issue wins)."""
        for dup, orig in self.duplicates:
            if dup.get("state") != "open" or not orig or not orig.get("number"):
                continue
            number = int(dup["number"])
            self.gh.comment(number, f"Duplicate of #{orig['number']}, where the release train tracks this. Closing.")
            self.gh.update_issue(number, state="closed", state_reason="not_planned")
            dup["state"] = "closed"
            self.log(f"closed duplicate issue #{number} (of #{orig['number']})")

    def advance_all(self):
        """Advance every open cycle, oldest first. One cycle's failure never blocks the others. When a cycle's
        advance fails (or reports an error), its skill-request changes are undone: the request's outputs aren't
        lost, and the worker's skill-result retry hands them over again."""
        for runner in self.open_runners():
            if self.lease is not None:
                self.lease.ensure()
            self.agentwork.begin()
            errors = self.errors_this_tick
            try:
                runner.advance()
            except Stopped:
                self.agentwork.rollback()
                raise
            except DryRunStop as exc:
                self.log(f"DRY-RUN: [{runner.cyc.id}] stopped at: {exc}")
            except Exception as exc:  # noqa: BLE001
                self.agentwork.rollback()
                self._error(f"cycle {runner.cyc.id} {runner.phase}", exc)
                continue
            if self.errors_this_tick > errors:
                self.agentwork.rollback()

    def sweep_requests(self):
        """Expire the skill requests no cycle step waits for any more (so no worker claims them)."""
        for runner in self.runners.values():
            self.agentwork.sweep(runner.st)

    # --- approvals ----------------------------------------------------------------------------
    def approvals(self):
        """Approval waits on the release and rollout runs the open cycles queued or adopted: the first email right
        away, then one combined reminder per hour in the reminder window."""
        current, checked, open_ids = {}, set(), set()
        wanted = {self.pid(name) for name in ROLLOUT_SLOTS}
        for runner in self.open_runners():
            open_ids.add(runner.cyc.id)
            for r in runner.st.get("runs") or []:
                pid, rid = _int(r.get("pipelineId")), _int(r.get("runId"))
                if pid not in wanted or not rid:
                    continue
                if r.get("retired"):
                    checked.add((pid, rid))
                    continue
                try:
                    if runner.build(rid).get("status") == "completed":
                        checked.add((pid, rid))
                        continue
                    waits = self.ado.timeline(pid, rid).waits()
                except HttpError as exc:
                    self.log(f"WARN: [{runner.cyc.id}] can't read run {rid}: {exc}")
                    continue
                checked.add((pid, rid))
                for w in waits:
                    current[w.key] = self._wait_entry(runner, w)
        closed = {cid for cid in self.runners if cid not in open_ids}
        closed |= {e.get("cycle") for e in (self.gstate.get("approvals") or {}).values()
                   if e.get("cycle") not in open_ids}
        ApprovalTracker(self.notifier, self.cal, self.gstate, self.log).process(
            self.now, current, checked, closed, first_email=self._approval_email)

    def _wait_entry(self, runner, w) -> dict:
        return {"kind": w.kind, "pipeline": int(w.pipeline_id), "run": int(w.run_id), "stage": w.stage,
                "stageName": w.stage_name, "since": w.since or iso(self.now), "link": w.link,
                "runUrl": self.ado.results_url(w.run_id), "pipelineName": self.ado.pipeline_name(w.pipeline_id),
                "cycle": runner.cyc.id, "version": runner.version, "issueUrl": runner.issue_url}

    def _approval_email(self, entry: dict):
        runner = self.runners.get(entry.get("cycle"))
        return approval_email(entry, extra_steps=runner.approval_steps(entry) if runner else None)

    # --- bookkeeping --------------------------------------------------------------------------
    def sync_issue_states(self):
        """Close a closed cycle's tracking issue once; reopen the issue of a cycle that is still running."""
        for runner in self.runners.values():
            issue = runner.issue
            if not issue or not issue.get("number"):
                continue
            number = int(issue["number"])
            try:
                if runner.phase in _TERMINAL:
                    if issue.get("state") == "open" and not runner.st.get("issueClosed"):
                        reason = "completed" if runner.phase == "DONE" else "not_planned"
                        self.gh.update_issue(number, bypass=True, state="closed", state_reason=reason)
                        issue["state"] = "closed"
                        runner.st["issueClosed"] = iso(self.now)
                    continue
                runner.st.pop("issueClosed", None)
                if issue.get("state") == "closed":
                    self.gh.update_issue(number, bypass=True, state="open")
                    issue["state"] = "open"
                    if not runner.st.get("reopenNoted"):
                        self.gh.comment(number, f"Reopened: release cycle {runner.cyc.id} is still running "
                                                f"({runner.phase}), and the train tracks it on this issue. To stop "
                                                "working on this cycle, comment `/release skip`.", bypass=True)
                        runner.st["reopenNoted"] = iso(self.now)
            except HttpError as exc:
                self.log(f"WARN: [{runner.cyc.id}] can't sync the open/closed state of #{number}: {exc}")

    def prune(self):
        if self.notifier is not None:
            self.notifier.prune()
        # A held run stays known while its cycle may still follow it.
        candidates = self._open_candidates()
        for key, retention, attr in (("foreign", FOREIGN_RETENTION, "at"), ("activeRuns", FOREIGN_RETENTION, "at"),
                                     ("errors", ERROR_RETENTION, "last")):
            records = self.gstate.get(key) or {}
            for k in [k for k, rec in records.items()
                      if (_ts((rec or {}).get(attr)) or _EPOCH) < self.now - retention
                      and not (key == "foreign" and (rec or {}).get("action") == "held"
                               and _int((rec or {}).get("pinned")) in candidates)]:
                if key == "foreign" and (records[k] or {}).get("endedBadly"):
                    # Unknown again: if a stage of it is rerun after all, the scan classifies it as a new run.
                    (self.gstate.get("activeRuns") or {}).pop(k, None)
                del records[k]

    def _open_candidates(self) -> set:
        """The build ids of the open cycles' release candidates."""
        return {_int((r.st.get("candidate") or {}).get("buildId")) for r in self.open_runners()} - {0}

    def _scan_start(self) -> datetime:
        """Where scan_foreign's window opens: it reads every run queued since then, and every run in progress."""
        return max(_ts(self.gstate.get("since")) or self.now, self.now - FOREIGN_WINDOW)

    # --- control state size -------------------------------------------------------------
    def _control_chars(self) -> int:
        return state_mod.body_chars(state_mod.control_markdown(self.gstate), self.gstate)

    def _fit_control(self):
        """GitHub rejects an issue body over its limit, and then nothing this tick recorded is saved. A control state
        over the limit is cut to CONTROL_FILL of it, so it doesn't fill up again at once, and the cut is reported as
        an error: it emails when it happens on consecutive ticks. If what may not be dropped still doesn't fit,
        render() raises StateTooLarge, nothing is saved and the conductor writes no heartbeat."""
        limit = self._max_chars()
        size = self._control_chars()
        if size <= limit:
            return
        dropped = self._shed_control(int(limit * CONTROL_FILL))
        what = ", ".join(f"{n} {label}" for label, n in dropped.items()) or "nothing"
        self._error(SHED_WHERE, state_mod.StateTooLarge(
            f"the control state needed {size} characters, over the {limit} allowed: dropped {what}"))

    def _shed_control(self, target: int) -> dict:
        """Drops control records until the body fits in `target` characters or nothing more may go, the oldest first
        within each tier:
          1. records of runs queued outside the train that the train no longer acts on: noted runs, held or adopted
             runs of closed cycles, and paused or stopped-time runs of no known version (supersede can't use them).
             Not the runs noted because they had been cancelled or had failed (tier 3). A dropped one is then
             missing from the prep digest, which lists the last 14 days' runs
          2. email dedup records (a repeated email can then go out early) and error records, except this cut's own
          3. cancelled or failed runs queued before the scan window, with their activeRuns entries (as prune does)
          4. the other run records, except held runs an open cycle may still follow and cancelled or failed runs the
             scan would only record again
          5. activeRuns entries of runs without a record (a rerun of a stage of such a run is then classified again,
             and can pause the train)
        A dropped run record leaves its run in activeRuns, so the scan doesn't classify it again, unless it was
        cancelled or failed. Pending commands, processed comments, approvals and the stop state are never dropped.
        Returns {what: count dropped}."""
        candidates, start = self._open_candidates(), self._scan_start()
        own = _error_key(SHED_WHERE, state_mod.StateTooLarge(""))
        foreign = self.gstate.get("foreign") or {}

        def tier(rec: dict):
            action = rec.get("action")
            if rec.get("endedBadly"):
                return 3 if (_ts(rec.get("queuedAt")) or _EPOCH) < start else None
            if action in ("held", "adopted") and _int(rec.get("pinned")) in candidates:
                return 4 if action == "adopted" else None
            if action in ("paused", "seen-while-stopped") and rec.get("version"):
                return 4
            return 1

        tiers = (("foreign", "at", lambda k, rec: tier(rec) == 1),
                 ("emails", "lastSent", lambda k, rec: k != f"error:{own}"),
                 ("errors", "last", lambda k, rec: k != own),
                 ("foreign", "at", lambda k, rec: tier(rec) == 3),
                 ("foreign", "at", lambda k, rec: tier(rec) == 4),
                 ("activeRuns", "at", lambda k, rec: k not in foreign))
        dropped = {}
        for key, attr, may_drop in tiers:
            records = self.gstate.get(key)
            if not isinstance(records, dict):
                continue
            # Newest first, so pop() takes the oldest.
            order = sorted((k for k, rec in records.items() if may_drop(k, rec if isinstance(rec, dict) else {})),
                           key=lambda k: (_ts((records[k] if isinstance(records[k], dict) else {}).get(attr))
                                          or _EPOCH, k), reverse=True)
            while order:
                excess = self._control_chars() - target
                if excess <= 0:
                    return dropped
                saved = 0
                while order and saved < excess:
                    saved += self._drop_control(key, order.pop())
                    dropped[SHED_LABELS[key]] = dropped.get(SHED_LABELS[key], 0) + 1
        return dropped

    def _drop_control(self, key: str, k: str) -> int:
        """Drops one control record; returns about how many characters that saves."""
        rec = self.gstate[key].pop(k)
        saved = len(state_mod.encode({k: rec}))
        if key == "foreign":
            rec = rec if isinstance(rec, dict) else {}
            active = self.gstate.setdefault("activeRuns", {})
            if rec.get("endedBadly"):
                gone = active.pop(k, None)
                if gone is not None:
                    saved += len(state_mod.encode({k: gone}))
            elif k not in active:
                active[k] = {"at": rec.get("at") or iso(self.now)}
                saved -= len(state_mod.encode({k: active[k]}))
        return saved

    def save(self):
        """Write the control state. A tick that changed nothing writes at most hourly (heartbeat and cursor), or
        whenever the comment cursor moves while it catches up with a listing that didn't end. A state over the issue
        body limit is cut first (_fit_control). `control_unsaved` stays set when the write doesn't finish: the
        conductor then writes no heartbeat, so a control state that can't be saved reaches the watchdog."""
        ci = self.control_issue
        if not ci or not ci.get("number"):
            return
        last_tick, prev_cursor = _ts(self.gstate.get("lastTickAt")), _ts(self.gstate.get("lastCommentAt"))
        cursor = _ts(self._comment_cursor)
        cursor_moved = cursor is not None and (prev_cursor is None or cursor - prev_cursor >= CURSOR_SAVE_STEP
                                               or (self._cursor_behind and cursor > prev_cursor))
        if (self._stable() == self._snapshot and last_tick is not None and self.now - last_tick < QUIET_SAVE
                and not cursor_moved):
            return
        self.control_unsaved = True
        self.gstate["lastTickAt"] = iso(self.now)
        if self._comment_cursor:
            self.gstate["lastCommentAt"] = self._comment_cursor
        self._adopt_remote()
        self._fit_control()
        body = state_mod.render(state_mod.control_markdown(self.gstate), self.gstate, self._max_chars())
        fields = {}
        if (ci.get("body") or "").replace("\r\n", "\n") != body:
            fields["body"] = body
        if ci.get("title") != self._control_title():
            fields["title"] = self._control_title()
        if fields:
            self.gh.update_issue(int(ci["number"]), bypass=True, **fields)
            ci.update(fields)
        self.control_unsaved = False

    def _step(self, name: str, fn) -> bool:
        """Run one tick step. False when the train was stopped during it (the remaining steps are skipped), and
        without running it once the run is halted (lost lease or actor mismatch)."""
        if self.halted:
            return False
        try:
            fn()
        except StopUnknown as exc:
            self._stopped_mid_tick = True
            self._error("stop check", exc)
            return False
        except Stopped as exc:
            if self.halted:
                self.log(f"writes halted during {name}: {type(exc).__name__}")
                return False
            self._stopped_mid_tick = True
            self.log(f"train stopped during {name}: {exc}")
            return False
        except DryRunStop as exc:
            self.log(f"DRY-RUN: {name} stopped at: {exc}")
        except Exception as exc:  # noqa: BLE001
            self._error(name, exc)
        return True

    def _note_stop(self, rec: dict):
        """Record a stop once in each open cycle's history."""
        since = rec.get("since")
        for runner in self.open_runners():
            if runner.st.get("stopNoted") == since:
                continue
            runner.st["stopNoted"] = since
            runner.event(f"train stopped by {_neutralize(rec.get('by') or 'a maintainer')}: "
                         f"{_neutralize(rec.get('reason') or 'no reason given')}"[:300])

    # --- entry points -------------------------------------------------------------------------
    def tick(self) -> int:
        """One conductor tick. Returns the number of errors (the run's status is failed unless 0). Once the run is
        halted (lost lease or actor mismatch) nothing else is written: the remaining steps and saves are skipped."""
        problems = self.load()
        self._make_notifier()
        for where, exc in problems:
            self._error(where, exc)
        if self.gstate.get("stopped"):
            self.guard.mark_stopped(self.gstate["stopped"].get("reason") or "stopped")
        self._step("runs queued outside the train", self.scan_foreign)
        self._build_foreign_notes()
        self._step("commands", self.process_commands)
        self._step("stop state", self.evaluate_stop)
        if not self.gstate.get("stopped"):
            for name, fn in (("duplicate issues", self.close_duplicates), ("supersede", self.supersede),
                             ("current cycle", self.ensure_current), ("missed cycles", self.mark_missed),
                             ("cycles", self.advance_all), ("approvals", self.approvals)):
                if not self._step(name, fn):
                    break
        if self._stopped_mid_tick and not self.halted:
            self._labelled = None
            if self._label_override is False:  # a resume earlier in this tick no longer outranks a label added since
                self._label_override = None
            self._step("commands", self.process_commands)
            self._step("stop state", self.evaluate_stop)
        rec = self.gstate.get("stopped")
        if rec:
            self._note_stop(rec)
        self._step("issue states", self.sync_issue_states)
        self._step("skill requests", self.sweep_requests)
        for runner in list(self.runners.values()):
            if self.halted:
                break
            try:
                self.checkpoint(runner)
            except Stopped as exc:
                self.log(f"can't save cycle {runner.cyc.id}: {exc}")
                break
            except HttpError as exc:
                self._error(f"save cycle {runner.cyc.id}", exc)
        self._step("prune", self.prune)
        self._step("save", self.save)
        return self.errors_this_tick

    # --- run summary (conductor JSON and heartbeat) --------------------------------------------
    def skill_requests(self) -> dict:
        return agentwork_mod.summary(r.st for r in self.open_runners())

    def next_milestone(self) -> dict | None:
        """The next scheduled time of an open cycle or of the next cycle: {"cycle", "step", "at"}, or None."""
        cur = self.cal.current_cycle(self.now)
        nxt = self.cal.cycle(self.cal.target(self.cal.index_of(cur.target) + 1)) if cur else self.cal.cycle(
            self.cal.anchor)
        cycles = {r.cyc.id: r.cyc for r in self.open_runners()}
        cycles.setdefault(nxt.id, nxt)
        best = None
        for cyc in cycles.values():
            for step, at in (("prep", cyc.prep), ("finalReminder", cyc.final_reminder), ("cutoff", cyc.cutoff),
                             ("releaseEarliest", cyc.release_target)):
                if at > self.now and (best is None or at < best[2]):
                    best = (cyc.id, step, at)
        return {"cycle": best[0], "step": best[1], "at": iso(best[2])} if best else None

    def last_error(self) -> dict | None:
        """The most recent error record in the control state: {"class", "at"} (no message text), or None."""
        best = None
        for rec in (self.gstate.get("errors") or {}).values():
            at = _ts((rec or {}).get("last"))
            if at is not None and (best is None or at > best[0]):
                best = (at, str(rec.get("class") or "Exception"))
        return {"class": best[1], "at": iso(best[0])} if best else None
