"""End-to-end tests of the conductor against the simulated GitHub repository and ADO project in tests/fakes.py.

Every tick builds a fresh Train from the issues and runs it once, like the scheduled pipeline does every 15 minutes.
"""
from __future__ import annotations

import html
import json
import unittest
from datetime import timedelta

from release_train import releasenotes
from release_train.machine import ACTION_BY, ENV_BY
from release_train.safefly import SafeFly
from release_train.tz import fmt_pt, parse_iso
from tests.fakes import NOTES_PATH, SKILL_PIPELINE, VERSION_PATH, FakeAdo, FakeSafeFlyApi, Timeline, World
from tests.test_core import load_cfg, utc

CY, NEXT_CY = "2027-01-12", "2027-01-26"
START = utc(2027, 1, 5, 13, 45)  # go-live: Tue, 15 minutes before the first cycle's prep (06:00 PST)
PREFIX = "[prometheus-collector release"
STOP_LABEL, GATING_LABEL = "release-train-stopped", "release-gating"
RUN_URL = f"{FakeAdo.BASE}/_build/results?buildId=1"
OLD_TAG = "7.6.0-main-12-10-2026-4dbb8a7f"
HOTFIX_TAG = "7.7.0-main-01-06-2027-0badc0de"
ROLLOUT_PARAMS = {"releaseTrain": "stable", "rolloutType": "normal", "overrideExtensionVersion": "auto"}
ZWSP = "\u200b"  # quoted @mentions get a zero-width space so they don't ping


def labels(item: dict) -> set:
    return {label["name"] for label in item["labels"]}


def pinned_to(w: World, run_id: int) -> int | None:
    pins = w.ado.pins.get(int(run_id)) or {}
    return next(iter(pins.values()))["pipeline"]["id"] if pins else None


def history(st: dict) -> list:
    return [h["event"] for h in st.get("history") or []]


class Drive:
    """A World plus the release-week milestones of the first cycle (2027-01-12). Every tick must be error-free."""

    def __init__(self, test: unittest.TestCase, start=START, **kw):
        self.test = test
        self.w = World(start, **kw)
        self._logs = self._emails = 0
        self.dep = self.feat = self.draft = self.bump_pr = None
        self.sha = self.tag = self.cand = self.rel = self.aks = self.arc = None

    # --- basics ----------------------------------------------------------------------------------------------
    def tick(self, **kw) -> dict:
        errs = self.w.tick(**kw)
        logs, self._logs = self.w.logs[self._logs:], len(self.w.logs)
        if errs:
            bad = [line for line in logs if "ERROR" in line or "WARN" in line or "Traceback" in line]
            self.test.fail(f"{errs} conductor error(s) on the tick at {self.w.now:%a %m-%d %H:%M}Z:\n"
                           + "\n".join(bad or logs[-20:]))
        return self.st()

    def st(self, cycle: str = CY) -> dict:
        return self.w.cycle_state(cycle)

    def phase(self, cycle: str = CY) -> str | None:
        return self.st(cycle).get("phase")

    def at(self, *args):
        self.w.at(utc(*args))

    def later(self, **delta):
        self.w.advance(**delta)

    def new_subjects(self) -> list:
        """Subjects of the emails sent since the last call."""
        out = [e["subject"] for e in self.w.emails[self._emails:]]
        self._emails = len(self.w.emails)
        return out

    def control_n(self) -> int:
        return int(self.w.control_issue()["number"])

    def comment(self, body: str, n: int | None = None, login: str = "alice", **kw) -> dict:
        return self.w.gh.add_comment(self.control_n() if n is None else n, body, login=login, **kw)

    def approval_timeline(self, run_id: int):
        """978 right after queueing: both stages wait for their approvals."""
        w = self.w
        tl = Timeline()
        prod = tl.stage("Deploy_to_Prod_Clusters", state="inProgress", result=None, start=w.now)
        tl.env_approval(prod, approved=False, at=w.now)
        push = tl.stage("Push_Images", state="inProgress", result=None, start=w.now)
        tl.ev2_approval(push, approved=False, at=w.now)
        w.ado.set_timeline(run_id, tl)

    # --- milestones --------------------------------------------------------------------------------------------
    def go_live(self) -> "Drive":
        self.tick()
        return self

    def prep(self) -> "Drive":
        """Tue Jan 5 14:00 UTC (06:00 PST): prep, with a Dependabot PR, a feature PR and a draft PR open."""
        gh = self.w.gh
        self.dep = gh.add_pr("Bump golang.org/x/net from 0.38.0 to 0.40.0 in /otelcollector/fluent-bit/src",
                             head="dependabot/go_modules/otelcollector/fluent-bit/src/golang.org/x/net-0.40.0",
                             author="dependabot[bot]", author_type="Bot",
                             files={"otelcollector/fluent-bit/src/go.mod": "module x\n"})
        self.feat = gh.add_pr("feat: a feature", author="carol", assignees=["dave"])
        self.draft = gh.add_pr("wip: a draft", author="carol", draft=True)
        self.at(2027, 1, 5, 14, 0)
        self.test.assertEqual(self.tick().get("phase"), "PREGATE")
        return self

    def cutoff(self) -> "Drive":
        """The Thu 13:00 PST final reminder, then the Fri Jan 8 13:00 PST cutoff, blocked by the Dependabot PR."""
        self.at(2027, 1, 7, 21, 0)
        self.tick()
        self.at(2027, 1, 8, 21, 0)
        self.test.assertEqual(self.tick().get("phase"), "GATE")
        return self

    def bump(self) -> "Drive":
        """The gating PR merges; the bump skill runs and the version bump PR opens."""
        w = self.w
        w.gh.approve(self.dep)
        w.gh.merge_pr(self.dep)
        self.later(minutes=15)
        self.tick()
        self.later(minutes=15)
        self.tick()
        self.test.assertEqual(w.skills.run_pending(), 1)
        self.later(minutes=15)
        st = self.tick()
        self.test.assertEqual(st.get("phase"), "BUMP_PR")
        self.bump_pr = st["bump"]["pr"]
        return self

    def merge_bump(self) -> "Drive":
        w = self.w
        w.gh.approve(self.bump_pr)
        self.sha = w.gh.merge_pr(self.bump_pr)
        self.tag = f"7.7.0-main-01-08-2027-{self.sha[:8]}"
        self.later(minutes=15)
        self.test.assertEqual(self.tick().get("phase"), "CANDIDATE")
        return self

    def candidate(self, phase: str | None = "RELEASE_HOLD") -> "Drive":
        """The bump merge's 440 build deploys to the dev clusters; 979 and the dev validation pass (Fri night PT).
        With phase=None it stops before the tick that reads the dev verdict."""
        w = self.w
        self.cand = w.ado.add_build(440, number=self.tag, sha=self.sha, reason="individualCI",
                                    queued=w.now - timedelta(minutes=10))
        tl = Timeline()
        stage = tl.stage("Deploy", state="inProgress", result=None, start=w.now)
        deployed = w.now + timedelta(hours=3)
        tl.job("Deploy.Deploy_AKS_Chart.Deploy_AKS_Chart", stage, start=w.now, finish=deployed)
        tl.job("Deploy.Deploy_AKS_Chart_Test_Cluster.Deploy_AKS_Chart_Test_Cluster", stage, start=w.now,
               finish=deployed)
        tl.job("Deploy.Deploy_AKS_Chart_OTel_Cluster.Deploy_AKS_Chart_OTel_Cluster", stage, start=w.now,
               finish=deployed)
        tl.job("Deploy.Deploy_Chart_ARC.Deploy_Chart_ARC", stage, start=w.now, finish=deployed + timedelta(minutes=4))
        tl.job("Deploy.Testkube.Testkube", stage, state="inProgress", result=None, start=deployed)
        w.ado.set_timeline(self.cand["id"], tl)
        self.later(hours=3, minutes=15)
        self.tick()
        config = w.ado.last(979)
        self.test.assertIsNotNone(config, "979 wasn't queued once the candidate was deployed")
        self.later(hours=1)
        w.ado.complete(self.cand["id"])
        self.tick()
        w.ado.complete(config["id"])
        self.later(minutes=15)
        self.tick()
        self.later(minutes=15)
        self.tick()
        self.test.assertEqual(w.skills.run_pending(), 1)
        self.later(minutes=15)
        if phase is not None:
            self.test.assertEqual(self.tick().get("phase"), phase)
        return self

    def release(self) -> "Drive":
        """Mon Jan 11 06:00 UTC: 978 is queued, then both of its approvals are pending."""
        self.at(2027, 1, 11, 6, 0)
        self.test.assertEqual(self.tick().get("phase"), "RELEASE")
        self.rel = self.w.ado.last(978)
        self.approval_timeline(self.rel["id"])
        self.later(minutes=15)
        self.tick()
        return self

    def prod_deployed(self) -> "Drive":
        """Both 978 approvals are granted and the prod clusters are deployed: the soak starts."""
        w = self.w
        tl = Timeline()
        prod = tl.stage("Deploy_to_Prod_Clusters", start=w.now - timedelta(minutes=40),
                        finish=w.now - timedelta(minutes=5))
        tl.env_approval(prod, approved=True, at=w.now - timedelta(hours=10), approved_at=w.now - timedelta(minutes=40))
        tl.job("Deploy_to_Prod_Clusters.Deploy.Deploy", prod, start=w.now - timedelta(minutes=40),
               finish=w.now - timedelta(minutes=5))
        push = tl.stage("Push_Images", state="inProgress", result=None, start=w.now)
        tl.ev2_approval(push, approved=True, at=w.now - timedelta(hours=10), approved_at=w.now - timedelta(minutes=30))
        w.ado.set_timeline(self.rel["id"], tl)
        self.later(minutes=15)
        self.test.assertEqual(self.tick().get("phase"), "SOAK")
        return self

    def images_published(self) -> "Drive":
        self.w.publish_images(self.tag)
        self.later(minutes=15)
        self.tick()
        return self

    def prod_validated(self) -> "Drive":
        """978 completes; after the soak (Tue 16:30 UTC) the prod validation runs and passes."""
        w = self.w
        tl = Timeline()
        tl.stage("Deploy_to_Prod_Clusters", start=w.now - timedelta(hours=1), finish=w.now - timedelta(minutes=35))
        tl.stage("Push_Images", start=w.now - timedelta(hours=1), finish=w.now)
        w.ado.set_timeline(self.rel["id"], tl)
        w.ado.complete(self.rel["id"])
        self.at(2027, 1, 12, 16, 30)
        self.test.assertEqual(self.tick().get("phase"), "VALIDATE_PROD")
        self.later(minutes=15)
        self.tick()
        self.test.assertEqual(w.skills.run_pending(), 1)
        return self

    def finish_release(self) -> "Drive":
        """978 completes and the prod validation passes; the 17:00 UTC tick queues 1196."""
        self.prod_validated()
        self.later(minutes=15)
        self.tick()
        self.later(minutes=15)
        self.test.assertEqual(self.tick().get("phase"), "ROLLOUT_AKS")
        self.aks = self.w.ado.last(1196)
        return self

    def aks_rollout(self) -> "Drive":
        """1196's PROD_Managed_SDP approval is requested, then granted; 1196 completes 6 days later."""
        w = self.w
        tl = Timeline()
        prod = tl.stage("PROD_Managed_SDP", state="inProgress", result=None, start=w.now)
        tl.ev2_approval(prod, approved=False, at=w.now)
        w.ado.set_timeline(self.aks["id"], tl)
        self.later(minutes=15)
        self.tick()
        tl = Timeline()
        prod = tl.stage("PROD_Managed_SDP", state="inProgress", result=None, start=w.now)
        tl.ev2_approval(prod, approved=True, at=w.now - timedelta(minutes=20), approved_at=w.now - timedelta(minutes=5))
        w.ado.set_timeline(self.aks["id"], tl)
        self.later(minutes=15)
        self.tick()
        self.later(days=6)
        w.ado.complete(self.aks["id"])
        self.test.assertEqual(self.tick().get("phase"), "ROLLOUT_ARC")
        self.arc = w.ado.last(1205)
        return self

    def arc_rollout(self) -> "Drive":
        self.later(days=7)
        self.w.ado.complete(self.arc["id"])
        self.test.assertEqual(self.tick().get("phase"), "DONE")
        return self


