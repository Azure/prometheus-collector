"""One release cycle's state machine.

A CycleRunner advances one cycle (one tracking issue) per tick. Handlers are
idempotent: each derives what to do from the cycle state plus live GitHub/ADO
data, makes a few guarded mutations, and records every mutation in the state
right away, so a tick that dies half-way resumes cleanly on the next tick.

Handlers return True when they moved the cycle to another phase (the runner then
runs the next handler in the same tick) and False when the cycle has to wait.
"""
from __future__ import annotations

import fnmatch
import hashlib
import re
from datetime import datetime, timedelta

from . import commands as commands_mod
from . import gating, memdsd, releasenotes
from . import skills as skills_mod
from . import state as state_mod
from . import verdict as verdict_mod
from .ado import NotQueued
from .config import safefly_ready
from .github import StaleBase
from .guard import DryRunStop, Stopped, StopUnknown
from .net import HttpError
from .notifier import Email, Link, Table, subject
from .safefly import SafeFlyError, fmt_time, window
from .tz import UTC, fmt_date, fmt_pt, iso, pacific_date, parse_iso

VERSION_PATH = "otelcollector/VERSION"
NOTES_PATH = "RELEASENOTES.md"
TEMPLATE_PATH = ".github/pull_request_template.md"
OWN_PREFIXES = ("bot/release-",)
BUMP_BRANCH = "bot/release-{}"
NOTES_BRANCH = "bot/release-notes-{}"
NOTES_TITLE = "docs(release-notes): fill image tags for v{}"
NOTES_FILL_PREFIX = "docs(release-notes): fill image tags"
DAILY = timedelta(days=1)
RESUME = "The train retries on its next tick (every 30 minutes) once this is resolved."
_CONTROL = (Stopped, DryRunStop)
_OK = ("succeeded", "partiallySucceeded")
CANDIDATE_PAGE, CANDIDATE_PAGES = 100, 5  # runs per page and pages read when looking for the bump commit's build
CANDIDATE_LOOKBACK = timedelta(hours=1)  # that search starts this long before the merge: ADO's clock isn't GitHub's
_PHASES = state_mod.PHASES
PRE_RELEASE = tuple(_PHASES[_PHASES.index("BUMP_SKILL"):_PHASES.index("RELEASE_HOLD") + 1])
RESTARTABLE = ("SKIPPED", "SUPERSEDED")
SLOTS = {"release": "release", "aksRollout": "aks", "arcRollout": "arc"}
# A run queued outside the train for a cycle's candidate is followed from the step that would queue it (the phase,
# then the check that comes before it); found earlier, it's held, and the train pauses (machine.scan_foreign).
ADOPT_FROM = {"release": ("RELEASE_HOLD", "dev validation"), "aks": ("CANARY_HOLD", "prod validation"),
              "arc": ("CANARY_HOLD", "prod validation")}
_SHA256_RE = re.compile(r"SHA256:\s*`?([0-9a-fA-F]{64})`?")
_DESCRIPTION_HEADING = re.compile(r"\A#[ \t]*PR Description[ \t]*(?:\n|\Z)", re.IGNORECASE)


def _verdict_sections(v) -> list:
    """Email sections for a skill verdict that isn't READY: failing checks, blockers and verdict problems."""
    sections = []
    if v.failing_checks():
        sections.append(("Failing checks", Table(["Check", "Detail"],
                                                 [[c["name"], c["detail"]] for c in v.failing_checks()])))
    if v.blockers:
        sections.append(("Blockers", list(v.blockers)))
    if v.problems:
        sections.append(("Verdict problems (treated as NOT READY)", list(v.problems)))
    return sections


def version_key(version) -> tuple:
    return tuple(int(p) if p.isdigit() else -1 for p in re.split(r"[.\-+]", str(version or "0").strip()))


def minor_bump(version: str) -> str:
    m = re.match(r"^\s*(\d+)\.(\d+)\.(\d+)", version or "")
    if not m:
        raise ValueError(f"{VERSION_PATH} holds {version!r}, not MAJOR.MINOR.PATCH")
    return f"{m.group(1)}.{int(m.group(2)) + 1}.0"


def fill_template(template: str | None, description: str, footer: str) -> str:
    """PR body from the repo's PR template: description under `# PR Description`, checklist marked N/A."""
    # Skills are told to leave the heading out; drop it if one adds it anyway, so it isn't doubled.
    description = _DESCRIPTION_HEADING.sub("", (description or "").replace("\r\n", "\n").strip()).strip()
    if not template:
        return f"{description}\n\n---\n{footer}\n"
    out, inserted = [], False
    for line in template.replace("\r\n", "\n").split("\n"):
        if line.lstrip().startswith("- [ ]"):
            line = f"{line.rstrip()} _(N/A: automated release-train PR)_"
        out.append(line)
        if not inserted and line.strip().lower() == "# pr description":
            out.extend(["", description, ""])
            inserted = True
    body = "\n".join(out).strip("\n")
    if not inserted:
        body = f"{description}\n\n{body}"
    return f"{body}\n\n---\n{footer}\n"


def issue_title(cyc, version: str | None) -> str:
    return f"Release train {cyc.id}" + (f" (v{version})" if version else "")


def new_state(cyc, now: datetime) -> dict:
    return {"schemaVersion": 1, "cycle": cyc.id, "phase": "PREP", "createdAt": iso(now), "version": None,
            "frozen": False, "runs": [], "sent": {}, "history": []}


def _body_sha256(body) -> str | None:
    m = _SHA256_RE.search(body or "")
    return m.group(1).lower() if m else None


def _first_line(text, limit: int = 200) -> str:
    return ((text or "").strip().splitlines() or [""])[0].strip()[:limit]


def _pr_refs(prs, limit: int = 30) -> str:
    refs = [f"#{p['number']}" for p in prs or []]
    return ", ".join(refs[:limit]) + (f" and {len(refs) - limit} more" if len(refs) > limit else "")