class ControlIssueTest(unittest.TestCase):
    def test_go_live_creates_and_pins_the_control_issue(self):
        d = Drive(self).go_live()
        w = d.w
        issue = w.control_issue()
        self.assertEqual(issue["title"], "Release train control")
        self.assertEqual(labels(issue), {"release-train"})
        self.assertEqual(w.gh.pinned, [issue["number"]])
        self.assertLessEqual({"release-train", STOP_LABEL, GATING_LABEL}, set(w.gh.repo_labels))
        self.assertIsNone(w.cycle_issue(CY), "the first cycle starts at its prep, not at go-live")
        self.assertEqual(w.emails, [])
        d.later(minutes=15)
        d.tick()
        self.assertEqual(len(w.issues("release-train")), 2)
        self.assertEqual(w.control_issue()["number"], issue["number"])

    def test_dry_run_changes_nothing(self):
        w = World(utc(2027, 1, 5, 14, 0))
        self.assertEqual(w.tick(dry_run=True), 0)
        self.assertIn("DRY-RUN: there is no control issue; the train state stays in memory for this run", w.logs)
        self.assertIn(f"DRY-RUN: cycle {CY} runs in memory only", w.logs)
        self.assertEqual(w.control("stop", "a test", dry_run=True), 0)
        self.assertIn("DRY-RUN: there is no control issue yet; nothing to change", w.logs)
        writes = [c for c in w.gh.calls if c[0] != "GET" and not c[1].endswith("/graphql")]
        self.assertEqual(writes, [])
        self.assertEqual((w.issues(), w.emails, w.ado.queued), ([], [], []))

    def test_quiet_ticks_write_the_control_issue_at_most_hourly(self):
        d = Drive(self, start=utc(2027, 1, 4, 18, 0))  # Mon: no cycle until Tuesday's prep
        d.tick()
        n = d.control_n()

        def writes():
            return len(d.w.gh.called("PATCH", rf"/issues/{n}$"))

        before = writes()
        d.at(2027, 1, 4, 18, 15)
        d.tick()
        self.assertEqual(writes(), before)
        d.at(2027, 1, 4, 19, 5)
        d.tick()
        self.assertEqual(writes(), before + 1, "the hourly heartbeat")

    def test_a_persistent_error_is_emailed_once(self):
        w = World(utc(2027, 1, 4, 18, 0))
        w.gh.fail("GET", r"/issues/comments", 500, times=1000)
        sent = []
        for _ in range(3):
            self.assertGreaterEqual(w.tick(), 1)
            sent.append(len(w.subjects("ERROR")))
            w.advance(minutes=15)
        self.assertEqual(sent, [0, 1, 1], "a one-off error isn't emailed; a recurring one is emailed once")
        self.assertEqual(w.subjects("ERROR"), [f"{PREFIX}] ERROR: conductor error in commands"])
        w.gh._faults.clear()
        self.assertEqual(w.tick(), 0)
        self.assertEqual(len(w.subjects("ERROR")), 1)


class StopResumeTest(unittest.TestCase):
    def test_stop_and_resume_by_command(self):
        d = Drive(self).go_live().prep()
        w = d.w
        n = d.control_n()
        d.new_subjects()
        stop = d.comment("/release stop investigating a regression")
        d.later(minutes=15)
        d.tick()
        rec = w.control_state()["stopped"]
        self.assertEqual({k: rec.get(k) for k in ("source", "by", "reason", "url")},
                         {"source": "command", "by": "@alice", "reason": "investigating a regression",
                          "url": stop["html_url"]})
        self.assertIn(STOP_LABEL, labels(w.gh.items[n]))
        self.assertEqual(d.new_subjects(), [f"{PREFIX}] STOPPED: release train stopped by @alice"])
        reply, notice = w.bot_comments(n)
        self.assertTrue(reply.startswith("> /release stop investigating a regression\n\n@alice: Stopping the release "
                                         "train: every automated action halts on this tick"), reply)
        self.assertTrue(notice.startswith(f"**Release train stopped** at "), notice)
        self.assertIn(f"by @{ZWSP}alice: investigating a regression", notice)
        self.assertIn((stop["id"], "+1"), w.gh.reactions)
        self.assertIn(f"train stopped by @{ZWSP}alice: investigating a regression", history(d.st()))

        # While stopped, nothing goes out: not the Thursday final reminder, not a second stop confirmation.
        d.comment("/release stop again")
        d.at(2027, 1, 7, 21, 0)
        d.tick()
        self.assertEqual(d.new_subjects(), [])
        self.assertTrue(w.bot_comments(n)[-1].startswith(
            "> /release stop again\n\n@alice: The train is already stopped (since "), w.bot_comments(n)[-1])
        self.assertEqual(w.bot_comments(d.dep), [])

        d.comment("/release resume")
        d.later(minutes=15)
        d.tick()
        self.assertNotIn("stopped", w.control_state())
        self.assertNotIn(STOP_LABEL, labels(w.gh.items[n]))
        self.assertIn(f"{PREFIX}] RESUMED: release train resumed by @alice", d.new_subjects())
        resumed = w.bot_comments(n)[-2:]
        self.assertTrue(resumed[0].startswith("> /release resume\n\n@alice: Resuming the release train"), resumed[0])
        self.assertTrue(resumed[1].startswith(f"**Release train resumed** by @{ZWSP}alice (stopped since "), resumed[1])
        self.assertIn("train resumed by @alice", history(d.st()))

        d.comment("/release resume")
        d.later(minutes=15)
        d.tick()
        self.assertTrue(w.bot_comments(n)[-1].endswith("@alice: The train isn't stopped; nothing to resume."))

    def test_stop_label_on_a_cycle_issue_moves_to_the_control_issue(self):
        d = Drive(self).go_live().prep()
        w = d.w
        n, cycle_n = d.control_n(), int(w.cycle_issue(CY)["number"])
        w.gh.human_label(cycle_n, STOP_LABEL, login="bob")
        d.later(minutes=15)
        d.tick()
        rec = w.control_state()["stopped"]
        self.assertEqual((rec["source"], rec["by"]), ("label", "@bob"))
        self.assertIn(STOP_LABEL, labels(w.gh.items[n]))
        self.assertNotIn(STOP_LABEL, labels(w.gh.items[cycle_n]))
        self.assertTrue(w.bot_comments(cycle_n)[-1].startswith(
            f"Moved the `{STOP_LABEL}` label to control issue #{n}: a stop applies to the whole train"))
        self.assertIn(f"{PREFIX}] STOPPED: release train stopped by @bob", w.subjects())

        w.gh.human_label(n, STOP_LABEL, login="bob", remove=True)
        d.later(minutes=15)
        d.tick()
        self.assertNotIn("stopped", w.control_state())
        self.assertIn(f"{PREFIX}] RESUMED: release train resumed by @bob", w.subjects())

    def test_pipeline_variable_stops_and_resumes_the_train(self):
        d = Drive(self).go_live().prep()
        w = d.w
        w.env["RELEASE_TRAIN_ENABLED"] = "false"
        d.later(minutes=15)
        d.tick()
        rec = w.control_state()["stopped"]
        self.assertEqual((rec["source"], rec["by"], rec["reason"]),
                         ("env", ENV_BY, "RELEASE_TRAIN_ENABLED is set to false"))
        self.assertIn(f"{PREFIX}] STOPPED: release train stopped by {ENV_BY}", w.subjects())
        w.env["RELEASE_TRAIN_ENABLED"] = "true"
        d.later(minutes=15)
        d.tick()
        self.assertNotIn("stopped", w.control_state())
        self.assertIn(f"{PREFIX}] RESUMED: release train resumed by {ENV_BY}", w.subjects())

    def test_control_runs_stop_and_resume_without_the_tick_lock(self):
        d = Drive(self).go_live().prep()
        w = d.w
        n = d.control_n()
        stop_by, resume_by = ACTION_BY.format("stop"), ACTION_BY.format("resume")
        d.later(minutes=5)
        self.assertEqual(w.control("stop", "emergency release of 7.6.1"), 0)
        rec = w.control_state()["stopped"]
        self.assertEqual({k: rec.get(k) for k in ("source", "by", "reason", "url")},
                         {"source": "action", "by": stop_by, "reason": "emergency release of 7.6.1", "url": RUN_URL})
        self.assertIn(STOP_LABEL, labels(w.gh.items[n]))
        self.assertEqual(w.subjects("STOPPED"), [f"{PREFIX}] STOPPED: release train stopped by {stop_by}"])

        self.assertEqual(w.control("stop", "again"), 0)
        self.assertTrue(w.bot_comments(n)[-1].startswith(
            f"Stop requested by {stop_by}: the train is already stopped (since "), w.bot_comments(n)[-1])
        d.later(minutes=10)
        d.tick()
        self.assertEqual(len(w.subjects("STOPPED")), 1)
        self.assertEqual(w.control_state()["stopped"]["source"], "action")

        self.assertEqual(w.control("resume"), 0)
        self.assertNotIn(STOP_LABEL, labels(w.gh.items[n]))
        self.assertEqual(w.bot_comments(n)[-1],
                         f"Resume requested by {resume_by}: removed the `{STOP_LABEL}` label. The next tick (within "
                         "15 minutes) re-syncs, resumes the train and emails a confirmation.")
        self.assertIn("stopped", w.control_state(), "the next tick resumes the train")
        d.later(minutes=15)
        d.tick()
        self.assertNotIn("stopped", w.control_state())
        self.assertEqual(w.subjects("RESUMED"), [f"{PREFIX}] RESUMED: release train resumed by {resume_by}"])

    def test_a_stop_from_a_control_run_during_a_tick_is_kept(self):
        d = Drive(self).go_live().prep()
        w = d.w
        real, codes = w.gh.request, []

        def request(method, url, *args, **kwargs):
            # The control run lands while the tick is between loading the control issue and saving it.
            if not codes and method == "GET" and "/issues/comments" in url:
                codes.append(w.control("stop", "a control run during a tick"))
            return real(method, url, *args, **kwargs)

        w.gh.request = request
        try:
            d.later(minutes=15)
            d.tick()
        finally:
            del w.gh.request
        self.assertEqual(codes, [0])
        st = w.control_state()
        self.assertEqual((st["stopped"]["source"], st["stopped"]["reason"]), ("action", "a control run during a tick"))
        self.assertGreaterEqual(st["controlRev"], 2)
        self.assertEqual(len(w.subjects("STOPPED")), 1)
        self.assertEqual(w.subjects("RESUMED"), [])

    def test_a_stop_while_a_branch_is_written_leaves_the_branch_as_it_was(self):
        """Every git write re-checks the stop: one that lands after the bump commit object is written still keeps the
        branch from being created, or moved when an earlier attempt left it behind. After the resume the PR opens once."""
        branch = "bot/release-7.7.0"
        for earlier in (False, True):
            with self.subTest(earlier_attempt=earlier):
                d = Drive(self).go_live().prep().cutoff()
                w = d.w
                n = d.control_n()
                old = (w.gh.commit_on(branch, {"README.md": "an earlier attempt\n"}, "an earlier attempt", base="main")
                       if earlier else None)
                w.gh.approve(d.dep)
                w.gh.merge_pr(d.dep)
                for _ in range(2):
                    d.later(minutes=15)
                    d.tick()
                self.assertEqual(w.skills.run_pending(), 1)
                real, stopped = w.gh.request, []

                def request(method, url, *args, **kwargs):
                    # bob stops the train while the conductor writes the commit object.
                    if not stopped and method == "POST" and url.endswith("/git/commits"):
                        stopped.append(w.gh.human_label(n, STOP_LABEL, login="bob"))
                    return real(method, url, *args, **kwargs)

                w.gh.request = request
                d.new_subjects()
                try:
                    d.later(minutes=15)
                    d.tick()
                finally:
                    del w.gh.request
                self.assertEqual(len(w.gh.called("POST", r"/git/commits$")), 1)
                self.assertEqual(w.gh.called("POST", r"/git/refs$") + w.gh.called("PATCH", r"/git/refs/"), [])
                self.assertEqual((w.gh.refs.get(branch), w.open_bot_pulls()), (old, []))
                self.assertEqual(d.new_subjects(), [f"{PREFIX}] STOPPED: release train stopped by @bob"])

                w.gh.human_label(n, STOP_LABEL, login="bob", remove=True)
                d.later(minutes=15)
                st = d.tick()
                self.assertEqual(st.get("phase"), "BUMP_PR")
                self.assertEqual((w.gh.refs[branch], w.gh.read(branch, VERSION_PATH)), (st["bump"]["headSha"], "7.7.0\n"))
                self.assertEqual(w.open_bot_pulls(), [st["bump"]["pr"]])
                self.assertEqual(w.gh.pulls[st["bump"]["pr"]]["head"], branch)
                self.assertEqual(len(w.gh.called("PATCH" if earlier else "POST", r"/git/refs")), 1)

    def test_an_unreadable_stop_state_blocks_every_change_until_it_can_be_read(self):
        d = Drive(self).go_live().prep().cutoff().bump().merge_bump().candidate()
        w = d.w
        d.later(minutes=5)
        d.comment("/release stop hold the release")
        w.gh.fail("GET", r"/issues/comments$", 502, times=1000)
        d.new_subjects()
        d.at(2027, 1, 11, 6, 0)  # the 978 slot
        for _ in range(2):
            self.assertGreaterEqual(w.tick(), 1)
            d.later(minutes=15)
        self.assertIsNone(w.ado.last(978), "978 was queued while the stop commands couldn't be read")
        self.assertNotIn("stopped", w.control_state())
        self.assertEqual(sorted(d.new_subjects()), [f"{PREFIX}] ERROR: conductor error in commands",
                                                    f"{PREFIX}] ERROR: conductor error in stop check"],
                         "the outage itself is still emailed")
        w.gh._faults.clear()
        d.tick()
        self.assertEqual(w.control_state()["stopped"]["by"], "@alice")
        self.assertEqual(d.new_subjects(), [f"{PREFIX}] STOPPED: release train stopped by @alice"])
        self.assertIsNone(w.ado.last(978))

    def test_commands_need_write_access_and_bot_comments_are_ignored(self):
        d = Drive(self).go_live()
        w = d.w
        n = d.control_n()
        denied = d.comment("/release stop not convinced", login="mallory")
        d.comment("/release stop from a bot", login="some-app[bot]", user_type="Bot")
        for _ in range(2):  # the second tick must not answer the same comments again
            d.later(minutes=5)
            d.tick()
        self.assertNotIn("stopped", w.control_state())
        self.assertEqual(w.bot_comments(n), [
            "> /release stop not convinced\n\n@mallory: Only maintainers (write access or above) can run "
            "release-train commands, so this one was ignored."])
        self.assertEqual(w.gh.reactions, [(denied["id"], "confused")])
        self.assertEqual(w.emails, [])

    def test_stop_with_cancel_pending_cancels_runs_waiting_for_approval(self):
        d = Drive(self).go_live().prep().cutoff().bump().merge_bump().candidate().release()
        w = d.w
        rid = d.rel["id"]
        d.comment("/release stop --cancel-pending hotfix 7.6.1 goes first")
        d.later(minutes=15)
        d.tick()
        self.assertEqual(w.ado.cancelled, [rid])
        rec = w.control_state()["stopped"]
        self.assertEqual((rec["by"], rec["reason"], rec.get("cancelPending")), ("@alice", "hotfix 7.6.1 goes first", True))
        reply, notice = w.bot_comments(d.control_n())[-2:]
        self.assertIn("The train's runs that are only waiting for an approval are cancelled", reply)
        self.assertIn(f"Cancelled (they were only waiting for an approval): [Release (978) run {rid}]", notice)
        self.assertIn(f"cancelled Release (978) run {rid}: the train was stopped with --cancel-pending",
                      history(d.st()))

    def test_cancel_pending_never_cancels_a_deploying_run(self):
        d = Drive(self).go_live().prep().cutoff().bump().merge_bump().candidate().release()
        w = d.w
        rid = d.rel["id"]
        tl = Timeline()
        prod = tl.stage("Deploy_to_Prod_Clusters", state="inProgress", result=None, start=w.now)
        tl.env_approval(prod, approved=True, at=w.now - timedelta(minutes=30), approved_at=w.now - timedelta(minutes=10))
        tl.job("Deploy_to_Prod_Clusters.Deploy.Deploy", prod, state="inProgress", result=None,
               start=w.now - timedelta(minutes=10))
        push = tl.stage("Push_Images", state="inProgress", result=None, start=w.now)
        tl.ev2_approval(push, approved=False, at=w.now)
        w.ado.set_timeline(rid, tl)
        self.assertEqual(w.control("stop", "hotfix first", cancel_pending=True), 0)
        self.assertEqual(w.ado.cancelled, [])
        notice = w.bot_comments(d.control_n())[-1]
        self.assertIn(f"Not cancelled: [Release (978) run {rid}]", notice)
        self.assertIn("already deploying", notice)