class CycleRunner:
    def __init__(self, train, cyc, issue: dict | None, st: dict):
        self.train = train
        self.cyc = cyc
        self.issue = issue
        self.st = st
        self._memo: dict = {}

    # --- context ---------------------------------------------------------------
    @property
    def cfg(self) -> dict:
        return self.train.cfg

    @property
    def gh(self):
        return self.train.gh

    @property
    def ado(self):
        return self.train.ado

    @property
    def now(self) -> datetime:
        return self.train.now

    @property
    def cal(self):
        return self.train.cal

    @property
    def version(self) -> str | None:
        return self.st.get("version")

    @property
    def phase(self) -> str:
        return self.st.get("phase") or "PREP"

    @property
    def issue_number(self):
        return (self.issue or {}).get("number")

    @property
    def issue_url(self):
        return (self.issue or {}).get("html_url")

    @property
    def base_branch(self) -> str:
        return self.cfg["repo"].get("defaultBranch") or "main"

    def pid(self, name: str) -> int:
        return int(self.cfg["ado"]["pipelines"][name])

    def log(self, msg: str):
        self.train.log(f"[{self.cyc.id}] {msg}")

    def issue_ref(self) -> str:
        return f"#{self.issue_number}" if self.issue_number else "the tracking issue"

    # --- phases and history ---------------------------------------------------
    def phase_index(self, phase: str | None = None) -> int:
        phase = phase or self.phase
        return _PHASES.index(phase) if phase in _PHASES else -1

    def between(self, first: str, last: str) -> bool:
        i = self.phase_index()
        return i >= 0 and _PHASES.index(first) <= i <= _PHASES.index(last)

    def forced(self, phase: str) -> bool:
        """True when this tick runs with `--force-step <phase>`: the phase then skips its time gate."""
        if (getattr(self.train, "force_step", None) or "") != phase:
            return False
        if not self._memo.get("forced:" + phase):
            self._memo["forced:" + phase] = True
            self.event(f"time gate skipped (--force-step {phase})")
        return True

    def prep_started(self) -> datetime:
        """The prep time, or the creation time of a cycle started early with `--force-step PREP`."""
        created = parse_iso(self.st.get("createdAt"))
        return min(self.cyc.prep, created) if created else self.cyc.prep

    def event(self, text: str):
        hist = self.st.setdefault("history", [])
        hist.append({"at": iso(self.now), "event": text})
        del hist[:-int((self.cfg.get("limits") or {}).get("maxHistory", 60))]
        self.log(text)

    def goto(self, phase: str, why: str = "") -> bool:
        if phase == self.phase:
            return False
        old = self.phase
        self.event(f"{old} -> {phase}" + (f": {why}" if why else ""))
        self.st["phase"] = phase
        self.st.pop("phaseNote", None)
        if phase in state_mod.TERMINAL:
            self.st["closedAt"] = iso(self.now)
            if old in _PHASES:
                self.st["closedFrom"] = old
        else:
            self.st.pop("closedAt", None)
            self.st.pop("closedFrom", None)
        return True

    def note(self, text: str) -> bool:
        self.st["phaseNote"] = text
        return False

    def checkpoint(self):
        self.train.checkpoint(self)

    # --- email ------------------------------------------------------------------
    def email(self, kind: str, text: str, *, key: str | None = None, repeat: timedelta | None = None,
              title: str | None = None, what: str = "", steps=None, links=None, sections=None,
              importance: str = "High", resume: str | None = None) -> bool:
        """Email the alias. With a key and no repeat the email goes out once per cycle.

        Raises when the relay fails. Callers set the flag that ends their step only after this returns, so the
        next tick builds and sends the email again (PR changes get their own flag, set right after them)."""
        sent_once = self.st.setdefault("sent", {})
        if key and repeat is None and key in sent_once:
            return False
        links = list(links or [])
        if self.issue_url:
            links.append(Link(f"Tracking issue #{self.issue_number}", self.issue_url))
        mail = Email(subject=subject(self.version, kind, text), title=title or text, what=what,
                     steps=list(steps or []), links=links, resume=RESUME if resume is None else resume,
                     sections=list(sections or []), importance=importance)
        gen = int(self.st.get("restarts") or 0)
        nkey = (f"{self.cyc.id}:r{gen}:{key}" if gen else f"{self.cyc.id}:{key}") if key else None
        sent = self.train.notifier.send(mail, key=nkey, repeat=repeat)
        if sent and key and repeat is None:
            sent_once[key] = iso(self.now)
        return sent

    def side_email(self, where: str, *args, **kwargs) -> bool | None:
        """email() for a step the release doesn't wait on: a relay failure is reported as a tick error instead of
        stopping the phase, and returns None so the caller leaves its flag unset and the next tick retries."""
        try:
            return self.email(*args, **kwargs)
        except _CONTROL:
            raise
        except Exception as exc:  # noqa: BLE001
            self.train._error(f"cycle {self.cyc.id}: {where}", exc)
            return None

    # --- cached reads -----------------------------------------------------------
    def main_sha(self) -> str:
        return self.train.cached("main_sha", lambda: self.gh.branch_sha(self.base_branch))

    def file_at(self, path: str, ref: str) -> str | None:
        return self.train.cached(f"file:{ref}:{path}", lambda: self.gh.get_file(path, ref))

    def main_version(self) -> str:
        text = self.file_at(VERSION_PATH, self.main_sha())
        if not text or not text.strip():
            raise RuntimeError(f"{VERSION_PATH} is missing or empty on {self.base_branch}")
        return text.strip()

    def open_pulls(self) -> list:
        return self.train.cached("open_pulls", lambda: self.gh.open_pulls(self.base_branch))

    def pr_files(self, pr: dict):
        """A PR's changed files (None past GitHub's listing limit), read once per tick and head commit."""
        return self.train.cached(f"pr_files:{pr['number']}:{pr['headSha']}",
                                 lambda: self.gh.pull_files(pr["number"]))

    def build(self, build_id) -> dict:
        return self.train.cached(f"build:{int(build_id)}", lambda: self.ado.build(int(build_id)))

    def gcfg(self) -> dict:
        g = dict(gating.DEFAULTS)
        g.update(self.cfg.get("gating") or {})
        g["label"] = self.cfg["labels"]["gating"]
        return g

    def milestones(self) -> dict:
        st = self.st
        rel = st.get("release") or {}
        return {
            "merged": parse_iso((st.get("bump") or {}).get("mergedAt")),
            "devReady": parse_iso((st.get("devValidation") or {}).get("readyAt")),
            "releaseQueued": parse_iso(rel.get("queuedAt")),
            "prodDeployed": parse_iso(rel.get("prodDeployedAt")),
            "prodReady": parse_iso(st.get("canaryReadyAt")),
            "aksQueued": parse_iso((st.get("aks") or {}).get("queuedAt")),
        }

    def projected(self) -> str:
        return fmt_date(self.cal.project_canary(self.now, self.cyc, self.milestones()))

    # --- runs and adoption ------------------------------------------------------
    def add_run(self, pid: int, run_id: int, adopted: bool = False, label: str = ""):
        runs = self.st.setdefault("runs", [])
        if any(int(r["pipelineId"]) == int(pid) and int(r["runId"]) == int(run_id) for r in runs):
            return
        runs.append({"pipelineId": int(pid), "runId": int(run_id), "adopted": bool(adopted),
                     "label": label or self.ado.pipeline_name(pid), "at": iso(self.now)})

    def slot_for(self, pid: int) -> str | None:
        for name, slot in SLOTS.items():
            if int(self.cfg["ado"]["pipelines"][name]) == int(pid):
                return slot
        return None

    def adoptable(self, pid: int) -> bool:
        """True once the cycle has reached the step that would queue this pipeline's run itself."""
        slot_name = self.slot_for(pid)
        return bool(slot_name) and self.phase_index() >= self.phase_index(ADOPT_FROM[slot_name][0])

    def adopt_gate(self, pid: int) -> str:
        """The check that must pass before the cycle follows a run of this pipeline queued outside the train."""
        return ADOPT_FROM.get(self.slot_for(pid) or "", ("", "the cycle's checks"))[1]

    def follow_held(self, pipeline: str) -> dict | None:
        """Follow the runs of `pipeline` that were queued outside the train for this cycle's candidate before the
        cycle got to the step that would queue them, and that weren't cancelled since. Returns the pipeline's slot
        when it has a run."""
        pid, changed = self.pid(pipeline), False
        for _key, rec in self.train.held_runs(self, pipeline):
            self.adopt(pid, int(rec["runId"]), rec.get("queuedAt"))
            rec["action"] = "adopted"
            changed = True
        if changed:
            self.checkpoint()
        slot = self.st.get(SLOTS[pipeline]) or {}
        return slot if slot.get("runId") else None

    def adopt(self, pid: int, run_id: int, queued_at: str | None = None) -> bool:
        """Track a run a human queued against this cycle's candidate. True when it took over a slot."""
        slot_name = self.slot_for(pid)
        if not slot_name:
            return False
        self.add_run(pid, run_id, adopted=True)
        slot = self.st.get(slot_name) or {}
        if slot.get("runId") and int(slot["runId"]) == int(run_id):
            return False
        replace = not slot.get("runId")
        if not replace:
            old = self.build(slot["runId"])
            replace = old.get("status") == "completed" and old.get("result") not in _OK
        name = self.ado.pipeline_name(pid)
        if not replace:
            self.event(f"noted {name} run {run_id}; the cycle keeps tracking run {slot['runId']}")
            return False
        previous = list(slot.get("previousRuns") or []) + ([int(slot["runId"])] if slot.get("runId") else [])
        self.st[slot_name] = {"runId": int(run_id), "queuedAt": queued_at or iso(self.now), "adopted": True,
                              "previousRuns": previous}
        self.event(f"adopted {name} run {run_id}")
        if slot_name == "release" and self.phase in ("SOAK", "VALIDATE_PROD"):
            self.st.pop("prodValidation", None)
            self.goto("RELEASE", f"release run replaced by run {run_id}")
        return True

    def advance(self):
        for _ in range(12):
            phase = self.phase
            if phase in state_mod.TERMINAL:
                return
            if not getattr(self, "h_" + phase.lower())() or self.phase == phase:
                break
        if self.phase not in state_mod.TERMINAL:
            self.check_at_risk()

    # --- PR scan, reminders and digest ------------------------------------------
    GATING_HEADERS = ["PR", "Title", "Why it gates", "Needs"]

    def pr_link(self, number):
        return Link(f"#{number}", f"{self.gh.repo_url}/pull/{number}") if number else "(none)"

    def scan(self) -> dict:
        """Classify open PRs to main, label new gating PRs and merge the eligible bot ones (once per tick)."""
        if "scan" in self._memo:
            return self._memo["scan"]
        g = self.st.setdefault("gating", {})
        gcfg = self.gcfg()
        label = gcfg["label"]
        prs = []
        for pull in self.open_pulls():
            pr = gating.normalize_pr_rest(pull)
            if pr["number"] is None or pr["headRef"].startswith(OWN_PREFIXES):
                continue
            if gating.is_dependabot(pr, gcfg):
                pr["files"] = self.pr_files(pr)
            prs.append(pr)
        classes = {pr["number"]: gating.classify_pr(pr, gcfg) for pr in prs}
        prior = {k: g[k] for k in ("labeled", "waived", "rolled", "frozenSet") if g.get(k) is not None}
        rolled_before = {int(n) for n in prior.get("rolled") or []}
        result, new_g = gating.decide_gating_set(prs, classes, prior, frozen=bool(self.st.get("frozen")),
                                                 now_iso=iso(self.now), label=label)
        for k in ("labeled", "waived", "rolled", "frozenSet"):
            if new_g.get(k) is not None:
                g[k] = new_g[k]
        labeled = g.setdefault("labeled", {})
        by_number = {pr["number"]: pr for pr in prs}
        for n in result["toLabel"]:
            if self.gh.add_labels(n, [label]) is not None:
                labeled[str(n)] = iso(self.now)
                self.event(f"labeled #{n} `{label}` ({', '.join(classes[n].get('categories') or [])})")
        for n in result["manual"]:
            labeled.setdefault(str(n), iso(self.now))
        for n in result["newlyWaived"]:
            self.event(f"#{n} waived: its `{label}` label was removed")
        for n in result["rolledOver"]:
            if n not in rolled_before:
                self.event(f"#{n} opened after the gating freeze; it gates the next cycle")
        still_open = []
        for n in result["gating"]:
            pull = self.gh.get_pull(n)
            status = self.gh.pr_status(n, pull)
            if status.get("state") != "open" or status.get("merged"):
                continue
            pr = by_number[n] = gating.normalize_pr_rest(pull, by_number[n]["files"], status)
            pr["mergeByTrain"] = self.may_merge(pr)
            if pr["mergeByTrain"] and self.merge_when_green(n, pr["title"], status):
                continue
            still_open.append(n)
        result["gating"] = still_open
        g["prs"] = [{"number": n, "title": by_number[n]["title"], "url": by_number[n]["url"],
                     "needs": gating.pr_needs(by_number[n], gcfg),
                     "categories": classes[n].get("categories") or []} for n in result["gating"]]
        scan = {"result": result, "prs": by_number, "classes": classes}
        self._memo["scan"] = scan
        return scan

    def bot_authors(self) -> list:
        return list((self.cfg.get("merge") or {}).get("botAuthors") or gating.DEFAULT_BOT_AUTHORS)

    def may_merge(self, pr: dict) -> bool:
        """The merge rule: the train merges a normalized PR from one of merge.botAuthors that gates the release or is
        its own."""
        return gating.merge_eligible(pr, self.bot_authors(), self.cfg["labels"]["gating"])

    def merge_when_green(self, number: int, title: str, status: dict) -> dict | None:
        """Squash-merge a PR the train may merge once its fresh pr_status is open, approved, clean and green.

        Returns GitHub's merge response, or None when the PR isn't ready. A 405 (not mergeable yet) or 409 (the head
        moved) is retried on the next tick. In a dry run the guard's "would squash-merge" line is the record, and the
        PR stays open for the rest of the tick.
        """
        if not (status.get("state") == "open" and not status.get("merged") and not status.get("draft")
                and status.get("base") == self.base_branch and status.get("review") == "APPROVED"
                and status.get("mergeableState") == "clean" and status.get("checks") == "SUCCESS"):
            return None
        res = self.gh.merge_pull(number, status["headSha"], title)
        if res is None and self.train.guard.dry_run:
            return None
        if not res or not res.get("merged"):
            code = (res or {}).get("status")
            self.log(f"#{number} wasn't merged" + (f" (HTTP {code})" if code else "") + "; retrying next tick")
            return None
        self.train.forget("main_sha")
        self.event(f"merged #{number} as {(res.get('sha') or '')[:8]}")
        return res

    def gating_rows(self, scan: dict, numbers) -> list:
        gcfg = self.gcfg()
        rows = []
        for n in numbers:
            pr = scan["prs"].get(n)
            if pr:
                rows.append([Link(f"#{n}", pr["url"]), pr["title"],
                             ", ".join(scan["classes"][n].get("categories") or []) or "labeled by a maintainer",
                             ", ".join(gating.pr_needs(pr, gcfg)) or "merge"])
        return rows

    def _owners(self, pr: dict) -> list:
        bots = {b.lower() for b in self.cfg.get("botLogins") or []}
        owners = []
        author = pr.get("author") or ""
        if author and author != "ghost" and not pr.get("authorIsBot") and author.lower() not in bots:
            owners.append(author)
        for a in pr.get("assignees") or []:
            login = (a.get("login") if isinstance(a, dict) else a) or ""
            low = login.lower()
            if login and not low.endswith("[bot]") and low not in bots and low not in {o.lower() for o in owners}:
                owners.append(login)
        return owners

    def remind(self, scan: dict):
        """One comment per cycle on each open non-gating PR, announcing the cutoff."""
        if self.now >= self.cyc.cutoff:
            return
        reminded = self.st.setdefault("reminded", {})
        for n in scan["result"]["reminders"]:
            pr = scan["prs"].get(n)
            if not pr or str(n) in reminded:
                continue
            owners = self._owners(pr)
            if not owners:
                reminded[str(n)] = "no-owner"
                continue
            body = (f"<!-- release-train-reminder cycle={self.cyc.id} -->\n"
                    f"{' '.join('@' + o for o in owners)} the next prometheus-collector release (v{self.version}) "
                    f"is cut at **{fmt_pt(self.cyc.cutoff)}**. To ship this PR in it, please get it approved and "
                    f"merged before then; later merges go to the following release (two weeks later). "
                    f"Release tracking: {self.issue_ref()}.")
            if self.gh.comment(n, body) is not None:
                reminded[str(n)] = iso(self.now)

    def final_reminders(self, scan: dict):
        done = self.st.setdefault("finalReminded", {})
        gcfg = self.gcfg()
        for n in scan["result"]["gating"]:
            pr = scan["prs"].get(n)
            if not pr or str(n) in done:
                continue
            owners = self._owners(pr)
            if not owners:
                continue
            needs = ", ".join(gating.pr_needs(pr, gcfg)) or "approval and merge"
            body = (f"<!-- release-train-final-reminder cycle={self.cyc.id} -->\n"
                    f"{' '.join('@' + o for o in owners)} final reminder: this PR blocks release v{self.version}, "
                    f"which is cut at **{fmt_pt(self.cyc.cutoff)}**. Still needed: {needs}. If it shouldn't block "
                    f"the release, a maintainer can remove the `{gcfg['label']}` label. Release tracking: "
                    f"{self.issue_ref()}.")
            if self.gh.comment(n, body) is not None:
                done[str(n)] = iso(self.now)

    def memdsd_summary(self):
        md = self.st.get("memdsd") or {}
        status = md.get("status")
        if status == "current":
            return "MetricsExtension, mdsd and the Windows Geneva MA are current; no upgrade PR is needed."
        if status == "existing":
            return [["An upgrade PR is already open: ", self.pr_link(md.get("pr"))]]
        if status == "pr":
            return [["Opened upgrade PR ", self.pr_link(md.get("pr")), f": {md.get('title') or ''}"]]
        if status == "pending":
            return "The upgrade analysis (upgrade-me-mdsd skill) is still running; its PR follows."
        if status == "windows-wait":
            tags = ", ".join(r["tag"] for _, r in sorted((md.get("rehosted") or {}).items()))
            return (f"Waiting until {fmt_pt(parse_iso(md.get('windowsDeadline')))} for the Windows ME/MA packages "
                    f"to be uploaded to draft release(s) {tags} (see the upload email); the upgrade PR follows.")
        if status == "deferred":
            return ("The Windows ME/MA bump moved to the next cycle (its packages weren't uploaded in time); nothing "
                    "else needs an upgrade.")
        if status in ("failed", "error"):
            return (f"The upgrade step failed: {md.get('error') or 'see the earlier email'}. "
                    "Run the upgrade-me-mdsd skill by hand if an upgrade is due.")
        return "Disabled in config." if status == "disabled" else str(status or "not checked")

    def send_digest(self, scan: dict):
        res, cyc, label = scan["result"], self.cyc, self.cfg["labels"]["gating"]
        rows = self.gating_rows(scan, res["gating"])
        sections = [
            ("Schedule", [
                f"Final reminder and gating freeze: {fmt_pt(cyc.final_reminder)}",
                f"Cutoff and version bump PR: {fmt_pt(cyc.cutoff)}",
                f"Release pipeline (978): {fmt_pt(cyc.release_target)}, or earlier once dev validation passes "
                "on a business day",
                f"Target canary (AKS extension rollout 1196): {fmt_date(cyc.canary_date)}",
            ]),
            (f"Gating PRs ({len(rows)})", Table(self.GATING_HEADERS, rows) if rows else "None right now."),
        ]
        notes = []
        for n in sorted(set(res["closeSuggested"]) | set(res["consolidate"])):
            pr = scan["prs"].get(n)
            for text in (scan["classes"].get(n) or {}).get("notes") or []:
                notes.append([Link(f"#{n}", pr["url"]), f" {text}"])
        if notes:
            sections.append(("Close or consolidate", notes))
        sections.append(("ME / mdsd / MA upgrade", self.memdsd_summary()))
        if self.train.foreign_notes:
            sections.append(("Release runs not tracked by the train", list(self.train.foreign_notes)))
        gap = self.cal.holiday_coverage_gap(self.now)
        if gap:
            sections.append(("Holiday list", f"The holiday list in tools/release-train/config.json doesn't cover "
                                             f"dates through {fmt_date(gap)}. Add the coming Microsoft US holidays "
                                             "and move calendar.holidaysCoverThrough."))
        reminded = sum(1 for v in (self.st.get("reminded") or {}).values() if v != "no-owner")
        self.email(
            "DIGEST", f"release prep, cutoff {fmt_pt(cyc.cutoff, with_utc=False)}", key="digest", importance="Normal",
            title=f"Release v{self.version}: prep for the {fmt_date(cyc.canary_date)} canary",
            what=(f"The release train started cycle {cyc.id}. Reminder comments announcing the cutoff were posted "
                  f"on {reminded} open PR(s)."),
            steps=[
                "Review and merge the gating PRs below before the cutoff; open gating PRs block the version bump.",
                f"To stop a PR from gating this release, a maintainer removes its `{label}` label.",
                "Merge any other PR that should ship in this release before the cutoff; later merges go to the "
                "next release.",
            ],
            sections=sections,
            resume="The version bump PR is opened automatically at the cutoff once no gating PR is open.")
        g = self.st.setdefault("gating", {})
        g["known"] = sorted(set(g.get("known") or []) | set(res["gating"]))

    # --- PREP, PREGATE, GATE ----------------------------------------------------
    def h_prep(self) -> bool:
        if not self.version:
            self.st["version"] = minor_bump(self.main_version())
            self.event(f"next version v{self.version}")
        self.memdsd_step()
        scan = self.scan()
        self.remind(scan)
        md = self.st.get("memdsd") or {}
        waiting = md.get("status") == "pending" or (md.get("status") == "pr" and md.get("pr") not in scan["prs"])
        if waiting and self.now < self.prep_started() + timedelta(hours=3):
            return self.note("waiting for the ME/mdsd/MA upgrade PR before sending the prep digest")
        self.send_digest(scan)
        return self.goto("PREGATE", "prep digest sent")

    def h_pregate(self) -> bool:
        self.memdsd_step()
        scan = self.scan()
        res, label = scan["result"], self.cfg["labels"]["gating"]
        g = self.st.setdefault("gating", {})
        known = set(g.get("known") or [])
        new = [n for n in res["gating"] if n not in known]
        if new:
            self.email("ACTION REQUIRED", f"{len(new)} new gating PR(s) before the cutoff",
                       key="gating:new:" + ",".join(str(n) for n in new),
                       what=f"These PRs now gate release v{self.version}, which is cut at {fmt_pt(self.cyc.cutoff)}.",
                       steps=["Review and merge them before the cutoff.",
                              f"To stop a PR from gating this release, a maintainer removes its `{label}` label."],
                       sections=[("New gating PRs", Table(self.GATING_HEADERS, self.gating_rows(scan, new)))],
                       resume="The version bump PR is opened at the cutoff once no gating PR is open.")
            g["known"] = sorted(known | set(new))
        self.remind(scan)
        if not self.st.get("frozen") and (self.now >= self.cyc.final_reminder or self.forced("GATE")):
            self.final_reminders(scan)
            self.st["frozen"] = True
            g["frozenSet"] = gating.freeze_set(res)
            self.event(f"gating set frozen with {len(g['frozenSet'])} PR(s); later non-CVE PRs gate the next cycle")
            if res["gating"]:
                g["freezeEmail"] = True
        if g.get("freezeEmail"):
            if res["gating"]:
                self.email("ACTION REQUIRED", f"{len(res['gating'])} gating PR(s) open before the cutoff", key="freeze",
                           what=(f"Release v{self.version} is cut at {fmt_pt(self.cyc.cutoff)}. These PRs are still "
                                 "open and block the version bump. Their owners got a final reminder."),
                           steps=["Approve and merge them before the cutoff, or close them.",
                                  f"To stop a PR from gating, a maintainer removes its `{label}` label."],
                           sections=[("Open gating PRs", Table(self.GATING_HEADERS, self.gating_rows(scan, res["gating"])))],
                           resume="The version bump PR is opened at the cutoff once no gating PR is open.")
            g.pop("freezeEmail", None)
        if self.now >= self.cyc.cutoff or self.forced("GATE"):
            return self.goto("GATE", "cutoff reached")
        return self.note(f"gating PRs are re-checked every tick until the cutoff ({fmt_pt(self.cyc.cutoff)})")

    def h_gate(self) -> bool:
        scan = self.scan()
        open_gating = scan["result"]["gating"]
        older = sorted((cid, s) for cid, s in self.train.cycle_states.items()
                       if cid < self.cyc.id and s.get("phase") in PRE_RELEASE)
        if open_gating or older:
            sections, steps = [], []
            if open_gating:
                sections.append(("Open gating PRs", Table(self.GATING_HEADERS, self.gating_rows(scan, open_gating))))
                steps.append("Merge or close each open gating PR, or remove its "
                             f"`{self.cfg['labels']['gating']}` label to waive it.")
            if older:
                sections.append(("Earlier cycle not released yet", [
                    f"Cycle {cid} (v{s.get('version')}) is in {s.get('phase')}." for cid, s in older]))
                steps.append("Only one cycle can be between the version bump and the release pipeline (978). "
                             "Let the earlier cycle reach 978, or comment `/release skip` on its tracking issue.")
            steps.append("To skip this release, comment `/release skip` on the tracking issue.")
            reason = (f"{len(open_gating)} gating PR(s) open" if open_gating
                      else f"cycle {older[0][0]} hasn't reached the release pipeline")
            self.email("ACTION REQUIRED", f"version bump blocked: {reason}", key="gate:blocked", repeat=DAILY,
                       what=(f"The cutoff ({fmt_pt(self.cyc.cutoff)}) has passed, but the version bump can't start. "
                             f"Projected canary: {self.projected()}."),
                       steps=steps, sections=sections,
                       resume="The train opens the bump PR on the first tick after the gate clears; this email "
                              "repeats daily while it stays blocked.")
            return self.note(f"gate blocked: {reason}")
        main_v = self.main_version()
        others = {s.get("version") for cid, s in self.train.cycle_states.items()
                  if cid != self.cyc.id and s.get("phase") not in state_mod.TERMINAL}
        if version_key(main_v) > version_key(self.version) or (main_v == self.version and main_v in others):
            old = self.version
            self.st["version"] = minor_bump(main_v)
            self.event(f"version v{old} -> v{self.version}: main is at {main_v}")
        if main_v != self.version and not self.st.get("restarts") and self.is_noop():
            self.email("SKIPPED", "no changes since the last release", key="noop", importance="Normal",
                       what=f"Nothing was merged to {self.base_branch} since the last version bump, so this cycle "
                            "is skipped.",
                       steps=["Nothing to do. To release anyway, comment `/release restart` on the tracking issue."],
                       resume="The next cycle starts on schedule.")
            return self.goto("SKIPPED", "nothing merged since the last release")
        return self.goto("BUMP_SKILL", "gate passed")

    def is_noop(self) -> bool:
        main = self.main_sha()
        last = self.gh.last_commit_for_path(VERSION_PATH, main)
        if not last:
            return False
        cmp = self.gh.compare(last, main) or {}
        ahead = int(cmp.get("ahead_by") or 0)
        if ahead == 0:
            return True
        commits = cmp.get("commits") or []
        return len(commits) == ahead and all(
            ((c.get("commit") or {}).get("message") or "").startswith(NOTES_FILL_PREFIX) for c in commits)

    def merged_prs(self, cmp: dict, skip=()) -> tuple[list, int, int]:
        """The PRs merged to main by a compare result's commits, except the train's own PRs and ``skip``.

        Returns (prs, checked, unchecked): how many commits were looked at (the first ``limits.maxRetargetCommits``)
        and how many of those couldn't be (GitHub API errors).
        """
        limit = int((self.cfg.get("limits") or {}).get("maxRetargetCommits", 100))
        commits = (cmp.get("commits") or [])[:limit]
        prs, seen, unchecked = [], set(skip), 0
        for c in commits:
            try:
                pulls = self.gh.pulls_for_commit(c["sha"])
            except HttpError as exc:
                self.log(f"WARN: can't list the PRs of commit {c['sha'][:8]}: {exc}")
                unchecked += 1
                continue
            for p in pulls:
                head, base = (p.get("head") or {}).get("ref") or "", (p.get("base") or {}).get("ref") or ""
                if (not p.get("merged_at") or base != self.base_branch or p["number"] in seen
                        or head.startswith(OWN_PREFIXES)):
                    continue
                seen.add(p["number"])
                prs.append({"number": p["number"], "title": (p.get("title") or "").strip()[:200],
                            "url": p.get("html_url")})
        return prs, len(commits), unchecked

    def list_late_prs(self, text: str, since: str, until: str) -> tuple[str, int, list]:
        """List the PRs merged in ``since..until`` in this version's section of ``text``, unless already listed.

        The bump skill lists the PRs merged through its ``baseSha``; PRs merged after that still ship when the
        candidate contains them. Returns (text, how many were added, what couldn't be checked).
        """
        cmp = self.gh.compare(since, until) or {}
        prs, checked, unchecked = self.merged_prs(cmp, skip={(self.st.get("bump") or {}).get("pr")})
        text, added = releasenotes.add_entries(text, self.version, [(p["title"], p["url"]) for p in prs])
        problems = []
        ahead = int(cmp.get("ahead_by") or 0)
        if ahead > checked:
            problems.append(f"only the first {checked} of the {ahead} commits after {since[:8]} were checked for PRs")
        if unchecked:
            problems.append(f"{unchecked} commit(s) after {since[:8]} couldn't be checked for PRs (GitHub API errors)")
        return text, added, problems

    # --- ME / mdsd / MA upgrade ----------------------------------------------------
    def memdsd_step(self):
        md = self.st.setdefault("memdsd", {})
        status = md.get("status")
        if not (self.cfg.get("memdsd") or {}).get("enabled", True):
            md.setdefault("status", "disabled")
            return
        if status in ("current", "existing", "pr", "failed", "error", "disabled", "deferred"):
            return
        if status == "pending":
            self._memdsd_poll(md)
            return
        if status == "windows-wait":
            self._windows_wait(md)
            return
        scan = self.scan()
        existing = sorted(n for n, c in scan["classes"].items() if "memdsd-upgrade" in (c.get("categories") or []))
        if existing:
            md.update(status="existing", pr=existing[0])
            self.event(f"ME/mdsd/MA upgrade PR #{existing[0]} is already open")
            return
        base = self.main_sha()
        try:
            files = {short: self.file_at(path, base) for short, path in memdsd.PIN_FILES.items()}
            missing = [memdsd.PIN_FILES[k] for k, v in files.items() if v is None]
            if missing:
                raise ValueError(f"missing on {self.base_branch}: {', '.join(missing)}")
            current = memdsd.current_pins(files)
            targets = memdsd.upgrade_targets(current, memdsd.discover(self.train.fetch, self.train.feed_headers()))
            if not targets:
                md.update(status="current", checkedAt=iso(self.now), current=current)
                self.event("ME/mdsd/MA pins are current")
                return
            rehosted = {c: self._rehost(c, v, base) for c, v in targets.items() if c in memdsd.REHOST_KINDS}
        except _CONTROL:
            raise
        except Exception as exc:  # network, feed access or pin parsing; the release isn't blocked by this step
            self._memdsd_fail(md, "error", f"the ME/mdsd/MA version check failed: {exc}")
            return
        md.update(baseSha=base, current=current, targets=targets, rehosted=rehosted)
        if not rehosted:
            self._memdsd_queue(md)
            return
        hours = float((self.cfg.get("memdsd") or {}).get("windowsUploadHours", 48))
        deadline = min(self.prep_started() + timedelta(hours=hours), self.cyc.final_reminder)
        md.update(status="windows-wait", windowsDeadline=iso(deadline))
        self.event(f"waiting until {fmt_pt(deadline)} for the Windows ME/MA package upload to "
                   + ", ".join(r["tag"] for _, r in sorted(rehosted.items())))
        self.checkpoint()
        self._windows_wait(md)

    def _memdsd_queue(self, md: dict):
        """Request the upgrade-me-mdsd skill for md's targets, once the Windows decision is final."""
        base, current, targets = md["baseSha"], md["current"], md["targets"]
        inputs = {"baseSha": base, "current": current, "targets": targets, "rehosted": md.get("rehosted") or {}}
        summary = ", ".join(f"{k} {current.get(k)} -> {v}" for k, v in sorted(targets.items()))
        request_id = self.train.agentwork.request(self.st, "memdsd", inputs, base)
        if request_id:
            md.update(status="pending", requestId=request_id, requestedAt=iso(self.now))
            self.event(f"requested the upgrade-me-mdsd skill ({request_id}): {summary}")
            self.checkpoint()

    def _memdsd_fail(self, md: dict, status: str, error: str, link=None, sections=None):
        sent = self.side_email("ME/mdsd/MA failure email", "FAILED", "ME/mdsd/MA upgrade step",
                               key=f"memdsd:{status}:{md.get('retries', 0)}",
                               what=str(error)[:1000],
                               links=[link] if link else [], sections=sections,
                               steps=["Check the error; fix feed access or the pins as needed.",
                                      "Before the cutoff, comment `/release retry` on the tracking issue to rerun this "
                                      "step, or run the upgrade-me-mdsd skill by hand."],
                               resume="This step doesn't block the release; the cycle continues on schedule.")
        if sent is None:
            return
        md.update(status=status, error=str(error)[:500])
        self.event(f"ME/mdsd/MA upgrade: {str(error)[:200]}")

    def find_release(self, tag: str) -> dict | None:
        """The GitHub release with this tag, drafts included (the by-tag endpoint doesn't return drafts)."""
        rel = self.gh.release_by_tag(tag)
        if rel is None:
            rel = next((r for r in self.train.cached("releases", self.gh.releases) if r.get("tag_name") == tag), None)
        return rel

    def _rehost(self, component: str, version: str, base: str) -> dict:
        """Prepare the re-host of a Windows ME/MA package: a draft GitHub prerelease whose body has the feed
        package's SHA-256. The train can't upload release assets; a human uploads the package (_windows_wait)."""
        names = memdsd.rehost_names(memdsd.REHOST_KINDS[component], version)
        feed = {"package": names["feedId"], "version": version,
                "url": memdsd.feed_package_url(names["feedId"], version)}
        rel = self.find_release(names["tag"])
        sha = _body_sha256((rel or {}).get("body"))
        if not sha:
            sha = hashlib.sha256(self.train.fetch(feed["url"], self.train.feed_headers())).hexdigest()
        if rel is None:
            body = (f"{names['asset']}, re-hosted unchanged from the msazure Official feed ({names['feedId']} "
                    f"{version}) for the release train.\n\nSHA256: `{sha}`\n")
            self.gh.create_release(names["tag"], names["tag"], body, base)
            self.train.forget("releases")
        return {"tag": names["tag"], "asset": names["asset"], "sha256": sha,
                "url": f"{self.gh.repo_url}/releases/download/{names['tag']}/{names['asset']}", "feed": feed}

    def _rehost_problem(self, r: dict) -> tuple:
        """(None, None) when a re-hosted package is ready: its release is published and has the asset with the feed
        package's SHA-256. Otherwise (what's missing, the asset's digest when the asset is there but doesn't match)."""
        rel = self.find_release(r["tag"])
        if rel is None:
            return f"release {r['tag']} is missing", None
        asset = next((a for a in rel.get("assets") or [] if a.get("name") == r["asset"]), None)
        if asset is None:
            return f"{r['asset']} isn't uploaded", None
        digest = asset.get("digest") or ""
        if digest != "sha256:" + r["sha256"]:
            return f"{r['asset']} doesn't match the feed package", digest
        if rel.get("draft"):
            return f"release {r['tag']} is still a draft", None
        return None, None

    def _windows_wait(self, md: dict):
        """Request the skill once every Windows package is uploaded and published. Past the deadline, the Windows
        bumps that aren't ready move to the next cycle, which reuses their draft releases."""
        rehosted = md.get("rehosted") or {}
        waiting = {}
        for kind, r in sorted(rehosted.items()):
            problem, digest = self._rehost_problem(r)
            if problem:
                waiting[kind] = (problem, digest)
        if not waiting:
            self._memdsd_queue(md)
            return
        deadline = parse_iso(md.get("windowsDeadline")) or self.cyc.final_reminder
        if self.now >= deadline:
            self._windows_defer(md, waiting, deadline)
            return
        repo = f"{self.cfg['repo']['owner']}/{self.cfg['repo']['name']}"
        for kind, (problem, digest) in waiting.items():
            r = rehosted[kind]
            feed = r.get("feed") or {}
            download = ["Download ", Link(f"{feed.get('package')} {feed.get('version')}", feed.get("url")),
                        f" from the msazure Official feed, save it as `{r['asset']}` and check that its SHA-256 is "
                        f"`{r['sha256']}`."]
            upload = [f"`gh release upload {r['tag']} {r['asset']} --repo {repo}`",
                      f"`gh release edit {r['tag']} --draft=false --repo {repo}`"]
            resume = ("The train checks the release on every tick and starts the upgrade analysis once the package "
                      "is published with this SHA-256.")
            if digest is None:
                self.side_email("Windows ME/MA upload email", "ACTION REQUIRED",
                                f"upload {r['asset']} to draft release {r['tag']}", key=f"memdsd:upload:{r['tag']}",
                                what=(f"The ME/mdsd/MA upgrade for release v{self.version} moves a Windows image to "
                                      f"{feed.get('package')} {feed.get('version')}. Windows images download it from "
                                      f"GitHub release {r['tag']}, which the train created as a draft prerelease. The "
                                      "train can't upload release assets, so upload the feed package unchanged by "
                                      f"{fmt_pt(deadline)}; after that, this Windows bump moves to the next cycle."),
                                steps=[download] + upload, resume=resume)
            else:
                self.side_email("Windows ME/MA digest email", "ACTION REQUIRED",
                                f"{r['asset']} on release {r['tag']} doesn't match the feed package",
                                key=f"memdsd:digest:{r['tag']}:{digest}",
                                what=(f"{r['asset']} on release {r['tag']} has SHA-256 "
                                      f"`{digest.split(':', 1)[-1] or 'unknown'}`, but the feed package "
                                      f"({feed.get('package')} {feed.get('version')}) has `{r['sha256']}`. Windows "
                                      "images must get the feed package unchanged. Replace the asset by "
                                      f"{fmt_pt(deadline)}; after that, this Windows bump moves to the next cycle."),
                                steps=[f"`gh release delete-asset {r['tag']} {r['asset']} --repo {repo} --yes`",
                                       download] + upload, resume=resume)

    def _windows_defer(self, md: dict, waiting: dict, deadline: datetime):
        rehosted, targets = md.get("rehosted") or {}, md.get("targets") or {}
        rest = sorted(k for k in targets if k not in waiting)
        sent = self.side_email(
            "Windows ME/MA deferral email", "ACTION REQUIRED", "Windows ME/MA bump moved to the next cycle",
            key="memdsd:windows-deferred",
            what=(f"The Windows ME/MA packages weren't uploaded and published by {fmt_pt(deadline)}, so "
                  + (f"the ME/mdsd/MA upgrade for release v{self.version} goes ahead without them "
                     f"({', '.join(rest)})." if rest else "there's no ME/mdsd/MA upgrade PR this cycle.")),
            sections=[("Not ready", [problem for _, (problem, _) in sorted(waiting.items())])],
            steps=["Upload and publish the packages before the next cycle's prep, as in the upload email; the draft "
                   "releases stay, and the next cycle bumps the Windows images."],
            resume="Nothing else to do for this cycle.")
        if sent is None:
            return
        for kind in waiting:
            targets.pop(kind, None)
            rehosted.pop(kind, None)
        md["deferred"] = sorted(waiting)
        self.event(f"Windows ME/MA bump moved to the next cycle: {', '.join(sorted(waiting))}")
        if targets:
            self._memdsd_queue(md)
            return
        md["status"] = "deferred"
        self.checkpoint()

    def _memdsd_poll(self, md: dict):
        out = self.train.agentwork.result(self.st, md.get("requestId"), "memdsd", {"baseSha": md["baseSha"]},
                                          required=verdict_mod.memdsd_required(md["targets"]))
        if out is None:
            return
        link = Link(f"Skill request {out.run_id} (release-train agent)", out.link)
        if not out.verdict.ready:
            self._memdsd_fail(md, "failed", f"upgrade-me-mdsd skill request {out.run_id}: {out.verdict.summary()}",
                              link, sections=_verdict_sections(out.verdict))
            return
        description = out.text("pr-body.md")
        base = md["baseSha"]
        try:
            if not (description or "").strip():
                raise ValueError("the skill produced no pr-body.md")
            files = {short: self.file_at(path, base) for short, path in memdsd.PIN_FILES.items()}
            changed = {memdsd.PIN_FILES[k]: v for k, v in memdsd.bump_pins(files, md["current"], md["targets"]).items()}
            patch = out.text("changes.patch") or ""
            if patch.strip():
                problems = skills_mod.check_guardrail(patch, skills_mod.guardrail_paths(self.cfg, "memdsd"))
                if problems:
                    raise ValueError("the patch is outside the guardrail: " + "; ".join(problems))
                patched = skills_mod.apply_patch(
                    patch, {p: self.file_at(p, base) for p in skills_mod.patch_paths(patch)})
                if any(v is None for v in patched.values()):
                    raise ValueError("the patch deletes files")
                changed.update(patched)
        except (ValueError, skills_mod.PatchError) as exc:
            self._memdsd_fail(md, "failed",
                              f"could not build the upgrade change from skill request {out.run_id}: {exc}", link)
            return
        branch = memdsd.branch_name(pacific_date(self.cyc.prep))
        title = memdsd.pr_title(md["current"], md["targets"])
        hosted = [f"- [{r['asset']}]({r['url']}) (prerelease `{r['tag']}`), SHA256 `{r['sha256']}`"
                  for r in (md.get("rehosted") or {}).values()]
        footer = (f"Opened by the release train ({self.issue_ref()}) from skill request {out.run_id}. "
                  "Pins were bumped deterministically; the skill reviewed release notes, DT_NEEDED libraries and "
                  "CVE deltas." + ("\n\nRe-hosted Windows packages:\n" + "\n".join(hosted) if hosted else "")
                  + ("\n\nThe Windows ME/MA bump moved to the next cycle: its packages weren't uploaded to their "
                     "draft releases in time." if md.get("deferred") else ""))
        body = fill_template(self.file_at(TEMPLATE_PATH, base), description, footer)
        try:
            sha = self.gh.commit_files(branch, base, changed, title, upstream=self.base_branch)
        except StaleBase as exc:
            self._memdsd_fail(md, "failed",
                              f"could not commit the upgrade change from skill request {out.run_id}: {exc}", link)
            return
        if not sha:
            return
        existing = self.gh.pulls_for_head(branch)
        if existing:
            number = existing[0]["number"]
            self.gh.update_pull(number, title=title, body=body)
        else:
            pr = self.gh.create_pull(title, branch, self.base_branch, body)
            if not pr:
                return
            number = pr["number"]
        md.update(status="pr", pr=number, title=title, branch=branch, headSha=sha)
        self.event(f"opened ME/mdsd/MA upgrade PR #{number}: {title}")
        self.checkpoint()

    # --- BUMP_SKILL, BUMP_PR, CANDIDATE ---------------------------------------------
    def h_bump_skill(self) -> bool:
        bump = self.st.setdefault("bump", {})
        main_v = self.main_version()
        if main_v == self.version:
            return self._adopt_human_bump()
        if bump.get("previousVersion") and bump["previousVersion"] != main_v:
            self.event(f"{VERSION_PATH} moved to {main_v} while the bump was prepared; preparing it again")
            self.st["bump"] = bump = {}
            if version_key(minor_bump(main_v)) > version_key(self.version):
                self.st["version"] = minor_bump(main_v)
        if bump.get("failed"):
            return self.note("the bump skill failed (see the email); comment `/release retry` to run it again")
        if not bump.get("requestId"):
            base = self.main_sha()
            inputs = {"version": self.version, "previousVersion": main_v, "baseSha": base,
                      "releaseDate": pacific_date(self.now).strftime("%m-%d-%Y")}
            if self.st.get("restarts"):
                # `/release restart` releases even when nothing was merged after the last version bump.
                inputs["allowNoCommits"] = True
            request_id = self.train.agentwork.request(self.st, "bump", inputs, base)
            if request_id:
                bump.update(requestId=request_id, baseSha=base, previousVersion=main_v, requestedAt=iso(self.now))
                self.event(f"requested the create-release-version-pr skill ({request_id}) for v{self.version}")
                self.checkpoint()
            return self.note("waiting for the version bump skill")
        out = self.train.agentwork.result(self.st, bump["requestId"], "bump", {"candidateTag": self.version})
        if out is None:
            return self.note(f"waiting for skill request {bump['requestId']}")
        link = Link(f"Skill request {out.run_id} (release-train agent)", out.link)
        if not out.verdict.ready:
            return self._bump_failed(bump, out.run_id, out.verdict.summary(), link,
                                     sections=_verdict_sections(out.verdict))
        return self._open_bump_pr(bump, out, link)

    def _bump_failed(self, bump: dict, run_id, error: str, link, sections=None) -> bool:
        self.email("FAILED", "version bump PR could not be prepared", key=f"bump:failed:{run_id}", what=str(error)[:1500],
                   links=[link], sections=sections,
                   steps=["Read the skill's verdict above; the linked agent has the skill run's thread.",
                          "Comment `/release retry` on the tracking issue to run the skill again, or",
                          f"open the bump PR by hand: set {VERSION_PATH} to {self.version} and add the v{self.version} "
                          f"section to {NOTES_PATH}. The train adopts the bump once it merges."])
        bump["failed"] = str(error)[:500]
        self.event(f"bump skill request {run_id} failed: {str(error)[:200]}")
        return self.note("the version bump skill failed")

    def _open_bump_pr(self, bump: dict, out, link) -> bool:
        patch = out.text("changes.patch") or ""
        base = self.main_sha()
        try:
            problems = skills_mod.check_guardrail(patch, self.cfg["guardrails"]["bump"])
            if problems:
                raise ValueError("the patch is outside the guardrail: " + "; ".join(problems))
            paths = skills_mod.patch_paths(patch)
            try:
                files = skills_mod.apply_patch(patch, {p: self.file_at(p, base) for p in paths})
            except skills_mod.PatchError:
                if base == bump["baseSha"]:
                    raise
                base = bump["baseSha"]
                files = skills_mod.apply_patch(patch, {p: self.file_at(p, base) for p in paths})
            if any(v is None for v in files.values()):
                raise ValueError("the patch deletes files")
            new_v = (files.get(VERSION_PATH) or "").strip()
            if new_v != self.version:
                raise ValueError(f"the patch sets {VERSION_PATH} to {new_v!r}, expected {self.version}")
            notes = files.get(NOTES_PATH)
            if notes is None or releasenotes.tbd_date(notes, self.version) is None:
                raise ValueError(f"the patch doesn't add a v{self.version} section with <TBD> image tags to {NOTES_PATH}")
        except (ValueError, skills_mod.PatchError) as exc:
            return self._bump_failed(bump, out.run_id, f"the skill's change was rejected: {exc}", link)
        # The skill listed the PRs merged through its base commit; the PR is opened on a newer main.
        late = 0
        if base != bump["baseSha"]:
            try:
                files[NOTES_PATH], late, _ = self.list_late_prs(files[NOTES_PATH], bump["baseSha"], base)
            except (HttpError, ValueError) as exc:
                self.log(f"WARN: can't list the PRs merged after {bump['baseSha'][:8]} in the bump PR: {exc}")
        title = _first_line(out.text("pr-title.txt"))
        if not title or self.version not in title:
            title = f"chore: release {self.version}"
        footer = (f"Opened by the release train ({self.issue_ref()}) from skill request {out.run_id}. "
                  "Merging this PR starts the release: the train uses the 440 build of the merge commit as the "
                  "release candidate. PRs merged before it ship in this release too; the release-notes PR lists any "
                  "that are missing here. PRs merged after it ship in the next release.")
        if late:
            footer += (f" The train listed {late} PR(s) merged after the skill's base commit "
                       f"{bump['baseSha'][:8]} in {NOTES_PATH}.")
        body = fill_template(self.file_at(TEMPLATE_PATH, base), out.text("pr-body.md") or f"Release {self.version}.",
                             footer)
        branch = BUMP_BRANCH.format(self.version)
        try:
            sha = self.gh.commit_files(branch, base, files, title, upstream=self.base_branch)
        except StaleBase as exc:
            return self._bump_failed(bump, out.run_id, f"the skill's change can't be committed: {exc}", link)
        if not sha:
            return False
        existing = self.gh.pulls_for_head(branch)
        if existing:
            pr = existing[0]
            self.gh.update_pull(pr["number"], title=title, body=body)
        else:
            pr = self.gh.create_pull(title, branch, self.base_branch, body)
            if not pr:
                return False
        bump.update(pr=pr["number"], url=pr.get("html_url"), branch=branch, headSha=sha, title=title)
        self.event(f"opened version bump PR #{pr['number']}")
        self.checkpoint()
        return self.goto("BUMP_PR", f"bump PR #{pr['number']} opened")

    def _adopt_human_bump(self) -> bool:
        """main's VERSION already equals this cycle's version: someone merged the bump by hand."""
        sha = self.gh.last_commit_for_path(VERSION_PATH, self.main_sha())
        if not sha:
            raise RuntimeError(f"no commit on {self.base_branch} touches {VERSION_PATH}")
        committed = ((self.gh.get_commit(sha) or {}).get("committer") or {}).get("date")
        bump = self.st.setdefault("bump", {})
        own = bump.get("pr")
        merged = [p for p in self.gh.pulls_for_commit(sha) if p.get("merged_at")]
        bump.update(mergedSha=sha, mergedAt=committed or iso(self.now), human=True)
        if merged:
            bump.update(pr=merged[0]["number"], url=merged[0].get("html_url"))
        extra = f"; close the train's bump PR #{own}" if own and merged and merged[0]["number"] != own else ""
        self.event(f"{VERSION_PATH} is already {self.version} (commit {sha[:8]}); using it as the bump{extra}")
        return self.goto("CANDIDATE", "version bumped by hand")

    def h_bump_pr(self) -> bool:
        bump = self.st["bump"]
        number = bump["pr"]
        pr = self.gh.get_pull(number)
        if pr.get("merged"):
            bump.update(mergedSha=pr.get("merge_commit_sha"), mergedAt=pr.get("merged_at") or iso(self.now))
            self.event(f"bump PR #{number} merged as {(bump['mergedSha'] or '')[:8]}")
            return self.goto("CANDIDATE", "bump PR merged")
        main_v = self.main_version()
        if main_v == self.version:
            return self._adopt_human_bump()
        if pr.get("state") == "closed":
            self.email("ACTION REQUIRED", f"version bump PR #{number} was closed without merging",
                       key=f"bump:closed:{number}", links=[self.pr_link(number)],
                       what=f"The v{self.version} bump PR was closed, so the release can't start.",
                       steps=["Reopen and merge the PR, or",
                              "comment `/release retry` on the tracking issue to open a new bump PR, or",
                              "comment `/release skip` to skip this release."])
            return self.note(f"bump PR #{number} was closed without merging")
        if main_v != bump.get("previousVersion"):
            self.email("ACTION REQUIRED", f"{VERSION_PATH} changed to {main_v} under the bump PR",
                       key=f"bump:version-moved:{main_v}", links=[self.pr_link(number)],
                       what=(f"{VERSION_PATH} on {self.base_branch} changed from {bump.get('previousVersion')} to "
                             f"{main_v} (for example, a hotfix) while bump PR #{number} for v{self.version} was open."),
                       steps=["Comment `/release restart` on the tracking issue: the train recomputes the version "
                              f"from main and prepares the bump again. If the version changes it closes PR #{number} "
                              f"and opens a new one; otherwise it updates PR #{number}."])
            return self.note(f"{VERSION_PATH} changed to {main_v}; waiting for `/release restart`")
        own = self.may_merge(gating.normalize_pr_rest(pr))
        if own:
            title = pr.get("title") or bump.get("title") or f"chore: release {self.version}"
            res = self.merge_when_green(number, title, self.gh.pr_status(number, pr))
            if res:
                bump.update(mergedSha=res.get("sha"), mergedAt=iso(self.now))
                return self.goto("CANDIDATE", "bump PR merged")
        merge = ("the train merges it once it is approved and its checks are green" if own
                 else "merge it once it is approved and its checks are green")
        self.email("APPROVAL NEEDED", f"version bump PR #{number}",
                   key=f"bump:approval:{number}:{(bump.get('headSha') or '')[:8]}",
                   links=[self.pr_link(number)],
                   what=(f"The v{self.version} bump PR is open; {merge}. Its merge commit becomes the "
                         f"release candidate. Approve it this afternoon (PT) so the release pipeline can start "
                         f"{fmt_pt(self.cyc.release_target)}; Monday morning PT at the latest. Projected canary: "
                         f"{self.projected()}."),
                   steps=[["Review and approve ", self.pr_link(number), "."],
                          "PRs merged after it ship in the next release."],
                   resume="Once it merges, the train builds, validates and releases the merge commit by itself.")
        return self.note(f"waiting for bump PR #{number} to be approved and merged")

    def h_candidate(self) -> bool:
        bump = self.st["bump"]
        cand = self.st.setdefault("candidate", {})
        if not cand.get("buildId"):
            pid, sha, base = self.pid("build"), bump["mergedSha"], self.base_branch
            merged = parse_iso(bump.get("mergedAt")) or self.now
            # Every run of the merge commit was queued after it merged. Runs not read are older than those read, so
            # the newest run of the commit that was read is its newest run.
            since = merged - CANDIDATE_LOOKBACK
            runs, complete = self.ado.builds_since(pid, iso(since), CANDIDATE_PAGE, CANDIDATE_PAGES,
                                                   branch=f"refs/heads/{base}")
            builds = [b for b in runs if b.get("sourceVersion") == sha and b.get("reason") != "pullRequest"]
            if not builds and not complete:
                # More runs only add to the ones it can't read, so waiting won't help.
                name = self.ado.pipeline_name(pid)
                self.email("ACTION REQUIRED", "couldn't find the build of the version bump commit",
                           key="candidate:search",
                           what=(f"The train looks for the {name} run of merge commit {sha} among the runs on {base} "
                                 f"queued since {fmt_pt(since)}. It read only the newest {len(runs)} of them, and "
                                 "none of those is a run of that commit; an older one may exist."),
                           steps=[f"Find the {name} run of commit {sha} on {base}, and comment "
                                  "`/release retarget <440 runId>` with it, or with a later main build.",
                                  f"Or queue the build pipeline on {base} for commit {sha}: the train finds the new "
                                  "run on its next tick."])
                return self.note(f"couldn't read every {name} run on {base} queued since {fmt_pt(since)}, only the "
                                 f"newest {len(runs)}, and none of them is a run of {sha[:8]}")
            if not builds:
                if self.now - merged > timedelta(hours=2):
                    self.email("ACTION REQUIRED", "no build for the version bump commit", key="candidate:nobuild",
                               what=(f"No {self.ado.pipeline_name(self.pid('build'))} run exists for merge commit "
                                     f"{bump['mergedSha']} two hours after it merged."),
                               steps=[f"Queue the build pipeline on {self.base_branch} for commit {bump['mergedSha']}.",
                                      "Or comment `/release retarget <440 runId>` with a later main build."])
                return self.note(f"waiting for the 440 build of {bump['mergedSha'][:8]}")
            b = max(builds, key=lambda x: x.get("queueTime") or "")
            tag = b.get("buildNumber") or ""
            try:
                version = releasenotes.parse_image_tag(tag).get("version")
            except ValueError:
                version = None
            if version != self.version:
                self.email("FAILED", f"candidate build {b['id']} is tagged {tag}", key=f"candidate:tag:{b['id']}",
                           links=[Link(f"Build {b['id']}", self.ado.results_url(b["id"]))],
                           what=f"The build of the bump commit has image tag {tag!r}, not version {self.version}.",
                           steps=["Check otelcollector/VERSION on the merge commit and the build number format.",
                                  "Comment `/release retarget <440 runId>` with a correct build, or `/release skip`."])
                return self.note(f"build {b['id']} has an unexpected image tag")
            cand.update(buildId=int(b["id"]), tag=tag, sha=bump["mergedSha"], queuedAt=b.get("queueTime"))
            self.event(f"release candidate: build {b['id']} ({tag})")
        tl = self.ado.timeline(self.pid("build"), cand["buildId"])
        self.watch_failures(tl)
        rec = tl.job(self.cfg["ado"]["candidateJobs"]["testClusterDeploy"])
        if tl.succeeded(rec):
            cand["deployedAt"] = rec.get("finishTime") or iso(self.now)
            return self.goto("CONFIG_TESTS", "candidate deployed to the dev clusters")
        build = self.build(cand["buildId"])
        if build.get("status") == "completed":
            self.email("FAILED", f"candidate build {cand['buildId']} didn't deploy to ci-dev-aks-tests",
                       key=f"candidate:done:{cand['buildId']}:{build.get('finishTime')}",
                       links=[Link(f"Build {cand['buildId']}", self.ado.results_url(cand["buildId"]))],
                       what=f"Build {cand['buildId']} finished ({build.get('result')}) without a successful "
                            "Deploy_AKS_Chart_Test_Cluster job.",
                       steps=["Fix the failure and rerun the failed stages of the build, or",
                              "comment `/release retarget <440 runId>` with a later main build, or `/release skip`."])
            return self.note(f"build {cand['buildId']} finished without deploying to ci-dev-aks-tests")
        return self.note(f"waiting for build {cand['buildId']} to deploy to the dev clusters")

    # --- CONFIG_TESTS, VALIDATE_DEV ------------------------------------------------------
    DEV_OPTIONS = [
        "Fix the cause (for example, rerun a failed TestKube job or wait for the cluster to recover), then comment "
        "`/release retry` to validate again.",
        "If the candidate was replaced or rolled back on the dev clusters (UNVERIFIED), comment "
        "`/release retarget <440 runId>` with a later main build.",
        "To release anyway, comment `/release override-validation <reason>`.",
    ]
    PROD_OPTIONS = [
        "Fix the cause, then comment `/release retry` to validate again.",
        "To start the rollout anyway, comment `/release override-validation <reason>`.",
        "To stop this release, comment `/release skip`.",
    ]

    def h_config_tests(self) -> bool:
        ct = self.st.setdefault("configTests", {})
        if ct.get("override"):
            return self.goto("VALIDATE_DEV", f"config tests overridden by @{ct['override']['by']}")
        cand = self.st["candidate"]
        self.watch_failures(self.ado.timeline(self.pid("build"), cand["buildId"]))
        pid = self.pid("configTests")
        name = self.ado.pipeline_name(pid)
        if not ct.get("runId"):
            run = self.ado.queue(pid, f"queue {name} for candidate {cand['tag']}", version=cand["sha"])
            if not run:
                return False
            ct.update(runId=int(run["id"]), queuedAt=iso(self.now))
            self.add_run(pid, run["id"])
            self.event(f"queued {name} run {run['id']}")
            self.checkpoint()
            return self.note(f"waiting for {name} run {run['id']}")
        b = self.build(ct["runId"])
        if b.get("status") != "completed":
            return self.note(f"waiting for {name} run {ct['runId']}")
        if b.get("result") in _OK:
            ct.update(result="succeeded", rawResult=b.get("result"), finishedAt=b.get("finishTime"))
            return self.goto("VALIDATE_DEV", f"{name} run {ct['runId']} {b.get('result')}")
        self.email("FAILED", f"{name} run {ct['runId']} {b.get('result')}",
                   key=f"config-tests:{ct['runId']}:{b.get('finishTime')}",
                   links=[Link(f"{name} run {ct['runId']}", self.ado.results_url(ct["runId"]))],
                   what=f"The config tests for candidate {cand['tag']} finished with result {b.get('result')}.",
                   steps=["Check the failing tests in the linked run.",
                          "Rerun the failed jobs in ADO (the train picks up the new result), or comment "
                          "`/release retry` to queue a new run.",
                          "To continue without them, comment `/release override-validation <reason>`."])
        return self.note(f"{name} run {ct['runId']} {b.get('result')}; see the email for the options")

    def config_tests_inputs(self) -> dict:
        """The skills' 979 inputs: the run to evaluate or, once `/release override-validation` waived the config
        tests, who waived them and why. The skills then record config-processing-979 as a warning."""
        ct = self.st.get("configTests") or {}
        o = ct.get("override")
        if o:
            return {"configTestsRunId": None,
                    "configTestsOverride": {"by": o.get("by"), "reason": o.get("reason"), "runId": ct.get("runId")}}
        return {"configTestsRunId": ct.get("runId"), "configTestsOverride": None}

    def h_validate_dev(self) -> bool:
        dv = self.st.setdefault("devValidation", {})
        cand = self.st["candidate"]
        if dv.get("override"):
            dv.setdefault("readyAt", iso(self.now))
            return self.goto("RELEASE_HOLD", f"dev validation overridden by @{dv['override']['by']}")
        if not dv.get("requestId"):
            self.watch_failures(self.ado.timeline(self.pid("build"), cand["buildId"]))
            if self.build(cand["buildId"]).get("status") != "completed":
                return self.note(f"waiting for candidate build {cand['buildId']} (TestKube) to finish")
            if self.cal.in_nightly_blackout(self.now):
                return self.note("waiting for the nightly test window to end at "
                                 f"{fmt_pt(self.cal.nightly_blackout_end(self.now))}")

        def inputs():
            return {"candidateTag": cand["tag"], "buildRunId": cand["buildId"], "buildSha": cand["sha"],
                    **self.config_tests_inputs(),
                    "deployWindows": self.deploy_windows(), "avoidWindowUtc": self.nightly_window()}
        if self._run_validation(dv, "devValidation", "dev validation", inputs, self.DEV_OPTIONS):
            return self.goto("RELEASE_HOLD", "dev validation READY")
        return False

    def _run_validation(self, slot: dict, key: str, label: str, inputs, options: list) -> bool:
        """Request a validation skill or read its result; True once it returned READY."""
        cand = self.st["candidate"]
        tag = cand["tag"]
        if not slot.get("requestId"):
            request_id = self.train.agentwork.request(self.st, key, inputs(), cand["sha"])
            if request_id:
                slot.update(requestId=request_id, requestedAt=iso(self.now))
                self.event(f"requested the {label} skill ({request_id}) for {tag}")
                self.checkpoint()
            return self.note(f"waiting for the {label} skill")
        if slot.get("doneRequestId") == slot["requestId"]:
            return self.note(f"{label} returned {slot.get('verdict')}; see the email for the options")
        out = self.train.agentwork.result(self.st, slot["requestId"], key, {"candidateTag": tag})
        if out is None:
            return self.note(f"waiting for {label} skill request {slot['requestId']}")
        v = out.verdict
        slot["verdict"] = v.status
        if v.ready:
            slot["readyAt"] = iso(self.now)
            self.event(f"{label} READY (skill request {out.run_id})")
            return True
        sections = _verdict_sections(v)
        self.email("ACTION REQUIRED", f"{label} {v.status} for {tag}", key=f"{key}:verdict:{out.run_id}",
                   what=f"Skill request {out.run_id} returned {v.summary()}. Projected canary: {self.projected()}.",
                   links=[Link(f"Skill request {out.run_id} (release-train agent)", out.link)],
                   steps=list(v.unblock_steps) + options, sections=sections)
        slot["doneRequestId"] = slot["requestId"]
        self.event(f"{label} skill request {out.run_id}: {v.summary()}")
        return self.note(f"{label} returned {v.status}; see the email for the options")

    def deploy_windows(self) -> dict:
        """Per dev cluster name: when the candidate's helm release went in, and the earliest deploy of another build
        after that. Builds don't deploy in queue order (each run's Deploy stage waits for a lock once its Build stage
        ends), so any non-PR build still running, or finished after the candidate's first deploy, may have replaced
        it, even one queued before the candidate. They're read in queue order, and as no deploy starts before its
        build was queued, the scan ends at the first build queued at or after the earliest replacement found so far.
        complete is False when the timeline budget or an ADO list ran out first; a build that wasn't read may then
        have ended the window before to (or at all, if to is None)."""
        ado_cfg, cand, pid = self.cfg["ado"], self.st["candidate"], self.pid("build")
        tl = self.ado.timeline(pid, cand["buildId"])
        starts = {}
        for cluster, spec in ado_cfg["devClusters"].items():
            job = ado_cfg["candidateJobs"][spec["job"]]
            starts[cluster] = (spec, job, tl.finish_time(job) if tl.succeeded(tl.job(job)) else None)
        first = min((start for _, _, start in starts.values() if start), default=None)
        pool, truncated, top = {}, False, 100
        if first:
            # Running builds are listed first, so one that finishes between the two calls is in at least one list.
            for rows in (self.ado.builds(pid, top=top, status="inProgress,cancelling"),
                         self.ado.builds(pid, top=top, min_time=iso(first), status="completed",
                                         order="finishTimeAscending")):
                truncated = truncated or len(rows) >= top
                pool.update((int(b["id"]), b) for b in rows if b.get("reason") != "pullRequest")
            pool.pop(int(cand["buildId"]), None)
        never = datetime.min.replace(tzinfo=UTC)
        later = sorted(pool.values(), key=lambda b: (parse_iso(b.get("queueTime")) or never, int(b["id"])))
        budget, fetched, windows = int(ado_cfg.get("maxWindowBuilds", 15)), set(), {}
        for cluster, (spec, job, start) in starts.items():
            entry = {"from": iso(start) if start else None, "to": None, "job": job, "replacedBy": None,
                     "complete": not (start and truncated)}
            best = by = None
            for b in later if start else []:
                queued = parse_iso(b.get("queueTime"))
                if best and queued and queued >= best:
                    break
                if not any(fnmatch.fnmatchcase(b.get("sourceBranch") or "", p) for p in spec["branches"]):
                    continue
                if int(b["id"]) not in fetched and len(fetched) >= budget:
                    entry["complete"] = False
                    break
                fetched.add(int(b["id"]))
                began = self.ado.timeline(pid, b["id"]).start_time(job)
                if began and began >= start and (best is None or began < best):
                    best, by = began, b
            if best:
                entry.update(to=iso(best), replacedBy={"buildId": int(by["id"]), "tag": by.get("buildNumber")})
            windows[cluster] = entry
        return windows

    def nightly_window(self) -> dict | None:
        """The daily UTC window (HH:MM) of the nightly test run, when pods on the dev clusters restart."""
        if not self.cal.blackout:
            return None
        first, last = self.cal.blackout
        return {"start": f"{first:%H:%M}", "end": f"{last:%H:%M}"}

    # --- RELEASE_HOLD, RELEASE, SOAK, VALIDATE_PROD --------------------------------------
    def queued_when(self, at: datetime) -> str:
        return "on the next tick" if at <= self.now else f"at {fmt_pt(at)}"

    def release_queue_at(self, at: datetime | None = None) -> datetime:
        """When 978 may be queued. Held from `at` (default: this tick's time) too, so a retry or resume on a weekend
        still waits."""
        at = at or self.now
        ready = parse_iso((self.st.get("devValidation") or {}).get("readyAt")) or at
        return self.cal.release_queue_at(self.cyc, max(ready, at))

    def canary_queue_at(self, at: datetime | None = None) -> datetime:
        """When 1196 may be queued: not before the cycle's canary start, and held from `at` (default: this tick's
        time) like 978."""
        at = at or self.now
        return self.cal.canary_queue_at(self.cyc, max(parse_iso(self.st.get("canaryReadyAt")) or at, at))

    def queue_recheck(self, phase: str, queue_at):
        """Ado.queue's last check for 978 or 1196 (`queue_at` is its hold, `phase` the phase that queues it): the hold
        again, at the current time, since this tick's checks used the time the tick started. The check returns why
        the run mustn't be queued yet, or None."""
        def recheck():
            now = self.train.clock()
            at = queue_at(now)
            if now >= at or self.forced(phase):
                return None
            return f"the PT business day ended while this tick ran; it waits until {fmt_pt(at)}"
        return recheck

    def h_release_hold(self) -> bool:
        rel = self.st.get("release") or {}
        if rel.get("runId"):
            return self.goto("RELEASE", f"following release run {rel['runId']}")
        held = self.follow_held("release")
        if held:
            return self.goto("RELEASE", f"following release run {held['runId']}, queued outside the train")
        at = self.release_queue_at()
        if self.now < at and not self.forced("RELEASE_HOLD"):
            return self.note(f"the release pipeline is queued at {fmt_pt(at)}")
        cand, pid = self.st["candidate"], self.pid("release")
        name = self.ado.pipeline_name(pid)
        hold = self.foreign_hold()
        if hold:
            return self.note(f"not queueing {name} yet: {hold}")
        try:
            run = self.ado.queue(pid, f"queue {name} pinned to build {cand['buildId']} ({cand['tag']})",
                                 pin_run=cand["buildId"],
                                 recheck=self.queue_recheck("RELEASE_HOLD", self.release_queue_at))
        except NotQueued as exc:
            self.log(f"WARN: not queueing {name}: {exc}")
            return self.note(f"not queueing {name}: {exc}")
        if not run:
            return False
        self.st["release"] = {"runId": int(run["id"]), "queuedAt": iso(self.now),
                              "previousRuns": list(rel.get("previousRuns") or [])}
        self.add_run(pid, run["id"])
        self.event(f"queued {name} run {run['id']} pinned to build {cand['buildId']}")
        self.checkpoint()
        return self.goto("RELEASE", f"release run {run['id']} queued")

    def _release_failed(self, rel: dict, b: dict, what: str) -> bool:
        name = self.ado.pipeline_name(self.pid("release"))
        self.email("FAILED", f"{name} run {rel['runId']} {b.get('result')}",
                   key=f"release:done:{rel['runId']}:{b.get('finishTime')}",
                   links=[Link(f"{name} run {rel['runId']}", self.ado.results_url(rel["runId"]))],
                   what=what + f" Projected canary: {self.projected()}.",
                   steps=["Rerun the failed stages of the run in ADO; the train follows the same run.",
                          "Or comment `/release retry` to queue a new release run pinned to the same candidate.",
                          "To stop this release, comment `/release skip`."])
        return self.note(f"{name} run {rel['runId']} {b.get('result')}; see the email for the options")

    def h_release(self) -> bool:
        rel = self.st["release"]
        self.notes_step()
        tl = self.ado.timeline(self.pid("release"), rel["runId"])
        self.watch_failures(tl)
        stage = tl.stage(self.cfg["ado"]["releaseProdStage"])
        if tl.succeeded(stage):
            rel["prodDeployedAt"] = stage.get("finishTime") or iso(self.now)
            return self.goto("SOAK", "deployed to the prod clusters")
        b = self.build(rel["runId"])
        if b.get("status") == "completed":
            return self._release_failed(rel, b, f"Run {rel['runId']} finished without deploying to the prod clusters.")
        return self.note(f"waiting for release run {rel['runId']} to deploy to the prod clusters "
                         "(approval emails go out separately)")

    def h_soak(self) -> bool:
        rel = self.st["release"]
        self.notes_step()
        self.watch_failures(self.ado.timeline(self.pid("release"), rel["runId"]))
        end = parse_iso(rel["prodDeployedAt"]) + self.cal.soak
        if self.now < end and not self.forced("SOAK"):
            return self.note(f"prod soak ends {fmt_pt(end)}")
        return self.goto("VALIDATE_PROD", "prod soak finished")

    def h_validate_prod(self) -> bool:
        rel = self.st["release"]
        pv = self.st.setdefault("prodValidation", {})
        self.notes_step()
        tl = self.ado.timeline(self.pid("release"), rel["runId"])
        self.watch_failures(tl)
        b = self.build(rel["runId"])
        if b.get("status") != "completed":
            return self.note(f"waiting for release run {rel['runId']} to finish pushing images")
        if b.get("result") not in _OK or not tl.succeeded(tl.stage(self.cfg["ado"]["releasePushStage"])):
            return self._release_failed(rel, b, f"Run {rel['runId']} finished without pushing all images.")
        if pv.get("override"):
            self.st["canaryReadyAt"] = iso(self.now)
            return self.goto("CANARY_HOLD", f"prod validation overridden by @{pv['override']['by']}")
        cand = self.st["candidate"]

        def inputs():
            return {"candidateTag": cand["tag"], "releaseRunId": rel["runId"], "deployedAt": rel["prodDeployedAt"],
                    "soakHours": self.cal.soak_hours, **self.config_tests_inputs()}
        if self._run_validation(pv, "prodValidation", "prod validation", inputs, self.PROD_OPTIONS):
            self.st["canaryReadyAt"] = iso(self.now)
            return self.goto("CANARY_HOLD", "prod validation READY; canary-ready")
        return False

    # --- CANARY_HOLD, ROLLOUT_AKS, ROLLOUT_ARC --------------------------------------------
    def foreign_hold(self) -> str | None:
        """Why no release or rollout run may be queued this tick, else None: the train couldn't check every run
        queued outside it, and one of them may be a release made by hand."""
        gaps = self.train.foreign_gaps
        if gaps == []:
            return None
        return ("the train couldn't check every release and rollout run queued outside it ("
                + ("; ".join(gaps) if gaps else "the check didn't finish") + "); it checks again on the next tick")

    def _queue_rollout(self, slot_name: str, pipeline: str, recheck=None) -> dict | None:
        """Queue the cycle's 1196 or 1205 run (or follow one queued outside the train). `recheck` is Ado.queue's last
        check (queue_recheck) for a run that has a hold."""
        held = self.follow_held(pipeline)
        if held:
            return held
        cand, pid = self.st["candidate"], self.pid(pipeline)
        name = self.ado.pipeline_name(pid)
        hold = self.foreign_hold()
        if hold:
            self.note(f"not queueing {name} yet: {hold}")
            return None
        old = self.st.get(slot_name) or {}
        try:
            run = self.ado.queue(pid, f"queue {name} pinned to build {cand['buildId']} ({cand['tag']})",
                                 pin_run=cand["buildId"], params=dict(self.cfg["ado"].get("rolloutParameters") or {}),
                                 recheck=recheck)
        except NotQueued as exc:
            self.log(f"WARN: not queueing {name}: {exc}")
            self.note(f"not queueing {name}: {exc}")
            return None
        if not run:
            return None
        self.st[slot_name] = slot = {"runId": int(run["id"]), "queuedAt": iso(self.now),
                                     "previousRuns": list(old.get("previousRuns") or [])}
        self.add_run(pid, run["id"])
        self.event(f"queued {name} run {run['id']} pinned to build {cand['buildId']}")
        self.checkpoint()
        return slot

    def h_canary_hold(self) -> bool:
        self.follow_held("arcRollout")
        aks = self.st.get("aks") or {}
        if aks.get("runId"):
            return self.goto("ROLLOUT_AKS", f"following AKS rollout run {aks['runId']}")
        held = self.follow_held("aksRollout")
        if held:
            return self.goto("ROLLOUT_AKS", f"following AKS rollout run {held['runId']}, queued outside the train")
        at = self.canary_queue_at()
        if self.now < at and not self.forced("CANARY_HOLD"):
            why = "the cycle's canary day" if at == self.cal.canary_start(self.cyc) else "next business day"
            return self.note(f"the AKS rollout is queued at {fmt_pt(at)} ({why})")
        slot = self._queue_rollout("aks", "aksRollout",
                                   recheck=self.queue_recheck("CANARY_HOLD", self.canary_queue_at))
        if not slot:
            return False
        self.safefly_step()
        return self.goto("ROLLOUT_AKS", f"AKS rollout run {slot['runId']} queued")

    def evidence_links(self) -> list:
        links, cand = [], self.st.get("candidate") or {}
        if cand.get("buildId"):
            links.append(Link(f"Build {cand['buildId']} ({cand.get('tag')})", self.ado.results_url(cand["buildId"])))
        for slot, label in (("configTests", "Config tests"), ("devValidation", "Dev validation"),
                            ("release", "Release"), ("prodValidation", "Prod validation")):
            run = (self.st.get(slot) or {}).get("runId")
            if run:
                links.append(Link(f"{label} run {run}", self.ado.results_url(run)))
        return links

    def safefly_step(self):
        """Draft the SafeFly request for the AKS rollout run, and submit it when `safefly.submit` is on. SafeFly never
        gates EV2: the train doesn't read the request's status."""
        aks = self.st.get("aks") or {}
        if not aks.get("runId") or self._memo.get("safefly"):
            return
        self._memo["safefly"] = True
        sf = aks.setdefault("safefly", {})
        # A draft that still has its form's questions was created, but a stop came before its answers were saved.
        created = sf if sf.get("id") and sf.get("questions") else None
        if not created and (sf.get("id") or sf.get("final") or int(sf.get("attempts") or 0) >= 3):
            return
        if self.train.safefly is None or not safefly_ready(self.cfg):
            sf.pop("questions", None)
            sf.update(final=True, error="SafeFly drafting isn't configured (safefly.serviceId and changeTypeId in "
                                        "tools/release-train/config.json)")
            self.event("SafeFly draft skipped: not configured")
            return
        if not created:
            sf["attempts"] = int(sf.get("attempts") or 0) + 1
        start, end = window(parse_iso(aks["queuedAt"]), float(self.cfg["safefly"].get("windowHours", 240)))
        notes = self.file_at(NOTES_PATH, self.main_sha()) or ""
        description = (releasenotes.section(notes, self.version) or f"prometheus-collector v{self.version}")[:3000]
        values = {"start": fmt_time(start), "end": fmt_time(end), "version": self.version, "runId": aks["runId"],
                  "candidateTag": self.st["candidate"]["tag"],
                  "links": "\n".join(f"{l.text}: {l.url}" for l in self.evidence_links())}
        title = f"prometheus-collector v{self.version}: AKS extension rollout (run {aks['runId']})"
        try:
            draft = self.train.safefly.draft(aks["runId"], self.ado.results_url(aks["runId"]), title, description,
                                             values, created=created)
        except _CONTROL as exc:
            sf.update(getattr(exc, "draft", None) or {})  # created before the stop: the resume saves just its answers
            raise
        except SafeFlyError as exc:
            sf.pop("questions", None)
            sf.update(exc.draft or {})
            sf["error"] = str(exc)[:500]
            self.event(f"SafeFly draft attempt {sf['attempts']} failed: {str(exc)[:200]}")
            return
        except Exception as exc:  # token or network errors: drafting never blocks the rollout
            sf.pop("questions", None)
            sf["error"] = f"{type(exc).__name__}: {exc}"[:500]
            self.event(f"SafeFly draft attempt {sf['attempts']} failed: {sf['error'][:200]}")
            return
        if draft:
            sf.pop("questions", None)
            sf.update(draft)
            sf.pop("error", None)
            self.event(f"SafeFly draft {draft['displayId']} saved for AKS rollout run {aks['runId']}")
            self.checkpoint()
            if not draft.get("missing") and self.cfg["safefly"].get("submit"):
                self._safefly_submit(sf, aks["runId"])

    def _safefly_submit(self, sf: dict, run_id):
        """Submit the draft saved in this tick. A failure is recorded, never retried: the approval email then asks a
        human to submit the draft."""
        try:
            submitted = self.train.safefly.submit(sf, run_id)
        except _CONTROL:
            raise
        except Exception as exc:  # noqa: BLE001
            sf["submitError"] = (str(exc) if isinstance(exc, SafeFlyError) else f"{type(exc).__name__}: {exc}")[:300]
            self.event(f"SafeFly request {sf['displayId']} wasn't submitted: {sf['submitError'][:200]}")
            self.checkpoint()
            return
        if not submitted:
            return
        sf["submitted"] = iso(self.now)
        self.event(f"SafeFly request {sf['displayId']} submitted for AKS rollout run {run_id}")
        self.checkpoint()

    def approval_steps(self, entry: dict) -> list:
        """Extra first-email steps for an approval wait on this cycle's runs (the AKS canary approval)."""
        aks = self.st.get("aks") or {}
        if (int(entry["pipeline"]) != self.pid("aksRollout") or int(entry["run"]) != int(aks.get("runId") or 0)
                or entry.get("stage") != self.cfg["ado"]["aksProdStage"]):
            return []
        sf = aks.get("safefly") or {}
        steps = ["Approve the EV2 request now: the canary (EUAP) starts as soon as it is approved."]
        if sf.get("url") and sf.get("submitted"):
            steps.append(["The SafeFly request ", Link(f"SafeFly {sf.get('displayId')}", sf["url"]),
                          " for this run is submitted for its reviewers; SafeFly doesn't gate the EV2 approval."])
        elif sf.get("url"):
            if sf.get("error"):  # the draft was created, but saving its answers failed
                fill = " Its answers couldn't be saved, so fill in the whole form before you submit it."
            elif sf.get("missing"):
                fill = f" Fill in: {', '.join(sf['missing'])}."
            elif sf.get("submitError"):
                fill = " The train couldn't submit it."
            else:
                fill = ""
            steps.append(["Submit the SafeFly draft ", Link(f"SafeFly {sf.get('displayId')}", sf["url"]),
                          f" for this run.{fill} SafeFly doesn't gate the EV2 approval."])
        else:
            why = f" (no draft was created: {sf['error']})" if sf.get("error") else ""
            steps.append(f"Create and submit the SafeFly request with the create-safefly-request skill for "
                         f"{entry['pipelineName']} run {entry['run']}{why}. SafeFly doesn't gate the EV2 approval.")
        steps.append("If the approval request expires before it is approved, rerun the stage in the same run; the "
                     "SafeFly request stays valid because the run ID doesn't change.")
        return steps

    def _rollout_failed(self, slot_name: str, pipeline: str, b: dict) -> bool:
        slot, name = self.st[slot_name], self.ado.pipeline_name(self.pid(pipeline))
        self.email("FAILED", f"{name} run {slot['runId']} {b.get('result')}",
                   key=f"{slot_name}:result:{slot['runId']}:{b.get('finishTime')}",
                   links=[Link(f"{name} run {slot['runId']}", self.ado.results_url(slot["runId"]))],
                   what=f"{name} run {slot['runId']} finished with result {b.get('result')}.",
                   steps=["Check the failed stage in the linked run (EV2 conflicts with an earlier rollout and "
                          "change-freeze blocks show up there).",
                          "Rerun the failed stages of the same run in ADO; the train follows it.",
                          "Or comment `/release retry` to queue a new run pinned to the same candidate.",
                          "To stop following this release, comment `/release skip`."])
        return self.note(f"{name} run {slot['runId']} {b.get('result')}; see the email for the options")

    def h_rollout_aks(self) -> bool:
        aks = self.st["aks"]
        self.notes_step()
        self.safefly_step()
        tl = self.ado.timeline(self.pid("aksRollout"), aks["runId"])
        self.watch_failures(tl)
        if not aks.get("startedAt") and tl.approval_ever_granted():
            aks["startedAt"] = iso(self.now)
            self.event(f"EV2 approved: the canary rollout of run {aks['runId']} started")
        b = self.build(aks["runId"])
        if b.get("status") != "completed":
            return self.note(f"AKS rollout run {aks['runId']} in progress"
                             + ("" if aks.get("startedAt") else " (waiting for the EV2 approval)"))
        if b.get("result") in _OK:
            aks["completedAt"] = b.get("finishTime") or iso(self.now)
            return self.goto("ROLLOUT_ARC", f"AKS rollout run {aks['runId']} {b.get('result')}")
        return self._rollout_failed("aks", "aksRollout", b)

    def h_rollout_arc(self) -> bool:
        arc = self.st.get("arc") or {}
        self.notes_step()
        if not arc.get("runId"):
            slot = self._queue_rollout("arc", "arcRollout")
            return self.note(f"waiting for Arc rollout run {slot['runId']}") if slot else False
        tl = self.ado.timeline(self.pid("arcRollout"), arc["runId"])
        self.watch_failures(tl)
        b = self.build(arc["runId"])
        if b.get("status") != "completed":
            return self.note(f"Arc rollout run {arc['runId']} in progress")
        if b.get("result") in _OK:
            arc["completedAt"] = b.get("finishTime") or iso(self.now)
            if self.issue_number and not arc.get("summaryPosted"):
                self.gh.comment(self.issue_number, self.summary_comment())
                arc["summaryPosted"] = iso(self.now)
                self.checkpoint()
            return self.goto("DONE", f"Arc rollout run {arc['runId']} {b.get('result')}")
        return self._rollout_failed("arc", "arcRollout", b)

    # --- release-notes PR ---------------------------------------------------------------
    def notes_step(self):
        """Commit the branch that fills the released image tags in RELEASENOTES.md, open its PR once the tags resolve
        on MCR, then merge the PR once it is approved and its checks are green."""
        cand = self.st.get("candidate") or {}
        rn = self.st.setdefault("releaseNotes", {})
        if self._memo.get("notes") or not cand.get("tag") or rn.get("merged") or rn.get("final"):
            return
        self._memo["notes"] = True
        if not rn.get("branch"):
            self._notes_create(rn)
            return
        pr = None
        if rn.get("pr"):
            number = rn["pr"]
            pr = self.gh.get_pull(number)
            if pr.get("merged"):
                rn["merged"] = pr.get("merged_at") or iso(self.now)
                self.event(f"release-notes PR #{number} merged")
                return
            if pr.get("state") == "closed":
                if self.side_email("release-notes email", "ACTION REQUIRED", f"release-notes PR #{number} was closed",
                                   key=f"notes:closed:{number}", importance="Normal", links=[self.pr_link(number)],
                                   what=f"The PR that fills the v{self.version} image tags in {NOTES_PATH} was closed "
                                        "unmerged.",
                                   steps=[f"Fill the v{self.version} `<TBD>` image tags in {NOTES_PATH} by hand with "
                                          f"`{cand['tag']}`.", "The release itself isn't affected."],
                                   resume="The train doesn't reopen the PR.") is None:
                    return
                rn["final"] = True
                self.event(f"release-notes PR #{number} was closed without merging")
                return
        stale = bool(rn.get("stale"))
        if stale or (pr is not None and pr.get("mergeable") is False
                     and rn.get("regeneratedFor") != self.main_sha()):
            rn.pop("mcr", None)
            self._notes_create(rn, "the release candidate changed" if stale else "it had merge conflicts")
            return
        existed = pr is not None
        if rn.get("verified") != cand["tag"]:
            present = releasenotes.mcr_tags_present(cand["tag"], self.train.fetch)
            missing = [f"{cand['tag']}{s}" for s, ok in present.items() if not ok]
            if missing:
                rn["mcr"] = missing
                return
            rn.pop("mcr", None)
            if pr is None:
                pr = self._notes_open(rn)
                if pr is None:
                    return
            self.gh.comment(pr["number"], f"All four `{cand['tag']}` images resolve on MCR, so the tags in this PR "
                                          "are final.")
            rn["verified"] = cand["tag"]
        if pr is None:
            return
        number, own = pr["number"], self.may_merge(gating.normalize_pr_rest(pr))
        if not rn.get("ready"):
            merge = ("the train merges it once it is approved and its checks are green" if own
                     else "merge it once it is approved and its checks are green")
            if self.side_email("release-notes email", "APPROVAL NEEDED", f"release-notes PR #{number}",
                               key=f"notes:approval:{number}:{(rn.get('headSha') or '')[:8]}", importance="Normal",
                               links=[self.pr_link(number)],
                               what=(f"The v{self.version} images (`{cand['tag']}`) are on MCR. PR #{number} updates "
                                     f"{NOTES_PATH}: " + "; ".join(rn.get("filled") or []) + "."),
                               steps=[["Review and approve ", self.pr_link(number), f"; {merge}."]],
                               resume="Nothing else in the release waits on this PR.") is None:
                return
            rn["ready"] = iso(self.now)
            self.checkpoint()
        if existed and own:
            if self.merge_when_green(number, NOTES_TITLE.format(self.version), self.gh.pr_status(number, pr)):
                rn["merged"] = iso(self.now)

    def _notes_open(self, rn: dict) -> dict | None:
        """Open the release-notes PR from its branch, or adopt an open PR from that branch."""
        branch, title = rn["branch"], NOTES_TITLE.format(self.version)
        body = self._notes_body(rn)
        existing = self.gh.pulls_for_head(branch)
        if existing:
            pr = existing[0]
            self.gh.update_pull(pr["number"], title=title, body=body)
        else:
            pr = self.gh.create_pull(title, branch, self.base_branch, body)
            if not pr:
                return None
        rn.update(pr=pr["number"], url=pr.get("html_url"))
        self.event(f"opened release-notes PR #{pr['number']}")
        self.checkpoint()
        return pr

    def _notes_body(self, rn: dict) -> str:
        version = self.version
        description = "\n".join([f"Updates `{NOTES_PATH}`:", ""] + [f"- {c}" for c in rn.get("filled") or []])
        if rn.get("late"):
            description += ("\n\nThe train lists PRs under **AKS and Arc Container Images**; move docs- or CI-only "
                            "ones to **Pipeline/Docs/Templates Updates**.")
        if rn.get("problems"):
            description += (f"\n\n**Check by hand:** {'; '.join(rn['problems'])}. Add any PRs missing from the "
                            f"v{version} section.")
        footer = (f"Opened by the release train ({self.issue_ref()}). Tags come from the builds pinned by the "
                  f"release runs; the v{version} tags were verified on MCR before this PR was opened.")
        return fill_template(self.file_at(TEMPLATE_PATH, rn.get("regeneratedFor") or self.main_sha()), description,
                             footer)

    @staticmethod
    def _fill_notes(text: str, version: str, tag: str) -> tuple:
        old = releasenotes.tbd_date(text, version)
        text, count = releasenotes.fill_release(text, tag)
        changes = [f"v{version}: {count} image tag(s) set to `{tag}`"] if count else []
        new_date = releasenotes.parse_image_tag(tag)["date"]
        if count and old and old != new_date:
            text, moved = releasenotes.set_header_date(text, version, old, new_date)
            if moved:
                changes.append(f"v{version}: release date {old} -> {new_date} (the build date)")
        return text, changes

    def _notes_create(self, rn: dict, why: str = ""):
        main, cand, bump = self.main_sha(), self.st["candidate"], self.st.get("bump") or {}
        text = self.file_at(NOTES_PATH, main) or ""
        late, problems = 0, []
        try:
            new, changes = self._fill_notes(text, self.version, cand["tag"])
            extra = [(p["title"], p["url"]) for p in cand.get("extraPrs") or []]
            if extra:
                new, late = releasenotes.add_entries(new, self.version, extra)
            # The candidate ships every PR merged after the bump skill's base commit: while the skill ran, while
            # the bump PR was open, and (after a retarget) after the bump merged.
            if bump.get("baseSha") and not bump.get("human") and cand.get("sha"):
                try:
                    new, more, problems = self.list_late_prs(new, bump["baseSha"], cand["sha"])
                    late += more
                except HttpError as exc:
                    self.log(f"WARN: can't list the PRs merged after {bump['baseSha'][:8]}: {exc}")
                    problems = [f"the PRs merged after {bump['baseSha'][:8]} couldn't be listed (HTTP {exc.status})"]
            if late:
                changes.append(f"v{self.version}: listed {late} PR(s) that ship in this release but were merged "
                               "after its release notes were written")
        except ValueError as exc:
            rn["error"] = str(exc)[:300]
            self.side_email("release-notes email", "ACTION REQUIRED", f"can't fill the image tags in {NOTES_PATH}",
                            key=f"notes:invalid:{main[:12]}", importance="Normal",
                            what=f"{NOTES_PATH} on {self.base_branch} can't be updated automatically: {exc}",
                            steps=[f"Fix {NOTES_PATH} on {self.base_branch}, or fill the v{self.version} image tags "
                                   f"with `{cand['tag']}` by hand."],
                            resume=f"The train retries on every tick and emails again if {self.base_branch} changes.")
            return
        rn.pop("error", None)
        for version, tag in sorted(self._backfill_tags(new).items(), key=lambda kv: version_key(kv[0]), reverse=True):
            try:
                new, more = self._fill_notes(new, version, tag)
            except ValueError as exc:
                self.log(f"WARN: not backfilling v{version} image tags: {exc}")
                continue
            changes += more
        if new == text:
            rn["final"] = True
            if rn.get("pr"):
                self.gh.comment(rn["pr"], f"{NOTES_PATH} on {self.base_branch} has no `<TBD>` image tags left to "
                                          "fill, so this PR is no longer needed.")
                self.gh.update_pull(rn["pr"], state="closed")
            self.event(f"{NOTES_PATH} has no `<TBD>` image tags to fill")
            return
        branch = NOTES_BRANCH.format(self.version)
        try:
            sha = self.gh.commit_files(branch, main, {NOTES_PATH: new}, NOTES_TITLE.format(self.version),
                                       upstream=self.base_branch)
        except StaleBase as exc:  # the branch got a newer main after this tick read main: the next tick redoes it
            self.log(f"WARN: not committing {branch} this tick: {exc}")
            return
        if not sha:
            return
        rn.update(branch=branch, headSha=sha, filled=changes, regeneratedFor=main, late=late, problems=problems)
        rn.pop("stale", None)
        rn.pop("ready", None)
        if rn.get("pr"):
            self.gh.update_pull(rn["pr"], body=self._notes_body(rn))
            self.event(f"regenerated release-notes PR #{rn['pr']} on {main[:8]}" + (f" ({why})" if why else ""))
        else:
            self.event(f"committed {branch} on {main[:8]}" + (f" ({why})" if why else "")
                       + f"; its PR opens once the v{self.version} images are on MCR")
        self.checkpoint()

    def _backfill_tags(self, text: str) -> dict:
        """version -> released tag for older releases whose image tags are still `<TBD>` (verified on MCR)."""
        wanted = {v for v in releasenotes.tbd_versions(text) if v != self.version}
        found: dict = {}
        if not wanted:
            return found
        pid = self.pid("release")
        top = int((self.cfg.get("releaseNotes") or {}).get("backfillLookbackRuns", 40))
        for b in self.ado.builds(pid, top=top, status="completed"):
            if b.get("result") not in _OK:
                continue
            try:
                tag = self.ado.pinned(pid, b["id"])[1]
                version = releasenotes.parse_image_tag(tag or "")["version"]
            except (ValueError, HttpError):
                continue
            if (version in wanted and version not in found
                    and all(releasenotes.mcr_tags_present(tag, self.train.fetch).values())):
                found[version] = tag
            if len(found) == len(wanted):
                break
        return found

    # --- failures and at-risk notices --------------------------------------------------
    def watch_failures(self, tl):
        """Email each failed stage attempt once; a rerun that fails again gets its own email."""
        for f in tl.failures():
            name = self.ado.pipeline_name(f.pipeline_id)
            jobs = f" (failed jobs: {', '.join(j for j in f.jobs if j)})" if any(f.jobs) else ""
            sections = [("Errors", f.messages or ["No error messages were recorded; open the log."])]
            if f.hints:
                sections.append(("Hints", f.hints))
            self.email("FAILED", f"{name} {f.stage_name} failed", key=f"failure:{f.key}",
                       links=[Link(f"{name} run {f.run_id}: {f.stage_name}", f.link or self.ado.results_url(f.run_id))],
                       what=f"Stage {f.stage_name} of {name} run {f.run_id} failed (attempt {f.attempt}){jobs}.",
                       sections=sections,
                       steps=["Check the log of the failed job.",
                              "Fix the cause, then rerun the failed stage in ADO; the train keeps following the run.",
                              "To stop this release, comment `/release skip` on the tracking issue."])

    def check_at_risk(self):
        """One AT RISK email per missed milestone, with the projected canary day."""
        cyc, now, st = self.cyc, self.now, self.st
        bump, rel = st.get("bump") or {}, st.get("release") or {}
        risks = []
        if now >= cyc.release_target and not bump.get("mergedSha") and self.between("GATE", "BUMP_PR"):
            risks.append(("merge", "the version bump isn't merged",
                          f"The version bump wasn't merged by {fmt_pt(cyc.release_target)}, when the release "
                          "pipeline was due to start.",
                          [["Approve and merge ", self.pr_link(bump["pr"]), "."]] if bump.get("pr") else
                          ["Resolve the blockers listed on the tracking issue so the bump PR can open."]))
        if (now >= cyc.deploy_at_risk and not rel.get("prodDeployedAt")
                and 0 <= self.phase_index() < self.phase_index("SOAK")):
            risks.append(("deploy", "the prod-cluster deploy isn't done",
                          f"The candidate wasn't deployed to the prod CI cluster by {fmt_pt(cyc.deploy_at_risk)}.",
                          [f"Approve the deploy to prod clusters in release run {rel['runId']}."] if rel.get("runId")
                          else ["Unblock the waiting step shown on the tracking issue."]))
        if (now >= cyc.canary_at_risk and not st.get("canaryReadyAt")
                and 0 <= self.phase_index() < self.phase_index("CANARY_HOLD")):
            risks.append(("canary", "the release isn't canary-ready",
                          f"The cycle wasn't canary-ready by {fmt_pt(cyc.canary_at_risk)}.",
                          ["Unblock the waiting step shown on the tracking issue."]))
        for key, text, what, steps in risks:
            self.email("AT RISK", text, key=f"at-risk:{key}", importance="Normal",
                       what=f"{what} Current step: {self.phase}. Projected canary: {self.projected()}.",
                       steps=steps + ["Later steps still run on their own as soon as their inputs are ready."],
                       resume="No action is needed if the waiting step is already being handled.")

    # --- commands ------------------------------------------------------------------------
    def apply_command(self, cmd) -> str:
        """Apply a `/release` cycle command and return the reply to post (stop/resume belong to the machine).

        Each comment applies at most once, even when a tick dies before the machine marks it processed.
        """
        applied = self.st.setdefault("commands", [])
        if cmd.comment_id in applied:
            return "Already applied."
        name = cmd.name
        handler = None if name.startswith("unknown:") else getattr(self, "cmd_" + name.replace("-", "_"), None)
        if handler is None:
            reply = f"Unknown command `/release {name.split(':', 1)[-1]}`. {state_mod.COMMANDS_HELP}"
        elif self.phase in state_mod.TERMINAL and not (name == "restart" and self.phase in RESTARTABLE):
            reply = f"This cycle is {self.phase}; " + ("only `/release restart` applies to it." if self.phase in
                                                       RESTARTABLE else "commands no longer apply to it.")
        else:
            reply = handler(cmd)
        applied.append(cmd.comment_id)
        del applied[:-50]
        args = f" {cmd.args[:120]}" if cmd.args else ""
        self.event(f"@{cmd.author}: `/release {name}{args}` -> {reply.split('. ')[0][:160]}")
        self.checkpoint()
        return reply

    def _close_pr(self, number, why: str) -> str:
        """Close one of the train's PRs; returns a reply fragment.

        A GitHub error doesn't fail the command: retrying a skip or restart on a later tick would leave the cycle
        running meanwhile, and the train could merge the PR."""
        try:
            if self.gh.get_pull(number).get("state") != "open":
                return ""
            self.gh.comment(number, why)
            self.gh.update_pull(number, state="closed")
        except StopUnknown:
            raise  # the whole command is retried once the stop state can be read
        except Stopped:
            return f" PR #{number} stays open because the train is stopped; close it by hand."
        except HttpError as exc:
            self.log(f"WARN: can't close PR #{number}: {exc}")
            return (f" Closing PR #{number} failed ({f'HTTP {exc.status}' if exc.status else 'a network error'}); "
                    "close it by hand if it's still open.")
        return f" Closed PR #{number}."

    @staticmethod
    def _runs_note(runs: list, what: str) -> str:
        runs = [r for r in runs if not r.get("retired")]
        if not runs:
            return ""
        return f" These runs {what}: " + ", ".join(f"[{r['label']} {r['runId']}]({r['url']})" for r in runs) + "."

    def _notes_pr_note(self) -> str:
        rn = self.st.get("releaseNotes") or {}
        if rn.get("pr") and not (rn.get("merged") or rn.get("final")):
            return f" Release-notes PR #{rn['pr']} is no longer updated by the train; merge or close it by hand."
        return ""

    def _reset(self, key: str, **keep) -> dict:
        """Start a step over: drop its state but keep the IDs of its earlier runs. Returns the old state."""
        old = self.st.get(key) or {}
        previous = list(old.get("previousRuns") or []) + ([int(old["runId"])] if old.get("runId") else [])
        self.st[key] = dict(keep, previousRuns=previous)
        return old

    def cmd_skip(self, cmd) -> str:
        reply = ("Skipped. The train stops working on this cycle and stops the approval reminders for its runs; the "
                 "next cycle starts on schedule.")
        bump = self.st.get("bump") or {}
        if bump.get("pr") and not bump.get("mergedSha"):
            reply += self._close_pr(bump["pr"], f"Closing: release cycle {self.cyc.id} was skipped by @{cmd.author} "
                                                f"({self.issue_ref()}). Reopen this PR to release v{self.version} by hand.")
        reply += self._notes_pr_note()
        reply += self._runs_note(self.inflight_runs(), "keep going; cancel them in ADO if they shouldn't finish")
        self.goto("SKIPPED", f"skipped by @{cmd.author}" + (f": {cmd.reason[:200]}" if cmd.reason else ""))
        return reply

    def cmd_restart(self, cmd) -> str:
        if self.phase in ("PREP", "PREGATE"):
            return (f"Nothing to restart yet: the version bump starts at the cutoff ({fmt_pt(self.cyc.cutoff)}). "
                    "To rerun a failed ME/mdsd/MA upgrade step, comment `/release retry`.")
        newer = sorted((cid, s) for cid, s in self.train.cycle_states.items()
                       if cid > self.cyc.id and s.get("phase") not in state_mod.TERMINAL
                       and s.get("phase") not in ("PREP", "PREGATE"))
        if newer:
            cid, s = newer[0]
            return (f"Cycle {cid} (v{s.get('version')}) is already past its cutoff ({s.get('phase')}) and ships this "
                    "cycle's changes, so this cycle can't be restarted. Comment `/release restart` on that cycle's "
                    "tracking issue instead.")
        main_v = self.main_version()
        new_version, old_version, old_phase = minor_bump(main_v), self.version, self.phase
        target = "PREGATE" if self.now < self.cyc.cutoff else "GATE"
        running = self.inflight_runs()
        bump = self.st.get("bump") or {}
        reply = (f"Restarted as v{new_version} ({VERSION_PATH} on {self.base_branch} is {main_v}). "
                 + ("The gate is checked on the next tick" if target == "GATE" else
                    f"The gate is checked at the cutoff ({fmt_pt(self.cyc.cutoff)})")
                 + ", without the no-op check; then the train opens the version bump PR.")
        if bump.get("pr") and not bump.get("mergedSha") and new_version != old_version:
            reply += self._close_pr(bump["pr"], f"Closing: release cycle {self.cyc.id} was restarted by @{cmd.author} "
                                                f"as v{new_version} ({self.issue_ref()}).")
        reply += self._notes_pr_note()
        md = self.st.get("memdsd") or {}
        if (target == "PREGATE" and md.get("status") == "pending"
                and not self.train.agentwork.still_open(self.st, md.get("requestId"))):
            # Its skill request expired while the cycle was closed; that isn't a failure of the step.
            self._reset("memdsd", retries=int(md.get("retries") or 0) + 1)
            reply += " The ME/mdsd/MA upgrade step runs again on the next tick."
        for key in ("bump", "candidate", "configTests", "devValidation", "release", "prodValidation", "aks", "arc",
                    "releaseNotes", "canaryReadyAt", "closedAt", "closedFrom", "phaseNote"):
            self.st.pop(key, None)
        for r in self.st.get("runs") or []:
            r["retired"] = True
        self.st.update(version=new_version, phase=target, sent={}, restartedAt=iso(self.now),
                       restarts=int(self.st.get("restarts") or 0) + 1)
        self.event(f"{old_phase} -> {target}: restarted by @{cmd.author} (v{old_version} -> v{new_version})")
        return reply + self._runs_note(running, "are no longer followed and get no approval reminders; cancel them in "
                                                "ADO if they shouldn't finish")

    def cmd_retry(self, cmd) -> str:
        phase, cand, by = self.phase, self.st.get("candidate") or {}, f"retry by @{cmd.author}"
        if phase in ("PREP", "PREGATE"):
            md = self.st.get("memdsd") or {}
            if md.get("status") not in ("failed", "error"):
                return "Nothing to retry: gating PRs are re-checked on every tick until the cutoff."
            self._reset("memdsd", retries=int(md.get("retries") or 0) + 1)
            return "The ME/mdsd/MA upgrade step runs again on the next tick."
        if phase == "GATE":
            return "Nothing to retry: the gate is re-checked on every tick (see the latest blocker email)."
        if phase in ("BUMP_SKILL", "BUMP_PR"):
            old = self._reset("bump")
            self.goto("BUMP_SKILL", by)
            return ("The version bump skill runs again on the next tick"
                    + (f"; its change replaces the branch of PR #{old['pr']} if that PR is open, otherwise it opens "
                       "a new PR." if old.get("pr") else "."))
        if phase == "CANDIDATE":
            if cand.get("retargeted"):
                return ("The candidate was retargeted by hand, so the train doesn't pick it again. Rerun the failed "
                        f"stages of build {cand.get('buildId')} in ADO, or comment `/release retarget <440 runId>`.")
            previous = list(cand.get("previousBuilds") or []) + ([int(cand["buildId"])] if cand.get("buildId") else [])
            self.st["candidate"] = {"previousBuilds": previous}
            sha = ((self.st.get("bump") or {}).get("mergedSha") or "")[:8]
            return (f"On the next tick the train picks the newest 440 build of the version bump commit {sha} again "
                    "(queue a new build of that commit first if the current one failed).")
        if phase in ("CONFIG_TESTS", "VALIDATE_DEV"):
            self._reset("configTests" if phase == "CONFIG_TESTS" else "devValidation")
            return ("A new config-tests run is queued on the next tick." if phase == "CONFIG_TESTS" else
                    "A new dev validation skill request is made on the next tick (outside the nightly test window).")
        if phase in ("RELEASE", "SOAK", "VALIDATE_PROD"):
            return self._retry_release(by)
        if phase in ("ROLLOUT_AKS", "ROLLOUT_ARC"):
            return self._retry_rollout(phase, by)
        return f"Nothing to retry: {phase} continues by itself (the tracking issue shows when)."

    def _still_running(self, name: str, run_id) -> str:
        return (f"{name} run {run_id} is still running and the train keeps following it. If a stage failed, rerun it "
                "in ADO, or cancel the run and comment `/release retry` again to queue a new one.")

    def _retry_release(self, by: str) -> str:
        rel, cand, pid = self.st.get("release") or {}, self.st["candidate"], self.pid("release")
        name = self.ado.pipeline_name(pid)
        if not rel.get("runId"):
            return f"Nothing to retry: the {name} run is queued on the next tick."
        b = self.build(rel["runId"])
        if b.get("status") != "completed":
            return self._still_running(name, rel["runId"])
        tl = self.ado.timeline(pid, rel["runId"])
        if b.get("result") in _OK and all(tl.succeeded(tl.stage(self.cfg["ado"][k]))
                                          for k in ("releaseProdStage", "releasePushStage")):
            if self.phase != "VALIDATE_PROD":
                return f"Nothing to retry: {name} run {rel['runId']} succeeded and the prod soak is running."
            self._reset("prodValidation")
            return "A new prod validation skill request is made on the next tick."
        self._reset("release")
        self.st.pop("prodValidation", None)
        self.st.pop("canaryReadyAt", None)
        self.goto("RELEASE_HOLD", by)
        return (f"A new {name} run pinned to build {cand['buildId']} (`{cand['tag']}`) is queued "
                f"{self.queued_when(self.release_queue_at())}.")

    def _retry_rollout(self, phase: str, by: str) -> str:
        slot_name, pipeline = ("aks", "aksRollout") if phase == "ROLLOUT_AKS" else ("arc", "arcRollout")
        slot, name = self.st.get(slot_name) or {}, self.ado.pipeline_name(self.pid(pipeline))
        if not slot.get("runId"):
            return f"Nothing to retry: the {name} run is queued on the next tick."
        b = self.build(slot["runId"])
        if b.get("status") != "completed":
            return self._still_running(name, slot["runId"])
        if b.get("result") in _OK:
            return f"Nothing to retry: {name} run {slot['runId']} succeeded."
        self._reset(slot_name)
        if slot_name == "aks":
            self.goto("CANARY_HOLD", by)
            return (f"A new {name} run pinned to build {self.st['candidate']['buildId']} is queued "
                    f"{self.queued_when(self.canary_queue_at())}, with a new SafeFly draft.")
        return f"A new {name} run pinned to build {self.st['candidate']['buildId']} is queued on the next tick."

    VALIDATION_SLOTS = {"CONFIG_TESTS": ("configTests", "Config tests"),
                        "VALIDATE_DEV": ("devValidation", "Dev validation"),
                        "VALIDATE_PROD": ("prodValidation", "Prod validation")}

    def cmd_override_validation(self, cmd) -> str:
        if self.phase not in self.VALIDATION_SLOTS:
            return ("`/release override-validation` applies only while config tests, dev validation or prod "
                    f"validation is the current step; this cycle is in {self.phase}.")
        if not cmd.reason:
            return "Give a reason: `/release override-validation <reason>`."
        key, label = self.VALIDATION_SLOTS[self.phase]
        self.st.setdefault(key, {})["override"] = {"by": cmd.author, "reason": cmd.reason[:300], "at": iso(self.now)}
        reply = f"{label} overridden; the release continues on the next tick."
        if self.phase == "VALIDATE_PROD":
            reply += " The AKS rollout still waits for the release run to finish pushing all images."
        return reply

    def cmd_retarget(self, cmd) -> str:
        """Make another 440 run the candidate. A run or commit that ADO or GitHub doesn't know (HTTP 404, or ADO's
        400 for an ID it rejects) gets a reply; any other GitHub or ADO error propagates, so the machine retries the
        command on a later tick. Nothing changes before both reads succeed."""
        if self.phase_index() < self.phase_index("CANDIDATE"):
            return "`/release retarget` applies once the version bump is merged."
        if self.phase_index() > self.phase_index("RELEASE_HOLD") or (self.st.get("release") or {}).get("runId"):
            return ("The release pipeline already runs for the current candidate, so it can't be retargeted. To ship "
                    "a different build, comment `/release skip` and release it by hand, or `/release restart` to "
                    "start over with a new version.")
        run_id = commands_mod.retarget_run_id(cmd)
        if not run_id:
            return "Usage: `/release retarget <440 runId>`, with the run ID of a build-pipeline run on main."
        cand, bump = self.st.get("candidate") or {}, self.st.get("bump") or {}
        if cand.get("buildId") and int(cand["buildId"]) == run_id:
            return f"Build {run_id} is already the release candidate."
        held = self._held_refusal()
        if held:
            return held
        merged = bump.get("mergedSha") or ""
        if not merged:
            return "The version bump commit isn't known yet; try again after the next tick."
        try:
            b = self.ado.build(run_id)
        except HttpError as exc:
            if exc.status not in (400, 404):
                raise
            return (f"ADO has no run {run_id} (HTTP {exc.status}). Usage: `/release retarget <440 runId>`, with the "
                    f"run ID of a build-pipeline run on {self.base_branch}.")
        tag, sha = b.get("buildNumber") or "", b.get("sourceVersion") or ""
        try:
            version = releasenotes.parse_image_tag(tag).get("version")
        except ValueError:
            version = None
        problems = []
        if int((b.get("definition") or {}).get("id") or 0) != self.pid("build"):
            problems.append(f"it isn't a run of {self.ado.pipeline_name(self.pid('build'))}")
        if b.get("sourceBranch") != f"refs/heads/{self.base_branch}" or b.get("reason") == "pullRequest":
            problems.append(f"it isn't a {self.base_branch} build")
        if version != self.version:
            problems.append(f"its image tag `{tag}` isn't for v{self.version}")
        if not problems:
            try:
                cmp = self.gh.compare(merged, sha) or {}
            except HttpError as exc:
                if exc.status != 404:
                    raise
                problems.append(f"GitHub can't compare its commit {sha[:8]} with the version bump commit "
                                f"{merged[:8]} (HTTP 404: the commit isn't in the repository, or shares no history "
                                "with it)")
            else:
                if cmp.get("status") not in ("ahead", "identical"):
                    problems.append(f"its commit {sha[:8]} doesn't contain the version bump commit {merged[:8]}")
        if problems:
            return f"Build {run_id} can't be the release candidate: " + "; ".join(problems) + "."
        extra, checked, unchecked = self.merged_prs(cmp, skip={bump.get("pr")})
        previous = list(cand.get("previousBuilds") or []) + ([int(cand["buildId"])] if cand.get("buildId") else [])
        self.st["candidate"] = {"buildId": run_id, "tag": tag, "sha": sha, "queuedAt": b.get("queueTime"),
                                "previousBuilds": previous, "extraPrs": extra,
                                "retargeted": {"by": cmd.author, "at": iso(self.now)}}
        self._reset("configTests")
        self._reset("devValidation")
        rn = self.st.get("releaseNotes") or {}
        if (rn.get("pr") or rn.get("branch")) and not (rn.get("merged") or rn.get("final")):
            rn["stale"] = True
        self.goto("CANDIDATE", f"retargeted by @{cmd.author} to build {run_id}")
        reply = (f"Build {run_id} (`{tag}`, commit {sha[:8]}) is the release candidate now. Config tests and dev "
                 "validation run again for it once it is deployed to the dev clusters.")
        if extra:
            reply += (f" {len(extra)} PR(s) merged after the version bump ship with it and go into the release "
                      f"notes: {_pr_refs(extra)}.")
        ahead = int(cmp.get("ahead_by") or 0)
        if ahead > checked:
            reply += (f" Only the first {checked} of its {ahead} commits after the version bump were checked for "
                      f"PRs; add the rest to {NOTES_PATH} by hand.")
        if unchecked:
            reply += (f" {unchecked} commit(s) couldn't be checked for PRs (GitHub API errors); add their PRs to "
                      f"{NOTES_PATH} by hand.")
        return reply

    def _held_refusal(self) -> str | None:
        """Why the candidate can't change while a run queued outside the train for it is held, else None. An ADO
        error propagates, so the machine retries the command on a later tick."""
        for pipeline in SLOTS:
            for _key, rec in self.train.held_runs(self, pipeline):
                name, rid = self.ado.pipeline_name(self.pid(pipeline)), rec["runId"]
                if self.build(rid).get("status") != "completed":
                    return (f"{name} run {rid}, queued outside the train for the current candidate, is still in "
                            "progress: cancel it in ADO first, then comment `/release retarget <440 runId>` again.")
                return (f"{name} run {rid} already ran for the current candidate outside the train, so the candidate "
                        "can't be retargeted. To ship a different build, comment `/release skip` and release it by "
                        "hand, or `/release restart` to start over with a new version.")
        return None

    # --- read-only views ----------------------------------------------------------------
    def inflight_runs(self) -> list:
        """Runs this cycle queued or adopted that haven't finished."""
        out = []
        for r in self.st.get("runs") or []:
            try:
                b = self.build(r["runId"])
            except HttpError as exc:
                self.log(f"WARN: can't read run {r['runId']}: {exc}")
                continue
            if b.get("status") == "completed":
                continue
            out.append({"cycle": self.cyc.id, "pipelineId": int(r["pipelineId"]), "runId": int(r["runId"]),
                        "label": r.get("label") or self.ado.pipeline_name(r["pipelineId"]),
                        "url": self.ado.results_url(r["runId"]), "status": b.get("status"),
                        "retired": bool(r.get("retired"))})
        return out

    def open_bot_prs(self) -> list:
        """The train's own PRs for this cycle that are still open."""
        st, found, wanted = self.st, [], []
        bump, rn, md = st.get("bump") or {}, st.get("releaseNotes") or {}, st.get("memdsd") or {}
        if bump.get("pr") and not bump.get("mergedSha"):
            wanted.append((bump["pr"], "version bump"))
        if rn.get("pr") and not (rn.get("merged") or rn.get("final")):
            wanted.append((rn["pr"], "release notes"))
        if md.get("status") == "pr" and md.get("pr"):
            wanted.append((md["pr"], "ME/mdsd/MA upgrade"))
        for number, kind in wanted:
            try:
                pr = self.gh.get_pull(number)
            except HttpError as exc:
                self.log(f"WARN: can't read PR #{number}: {exc}")
                continue
            if pr.get("state") == "open":
                found.append({"cycle": self.cyc.id, "number": int(number), "kind": kind,
                              "url": pr.get("html_url") or f"{self.gh.repo_url}/pull/{number}"})
        return found

    def status_lines(self) -> list:
        """Extra tracking-issue lines. The issue is public: short facts and links only, never raw errors."""
        st, lines = self.st, []
        md = st.get("memdsd") or {}
        status = md.get("status")
        if md.get("pr") and status in ("pr", "existing"):
            lines.append(f"ME/mdsd/MA upgrade: #{md['pr']}")
        elif status == "pending" and md.get("requestId"):
            lines.append(f"ME/mdsd/MA upgrade: skill request {md['requestId']} in progress")
        elif status == "windows-wait":
            lines.append(f"ME/mdsd/MA upgrade: waiting until {fmt_pt(parse_iso(md.get('windowsDeadline')))} for the "
                         "Windows packages to be uploaded to their draft releases")
        elif status == "deferred":
            lines.append("ME/mdsd/MA upgrade: the Windows ME/MA bump moved to the next cycle; nothing else needs an "
                         "upgrade")
        elif status == "current":
            lines.append("ME/mdsd/MA upgrade: the pins are current")
        elif status in ("failed", "error"):
            lines.append("ME/mdsd/MA upgrade: failed (details were emailed); `/release retry` runs it again before "
                         "the cutoff")
        cand = st.get("candidate") or {}
        moved = cand.get("retargeted")
        if moved and cand.get("buildId"):
            lines.append(f"Candidate retargeted by {moved.get('by')} ({fmt_pt(parse_iso(moved.get('at')))}) to build "
                         f"[{cand['buildId']}]({self.ado.results_url(cand['buildId'])}) `{cand.get('tag')}`")
        if cand.get("extraPrs"):
            lines.append(f"Merged after the version bump and shipping in this release: {_pr_refs(cand['extraPrs'])}")
        for key, label in (("configTests", "Config tests"), ("devValidation", "Dev validation"),
                           ("prodValidation", "Prod validation")):
            o = (st.get(key) or {}).get("override")
            if o:
                lines.append(f"{label} overridden by {o.get('by')} ({fmt_pt(parse_iso(o.get('at')))}): "
                             f"{o.get('reason')}")
        aks = st.get("aks") or {}
        sf = aks.get("safefly") or {}
        if aks.get("runId") and sf.get("url") and sf.get("submitted"):
            lines.append(f"SafeFly request [{sf.get('displayId') or 'request'}]({sf['url']}) for AKS rollout run "
                         f"{aks['runId']}: submitted for its reviewers; it doesn't gate the EV2 approval")
        elif aks.get("runId") and sf.get("url"):
            unsaved = (" (its answers couldn't be saved; fill in the form)" if sf.get("error")
                       else " (its answers are saved when the train resumes)" if sf.get("questions") else "")
            lines.append(f"SafeFly draft [{sf.get('displayId') or 'request'}]({sf['url']}) for AKS rollout run "
                         f"{aks['runId']}{unsaved}: a human submits it; it doesn't gate the EV2 approval")
        elif aks.get("runId") and (sf.get("final") or int(sf.get("attempts") or 0) >= 3):
            lines.append(f"SafeFly: no draft was created; create the request with the create-safefly-request skill "
                         f"for AKS rollout run {aks['runId']}")
        rn = st.get("releaseNotes") or {}
        if rn.get("pr") and not (rn.get("merged") or rn.get("final")):
            if rn.get("mcr"):
                lines.append(f"Release-notes PR #{rn['pr']}: waiting for {len(rn['mcr'])} image tag(s) on MCR")
            elif rn.get("ready"):
                lines.append(f"Release-notes PR #{rn['pr']}: ready for review")
        elif rn.get("branch") and not (rn.get("merged") or rn.get("final")):
            lines.append("Release-notes branch ready; its PR opens once the image tags resolve on MCR"
                         + (f" (waiting for {len(rn['mcr'])} tag(s))" if rn.get("mcr") else ""))
        if st.get("restarts"):
            lines.append(f"Restarted {st['restarts']} time(s), last at {fmt_pt(parse_iso(st.get('restartedAt')))}")
        return lines

    def markdown(self) -> str:
        return state_mod.cycle_markdown(self.st, self.cyc, self.ado.base, self.gh.repo_url, extra=self.status_lines())

    def summary_comment(self) -> str:
        st, cyc = self.st, self.cyc
        cand, bump, rel = st.get("candidate") or {}, st.get("bump") or {}, st.get("release") or {}
        aks, arc, rn = st.get("aks") or {}, st.get("arc") or {}, st.get("releaseNotes") or {}

        def run(pipeline: str, slot: dict) -> str:
            name, rid = self.ado.pipeline_name(self.pid(pipeline)), slot.get("runId")
            return f"[{name} run {rid}]({self.ado.results_url(rid)})" if rid else f"{name}: no run"

        def check(key: str) -> str:
            s = st.get(key) or {}
            o = s.get("override")
            if o:
                return f"overridden by {o.get('by')} ({o.get('reason')})"
            rid = s.get("requestId")
            result = s.get("verdict") or s.get("result") or "n/a"
            return result + (f" (skill request {rid})" if rid else "")

        def span(start, end) -> str:
            if not start or not end:
                return "n/a"
            hours = (end - start).total_seconds() / 3600
            return f"{hours / 24:.1f} days" if hours >= 48 else f"{hours:.1f} hours"

        started, done = parse_iso(aks.get("startedAt")), parse_iso(arc.get("completedAt")) or self.now
        lines = [f"### Release v{self.version} complete", ""]
        if cand.get("buildId"):
            moved = cand.get("retargeted")
            lines.append(f"- Candidate: build [{cand['buildId']}]({self.ado.results_url(cand['buildId'])}) "
                         f"`{cand.get('tag')}` (commit {(cand.get('sha') or '')[:8]})"
                         + (f", retargeted by {moved.get('by')}" if moved else ""))
        if cand.get("extraPrs"):
            lines.append(f"- Merged after the version bump and shipped with it: {_pr_refs(cand['extraPrs'])}")
        if bump.get("pr"):
            lines.append(f"- Version bump: #{bump['pr']}" + (" (merged by hand)" if bump.get("human") else ""))
        lines += [
            f"- Config tests: {run('configTests', st.get('configTests') or {})}: {check('configTests')}",
            f"- Dev validation: {check('devValidation')}",
            f"- Release: {run('release', rel)}; prod clusters deployed "
            f"{fmt_pt(parse_iso(rel.get('prodDeployedAt')))}",
            f"- Prod validation: {check('prodValidation')}",
            f"- AKS rollout: {run('aksRollout', aks)}; canary started {fmt_pt(started)}, completed "
            f"{fmt_pt(parse_iso(aks.get('completedAt')))}",
        ]
        sf = aks.get("safefly") or {}
        if sf.get("url"):
            lines.append(f"- SafeFly: [{sf.get('displayId') or 'request'}]({sf['url']})")
        lines.append(f"- Arc rollout: {run('arcRollout', arc)}; completed {fmt_pt(parse_iso(arc.get('completedAt')))}")
        if rn.get("pr"):
            lines.append(f"- Release notes: #{rn['pr']} "
                         + ("(merged)" if rn.get("merged") else "(closed)" if rn.get("final") else "(open)"))
        if st.get("restarts"):
            lines.append(f"- Restarted {st['restarts']} time(s)")
        lines += ["", f"From the cutoff ({fmt_pt(cyc.cutoff)}): canary started after {span(cyc.cutoff, started)}, "
                      f"done after {span(cyc.cutoff, done)}."]
        return "\n".join(lines)