class ForeignRunTest(unittest.TestCase):
    def test_release_run_queued_outside_the_train_pauses_it_and_supersedes_the_cycle(self):
        d = Drive(self).go_live().prep()
        w = d.w
        n = d.control_n()
        d.at(2027, 1, 6, 15, 0)
        hotfix = w.ado.add_build(440, number=HOTFIX_TAG, status="completed", queued=w.now - timedelta(hours=4))
        run = w.ado.add_build(978, pin=hotfix["id"], requested_for="Pat Doe")
        rid = run["id"]
        early = d.comment("/release resume")
        d.later(minutes=15)
        d.tick()
        st = w.control_state()
        self.assertEqual({k: st["stopped"][k] for k in ("source", "by", "reason")},
                         {"source": "auto", "by": "auto-pause",
                          "reason": f"Release (978) run {rid} ({HOTFIX_TAG}) was queued outside the train"})
        self.assertEqual(st["foreign"][f"978:{rid}"]["action"], "paused")
        self.assertIn(STOP_LABEL, labels(w.gh.items[n]))
        self.assertIn(f"{PREFIX}] STOPPED: release train stopped by auto-pause", w.subjects())
        self.assertTrue(any(c.startswith("> /release resume\n\n@alice: Not resumed: ") for c in w.bot_comments(n)))
        self.assertIn((early["id"], "confused"), w.gh.reactions)
        self.assertEqual(d.phase(), "PREGATE")

        d.comment("/release resume")
        d.later(minutes=15)
        d.tick()
        self.assertNotIn("stopped", w.control_state())
        self.assertIn(f"{PREFIX}] RESUMED: release train resumed by @alice", w.subjects())
        self.assertIn(f"{PREFIX} v7.7.0] SUPERSEDED: cycle {CY} superseded by v7.7.0 (Release (978) run {rid}, "
                      f"`{HOTFIX_TAG}`)", w.subjects())
        self.assertEqual(d.phase(), "SUPERSEDED")
        issue = w.cycle_issue(CY)
        self.assertEqual((issue["state"], issue["state_reason"]), ("closed", "not_planned"))
        self.assertTrue(w.bot_comments(issue["number"])[-1].startswith("**Superseded** by v7.7.0"))
        self.assertIn("Closed as superseded:", w.bot_comments(n)[-1])

    def test_resume_after_an_older_hotfix_continues_the_cycle(self):
        d = Drive(self).go_live().prep()
        w = d.w
        hotfix = w.ado.add_build(440, number="7.6.1-main-01-05-2027-0badc0de", status="completed")
        w.ado.add_build(978, pin=hotfix["id"])
        d.later(minutes=15)
        d.tick()
        self.assertEqual(w.control_state()["stopped"]["source"], "auto")
        d.comment("/release resume")
        d.later(minutes=15)
        d.tick()
        self.assertNotIn("stopped", w.control_state())
        self.assertEqual(w.subjects("SUPERSEDED"), [])
        self.assertEqual(d.phase(), "PREGATE")

    def test_rollout_run_for_an_older_release_is_only_noted(self):
        d = Drive(self).go_live().prep()
        w = d.w
        old = w.ado.add_build(440, number=OLD_TAG, status="completed", queued=utc(2026, 12, 10, 18))
        run = w.ado.add_build(1196, pin=old["id"])
        d.later(minutes=15)
        d.tick()
        self.assertNotIn("stopped", w.control_state())
        self.assertEqual(w.control_state()["foreign"][f"1196:{run['id']}"]["action"], "noted")
        self.assertTrue(any(e.startswith(f"noted AKS extension rollout (1196) run {run['id']} ({OLD_TAG})")
                            for e in history(d.st())))

    def test_adopts_a_release_run_a_human_queued_for_the_candidate(self):
        d = Drive(self).go_live().prep().cutoff().bump().merge_bump().candidate()
        w = d.w
        d.new_subjects()
        d.later(hours=8)  # Sat morning: a maintainer queues 978 instead of waiting for Mon 06:00 UTC
        run = w.ado.add_build(978, pin=d.cand["id"], requested_for="Pat Doe")
        d.approval_timeline(run["id"])
        d.later(minutes=15)
        st = d.tick()
        self.assertEqual(st["phase"], "RELEASE")
        self.assertEqual(st["release"]["runId"], run["id"])
        self.assertTrue(st["release"].get("adopted"))
        self.assertNotIn("stopped", w.control_state())
        subjects = d.new_subjects()
        self.assertIn(f"{PREFIX} v7.7.0] APPROVAL NEEDED: Release (978) Deploy_to_Prod_Clusters", subjects)
        self.assertFalse([s for s in subjects if "STOPPED" in s], subjects)
        d.at(2027, 1, 11, 6, 0)
        d.tick()
        self.assertEqual([b["id"] for b in w.ado.runs(978)], [run["id"]])


class CycleTest(unittest.TestCase):
    def test_full_cycle_from_prep_to_done(self):
        d = Drive(self)
        w = d.w
        # v7.6.0 shipped before the train went live, but its image tags are still <TBD> in RELEASENOTES.md.
        old = w.ado.add_build(440, number=OLD_TAG, status="completed", queued=utc(2026, 12, 10, 18))
        w.ado.add_build(978, status="completed", queued=utc(2026, 12, 11, 17), pin=old["id"])
        w.publish_images(OLD_TAG)

        d.go_live()
        self.assertIsNone(w.cycle_issue(CY))
        d.prep()
        self.assertEqual(w.cycle_issue(CY)["title"], f"Release train {CY} (v7.7.0)")
        self.assertEqual(d.new_subjects(), [f"{PREFIX} v7.7.0] DIGEST: release prep, cutoff Fri Jan 8 2027 13:00 PST"])
        self.assertIn(GATING_LABEL, labels(w.gh.items[d.dep]))
        self.assertTrue(w.gh.pulls[d.dep]["auto_merge"])
        self.assertNotIn(GATING_LABEL, labels(w.gh.items[d.feat]))
        reminders = w.bot_comments(d.feat)
        self.assertEqual(len(reminders), 1)
        self.assertTrue(reminders[0].startswith(f"<!-- release-train-reminder cycle={CY} -->\n@carol @dave "))
        self.assertIn("**Fri Jan 8 2027 13:00 PST (21:00 UTC)**", reminders[0])
        self.assertEqual(w.bot_comments(d.draft), [])

        d.cutoff()
        self.assertEqual(d.new_subjects(), [
            f"{PREFIX} v7.7.0] ACTION REQUIRED: 1 gating PR(s) open before the cutoff",
            f"{PREFIX} v7.7.0] ACTION REQUIRED: version bump blocked: 1 gating PR(s) open"])

        d.bump()
        n = d.bump_pr
        self.assertEqual((w.gh.items[n]["title"], w.gh.pulls[n]["head"]), ("chore: release 7.7.0", "bot/release-7.7.0"))
        self.assertEqual(w.gh.pr_files(n), sorted([NOTES_PATH, VERSION_PATH]))
        self.assertEqual(w.gh.read("bot/release-7.7.0", VERSION_PATH), "7.7.0\n")
        self.assertEqual(d.new_subjects(), [f"{PREFIX} v7.7.0] APPROVAL NEEDED: version bump PR #{n}"])

        d.merge_bump().candidate()
        cand = d.st()["candidate"]
        self.assertEqual((cand["buildId"], cand["tag"]), (d.cand["id"], d.tag))
        self.assertEqual(w.ado.last(979)["sourceVersion"], d.sha)
        # The dev skill takes deployWindows keyed by cluster name and the nightly window as daily HH:MM bounds.
        dev = dict(w.skills.handled)["devValidation"]
        windows = dev["deployWindows"]
        self.assertEqual(sorted(windows), ["ci-dev-aks-mac-eus", "ci-dev-aks-tests", "ci-dev-arc-wcus",
                                           "ciprom-dev-aks-otlp"])
        self.assertEqual({win["to"] for win in windows.values()}, {None})
        start = {cluster: parse_iso(win["from"]) for cluster, win in windows.items()}
        self.assertEqual(start["ci-dev-arc-wcus"] - start["ci-dev-aks-mac-eus"], timedelta(minutes=4))
        self.assertEqual(start["ciprom-dev-aks-otlp"], start["ci-dev-aks-mac-eus"])
        self.assertEqual(dev["avoidWindowUtc"], {"start": "09:00", "end": "10:30"})

        d.release()
        self.assertEqual(pinned_to(w, d.rel["id"]), d.cand["id"])
        self.assertEqual(sorted(d.new_subjects()), [
            f"{PREFIX} v7.7.0] APPROVAL NEEDED: Release (978) Deploy_to_Prod_Clusters",
            f"{PREFIX} v7.7.0] APPROVAL NEEDED: Release (978) Push_Images"])
        notes = w.open_bot_pulls()
        self.assertEqual(len(notes), 1)
        notes_n = notes[0]
        self.assertEqual(w.gh.items[notes_n]["title"], "docs(release-notes): fill image tags for v7.7.0")
        self.assertTrue(w.gh.pulls[notes_n]["draft"])
        self.assertEqual(w.gh.pr_files(notes_n), [NOTES_PATH])
        text = w.gh.read(w.gh.pulls[notes_n]["head"], NOTES_PATH)
        for suffix in ("", "-win", "-targetallocator", "-cfg"):
            self.assertIn(f"images:{d.tag}{suffix}`", text)
            self.assertIn(f"images:{OLD_TAG}{suffix}`", text)
        self.assertIn("## Release 01-08-2027", text)
        self.assertIn("## Release 12-10-2026", text)
        self.assertNotIn("## Release 12-08-2026", text)
        self.assertIn("7.5.0-main-11-03-2026-<TBD>", text, "no release run to backfill 7.5.0 from")

        # Hourly reminders for the pending approvals, only inside Mon-Fri 07:00-19:00 PT.
        d.at(2027, 1, 11, 15, 0)
        d.tick()
        self.assertEqual(d.new_subjects(), [f"{PREFIX}] REMINDER: 2 approvals pending"])
        d.later(minutes=30)
        d.tick()
        self.assertEqual(d.new_subjects(), [])
        d.at(2027, 1, 11, 16, 0)
        d.tick()
        self.assertEqual(d.new_subjects(), [f"{PREFIX}] REMINDER: 2 approvals pending"])

        d.prod_deployed().images_published()
        self.assertEqual(d.new_subjects(), [f"{PREFIX} v7.7.0] APPROVAL NEEDED: release-notes PR #{notes_n}"])
        self.assertFalse(w.gh.pulls[notes_n]["draft"])
        self.assertTrue(w.gh.pulls[notes_n]["auto_merge"])

        d.finish_release()
        # The prod skill computes the soak end with bash arithmetic, so soakHours must be a JSON integer.
        self.assertEqual(json.dumps(dict(w.skills.handled)["prodValidation"]["soakHours"]), "24")
        self.assertEqual({k: d.aks["templateParameters"].get(k) for k in ROLLOUT_PARAMS}, ROLLOUT_PARAMS)
        self.assertEqual(pinned_to(w, d.aks["id"]), d.cand["id"])
        d.aks_rollout()
        self.assertIn(f"{PREFIX} v7.7.0] APPROVAL NEEDED: AKS extension rollout (1196) PROD_Managed_SDP",
                      d.new_subjects())
        self.assertEqual({k: d.arc["templateParameters"].get(k) for k in ROLLOUT_PARAMS}, ROLLOUT_PARAMS)
        self.assertEqual(pinned_to(w, d.arc["id"]), d.cand["id"])

        d.arc_rollout()
        issue = w.cycle_issue(CY)
        self.assertEqual((issue["state"], issue["state_reason"]), ("closed", "completed"))
        self.assertTrue(w.bot_comments(issue["number"])[-1].startswith("### Release v7.7.0 complete"))
        # Nothing was merged after the version bump, so the next cycle (prep Jan 19) is skipped.
        self.assertEqual(d.phase(NEXT_CY), "SKIPPED")
        self.assertEqual(len(w.ado.runs(978)), 2)
        for kind in ("FAILED", "ERROR", "AT RISK", "STOPPED", "MISSED"):
            self.assertEqual([s for s in w.subjects() if f"] {kind}:" in s], [], kind)

    def test_cycle_still_gated_when_the_next_prep_starts_is_missed(self):
        d = Drive(self).go_live().prep().cutoff()
        w = d.w
        d.at(2027, 1, 19, 14, 0)
        d.tick()
        self.assertEqual(d.phase(), "MISSED")
        issue = w.cycle_issue(CY)
        self.assertEqual((issue["state"], issue["state_reason"]), ("closed", "not_planned"))
        self.assertIn(f"{PREFIX} v7.7.0] MISSED: cycle {CY} closed before its version bump", w.subjects())
        self.assertEqual(d.phase(NEXT_CY), "PREGATE")
        self.assertEqual(w.cycle_issue(NEXT_CY)["state"], "open")

    def test_force_step_prep_starts_a_cycle_whose_prep_was_before_go_live(self):
        d = Drive(self, start=utc(2027, 1, 6, 18, 0))  # Wed, a day after the first cycle's prep
        w = d.w
        d.tick()
        self.assertIsNone(w.cycle_issue(CY))
        d.later(minutes=15)
        self.assertEqual(d.tick(force_step="PREP").get("phase"), "PREGATE")
        self.assertTrue(any(f"--force-step PREP: starting cycle {CY} before its prep" in line for line in w.logs))
        d.later(minutes=15)
        self.assertEqual(d.tick().get("phase"), "PREGATE")
        self.assertIsNone(w.cycle_issue(NEXT_CY))

    def test_cycle_with_nothing_new_since_the_last_release_is_skipped(self):
        d = Drive(self)
        w = d.w
        w.gh.push_main({VERSION_PATH: "7.6.1\n"}, "chore: release 7.6.1 (#1900)")
        w.gh.push_main(message="docs(release-notes): fill image tags for v7.6.1 (#1901)")
        d.go_live()
        d.at(2027, 1, 5, 14, 0)
        d.tick()
        d.at(2027, 1, 8, 21, 0)
        self.assertEqual(d.tick().get("phase"), "SKIPPED")
        self.assertIn(f"{PREFIX} v7.7.0] SKIPPED: no changes since the last release", w.subjects())
        self.assertEqual(w.ado.runs(SKILL_PIPELINE), [])
        self.assertEqual(w.cycle_issue(CY)["state"], "closed")

    def test_a_change_merged_before_the_cutoff_is_released(self):
        d = Drive(self)
        w = d.w
        w.gh.push_main({VERSION_PATH: "7.6.1\n"}, "chore: release 7.6.1 (#1900)")
        d.go_live()
        d.at(2027, 1, 5, 14, 0)
        d.tick()
        w.gh.push_main(message="fix: a bug (#1902)")
        d.at(2027, 1, 8, 21, 0)
        self.assertEqual(d.tick().get("phase"), "BUMP_SKILL")
        self.assertEqual(len(w.ado.runs(SKILL_PIPELINE)), 1)

    def test_prs_merged_after_the_bump_skill_read_main_are_in_the_release_notes(self):
        d = Drive(self).go_live().prep().cutoff()
        w = d.w
        w.gh.approve(d.dep)
        w.gh.merge_pr(d.dep)
        d.later(minutes=15)
        d.tick()
        d.later(minutes=15)
        d.tick()
        # A PR merges while the bump skill runs, so the skill's notes stop before it.
        w.gh.approve(d.feat)
        w.gh.merge_pr(d.feat)
        self.assertEqual(w.skills.run_pending(), 1)
        d.later(minutes=15)
        st = d.tick()
        self.assertEqual(st.get("phase"), "BUMP_PR")
        d.bump_pr = st["bump"]["pr"]
        feat = f"  + feat: a feature ({w.gh.items[d.feat]['html_url']})"
        self.assertIn(feat, releasenotes.section(w.gh.read("bot/release-7.7.0", NOTES_PATH), "7.7.0"))
        self.assertIn("The train listed 1 PR(s) merged after the skill's base commit", w.gh.items[d.bump_pr]["body"])
        # Another merges while the bump PR waits for approval; the bump merge commit (the candidate) ships it too.
        fix = w.gh.add_pr("fix: merged while the bump PR was open", author="carol")
        w.gh.approve(fix)
        w.gh.merge_pr(fix)
        d.merge_bump().candidate().release()
        notes_n = w.open_bot_pulls()[0]
        section = releasenotes.section(w.gh.read(w.gh.pulls[notes_n]["head"], NOTES_PATH), "7.7.0")
        self.assertIn(f"  + fix: merged while the bump PR was open ({w.gh.items[fix]['html_url']})", section)
        self.assertEqual(section.count(feat), 1)
        self.assertIn("listed 1 PR(s) that ship in this release", w.gh.items[notes_n]["body"])

    def test_a_release_retried_on_a_weekend_waits_for_the_next_business_day(self):
        d = Drive(self).go_live().prep().cutoff().bump().merge_bump().candidate().release()
        w = d.w
        w.ado.complete(d.rel["id"], result="failed")
        n = w.cycle_issue(CY)["number"]
        d.at(2027, 1, 16, 18, 0)  # Sat; dev validation was READY last week. Mon Jan 18 is MLK Day.
        d.comment("/release retry", n=n)
        self.assertEqual(d.tick().get("phase"), "RELEASE_HOLD")
        self.assertIn("is queued at Mon Jan 18 2027 22:00 PST (06:00 UTC).", w.bot_comments(n)[-1])
        d.at(2027, 1, 18, 18, 0)
        d.tick()
        self.assertEqual(len(w.ado.runs(978)), 1)
        d.at(2027, 1, 19, 6, 0)
        self.assertEqual(d.tick().get("phase"), "RELEASE")
        self.assertEqual(len(w.ado.runs(978)), 2)

    def test_a_rollout_retried_on_a_weekend_waits_for_the_next_business_day(self):
        d = Drive(self).go_live().prep().cutoff().bump().merge_bump().candidate().release().prod_deployed()
        d.images_published().finish_release()
        w = d.w
        w.ado.complete(d.aks["id"], result="failed")
        n = w.cycle_issue(CY)["number"]
        d.at(2027, 1, 16, 18, 0)  # Sat; the cycle was canary-ready on Tuesday. Mon Jan 18 is MLK Day.
        d.comment("/release retry", n=n)
        self.assertEqual(d.tick().get("phase"), "CANARY_HOLD")
        self.assertIn("is queued at Mon Jan 18 2027 22:00 PST (06:00 UTC), with a new SafeFly draft.",
                      w.bot_comments(n)[-1])
        d.at(2027, 1, 18, 18, 0)
        d.tick()
        self.assertEqual(len(w.ado.runs(1196)), 1)
        d.at(2027, 1, 19, 6, 0)
        self.assertEqual(d.tick().get("phase"), "ROLLOUT_AKS")
        self.assertEqual(len(w.ado.runs(1196)), 2)

    def test_a_ready_dev_verdict_without_a_required_check_does_not_release(self):
        d = Drive(self).go_live().prep().cutoff().bump().merge_bump()
        w = d.w

        def without_testkube_arc(inputs):
            files = w.skills.outputs("devValidation", w.cfg["skills"]["devValidation"], inputs)
            doc = json.loads(files["verdict.json"])
            doc["checks"] = [c for c in doc["checks"] if c["name"] != "testkube-arc"]
            return dict(files, **{"verdict.json": json.dumps(doc)})
        w.skills.verdicts["devValidation"] = without_testkube_arc
        d.candidate(phase="VALIDATE_DEV")
        self.assertEqual(w.ado.runs(978), [])
        body = next(e["htmlBody"] for e in w.emails if "] ACTION REQUIRED: dev validation NOT_READY" in e["subject"])
        self.assertIn("READY verdict lacks required check(s): testkube-arc", body)


class EmailRetryTest(unittest.TestCase):
    """A relay failure doesn't lose an email: the step stays open until the email goes out, and the retry doesn't
    repeat the PR changes or comments made before it."""

    def test_the_freeze_email_is_retried_without_repeating_the_final_reminders(self):
        d = Drive(self).go_live().prep()
        w = d.w
        w.gh.items[d.dep]["assignees"] = [{"login": "dave"}]  # the final reminder needs a human owner to @mention
        d.new_subjects()

        def final_reminders():
            return [c for c in w.bot_comments(d.dep) if "release-train-final-reminder" in c]
        w.fail_email("gating PR(s) open before the cutoff")
        d.at(2027, 1, 7, 21, 0)
        self.assertGreaterEqual(w.tick(), 1)
        self.assertTrue(d.st()["frozen"])
        self.assertTrue(d.st()["gating"]["freezeEmail"])
        self.assertEqual(d.new_subjects(), [])
        self.assertEqual(len(final_reminders()), 1)
        d.later(minutes=15)
        d.tick()
        self.assertEqual(d.new_subjects(), [f"{PREFIX} v7.7.0] ACTION REQUIRED: 1 gating PR(s) open before the cutoff"])
        self.assertNotIn("freezeEmail", d.st()["gating"])
        self.assertEqual(len(final_reminders()), 1)
        d.later(minutes=15)
        d.tick()
        self.assertEqual(d.new_subjects(), [])

    def test_a_failed_upgrade_step_email_is_retried_without_holding_up_prep(self):
        d = Drive(self).go_live()
        w = d.w
        w.cfg["memdsd"]["enabled"] = True  # main has no ccpsetup.sh or setup.ps1, so the version check fails
        failed = f"{PREFIX} v7.7.0] FAILED: ME/mdsd/MA upgrade step"
        w.fail_email("ME/mdsd/MA upgrade step", times=2)  # PREP and PREGATE both run the step on the prep tick
        d.at(2027, 1, 5, 14, 0)
        self.assertGreaterEqual(w.tick(), 1)
        self.assertEqual(d.phase(), "PREGATE")
        self.assertNotIn("status", d.st()["memdsd"])
        self.assertEqual(w.subjects("ME/mdsd/MA"), [])
        d.later(minutes=15)
        d.tick()
        self.assertEqual(w.subjects("ME/mdsd/MA"), [failed])
        self.assertEqual(d.st()["memdsd"]["status"], "error")
        d.later(minutes=15)
        d.tick()
        self.assertEqual(w.subjects("ME/mdsd/MA"), [failed])

    def test_a_failed_bump_email_is_retried_before_the_bump_counts_as_failed(self):
        d = Drive(self).go_live().prep().cutoff()
        w = d.w
        w.skills.verdicts["bump"] = "NOT_READY"
        w.gh.approve(d.dep)
        w.gh.merge_pr(d.dep)
        d.later(minutes=15)
        d.tick()
        d.later(minutes=15)
        d.tick()
        self.assertEqual(w.skills.run_pending(), 1)
        d.new_subjects()
        w.fail_email("version bump PR could not be prepared")
        d.later(minutes=15)
        self.assertGreaterEqual(w.tick(), 1)
        self.assertNotIn("failed", d.st()["bump"])
        self.assertEqual(d.new_subjects(), [])
        d.later(minutes=15)
        d.tick()
        self.assertEqual(d.new_subjects(), [f"{PREFIX} v7.7.0] FAILED: version bump PR could not be prepared"])
        self.assertIn("failed", d.st()["bump"])
        d.later(minutes=15)
        d.tick()
        self.assertEqual(d.new_subjects(), [])

    def test_a_failed_dev_verdict_email_is_retried(self):
        d = Drive(self).go_live().prep().cutoff().bump().merge_bump()
        w = d.w
        w.skills.verdicts["devValidation"] = "NOT_READY"
        d.candidate(phase=None)
        d.new_subjects()
        w.fail_email("dev validation NOT_READY")
        self.assertGreaterEqual(w.tick(), 1)
        self.assertNotIn("doneRunId", d.st()["devValidation"])
        self.assertEqual(d.new_subjects(), [])
        d.later(minutes=15)
        d.tick()
        self.assertEqual(d.new_subjects(), [f"{PREFIX} v7.7.0] ACTION REQUIRED: dev validation NOT_READY for {d.tag}"])
        dv = d.st()["devValidation"]
        self.assertEqual(dv["doneRunId"], dv["runId"])
        d.later(minutes=15)
        self.assertEqual(d.tick().get("phase"), "VALIDATE_DEV")
        self.assertEqual(d.new_subjects(), [])
        self.assertEqual(w.ado.runs(978), [])

    def test_release_notes_emails_are_retried_without_repeating_the_pr_changes(self):
        d = Drive(self).go_live().prep().cutoff().bump().merge_bump().candidate().release().prod_deployed()
        w = d.w
        (notes_n,) = w.open_bot_pulls()
        d.new_subjects()

        def mcr_comments():
            return [c for c in w.bot_comments(notes_n) if "images resolve on MCR" in c]
        w.fail_email("APPROVAL NEEDED: release-notes PR")
        w.publish_images(d.tag)
        d.later(minutes=15)
        self.assertGreaterEqual(w.tick(), 1)
        rn = d.st()["releaseNotes"]
        self.assertTrue(rn["prepared"])
        self.assertNotIn("ready", rn)
        self.assertFalse(w.gh.pulls[notes_n]["draft"])
        self.assertEqual(len(mcr_comments()), 1)
        self.assertEqual(d.new_subjects(), [])
        d.later(minutes=15)
        d.tick()
        self.assertEqual(d.new_subjects(), [f"{PREFIX} v7.7.0] APPROVAL NEEDED: release-notes PR #{notes_n}"])
        self.assertIn("ready", d.st()["releaseNotes"])
        self.assertEqual(len(mcr_comments()), 1)

        w.gh.close_pr(notes_n)
        w.fail_email(f"release-notes PR #{notes_n} was closed")
        d.later(hours=2)  # the same relay error within an hour would also send a conductor ERROR email
        self.assertGreaterEqual(w.tick(), 1)
        self.assertNotIn("final", d.st()["releaseNotes"])
        self.assertEqual(d.new_subjects(), [])
        d.later(minutes=15)
        d.tick()
        self.assertEqual(d.new_subjects(), [f"{PREFIX} v7.7.0] ACTION REQUIRED: release-notes PR #{notes_n} was closed"])
        self.assertTrue(d.st()["releaseNotes"]["final"])
        d.later(minutes=15)
        d.tick()
        self.assertEqual(d.new_subjects(), [])

    def test_stop_and_resume_emails_are_retried_without_repeating_the_comments(self):
        d = Drive(self).go_live().prep()
        w = d.w
        n = d.control_n()
        d.new_subjects()

        def notices(start: str) -> int:
            return sum(1 for c in w.bot_comments(n) if c.startswith(start))
        w.fail_email("STOPPED")
        d.comment("/release stop investigating a regression")
        d.later(minutes=15)
        self.assertGreaterEqual(w.tick(), 1)
        self.assertTrue(w.control_state()["stopped"]["noticePending"])
        self.assertEqual(d.new_subjects(), [])
        self.assertEqual(notices("**Release train stopped**"), 1)
        d.later(minutes=15)
        d.tick()
        self.assertEqual(d.new_subjects(), [f"{PREFIX}] STOPPED: release train stopped by @alice"])
        self.assertNotIn("noticePending", w.control_state()["stopped"])
        self.assertEqual(notices("**Release train stopped**"), 1)
        d.later(minutes=15)
        d.tick()
        self.assertEqual(d.new_subjects(), [])

        w.fail_email("RESUMED")
        d.comment("/release resume")
        d.later(minutes=15)
        resumed_at = w.now
        self.assertGreaterEqual(w.tick(), 1)
        state = w.control_state()
        self.assertNotIn("stopped", state)
        self.assertEqual(state["resumeNotice"]["by"], "@alice")
        self.assertEqual(d.new_subjects(), [])
        self.assertEqual(notices("**Release train resumed**"), 1)
        d.later(minutes=15)
        d.tick()
        self.assertEqual(d.new_subjects(), [f"{PREFIX}] RESUMED: release train resumed by @alice"])
        # The retry reports when the train was resumed, not when the email finally went out.
        self.assertIn(f"resumed at {fmt_pt(resumed_at)} by @alice", html.unescape(w.emails[-1]["htmlBody"]))
        self.assertNotIn("resumeNotice", w.control_state())
        self.assertEqual(notices("**Release train resumed**"), 1)
        d.later(minutes=15)
        d.tick()
        self.assertEqual(d.new_subjects(), [])


class SafeFlyTest(unittest.TestCase):
    """The SafeFly draft for the AKS rollout run: created once, and never holding up the canary approval."""

    FORM = ("core.sdp", "core.orchestrator_name", "core.rollback_strategy", "core.health_monitoring", "ado.build_na",
            "ev2.servicegroup", "core.team_assessed_risk", "core.team_risk.justification", "ev2.build", "ado.build",
            "core.anticipated_start", "core.anticipated_end")
    CANARY = f"{PREFIX} v7.7.0] APPROVAL NEEDED: AKS extension rollout (1196) PROD_Managed_SDP"

    def drive(self, api, configured: bool = True) -> Drive:
        """The first cycle up to 978 publishing its images, with SafeFly calls going to `api`."""
        cfg = load_cfg()
        if configured:
            cfg["safefly"].update(serviceId="11111111-2222-4333-8444-555555555555",
                                  changeTypeId="66666666-7777-4888-9999-aaaaaaaaaaaa", leaseIds=["lease-1"],
                                  extraAnswers={"core.anticipated_start": "{start}", "core.anticipated_end": "{end}"})
        d = Drive(self, cfg=cfg)
        w = d.w
        w.safefly_factory = lambda guard: SafeFly(w.cfg, lambda: "sf-token", guard, w.log, request=api)
        return d.go_live().prep().cutoff().bump().merge_bump().candidate().release().prod_deployed().images_published()

    def queue_rollout(self, api: FakeSafeFlyApi, configured: bool = True) -> Drive:
        """The first cycle up to 1196 being queued (Tue Jan 12), with SafeFly calls going to `api`."""
        return self.drive(api, configured).finish_release()

    def canary_steps(self, d: Drive) -> str:
        """The steps of the first email for the canary's EV2 approval; then the rollout completes."""
        d.aks_rollout()
        bodies = [e["htmlBody"] for e in d.w.emails if e["subject"] == self.CANARY]
        self.assertEqual(len(bodies), 1)
        return html.unescape(bodies[0].split("<ol>", 1)[1].split("</ol>", 1)[0])

    def test_drafts_the_request_once_for_the_aks_rollout_run(self):
        api = FakeSafeFlyApi(questions=self.FORM)
        d = self.queue_rollout(api)
        w, rid = d.w, d.aks["id"]
        (req_id, draft), = api.drafts.items()
        url = w.cfg["safefly"]["portalUrl"].format(displayId="SF-1001")
        sf = d.st()["aks"]["safefly"]
        self.assertEqual({k: sf.get(k) for k in ("id", "displayId", "url", "missing", "error")},
                         {"id": req_id, "displayId": "SF-1001", "url": url, "missing": [], "error": None})
        first = api.saves[0]["body"]
        self.assertEqual(first["changeTitle"], f"prometheus-collector v7.7.0: AKS extension rollout (run {rid})")
        self.assertEqual(first["requestExceptions"], [{"requestExceptionId": "lease-1", "exceptionType": 1}])
        answers = draft["answers"]
        self.assertEqual((answers["ev2.build"], answers["ado.build"]),
                         (str(rid), f"{FakeAdo.BASE}/_build/results?buildId={rid}"))
        # 1196 was queued on the hour (Tue 17:00 UTC), so the window starts then and lasts windowHours (240).
        self.assertEqual(d.st()["aks"]["queuedAt"], "2027-01-12T17:00:00Z")
        self.assertEqual((answers["core.anticipated_start"], answers["core.anticipated_end"]),
                         ("2027-01-12T17:00:00", "2027-01-22T17:00:00"))
        self.assertIn(f"SafeFly draft SF-1001 saved for AKS rollout run {rid}", history(d.st()))
        steps = self.canary_steps(d)
        self.assertIn(f"<li>Submit the SafeFly draft <a href=\"{url}\">SafeFly SF-1001</a> for this run. SafeFly "
                      "doesn't gate the EV2 approval.</li>", steps)
        self.assertEqual(len(api.saves), 2, "later ticks never draft again")

    def test_drafting_failures_never_hold_up_the_rollout(self):
        api = FakeSafeFlyApi(questions=self.FORM, fail=dict.fromkeys(range(1, 10), 403))
        d = self.queue_rollout(api)
        rid = d.aks["id"]
        why = "SafeFly draft creation failed: HTTP 403: the request failed"
        steps = self.canary_steps(d)  # the approval is granted and the rollout completes: ROLLOUT_ARC
        self.assertIn(f"<li>Create and submit the SafeFly request with the create-safefly-request skill for AKS "
                      f"extension rollout (1196) run {rid} (no draft was created: {why}). SafeFly doesn't gate the "
                      "EV2 approval.</li>", steps)
        sf = d.st()["aks"]["safefly"]
        self.assertEqual((sf["attempts"], len(api.saves), api.drafts), (3, 3, {}), "three attempts, one per tick")
        self.assertEqual([e for e in history(d.st()) if e.startswith("SafeFly")],
                         [f"SafeFly draft attempt {n} failed: {why}" for n in (1, 2, 3)])
        self.assertIn(f"SafeFly: no draft was created; create the request with the create-safefly-request skill for "
                      f"AKS rollout run {rid}", d.w.cycle_issue(CY)["body"])

    def test_a_retry_keeps_the_window_of_the_queue_time(self):
        api = FakeSafeFlyApi(questions=self.FORM, fail={1: 503})
        d = self.queue_rollout(api)  # 1196 is queued at 17:00 UTC; the draft is retried on the 17:15 tick
        sf = d.st()["aks"]["safefly"]
        self.assertEqual((sf["attempts"], sf["displayId"], sf.get("error")), (2, "SF-1001", None))
        answers = api.drafts[sf["id"]]["answers"]
        self.assertEqual((answers["core.anticipated_start"], answers["core.anticipated_end"]),
                         ("2027-01-12T17:00:00", "2027-01-22T17:00:00"))
        self.assertEqual([e for e in history(d.st()) if e.startswith("SafeFly")], [
            "SafeFly draft attempt 1 failed: SafeFly draft creation failed: HTTP 503: the request failed",
            f"SafeFly draft SF-1001 saved for AKS rollout run {d.aks['id']}"])

    def test_a_draft_whose_answers_were_not_saved_is_kept(self):
        api = FakeSafeFlyApi(questions=self.FORM, fail={2: 500})
        d = self.queue_rollout(api)
        sf = d.st()["aks"]["safefly"]
        self.assertEqual(sf["error"], "SafeFly draft SF-1001 was created but saving its answers failed: HTTP 500: the "
                                      "request failed")
        steps = self.canary_steps(d)
        self.assertIn(f"<li>Submit the SafeFly draft <a href=\"{sf['url']}\">SafeFly SF-1001</a> for this run. Its "
                      "answers couldn't be saved, so fill in the whole form before you submit it. SafeFly doesn't "
                      "gate the EV2 approval.</li>", steps)
        self.assertEqual((len(api.drafts), len(api.saves)), (1, 2), "the draft is never created again")
        self.assertIn(f"SafeFly draft [SF-1001]({sf['url']}) for AKS rollout run {d.aks['id']} (its answers couldn't "
                      "be saved; fill in the form)", d.w.cycle_issue(CY)["body"])

    def test_a_stop_between_the_two_saves_keeps_the_draft_and_the_resume_saves_its_answers(self):
        api, stop = FakeSafeFlyApi(questions=self.FORM), []

        def request(method, url, headers=None, body=None):
            reply = api(method, url, headers, body)
            if stop and not body.get("requestId"):  # bob stops the train while the draft is created
                w, n = stop.pop()
                w.gh.human_label(n, STOP_LABEL, login="bob")
            return reply

        d = self.drive(request).prod_validated()
        w, n = d.w, d.control_n()
        stop.append((w, n))
        d.new_subjects()
        d.later(minutes=15)
        st = d.tick()  # 17:00 UTC: 1196 is queued and its draft created, then the train is stopped
        (req_id, draft), = api.drafts.items()
        sf, rid = st["aks"]["safefly"], st["aks"]["runId"]
        self.assertEqual((st["phase"], len(api.saves), draft["answers"]), ("CANARY_HOLD", 1, {}))
        self.assertEqual((sf["id"], sf["displayId"], sf["questions"], sf.get("error")),
                         (req_id, "SF-1001", {q["name"]: q["id"] for q in api.questions}, None))
        self.assertEqual(d.new_subjects(), [f"{PREFIX}] STOPPED: release train stopped by @bob"])
        self.assertIn(f"SafeFly draft [SF-1001]({sf['url']}) for AKS rollout run {rid} (its answers are saved when "
                      "the train resumes)", w.cycle_issue(CY)["body"])

        w.gh.human_label(n, STOP_LABEL, login="bob", remove=True)
        d.later(minutes=15)
        st = d.tick()
        sf, d.aks = st["aks"]["safefly"], w.ado.last(1196)
        self.assertEqual((st["phase"], d.aks["id"]), ("ROLLOUT_AKS", rid))
        self.assertEqual((len(api.drafts), len(api.saves), api.saves[1]["body"]["requestId"]), (1, 2, req_id))
        self.assertEqual((draft["answers"]["ev2.build"], draft["answers"]["core.anticipated_start"]),
                         (str(rid), "2027-01-12T17:00:00"))
        self.assertEqual({k: sf.get(k) for k in ("id", "attempts", "missing", "questions", "error")},
                         {"id": req_id, "attempts": 1, "missing": [], "questions": None, "error": None})
        self.assertIn(f"SafeFly draft SF-1001 saved for AKS rollout run {rid}", history(st))
        self.assertIn(f"<li>Submit the SafeFly draft <a href=\"{sf['url']}\">SafeFly SF-1001</a> for this run. SafeFly "
                      "doesn't gate the EV2 approval.</li>", self.canary_steps(d))

    def test_without_safefly_ids_the_email_points_to_the_skill(self):
        api = FakeSafeFlyApi(questions=self.FORM)
        d = self.queue_rollout(api, configured=False)
        self.assertIn("SafeFly draft skipped: not configured", history(d.st()))
        steps = self.canary_steps(d)
        self.assertIn(f"skill for AKS extension rollout (1196) run {d.aks['id']} (no draft was created: SafeFly "
                      "drafting isn't configured (safefly.serviceId and changeTypeId in "
                      "tools/release-train/config.json)).", steps)
        self.assertEqual(api.saves, [])


if __name__ == "__main__":
    unittest.main()
