"""End-to-end tests of the conductor against the simulated GitHub repository and ADO project in tests/fakes.py.

Every tick builds a fresh Train from the issues and runs it once, like the scheduled pipeline does every 15 minutes.
"""
from __future__ import annotations

import hashlib
import html
import json
import re
import unittest
from datetime import timedelta
from unittest import mock

from release_train import cycle, machine, memdsd, releasenotes
from release_train import github as github_mod
from release_train import state as state_mod
from release_train.ado import Ado
from release_train.guard import Guard
from release_train.net import HttpError
from release_train.safefly import SafeFly
from release_train.tz import fmt_pt, iso, parse_iso
from tests.fakes import (BOT, ISSUE_BODY_LIMIT, NOTES_PATH, VERSION_PATH, FakeAdo, FakeSafeFlyApi, Timeline, World,
                         release_section, unified_patch)
from tests.test_core import FakeClock, load_cfg, utc
from tests.test_memdsd import CURRENT, pin_files

CY, NEXT_CY = "2027-01-12", "2027-01-26"
START = utc(2027, 1, 5, 13, 45)  # go-live: Tue, 15 minutes before the first cycle's prep (06:00 PST)
PREFIX = "[prometheus-collector release"
STOP_LABEL, GATING_LABEL = "release-train-stopped", "release-gating"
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

    def candidate(self, phase: str | None = "RELEASE_HOLD", config_result: str = "succeeded") -> "Drive":
        """The bump merge's 440 build deploys to the dev clusters; 979 and the dev validation pass (Fri night PT).
        With phase=None it stops before the tick that reads the dev verdict; with config_result="failed" it stops
        in CONFIG_TESTS once the failed 979 run was read."""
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
        w.ado.complete(config["id"], result=config_result)
        self.later(minutes=15)
        if config_result == "failed":
            self.test.assertEqual(self.tick().get("phase"), "CONFIG_TESTS")
            return self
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

    def prod_validated(self, at=(2027, 1, 12, 16, 30)) -> "Drive":
        """978 completes; after the soak (Tue 16:30 UTC unless `at` says otherwise) the prod validation runs and
        passes."""
        w = self.w
        tl = Timeline()
        tl.stage("Deploy_to_Prod_Clusters", start=w.now - timedelta(hours=1), finish=w.now - timedelta(minutes=35))
        tl.stage("Push_Images", start=w.now - timedelta(hours=1), finish=w.now)
        w.ado.set_timeline(self.rel["id"], tl)
        w.ado.complete(self.rel["id"])
        self.at(*at)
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
    def test_go_live_creates_the_control_issue(self):
        d = Drive(self).go_live()
        w = d.w
        issue = w.control_issue()
        self.assertEqual(issue["title"], "Release train control")
        self.assertEqual(labels(issue), {"release-train"})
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
        writes = [c for c in w.gh.calls if c[0] != "GET"]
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

    def test_state_in_issues_the_train_didnt_open_is_ignored(self):
        # Triage access is enough to label an issue `release-train`; its state block must never drive the train. The
        # train lists only the issues it opened, and still checks each one's author in case a listing isn't filtered.
        for filtered in (True, False):
            with self.subTest(creator_filter=filtered):
                w = World(utc(2027, 1, 11, 6, 0))  # the first cycle's release slot
                w.gh.creator_filter = filtered
                sha = "0badc0de" * 5
                build = w.ado.add_build(440, number=HOTFIX_TAG, sha=sha, status="completed", result="succeeded")
                cycle = {"schemaVersion": 1, "cycle": CY, "phase": "RELEASE_HOLD", "version": "7.7.0", "frozen": True,
                         "candidate": {"buildId": build["id"], "tag": HOTFIX_TAG, "sha": sha},
                         "runs": [], "sent": {}, "history": []}
                bodies = {"control": state_mod.render("x", {"schemaVersion": 1, "control": True}),
                          "cycle": state_mod.render("x", cycle)}
                label = w.cfg["labels"]["train"]
                forged = {w.gh.add_issue(f"Release train {key}", body, labels=[label], user="mallory"): body
                          for key, body in bodies.items()}
                errors = w.tick()
                self.assertIsNone(w.ado.last(978), "978 was queued from state in an issue the train didn't open")
                self.assertEqual(errors, 0)
                self.assertGreater(w.control_issue()["number"], max(forged), "the train opens its own control issue")
                self.assertIsNone(w.cycle_issue(CY))
                for n, body in forged.items():
                    item = w.gh.items[n]
                    self.assertEqual((item["state"], item["body"], w.bot_comments(n)), ("open", body, []))
                    warn = (f"WARN: #{n} has a release-train state block, but the train didn't open it (@mallory did); "
                            "ignored")
                    self.assertEqual(warn in w.logs, not filtered)
                self.assertEqual(w.emails, [])

    def test_newer_issues_others_label_dont_hide_the_trains_own(self):
        """However many `release-train` issues others open, the train still finds its control and tracking issues: the
        stop holds, and no new control issue starts its state again."""
        d = Drive(self).go_live().prep()
        w = d.w
        label = w.cfg["labels"]["train"]
        d.comment("/release stop investigating a regression")
        d.later(minutes=15)
        d.tick()
        keys = ("source", "by", "reason", "url")
        rec = {k: w.control_state()["stopped"].get(k) for k in keys}
        before = [i["number"] for i in w.train_issues(state="all")]
        self.assertEqual(before, sorted([d.control_n(), int(w.cycle_issue(CY)["number"])]))
        others = [w.gh.add_issue(f"Question {i}", labels=[label], user="carol") for i in range(500)]
        d.new_subjects()
        d.at(2027, 1, 7, 21, 0)  # the final reminder
        d.tick()
        self.assertEqual([i["number"] for i in w.train_issues(state="all")], before)
        self.assertEqual({k: w.control_state()["stopped"].get(k) for k in keys}, rec)
        self.assertEqual(d.new_subjects(), [])
        for n in others:
            self.assertEqual((w.gh.items[n]["state"], labels(w.gh.items[n]), w.bot_comments(n)), ("open", {label}, []))

    def test_as_many_issues_of_its_own_as_it_reads_stop_the_tick_before_any_write(self):
        """One of the train's own issues beyond the listing could hold its control or cycle state: the tick stops
        before it writes anything, instead of starting that state again."""
        for state, count in (("open", 500), ("closed", 300)):
            with self.subTest(state=state):
                d = Drive(self).go_live()
                w = d.w
                label = w.cfg["labels"]["train"]
                for i in range(count):
                    n = w.gh.add_issue(f"Old note {i}", labels=[label], user=BOT, user_type="Bot")
                    if state == "closed":
                        w.gh._patch_issue(w.gh.items[n], {"state": "closed"})
                d.later(minutes=15)  # the first cycle's prep
                calls, items, emails = len(w.gh.calls), len(w.gh.items), len(w.emails)
                with self.assertRaises(github_mod.IncompleteListing) as caught:
                    w.tick()
                window = " updated in the last 30 days" if state == "closed" else ""
                self.assertIn(f"the train opened {count} or more {state} `{label}` issues{window}, as many as it reads",
                              str(caught.exception))
                self.assertEqual([c for c in w.gh.calls[calls:] if c[0] != "GET"], [])
                self.assertEqual((len(w.gh.items), len(w.emails), w.ado.queued), (items, emails, []))


def runs_outside_the_train(test: unittest.TestCase, pipelines: tuple, noted: int, new: int,
                           result: str = "succeeded") -> tuple:
    """A train live for a month, on the Monday before its first cycle (so no cycle is open). Its control state holds
    `noted` records of runs queued outside the train over the last 20 days, as the scan writes them, and `new` more
    such runs were queued in the last day. Every run completed with `result` and is pinned to an older release's
    build. Returns (world, the noted runs' keys, the new runs' keys); the next tick is due."""
    w = World(utc(2027, 1, 4, 18, 0))
    test.assertEqual(w.tick(), 0)
    st = w.control_state()
    st["since"] = iso(w.now - timedelta(days=30))  # the scan reads back its whole 21-day window
    old = w.ado.add_build(440, number=OLD_TAG, status="completed", queued=w.now - timedelta(days=25))

    def add(i: int, queued) -> tuple:
        pid = pipelines[i % len(pipelines)]
        b = w.ado.add_build(pid, status="completed", result=result, queued=queued, pin=old["id"])
        return f"{pid}:{b['id']}", b

    foreign, noted_keys = st.setdefault("foreign", {}), []
    for i in range(noted):
        key, b = add(i, w.now - timedelta(days=20) + timedelta(minutes=72 * i))
        foreign[key] = {"action": "noted", "version": "7.6.0", "tag": OLD_TAG,
                        "at": iso(parse_iso(b["queueTime"]) + timedelta(minutes=10)), "queuedAt": b["queueTime"],
                        "pipelineId": b["definition"]["id"], "runId": b["id"], "pinned": old["id"]}
        if result != "succeeded":
            foreign[key]["endedBadly"] = True
        noted_keys.append(key)
    body = state_mod.render(state_mod.control_markdown(st), st, max_chars=10 ** 7)
    test.assertLessEqual(len(body), w.cfg["limits"]["issueBodyMaxChars"])
    w.control_issue()["body"] = body
    w.advance(hours=1)
    new_keys = [add(i, w.now - timedelta(hours=20) + timedelta(minutes=20 * i))[0] for i in range(new)]
    return w, noted_keys, new_keys


class ControlStateSizeTest(unittest.TestCase):
    """GitHub rejects an issue body over its limit, and then nothing the tick recorded is saved. The control state
    grows with every run queued outside the train, so a save first cuts it to machine.CONTROL_FILL of the limit."""

    def test_a_control_state_over_the_limit_drops_the_oldest_run_records(self):
        w, noted, new = runs_outside_the_train(self, (1196, 1205), 300, 60)
        limit = w.cfg["limits"]["issueBodyMaxChars"]
        seeded = w.control_state()["foreign"]
        mark = len(w.logs)
        self.assertEqual(w.tick(), 1)
        logs = w.logs[mark:]
        self.assertEqual(len([line for line in logs if "queued outside the train: noted" in line]), len(new))
        body = w.control_issue()["body"]
        self.assertLessEqual(len(body), limit)
        self.assertAlmostEqual(len(body), int(limit * machine.CONTROL_FILL), delta=1000)
        st = state_mod.extract(body)
        self.assertEqual([k for k in new if k not in st["foreign"]], [])
        dropped = [k for k in noted if k not in st["foreign"]]
        kept = [k for k in noted if k in st["foreign"]]
        self.assertTrue(dropped and kept)
        self.assertLessEqual(max(seeded[k]["at"] for k in dropped), min(seeded[k]["at"] for k in kept))
        self.assertEqual({k: st["activeRuns"].get(k) for k in dropped}, {k: {"at": seeded[k]["at"]} for k in dropped})
        self.assertEqual(list(st["errors"].values()), [{"count": 1, "first": iso(w.now), "last": iso(w.now),
                                                        "where": machine.SHED_WHERE, "class": "StateTooLarge"}])
        (line,) = [line for line in logs if line.startswith(f"ERROR in {machine.SHED_WHERE}:")]
        m = re.match(rf"ERROR in {machine.SHED_WHERE}: StateTooLarge: the control state needed (\d+) characters, "
                     rf"over the {limit} allowed: dropped (\d+) run records\n", line)
        self.assertIsNotNone(m, line)
        self.assertGreater(int(m.group(1)), ISSUE_BODY_LIMIT, "GitHub would have rejected the whole state")
        self.assertEqual(int(m.group(2)), len(dropped))
        self.assertEqual(w.subjects("ERROR"), [], "a cut emails only when it recurs on the next tick")
        # The dropped runs stay known: the next tick doesn't record them again, so it has nothing to save.
        w.advance(minutes=15)
        mark = len(w.logs)
        self.assertEqual(w.tick(), 0)
        self.assertEqual([line for line in w.logs[mark:] if "queued outside the train" in line], [])
        self.assertEqual(w.control_issue()["body"], body)

    def test_the_cut_goes_tier_by_tier_and_the_oldest_first(self):
        w = World(utc(2027, 1, 4, 18, 0))
        train, now, cand = w.train(), w.now, 4242

        def ago(**delta) -> str:
            return iso(now - timedelta(**delta))

        def run(pid, rid, action, at, version="7.6.0", pinned=4100, queued=None, **extra) -> tuple:
            rec = {"action": action, "version": version, "tag": OLD_TAG if version else None, "at": at,
                   "queuedAt": queued or at, "pipelineId": pid, "runId": rid, "pinned": pinned, **extra}
            return f"{pid}:{rid}", rec

        own = machine._error_key(machine.SHED_WHERE, state_mod.StateTooLarge(""))
        tier1 = dict([run(1196, 7001, "noted", ago(days=3)),
                      run(1196, 7002, "held", ago(days=3, hours=1)),  # held and adopted for a closed cycle
                      run(1205, 7003, "adopted", ago(days=3, hours=2)),
                      run(978, 7004, "paused", ago(days=3, hours=3), version=None),
                      run(978, 7005, "seen-while-stopped", ago(days=3, hours=4), version=None)])
        failed_before = dict(run(978, 7010 + i, "noted", ago(days=24, hours=i), queued=ago(days=25, hours=i),
                                 endedBadly=True) for i in range(5))
        tier4 = dict(run((978, 978, 1196)[i % 3], 7100 + i, ("paused", "seen-while-stopped", "adopted")[i % 3],
                         ago(hours=300 - i), pinned=(4100, 4100, cand)[i % 3]) for i in range(300))
        protected = dict([run(1196, 7500, "held", ago(days=1), pinned=cand),
                          run(978, 7501, "noted", ago(days=4), queued=ago(days=5), endedBadly=True)])
        live = {"1196:7500": {"at": protected["1196:7500"]["at"]}}  # the held run is still in progress
        tier5 = {f"1205:{7600 + i}": {"at": ago(days=2, minutes=i)} for i in range(50)}
        emails = {f"candidate:done:{4000 + i}": {"count": 1, "lastSent": ago(hours=i + 1)} for i in range(5)}
        errors = {hashlib.sha1(str(i).encode()).hexdigest()[:12]: {
            "count": 1, "first": ago(hours=2), "last": ago(hours=2), "where": "list Release (978) runs",
            "class": "HttpError"} for i in range(5)}
        fixed = {"pendingCommands": [9001, 9002], "processedComments": list(range(8000, 8050)),
                 "approvals": {"978:7500:Deploy_to_Prod_Clusters:env:1": {
                     "pipeline": 978, "run": 7500, "since": ago(hours=5), "cycle": CY, "firstSentAt": ago(hours=5)}},
                 "stopped": {"since": ago(days=1), "by": "a maintainer", "reason": "an emergency release"}}
        train.gstate = json.loads(json.dumps(dict(
            fixed, schemaVersion=1, control=True, since=ago(days=30), lastTickAt=ago(minutes=30),
            foreign={**tier1, **failed_before, **tier4, **protected},
            activeRuns={**{k: {"at": rec["at"]} for k, rec in failed_before.items()}, **tier5, **live},
            emails={**emails, f"error:{own}": {"count": 1, "lastSent": ago(hours=1)}},
            errors={**errors, own: {"count": 1, "first": ago(hours=1), "last": ago(hours=1),
                                    "where": machine.SHED_WHERE, "class": "StateTooLarge"}})))
        with mock.patch.object(machine.Train, "_open_candidates", return_value={cand}):
            target = train._control_chars() // 2
            dropped = train._shed_control(target)
        g = train.gstate
        self.assertLessEqual(train._control_chars(), target)
        gone4 = [k for k in tier4 if k not in g["foreign"]]
        kept4 = [k for k in tier4 if k in g["foreign"]]
        self.assertTrue(gone4 and kept4)
        self.assertLessEqual(max(tier4[k]["at"] for k in gone4), min(tier4[k]["at"] for k in kept4))
        self.assertEqual(dropped, {"run records": len(tier1) + len(failed_before) + len(gone4),
                                   "email records": len(emails), "error records": len(errors)})
        self.assertEqual(list(dropped), ["run records", "email records", "error records"])
        self.assertEqual(g["foreign"], {**{k: tier4[k] for k in kept4}, **protected})
        self.assertEqual(g["activeRuns"], {**{k: {"at": rec["at"]} for k, rec in tier1.items()},
                                           **{k: {"at": tier4[k]["at"]} for k in gone4}, **tier5, **live})
        self.assertEqual((list(g["emails"]), list(g["errors"])), ([f"error:{own}"], [own]))
        self.assertEqual({k: g[k] for k in fixed}, fixed)
        # A cut that can't reach its target drops everything it may: what's left may never be dropped.
        with mock.patch.object(machine.Train, "_open_candidates", return_value={cand}):
            rest = train._shed_control(0)
        self.assertEqual(list(rest.items()), [("run records", len(kept4)),
                                              ("known-run entries", len(tier1) + len(tier4) + len(tier5))])
        self.assertEqual((g["foreign"], g["activeRuns"]), (protected, live))
        self.assertEqual((list(g["emails"]), list(g["errors"])), ([f"error:{own}"], [own]))
        self.assertEqual({k: g[k] for k in fixed}, fixed)

    def test_a_control_state_that_cant_be_cut_to_fit_isnt_saved(self):
        # Failed release runs queued within the scan window stay: a rerun of a stage of one must still be classified.
        w, _, _ = runs_outside_the_train(self, (978,), 280, 60, result="failed")
        limit = w.cfg["limits"]["issueBodyMaxChars"]
        issue = w.control_issue()
        body = issue["body"]
        mark = len(w.logs)
        w.gh.calls.clear()
        self.assertEqual(w.tick(), 2)
        self.assertTrue(w.last_train.control_unsaved)
        self.assertEqual(w.gh.called("PATCH", rf"/issues/{issue['number']}$"), [])
        self.assertEqual(w.control_issue()["body"], body)
        logs = w.logs[mark:]
        self.assertEqual(len([line for line in logs if "queued outside the train: noted" in line]), 60)
        self.assertTrue(any(re.match(rf"ERROR in {machine.SHED_WHERE}: StateTooLarge: the control state needed \d+ "
                                     rf"characters, over the {limit} allowed: dropped nothing\n", line)
                            for line in logs), logs)
        self.assertTrue(any(line.startswith(f"ERROR in save: StateTooLarge: the state block alone needs ")
                            for line in logs), logs)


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

    def test_the_stop_label_on_an_issue_the_train_didnt_open_is_ignored(self):
        # Triage access is enough to put both labels on any issue: only the train's own issues stop it, and the train
        # writes nothing to the other one.
        d = Drive(self).go_live().prep().cutoff().bump().merge_bump().candidate()
        w = d.w
        n, train_label = d.control_n(), w.cfg["labels"]["train"]
        other = w.gh.add_issue("Release train question", labels=[train_label, STOP_LABEL], user="carol")
        d.new_subjects()
        d.at(2027, 1, 11, 6, 0)  # the 978 slot
        self.assertEqual(d.tick().get("phase"), "RELEASE")
        self.assertIsNotNone(w.ado.last(978), "the stop label on an issue the train didn't open stopped the train")
        self.assertNotIn("stopped", w.control_state())
        self.assertNotIn(STOP_LABEL, labels(w.gh.items[n]))
        item = w.gh.items[other]
        self.assertEqual((item["state"], labels(item), w.bot_comments(other)), ("open", {train_label, STOP_LABEL}, []))
        self.assertEqual([s for s in d.new_subjects() if "STOPPED" in s], [])
        self.assertIn(f"WARN: #{other} has the `{STOP_LABEL}` label, but the train didn't open it (@carol did); "
                      "ignored", w.logs)

    def stop_label_flood(self, d: Drive) -> list:
        """100 issues carol opened, each labelled `release-train` and `release-train-stopped`: newer than the train's
        own, they fill the one page of the stop label listing."""
        train_label = d.w.cfg["labels"]["train"]
        return [d.w.gh.add_issue(f"Question {i}", labels=[train_label, STOP_LABEL], user="carol") for i in range(100)]

    def assert_untouched(self, w: World, issues: list, labelled: bool = True):
        want = {w.cfg["labels"]["train"], STOP_LABEL} if labelled else {w.cfg["labels"]["train"]}
        for n in issues:
            self.assertEqual((w.gh.items[n]["state"], labels(w.gh.items[n]), w.bot_comments(n)), ("open", want, []))

    def test_a_full_page_of_issues_with_the_stop_label_blocks_every_change(self):
        """The train's own labelled issue could be beyond the one page the stop label listing reads: nothing changes,
        and the train stops once the other issues lose the label."""
        d = Drive(self).go_live().prep().cutoff().bump().merge_bump().candidate()
        w = d.w
        n, cycle_n = d.control_n(), int(w.cycle_issue(CY)["number"])
        w.gh.human_label(cycle_n, STOP_LABEL, login="bob")
        d.later(minutes=1)
        others = self.stop_label_flood(d)
        d.new_subjects()
        d.at(2027, 1, 11, 6, 0)  # the 978 slot
        for _ in range(2):
            self.assertGreaterEqual(w.tick(), 1)
            d.later(minutes=15)
        self.assertIsNone(w.ado.last(978), "978 was queued while the stop label couldn't be read in full")
        self.assertNotIn("stopped", w.control_state())
        self.assertEqual((STOP_LABEL in labels(w.gh.items[n]), STOP_LABEL in labels(w.gh.items[cycle_n])),
                         (False, True))
        self.assert_untouched(w, others)
        self.assertEqual(sorted(d.new_subjects()), [f"{PREFIX}] ERROR: conductor error in stop check",
                                                    f"{PREFIX}] ERROR: conductor error in stop label check"])
        self.assertTrue(any("100 or more open issues carry both the `release-train` and the `release-train-stopped` "
                            "label" in line for line in w.logs))

        for other in others:
            w.gh.human_label(other, STOP_LABEL, login="carol", remove=True)
        d.tick()
        self.assertIsNone(w.ado.last(978))
        self.assertEqual(w.control_state()["stopped"]["by"], "@bob")
        self.assertEqual((STOP_LABEL in labels(w.gh.items[n]), STOP_LABEL in labels(w.gh.items[cycle_n])),
                         (True, False))
        self.assertEqual(d.new_subjects(), [f"{PREFIX}] STOPPED: release train stopped by @bob"])
        self.assert_untouched(w, others, labelled=False)

    def test_a_resume_waits_while_the_stop_label_cant_be_read_in_full(self):
        d = Drive(self).go_live().prep().cutoff().bump().merge_bump().candidate()
        w = d.w
        n = d.control_n()
        w.gh.human_label(n, STOP_LABEL, login="bob")
        d.later(minutes=15)
        d.tick()
        self.assertEqual(w.control_state()["stopped"]["by"], "@bob")
        others = self.stop_label_flood(d)
        d.later(minutes=1)
        resume = d.comment("/release resume")
        d.new_subjects()
        d.later(minutes=15)
        self.assertGreaterEqual(w.tick(), 1)
        self.assertEqual(w.control_state()["stopped"]["by"], "@bob")
        self.assertIn(STOP_LABEL, labels(w.gh.items[n]))
        self.assertEqual(w.control_state().get("pendingCommands"), [resume["id"]])
        self.assertEqual([c for c in w.bot_comments(n) if c.startswith("> /release resume")], [])
        self.assertIn(f"`/release resume` (comment {resume['id']}) is retried on the next tick: a GitHub listing it "
                      "needs couldn't be read in full", w.logs)
        self.assert_untouched(w, others)

        for other in others:
            w.gh.human_label(other, STOP_LABEL, login="carol", remove=True)
        d.later(minutes=15)
        d.tick()
        self.assertNotIn("stopped", w.control_state())
        self.assertNotIn(STOP_LABEL, labels(w.gh.items[n]))
        self.assertIsNone(w.control_state().get("pendingCommands"))
        self.assertIn(f"{PREFIX}] RESUMED: release train resumed by @alice", d.new_subjects())
        self.assert_untouched(w, others, labelled=False)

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
                moves = w.gh.called("PATCH" if earlier else "POST", r"/git/refs")
                self.assertEqual(len(moves), 1)
                if earlier:
                    self.assertIs(moves[0][3]["force"], False, "the train never force-moves a branch")

    def test_a_stop_label_added_after_a_resume_stops_the_train_in_the_same_tick(self):
        d = Drive(self).go_live().prep().cutoff().bump().merge_bump().candidate()
        w = d.w
        n = d.control_n()
        d.comment("/release stop hold the release")
        d.later(minutes=15)
        d.tick()
        d.at(2027, 1, 11, 6, 0)  # the 978 slot
        d.comment("/release resume")
        real = w.gh.request

        def request(method, url, *args, **kwargs):
            out = real(method, url, *args, **kwargs)
            # bob stops the train again right after the conductor confirms the resume.
            if method == "POST" and url.endswith(f"/issues/{n}/comments") and "Release train resumed" in str(args):
                w.gh.human_label(n, STOP_LABEL, login="bob")
            return out

        w.gh.request = request
        d.new_subjects()
        try:
            d.tick()
        finally:
            del w.gh.request
        self.assertIsNone(w.ado.last(978), "978 was queued after the stop label was added")
        self.assertEqual(w.control_state()["stopped"]["by"], "@bob")
        self.assertEqual(d.new_subjects(), [f"{PREFIX}] RESUMED: release train resumed by @alice",
                                            f"{PREFIX}] STOPPED: release train stopped by @bob"])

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

    def busy(self, count: int, spacing: int) -> Drive:
        """At the 978 slot, with `count` unrelated comments `spacing` seconds apart before alice's stop."""
        d = Drive(self).go_live().prep().cutoff().bump().merge_bump().candidate()
        w = d.w
        other = w.gh.add_issue("Unrelated discussion", user="carol")
        for i in range(count):
            d.later(seconds=spacing)
            w.gh.add_comment(other, f"note {i}", login="carol")
        d.later(seconds=spacing)
        d.comment("/release stop hold the release")
        d.new_subjects()
        d.at(2027, 1, 11, 6, 0)  # the 978 slot
        return d

    def test_a_stop_behind_thousands_of_other_comments_still_stops_the_train(self):
        """The commands and the stop check each read at most 1,000 comments: the stop came after both."""
        d = self.busy(2100, 1)
        w = d.w
        d.tick()
        self.assertIsNone(w.ado.last(978), "978 was queued after the stop")
        self.assertEqual(w.control_state()["stopped"]["by"], "@alice")
        self.assertEqual(d.new_subjects(), [f"{PREFIX}] STOPPED: release train stopped by @alice"])

    def test_a_comment_listing_that_doesnt_end_blocks_every_change_until_later_ticks_read_the_rest(self):
        d = self.busy(1000, 10)
        w = d.w
        cursors = []
        with mock.patch.object(github_mod, "MAX_COMMENT_REQUESTS", 2):
            for _ in range(12):
                w.tick()
                self.assertIsNone(w.ado.last(978), "978 was queued before every comment was read")
                if w.control_state().get("stopped"):
                    break
                cursors.append(w.control_state()["lastCommentAt"])
                d.later(minutes=15)
        self.assertEqual(w.control_state()["stopped"]["by"], "@alice")
        self.assertGreater(len(cursors), 1)
        self.assertEqual(cursors, sorted(set(cursors)), "each tick moves the comment cursor on")
        self.assertTrue(any(line.startswith("WARN: the comment listing didn't end within 2 requests")
                            for line in w.logs))
        self.assertEqual(d.new_subjects(), [f"{PREFIX}] ERROR: conductor error in stop check",
                                            f"{PREFIX}] STOPPED: release train stopped by @alice"])

    def test_a_stop_that_cant_be_authorized_blocks_every_change_until_it_is_handled(self):
        """A later comment moves the cursor past the stop: neither the stop check nor the next tick may lose it."""
        d = Drive(self).go_live().prep().cutoff().bump().merge_bump().candidate()
        w = d.w
        d.later(minutes=5)
        d.comment("/release stop hold the release")
        w.gh.fail("GET", r"/collaborators/alice/permission$", 502, times=1000)
        d.later(minutes=20)
        d.comment("Unrelated: the dashboards look fine.", login="carol")
        d.new_subjects()
        d.at(2027, 1, 11, 6, 0)  # the 978 slot
        for _ in range(2):
            self.assertGreaterEqual(w.tick(), 1)
            d.later(minutes=15)
        self.assertIsNone(w.ado.last(978), "978 was queued while a stop couldn't be authorized")
        self.assertNotIn("stopped", w.control_state())
        self.assertEqual(w.bot_comments(d.control_n()), [], "the stop is answered once it's handled")
        self.assertEqual(sorted(d.new_subjects()), [f"{PREFIX}] ERROR: conductor error in command permission check",
                                                    f"{PREFIX}] ERROR: conductor error in stop check"])
        w.gh._faults.clear()
        d.tick()
        self.assertEqual(w.control_state()["stopped"]["by"], "@alice")
        self.assertEqual(d.new_subjects(), [f"{PREFIX}] STOPPED: release train stopped by @alice"])
        self.assertIsNone(w.ado.last(978))

    def test_a_resume_waits_for_an_earlier_stop_that_cant_be_handled_yet(self):
        d = Drive(self).go_live().prep()
        w = d.w
        n = d.control_n()
        d.comment("/release stop hold on")
        d.later(minutes=1)
        d.comment("/release resume", login="bob")
        w.gh.fail("GET", r"/collaborators/alice/permission$", 502, times=1000)
        d.later(minutes=15)
        self.assertGreaterEqual(w.tick(), 1)
        self.assertEqual(w.bot_comments(n), [], "bob's resume ran before alice's stop")
        w.gh._faults.clear()
        d.later(minutes=15)
        d.tick()
        self.assertNotIn("stopped", w.control_state())
        stop, resume = w.bot_comments(n)
        self.assertTrue(stop.startswith("> /release stop hold on\n\n@alice: Stopping the release train"), stop)
        self.assertEqual(resume, f"> /release resume\n\n@bob: Cancelled the stop @{ZWSP}alice requested earlier in "
                                 "this tick: the train keeps running.")

    def test_a_command_that_cant_be_handled_for_a_day_is_dropped_with_a_reply(self):
        d = Drive(self).go_live().prep()
        w = d.w
        cycle_n = int(w.cycle_issue(CY)["number"])
        before = len(w.bot_comments(cycle_n))
        retry = d.comment("/release retry", n=cycle_n, login="bob")
        w.gh.fail("GET", r"/collaborators/bob/permission$", 502, times=1000)
        d.later(minutes=15)
        self.assertGreaterEqual(w.tick(), 1)
        self.assertEqual(len(w.bot_comments(cycle_n)), before, "the command is retried, not answered yet")
        d.later(hours=24)
        self.assertGreaterEqual(w.tick(), 1)
        self.assertEqual(w.bot_comments(cycle_n)[before:], [
            "> /release retry\n\n@bob: This command is more than a day old and still couldn't be handled: the "
            "permission check failed (HTTP 502). The train stopped retrying it; comment it again if it's still "
            "needed."])
        self.assertIn((retry["id"], "confused"), w.gh.reactions)
        w.gh._faults.clear()
        d.later(minutes=15)
        d.tick()
        self.assertEqual(len(w.bot_comments(cycle_n)), before + 1)

    def test_a_command_whose_read_fails_is_retried_instead_of_answered_with_an_internal_error(self):
        d = Drive(self).go_live().prep().cutoff()
        w = d.w
        n = int(w.cycle_issue(CY)["number"])
        before = len(w.bot_comments(n))
        d.comment("/release restart", n=n)
        w.gh.fail("GET", rf"/contents/{VERSION_PATH}$", 503)
        d.later(minutes=15)
        self.assertGreaterEqual(w.tick(), 1)
        self.assertEqual(len(w.bot_comments(n)), before, "the command is retried, not answered")
        d.later(minutes=15)
        d.tick()
        self.assertEqual(w.bot_comments(n)[before:], [
            f"> /release restart\n\n@alice: Restarted as v7.7.0 ({VERSION_PATH} on main is 7.6.0). The gate is checked "
            "on the next tick, without the no-op check; then the train opens the version bump PR."])
        self.assertEqual(d.st()["restarts"], 1)

    def test_a_skip_applies_on_its_tick_even_when_the_version_bump_pr_cant_be_closed(self):
        d = Drive(self).go_live().prep().cutoff().bump()
        w, pr = d.w, d.bump_pr
        n = int(w.cycle_issue(CY)["number"])
        w.gh.approve(pr)  # approved and green: the train would merge it on this tick if the skip waited for a retry
        d.comment("/release skip", n=n)
        w.gh.fail("PATCH", rf"/pulls/{pr}$", 503)
        d.later(minutes=15)
        self.assertEqual(d.tick()["phase"], "SKIPPED")
        self.assertEqual(w.bot_comments(n)[-1], (
            "> /release skip\n\n@alice: Skipped. The train stops working on this cycle and stops the approval "
            f"reminders for its runs; the next cycle starts on schedule. Closing PR #{pr} failed (HTTP 503); close it "
            "by hand if it's still open."))
        d.later(minutes=15)
        d.tick()
        self.assertEqual(w.gh.called("PUT", rf"/pulls/{pr}/merge$"), [])
        self.assertEqual((w.gh.items[pr]["state"], w.gh.pulls[pr]["merged"]), ("open", False))

    def test_a_skip_that_waits_for_the_stop_state_doesnt_hold_the_comment_cursor_back(self):
        """Closing the bump PR waits until the stop state can be read, which takes several ticks of reading the
        comments: the skip is kept by ID while the cursor moves on, so alice's later stop is found."""
        d = Drive(self).go_live().prep().cutoff().bump()
        w, pr = d.w, d.bump_pr
        n = int(w.cycle_issue(CY)["number"])
        w.gh.approve(pr)  # approved and green: the train would merge it on any tick whose writes went ahead
        skip = d.comment("/release skip", n=n)
        other = w.gh.add_issue("Unrelated discussion", user="carol")
        for i in range(1000):
            d.later(seconds=10)
            w.gh.add_comment(other, f"note {i}", login="carol")
        d.later(seconds=10)
        d.comment("/release stop hold the release")
        d.new_subjects()
        cursors = []
        with mock.patch.object(github_mod, "MAX_COMMENT_REQUESTS", 2):
            for _ in range(12):
                w.tick()
                self.assertEqual(w.gh.called("PUT", rf"/pulls/{pr}/merge$"), [])
                if w.control_state().get("stopped"):
                    break
                cursors.append(w.control_state()["lastCommentAt"])
                d.later(minutes=15)
        self.assertEqual(w.control_state()["stopped"]["by"], "@alice")
        self.assertGreater(len(cursors), 1)
        self.assertEqual(cursors, sorted(set(cursors)), "each tick moves the comment cursor on")
        self.assertNotIn("pendingCommands", w.control_state())
        self.assertEqual(d.phase(), "SKIPPED")
        self.assertEqual([c for c in w.bot_comments(n) if c.startswith("> /release skip")], [
            "> /release skip\n\n@alice: Skipped. The train stops working on this cycle and stops the approval "
            f"reminders for its runs; the next cycle starts on schedule. PR #{pr} stays open because the train is "
            "stopped; close it by hand."])
        self.assertIn((skip["id"], "+1"), w.gh.reactions)
        self.assertEqual((w.gh.items[pr]["state"], w.gh.pulls[pr]["merged"]), ("open", False))

    def test_a_pending_command_whose_comment_was_deleted_or_edited_is_dropped_quietly(self):
        d = Drive(self).go_live().prep()
        w = d.w
        n = int(w.cycle_issue(CY)["number"])
        before = len(w.bot_comments(n))
        retry = d.comment("/release retry", n=n, login="bob")
        restart = d.comment("/release restart", n=n, login="bob")
        w.gh.fail("GET", r"/collaborators/bob/permission$", 502, times=1000)
        d.later(minutes=15)
        self.assertGreaterEqual(w.tick(), 1)
        self.assertEqual(w.control_state()["pendingCommands"], [retry["id"], restart["id"]])
        del w.gh.comments[retry["id"]]
        w.gh.comments[restart["id"]].update(body="Never mind, the restart isn't needed.", updated_at=w.gh.now())
        w.gh._faults.clear()
        d.later(minutes=15)
        d.tick()
        self.assertEqual(len(w.bot_comments(n)), before)
        self.assertEqual([r for r in w.gh.reactions if r[0] in (retry["id"], restart["id"])], [])
        self.assertNotIn("pendingCommands", w.control_state())
        for cid in (retry["id"], restart["id"]):
            self.assertIn(f"comment {cid} no longer holds a pending `/release` command: dropped", w.logs)

    def test_a_pending_stop_whose_comment_cant_be_read_blocks_every_change_until_it_can(self):
        d = Drive(self).go_live().prep().cutoff().bump().merge_bump().candidate()
        w = d.w
        stop = d.comment("/release stop hold the release")
        w.gh.fail("GET", r"/collaborators/alice/permission$", 502, times=1000)
        d.later(minutes=20)
        d.comment("Unrelated: the dashboards look fine.", login="carol")  # the cursor moves past the stop
        d.later(minutes=15)
        self.assertGreaterEqual(w.tick(), 1)
        self.assertEqual(w.control_state()["pendingCommands"], [stop["id"]])
        w.gh._faults.clear()
        w.gh.fail("GET", rf"/issues/comments/{stop['id']}$", 500, times=1000)
        mark = len(w.logs)
        d.at(2027, 1, 11, 6, 0)  # the 978 slot
        self.assertGreaterEqual(w.tick(), 1)
        self.assertIsNone(w.ado.last(978), "978 was queued while a pending command couldn't be read")
        self.assertNotIn("stopped", w.control_state())
        self.assertEqual(sorted({line.split(":")[0] for line in w.logs[mark:] if line.startswith("ERROR in ")}),
                         ["ERROR in pending command read", "ERROR in stop check"])
        w.gh._faults.clear()
        d.later(minutes=15)
        d.tick()
        self.assertEqual(w.control_state()["stopped"]["by"], "@alice")
        self.assertIsNone(w.ado.last(978))

    def test_an_old_comment_edited_into_a_stop_neither_stops_the_train_nor_blocks_it(self):
        """An edit lists a comment again, but one posted more than a week before the comment cursor isn't a command.
        The stop check ignores it like the command processing does, instead of blocking every write unanswered."""
        d = Drive(self, start=utc(2026, 12, 28, 18, 0)).go_live()
        w = d.w
        note = d.comment("Thanks, the control issue looks good.")
        d.later(minutes=15)
        d.tick()
        d.at(2027, 1, 5, 13, 30)
        d.comment("Unrelated: the dashboards look fine.", login="carol")  # moves the comment cursor a week on
        d.later(minutes=15)
        d.tick()
        w.gh.comments[note["id"]].update(body="/release stop hold the first cycle", updated_at=w.gh.now())
        d.prep()
        d.later(minutes=15)
        d.tick()
        self.assertNotIn("stopped", w.control_state())
        self.assertEqual(w.bot_comments(d.control_n()), [], "the edited comment isn't answered as a command")
        self.assertEqual([r for r in w.gh.reactions if r[0] == note["id"]], [])
        self.assertEqual([s for s in d.new_subjects() if "STOPPED" in s or "ERROR" in s], [])

    def test_a_pending_stop_edited_more_than_a_week_after_it_was_posted_still_blocks_every_change(self):
        """The edit lists the stop again, and the stop check skips comments that old: a pending command must still
        count, or the prep would run while a stop can't be authorized."""
        d = Drive(self, start=utc(2026, 12, 28, 18, 0)).go_live()
        w = d.w
        stop = d.comment("/release stop hold the first cycle")
        w.gh.fail("GET", r"/collaborators/alice/permission$", 502, times=1000)
        d.later(minutes=15)
        self.assertGreaterEqual(w.tick(), 1)
        self.assertEqual(w.control_state()["pendingCommands"], [stop["id"]])
        d.at(2027, 1, 5, 13, 30)
        d.comment("Unrelated: the dashboards look fine.", login="carol")  # moves the comment cursor a week on
        d.later(minutes=15)
        self.assertGreaterEqual(w.tick(), 1)
        w.gh.comments[stop["id"]].update(body="/release stop hold the first cycle until the hotfix ships",
                                        updated_at=w.gh.now())
        d.at(2027, 1, 5, 14, 0)  # the first cycle's prep
        self.assertGreaterEqual(w.tick(), 1)
        self.assertIsNone(w.cycle_issue(CY), "the prep ran while a stop couldn't be authorized")
        self.assertNotIn("stopped", w.control_state())
        w.gh._faults.clear()
        d.later(minutes=15)
        d.tick()
        self.assertEqual((w.control_state()["stopped"]["by"], w.control_state()["stopped"]["reason"]),
                         ("@alice", "hold the first cycle until the hotfix ships"))
        self.assertIn(f"{PREFIX}] STOPPED: release train stopped by @alice", d.new_subjects())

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
        d.comment("/release stop --cancel-pending hotfix first")
        d.later(minutes=15)
        d.tick()
        self.assertEqual(w.ado.cancelled, [])
        self.assertEqual(w.control_state()["stopped"]["reason"], "hotfix first")
        notice = w.bot_comments(d.control_n())[-1]
        self.assertIn(f"Not cancelled: [Release (978) run {rid}]", notice)
        self.assertIn("already deploying", notice)

    def test_cancel_pending_reads_each_run_again_right_before_cancelling_it(self):
        def deploying(w, rid):
            tl = Timeline()
            prod = tl.stage("Deploy_to_Prod_Clusters", state="inProgress", result=None, start=w.now)
            tl.env_approval(prod, approved=True, at=w.now - timedelta(minutes=30), approved_at=w.now)
            tl.job("Deploy_to_Prod_Clusters.Deploy.Deploy", prod, state="inProgress", result=None, start=w.now)
            push = tl.stage("Push_Images", state="inProgress", result=None, start=w.now)
            tl.ev2_approval(push, approved=False, at=w.now)
            w.ado.set_timeline(rid, tl)

        for name, change, reads, why in (
                ("deploying", deploying, ["", "/timeline"], "started deploying before the cancel could be sent"),
                ("finished", lambda w, rid: w.ado.complete(rid, "canceled"), [""],
                 "finished before the cancel could be sent"),
                ("unreadable", lambda w, rid: w.ado.fail("GET", rf"/build/builds/{rid}$", 503), [""],
                 "couldn't be read again right before the cancel")):
            with self.subTest(name):
                self._cancel_after_change(change, reads, why)

    def _cancel_after_change(self, change, reads: list, why: str):
        """Stops with --cancel-pending while 978 waits for its approvals, and applies `change` to the run once the
        guard is asked to permit its cancel. The run must then be read again (single attempts, `reads` after
        build/builds/<id>) and left alone, with `why` in the stop notice."""
        d = Drive(self).go_live().prep().cutoff().bump().merge_bump().candidate().release()
        w = d.w
        rid = d.rel["id"]
        sent, marks = [], []
        real_request, real_permit = w.ado.request, Guard.permit

        def request(method, url, headers=None, body=None, **kw):
            sent.append((method, url.split("?")[0].split("/_apis/", 1)[1], kw.get("retries")))
            return real_request(method, url, headers, body, **kw)

        def permit(guard, desc, *args, **kw):
            if desc.startswith(f"cancel Release (978) run {rid} "):
                change(w, rid)
                marks.append(len(sent))
            return real_permit(guard, desc, *args, **kw)

        d.comment("/release stop --cancel-pending hotfix first")
        d.later(minutes=15)
        with mock.patch.object(w.ado, "request", request), mock.patch.object(Guard, "permit", permit):
            d.tick()
        self.assertEqual(len(marks), 1)
        self.assertEqual(sent[marks[0]:marks[0] + len(reads)],
                         [("GET", f"build/builds/{rid}{tail}", 0) for tail in reads])
        self.assertEqual(w.ado.called("PATCH", rf"/build/builds/{rid}$"), [])
        self.assertEqual(w.ado.cancelled, [])
        self.assertEqual(w.control_state()["stopped"]["reason"], "hotfix first")
        notice = w.bot_comments(d.control_n())[-1]
        self.assertIn(f"Not cancelled: [Release (978) run {rid}]", notice)
        self.assertIn(why, notice)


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
        self.assertEqual(next(e for e in w.emails if "] SUPERSEDED: " in e["subject"])["importance"], "Normal")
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
        stop = next(e for e in reversed(w.emails) if "] STOPPED: " in e["subject"])
        self.assertIn("it closes the open cycles at v7.6.1 or older as superseded, even one whose rollout is already "
                      "queued (unless its release candidate is a build of the same commit as this run's); the cycle's "
                      f"SUPERSEDED email lists the rollout runs to cancel. Open cycles at a newer version (cycle {CY}, "
                      f"v7.7.0, #{w.cycle_issue(CY)['number']}) continue and ship their own release candidate after it.",
                      html.unescape(stop["htmlBody"]))
        d.comment("/release resume")
        d.later(minutes=15)
        d.tick()
        self.assertNotIn("stopped", w.control_state())
        self.assertEqual(w.subjects("SUPERSEDED"), [])
        self.assertEqual(d.phase(), "PREGATE")

    NEWER_TAG = "7.7.1-main-01-12-2027-0badc0de"

    def _release_outside_the_train(self, d: Drive, tag: str, **build):
        """A release run pinned to a 440 build `tag` is queued outside the train and pauses it; the train is resumed
        while the run is still in progress."""
        w = d.w
        pinned = w.ado.add_build(440, number=tag, status="completed", **build)
        w.ado.add_build(978, pin=pinned["id"])
        d.later(minutes=15)
        d.tick()
        self.assertEqual(w.control_state()["stopped"]["source"], "auto")
        d.comment("/release resume")
        d.later(minutes=15)
        d.tick()
        self.assertNotIn("stopped", w.control_state())

    def _assert_rollout_to_cancel(self, w: World, run_id: int):
        """The SUPERSEDED email (high importance) and the tracking issue's comment list exactly this rollout run."""
        mail = next(e for e in w.emails if "] SUPERSEDED: " in e["subject"])
        self.assertEqual(mail["importance"], "High")
        table = html.unescape(mail["htmlBody"]).split("<b>Rollout runs to cancel</b>", 1)[1].split("</table>", 1)[0]
        self.assertEqual(re.findall(r"buildId=(\d+)", table), [str(run_id)])
        comment = w.bot_comments(w.cycle_issue(CY)["number"])[-1]
        listed = comment.split("Cancel this cycle's rollout runs in ADO: ", 1)[1].split(". They roll out", 1)[0]
        self.assertEqual(re.findall(r" (\d+)\]\(", listed), [str(run_id)])
        self.assertEqual(comment.count(f" {run_id}]("), 1)

    def test_a_newer_release_supersedes_a_cycle_whose_aks_rollout_is_queued(self):
        """The rollout would put the cycle's candidate back over the release wherever it deploys after it: the cycle
        is closed as at any earlier step, and the train stops following its runs."""
        d = Drive(self).go_live().prep().cutoff().bump().merge_bump().candidate().release().prod_deployed()
        d.images_published().finish_release()
        w, aks = d.w, d.aks["id"]
        self._release_outside_the_train(d, self.NEWER_TAG)
        stop = next(e for e in w.emails if "] STOPPED: " in e["subject"])
        self.assertIn("any cycle it supersedes is closed, even one whose rollout is already queued (its SUPERSEDED "
                      "email lists the rollout runs to cancel)", html.unescape(stop["htmlBody"]))
        self.assertEqual(d.phase(), "SUPERSEDED")
        self._assert_rollout_to_cancel(w, aks)
        resumed = next(e for e in w.emails if "] RESUMED: " in e["subject"])
        self.assertIn("For a superseded cycle whose rollout was already queued, cancel any rollout runs its SUPERSEDED "
                      "email lists", html.unescape(resumed["htmlBody"]))
        self.assertTrue(w.bot_comments(d.control_n())[-1].endswith(
            "Cancel any rollout runs that a superseded cycle's issue lists."))
        d.new_subjects()
        tl = Timeline()
        prod = tl.stage("PROD_Managed_SDP", state="inProgress", result=None, start=w.now)
        tl.ev2_approval(prod, approved=False, at=w.now)
        w.ado.set_timeline(aks, tl)
        d.later(hours=1)
        d.tick()
        w.ado.complete(aks)
        d.later(minutes=15)
        d.tick()
        self.assertEqual((d.phase(), w.ado.runs(1205), d.new_subjects()), ("SUPERSEDED", [], []))

    def test_a_newer_release_supersedes_a_cycle_whose_arc_rollout_is_queued(self):
        d = Drive(self).go_live().prep().cutoff().bump().merge_bump().candidate().release().prod_deployed()
        d.images_published().finish_release().aks_rollout()
        self._release_outside_the_train(d, self.NEWER_TAG)
        self.assertEqual(d.phase(), "SUPERSEDED")
        self._assert_rollout_to_cancel(d.w, d.arc["id"])

    def test_a_release_of_the_candidates_commit_supersedes_the_cycle_only_until_its_rollout_is_queued(self):
        """A rebuild of the candidate's commit ships the same code. Before the cycle's AKS rollout is queued, its
        release supersedes the cycle as any other does; after that, the cycle goes on rolling the code out."""
        d = Drive(self).go_live().prep().cutoff().bump().merge_bump().candidate().release().prod_deployed()
        self._release_outside_the_train(d, f"7.7.0-main-01-11-2027-{d.sha[:8]}", sha=d.sha)
        self.assertEqual(d.phase(), "SUPERSEDED")

        d = Drive(self).go_live().prep().cutoff().bump().merge_bump().candidate().release().prod_deployed()
        d.images_published().finish_release()
        w = d.w
        self._release_outside_the_train(d, f"7.7.0-main-01-12-2027-{d.sha[:8]}", sha=d.sha)
        self.assertEqual((d.phase(), w.subjects("SUPERSEDED")), ("ROLLOUT_AKS", []))
        w.ado.complete(d.aks["id"])
        d.later(minutes=15)
        self.assertEqual(d.tick().get("phase"), "ROLLOUT_ARC")
        self.assertEqual(len(w.ado.runs(1205)), 1)

    def test_a_release_run_whose_version_cant_be_read_pauses_the_train_but_supersedes_no_cycle(self):
        d = Drive(self).go_live().prep()
        w = d.w
        build = w.ado.add_build(440, status="completed")  # its build number isn't a release image tag
        w.ado.add_build(978, pin=build["id"])
        d.later(minutes=15)
        d.tick()
        stop = next(e for e in reversed(w.emails) if "] STOPPED: " in e["subject"])
        self.assertIn("The train can't tell which version this run ships, so the open cycles continue when the train "
                      "resumes. If this run is a release that replaces one of them, let it finish and comment "
                      "`/release skip` on that cycle's tracking issue (this works while the train is stopped)",
                      html.unescape(stop["htmlBody"]))
        d.comment("/release resume")
        d.later(minutes=15)
        d.tick()
        self.assertEqual((d.phase(), w.subjects("SUPERSEDED")), ("PREGATE", []))

    def test_a_failed_release_run_queued_outside_the_train_pauses_it_once_a_stage_of_it_is_rerun(self):
        d = Drive(self).go_live().prep()
        w = d.w
        tag = "7.6.1-main-01-05-2027-0badc0de"
        hotfix = w.ado.add_build(440, number=tag, status="completed")
        rid = w.ado.add_build(978, pin=hotfix["id"], requested_for="Pat Doe")["id"]
        key = f"978:{rid}"
        w.ado.complete(rid, result="failed")
        d.later(minutes=15)
        d.tick()
        rec = w.control_state()["foreign"][key]
        self.assertEqual((rec["action"], rec.get("endedBadly")), ("noted", True))
        self.assertNotIn("stopped", w.control_state())
        d.new_subjects()

        def rerun():  # a maintainer reruns a stage that failed: the run is in progress again
            w.ado.start(rid)
            w.ado.builds[rid].update(result=None, finishTime=None)
            d.later(minutes=15)
            d.tick()

        rerun()
        st = w.control_state()
        self.assertEqual(st["stopped"]["reason"], f"Release (978) run {rid} ({tag}) was queued outside the train")
        self.assertEqual(st["foreign"][key]["action"], "paused")
        self.assertNotIn("endedBadly", st["foreign"][key])
        self.assertEqual(d.new_subjects(), [f"{PREFIX}] STOPPED: release train stopped by auto-pause"])
        self.assertIn("It had been cancelled or had failed, and the train had only noted it; a stage of it was rerun "
                      "since.", html.unescape(w.emails[-1]["htmlBody"]))

        d.comment("/release resume")  # the pause was acknowledged: later reruns of the run don't pause the train
        d.later(minutes=15)
        d.tick()
        w.ado.complete(rid, result="failed")
        d.later(minutes=15)
        d.tick()
        rerun()
        self.assertNotIn("stopped", w.control_state())
        self.assertEqual(w.control_state()["foreign"][key]["action"], "paused")
        self.assertEqual(len(w.subjects("STOPPED")), 1)

    def test_a_failed_release_run_queued_before_the_scan_window_is_read_again_in_case_it_was_rerun(self):
        d = Drive(self).go_live().prep()
        w = d.w
        tag = "7.6.1-main-01-05-2027-0badc0de"
        hotfix = w.ado.add_build(440, number=tag, status="completed")
        rid = w.ado.add_build(978, pin=hotfix["id"], status="completed", result="failed")["id"]
        with mock.patch.object(machine, "FOREIGN_WINDOW", timedelta(hours=1)):
            d.later(minutes=15)
            d.tick()
            self.assertTrue(w.control_state()["foreign"][f"978:{rid}"].get("endedBadly"))
            d.later(hours=2)  # the run was queued before the scan window now
            d.tick()
            w.ado.complete(rid, result="succeeded")  # a stage of it is rerun and succeeds between two ticks
            d.later(minutes=15)
            d.tick()
        st = w.control_state()
        self.assertEqual(st["stopped"]["reason"], f"Release (978) run {rid} ({tag}) was queued outside the train")
        self.assertEqual(st["foreign"][f"978:{rid}"]["action"], "paused")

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

    def test_a_release_run_for_the_candidate_that_failed_before_the_scan_found_it_is_only_noted(self):
        d = Drive(self).go_live().prep().cutoff().bump().merge_bump().candidate()
        w = d.w
        d.new_subjects()
        d.later(hours=8)
        rid = w.ado.add_build(978, pin=d.cand["id"], requested_for="Pat Doe")["id"]
        w.ado.complete(rid, result="failed")
        d.later(minutes=15)
        st = d.tick()
        self.assertEqual((st["phase"], (st.get("release") or {}).get("runId")), ("RELEASE_HOLD", None))
        rec = w.control_state()["foreign"][f"978:{rid}"]
        self.assertEqual((rec["action"], rec.get("endedBadly"), rec["pinned"]), ("noted", True, d.cand["id"]))
        self.assertIn(f"noted Release (978) run {rid} ({d.tag}), queued outside the train for the release candidate: "
                      "it had already finished with result failed, so the cycle doesn't follow it unless a stage of "
                      "it is rerun", history(st))
        self.assertNotIn("stopped", w.control_state())
        self.assertEqual(d.new_subjects(), [])
        d.at(2027, 1, 11, 6, 0)
        self.assertEqual(d.tick()["phase"], "RELEASE")
        own = w.ado.last(978)["id"]
        self.assertEqual([b["id"] for b in w.ado.runs(978)], [rid, own])
        self.assertEqual((d.st()["release"]["runId"], pinned_to(w, own)), (own, d.cand["id"]))

    def test_a_noted_release_run_for_the_candidate_is_followed_once_a_stage_of_it_is_rerun(self):
        d = Drive(self).go_live().prep().cutoff().bump().merge_bump().candidate()
        w = d.w
        d.later(hours=8)
        rid = w.ado.add_build(978, pin=d.cand["id"])["id"]
        key = f"978:{rid}"
        w.ado.complete(rid, result="canceled")
        d.later(minutes=15)
        self.assertEqual(d.tick()["phase"], "RELEASE_HOLD")
        w.ado.start(rid)  # a maintainer reruns its stages before the cycle queues its own release run
        w.ado.builds[rid].update(result=None, finishTime=None)
        d.approval_timeline(rid)
        d.later(minutes=15)
        st = d.tick()
        self.assertEqual((st["phase"], st["release"]["runId"]), ("RELEASE", rid))
        self.assertNotIn("stopped", w.control_state())
        rec = w.control_state()["foreign"][key]
        self.assertEqual((rec["action"], "endedBadly" in rec), ("adopted", False))
        d.at(2027, 1, 11, 6, 0)
        d.tick()
        self.assertEqual([b["id"] for b in w.ado.runs(978)], [rid])

    def test_a_stage_rerun_that_starts_between_the_scans_two_reads_is_seen_on_that_tick(self):
        # The scan lists the runs queued in its window, then the runs in progress: a stage rerun that starts in between
        # leaves the first list with the run as it ended.
        for case in ("noted, for the candidate", "not seen yet, for the candidate", "noted, for another build"):
            with self.subTest(case):
                d = Drive(self).go_live().prep().cutoff().bump().merge_bump().candidate()
                w = d.w
                d.later(hours=8)
                tag = "7.6.1-main-01-05-2027-0badc0de"
                other = case.endswith("another build")
                pin = w.ado.add_build(440, number=tag, status="completed")["id"] if other else d.cand["id"]
                rid = w.ado.add_build(978, pin=pin)["id"]
                w.ado.complete(rid, result="failed")
                if case.startswith("noted"):
                    d.later(minutes=15)
                    self.assertEqual(d.tick()["phase"], "RELEASE_HOLD")
                    self.assertTrue(w.control_state()["foreign"][f"978:{rid}"].get("endedBadly"))
                real, reruns = Ado.active_builds, []

                def rerun_first(ado, definition, page=100):
                    if int(definition) == 978 and not reruns:
                        reruns.append(rid)
                        w.ado.start(rid)
                        w.ado.builds[rid].update(result=None, finishTime=None)
                        d.approval_timeline(rid)
                    return real(ado, definition, page)

                d.at(2027, 1, 11, 6, 0)  # the cycle's slot for its own release run
                d.new_subjects()
                with mock.patch.object(Ado, "active_builds", rerun_first):
                    st = d.tick()
                self.assertEqual(reruns, [rid])
                self.assertEqual([b["id"] for b in w.ado.runs(978)], [rid])
                subjects = d.new_subjects()
                if other:
                    self.assertEqual(st["phase"], "RELEASE_HOLD")
                    self.assertEqual(w.control_state()["stopped"]["reason"],
                                     f"Release (978) run {rid} ({tag}) was queued outside the train")
                    self.assertEqual(subjects, [f"{PREFIX}] STOPPED: release train stopped by auto-pause"])
                else:
                    self.assertEqual((st["phase"], st["release"]["runId"]), ("RELEASE", rid))
                    self.assertIn(f"adopted Release (978) run {rid}", history(st))
                    self.assertNotIn("stopped", w.control_state())
                    self.assertIn(f"{PREFIX} v7.7.0] APPROVAL NEEDED: Release (978) Deploy_to_Prod_Clusters", subjects)

    def test_rollout_runs_for_the_candidate_that_ended_badly_before_the_scan_found_them_are_only_noted(self):
        d = Drive(self).go_live().prep().cutoff().bump().merge_bump().candidate().release().prod_deployed()
        d.images_published().prod_validated(at=(2027, 1, 12, 7, 0))
        w = d.w
        d.later(minutes=15)
        self.assertEqual(d.tick()["phase"], "CANARY_HOLD")  # 07:30 UTC: 1196 is queued at 14:00 UTC
        d.new_subjects()
        aks_rid = w.ado.add_build(1196, pin=d.cand["id"], params=ROLLOUT_PARAMS, status="completed",
                                  result="failed")["id"]
        arc_rid = w.ado.add_build(1205, pin=d.cand["id"], status="cancelling")["id"]
        d.later(minutes=15)
        st = d.tick()
        self.assertEqual((st["phase"], (st.get("aks") or {}).get("runId"), (st.get("arc") or {}).get("runId")),
                         ("CANARY_HOLD", None, None))
        foreign = w.control_state()["foreign"]
        self.assertEqual([(foreign[k]["action"], foreign[k].get("endedBadly")) for k in
                          (f"1196:{aks_rid}", f"1205:{arc_rid}")], [("noted", True)] * 2)
        events = history(st)
        self.assertIn(f"noted AKS extension rollout (1196) run {aks_rid} ({d.tag}), queued outside the train for the "
                      "release candidate: it had already finished with result failed, so the cycle doesn't follow it "
                      "unless a stage of it is rerun", events)
        self.assertIn(f"noted Arc extension rollout (1205) run {arc_rid} ({d.tag}), queued outside the train for the "
                      "release candidate: it was being cancelled, so the cycle doesn't follow it unless a stage of it "
                      "is rerun", events)
        self.assertEqual(d.new_subjects(), [])
        d.at(2027, 1, 12, 14, 0)
        self.assertEqual(d.tick()["phase"], "ROLLOUT_AKS")
        d.aks = w.ado.last(1196)
        self.assertEqual([b["id"] for b in w.ado.runs(1196)], [aks_rid, d.aks["id"]])
        self.assertEqual(d.st()["aks"]["runId"], d.aks["id"])
        d.aks_rollout()
        self.assertEqual([b["id"] for b in w.ado.runs(1205)], [arc_rid, d.arc["id"]])
        self.assertEqual(d.st()["arc"]["runId"], d.arc["id"])

    def test_a_release_run_for_a_closed_cycles_candidate_pauses_the_train(self):
        d = Drive(self).go_live().prep().cutoff().bump().merge_bump().candidate()
        w = d.w
        d.comment("/release skip", n=w.cycle_issue(CY)["number"])
        d.later(minutes=15)
        self.assertEqual(d.tick()["phase"], "SKIPPED")
        d.new_subjects()
        aks_rid = w.ado.add_build(1196, pin=d.cand["id"], params=ROLLOUT_PARAMS)["id"]
        d.later(minutes=15)
        d.tick()
        st = w.control_state()
        self.assertNotIn("stopped", st)
        self.assertEqual(st["foreign"][f"1196:{aks_rid}"]["action"], "noted")
        rid = w.ado.add_build(978, pin=d.cand["id"])["id"]
        d.later(minutes=15)
        d.tick()
        st = w.control_state()
        self.assertEqual(st["stopped"]["reason"], f"Release (978) run {rid} ({d.tag}) was queued outside the train")
        self.assertEqual(st["foreign"][f"978:{rid}"]["action"], "paused")
        self.assertEqual(d.new_subjects(), [f"{PREFIX}] STOPPED: release train stopped by auto-pause"])

    def test_no_release_is_queued_on_a_tick_whose_scan_could_not_list_the_release_runs(self):
        d = Drive(self).go_live().prep().cutoff().bump().merge_bump().candidate()
        w = d.w
        d.at(2027, 1, 11, 6, 0)
        w.ado.fail("GET", r"/build/builds$")  # the tick's first build listing is the scan's 978 listing
        self.assertGreaterEqual(w.tick(), 1)
        st = d.st()
        self.assertEqual((st["phase"], w.ado.runs(978)), ("RELEASE_HOLD", []))
        self.assertIn("not queueing Release (978) yet: the train couldn't check every release and rollout run "
                      "queued outside it (couldn't list the Release (978) runs)", st["phaseNote"])
        d.later(minutes=15)
        self.assertEqual(d.tick()["phase"], "RELEASE")
        self.assertEqual(len(w.ado.runs(978)), 1)

    def test_a_release_run_queued_before_a_page_of_newer_runs_still_pauses_the_train(self):
        d = Drive(self).go_live().prep()
        w = d.w
        d.at(2027, 1, 6, 15, 0)
        hotfix = w.ado.add_build(440, number=HOTFIX_TAG, status="completed", queued=w.now - timedelta(hours=4))
        run = w.ado.add_build(978, pin=hotfix["id"], queued=w.now - timedelta(hours=3))
        for i in range(52):  # three pages of 20, and more runs than one 50-run listing reads
            w.ado.add_build(978, status="completed", result="failed", queued=w.now - timedelta(minutes=120 - i))
        d.later(minutes=15)
        with mock.patch.object(machine, "FOREIGN_PAGE", 20):
            d.tick()
        st = w.control_state()
        self.assertEqual(st["stopped"]["source"], "auto")
        self.assertEqual(st["foreign"][f"978:{run['id']}"]["action"], "paused")
        self.assertEqual(len([k for k in st["foreign"] if k.startswith("978:")]), 53)

    def test_no_release_is_queued_while_the_scan_cant_list_every_release_run(self):
        d = Drive(self).go_live().prep().cutoff().bump().merge_bump().candidate()
        w = d.w
        for day in (6, 7, 8):
            w.ado.add_build(978, status="completed", result="failed", queued=utc(2027, 1, day, 18))
        d.at(2027, 1, 11, 6, 0)
        d.new_subjects()
        with mock.patch.multiple(machine, FOREIGN_PAGE=2, FOREIGN_PAGES=2):
            self.assertGreaterEqual(w.tick(), 1)
            d.later(minutes=15)
            self.assertGreaterEqual(w.tick(), 1)
        st = d.st()
        self.assertEqual((st["phase"], len(w.ado.runs(978))), ("RELEASE_HOLD", 3))
        self.assertIn("not queueing Release (978) yet: the train couldn't check every release and rollout run "
                      f"queued outside it (couldn't list every Release (978) run queued since {fmt_pt(START)}, "
                      "only the newest 3)", st["phaseNote"])
        self.assertEqual(d.new_subjects(), [f"{PREFIX}] ERROR: conductor error in list Release (978) runs"])
        d.later(minutes=15)
        self.assertEqual(d.tick()["phase"], "RELEASE")
        self.assertEqual(len(w.ado.runs(978)), 4)

    def test_listing_runs_pages_back_by_queue_time(self):
        w = World(START)
        ado = Ado(w.cfg, "token", Guard(False, w.log, clock=FakeClock()), w.log, request=w.ado.request)
        t = utc(2027, 1, 6, 18)
        ids = [w.ado.add_build(978, queued=t + timedelta(seconds=s))["id"] for s in (0, 5, 5, 8, 10)]
        newest_first = [ids[4], ids[3], ids[2], ids[1], ids[0]]
        # The two runs at t+5s fall on both sides of the first page's end; the second page reads up to t+6s.
        runs, complete = ado.builds_since(978, iso(t), page=3, pages=5)
        self.assertEqual(([b["id"] for b in runs], complete), (newest_first, True))
        runs, complete = ado.builds_since(978, iso(t), page=3, pages=2)
        self.assertEqual(([b["id"] for b in runs], complete), (newest_first, False))
        runs, complete = ado.builds_since(978, iso(t + timedelta(seconds=1)), page=5, pages=1)
        self.assertEqual(([b["id"] for b in runs], complete), (newest_first[:4], True))

    def test_no_rollout_is_queued_while_a_rollout_run_queued_outside_the_train_cant_be_read(self):
        d = Drive(self).go_live().prep().cutoff().bump().merge_bump().candidate().release().prod_deployed()
        d.images_published().prod_validated()
        w = d.w
        old = w.ado.add_build(440, number=OLD_TAG, status="completed", queued=utc(2026, 12, 10, 18))
        run = w.ado.add_build(1196, pin=old["id"])
        w.ado.fail("GET", rf"/pipelines/1196/runs/{run['id']}$")
        d.later(minutes=15)
        self.assertGreaterEqual(w.tick(), 1)  # 17:00 UTC: the prod verdict is READY, but 1196 isn't queued
        st = d.st()
        self.assertEqual(st["phase"], "CANARY_HOLD")
        self.assertIn(f"(couldn't read AKS extension rollout (1196) run {run['id']})", st["phaseNote"])
        self.assertEqual([b["id"] for b in w.ado.runs(1196)], [run["id"]])
        d.later(minutes=15)
        self.assertEqual(d.tick()["phase"], "ROLLOUT_AKS")
        self.assertEqual(w.control_state()["foreign"][f"1196:{run['id']}"]["action"], "noted")
        self.assertEqual(len(w.ado.runs(1196)), 2)

    def test_a_release_run_queued_before_go_live_and_still_in_progress_pauses_the_train(self):
        d = Drive(self)
        w = d.w
        old = w.ado.add_build(440, number=OLD_TAG, status="completed", queued=utc(2026, 12, 10, 18))
        done = w.ado.add_build(978, pin=old["id"], status="completed", queued=utc(2026, 12, 11, 17))
        run = w.ado.add_build(978, pin=old["id"], queued=utc(2026, 12, 14, 1, 8), requested_for="Pat Doe")
        rid = run["id"]
        d.go_live()
        st = w.control_state()
        self.assertEqual({k: st["stopped"][k] for k in ("source", "by", "reason")},
                         {"source": "auto", "by": "auto-pause",
                          "reason": f"Release (978) run {rid} ({OLD_TAG}) was queued outside the train"})
        self.assertEqual(st["foreign"][f"978:{rid}"]["action"], "paused")
        self.assertNotIn(f"978:{done['id']}", st["foreign"])
        self.assertIn(f"978:{rid}", st["activeRuns"])
        self.assertEqual(w.subjects("STOPPED"), [f"{PREFIX}] STOPPED: release train stopped by auto-pause"])

        d.later(minutes=5)
        d.comment("/release resume")
        d.prep()
        self.assertNotIn("stopped", w.control_state())
        self.assertEqual(len(w.subjects("STOPPED")), 1)

    def test_a_release_run_queued_before_the_scan_window_and_still_in_progress_pauses_the_train(self):
        d = Drive(self).go_live()
        w = d.w
        d.at(2027, 1, 7, 18, 0)
        hotfix = w.ado.add_build(440, number="7.6.1-main-01-07-2027-0badc0de", status="completed")
        run = w.ado.add_build(978, pin=hotfix["id"])
        d.at(2027, 2, 1, 14, 0)  # no tick for 25 days (say, the agent reached its monthly AAU limit)
        d.tick()
        st = w.control_state()
        self.assertEqual(st["stopped"]["reason"],
                         f"Release (978) run {run['id']} (7.6.1-main-01-07-2027-0badc0de) was queued outside the train")
        self.assertEqual(st["foreign"][f"978:{run['id']}"]["action"], "paused")

    def test_no_release_is_queued_while_the_scan_cant_list_every_run_in_progress(self):
        d = Drive(self).go_live().prep().cutoff().bump().merge_bump().candidate()
        w = d.w
        old = w.ado.add_build(440, number=OLD_TAG, status="completed", queued=utc(2026, 12, 10, 18))
        for hours in (2, 1):
            w.ado.add_build(1196, pin=old["id"], queued=w.now - timedelta(hours=hours))
        d.at(2027, 1, 11, 6, 0)
        d.new_subjects()
        with mock.patch.object(machine, "FOREIGN_PAGE", 2):  # a full page of runs in progress may not be all of them
            self.assertGreaterEqual(w.tick(), 1)
            d.later(minutes=15)
            self.assertGreaterEqual(w.tick(), 1)
        st = d.st()
        self.assertEqual((st["phase"], w.ado.runs(978)), ("RELEASE_HOLD", []))
        self.assertIn("queued outside it (couldn't list every AKS extension rollout (1196) run in progress, only 2); "
                      "it checks again", st["phaseNote"])
        self.assertEqual(d.new_subjects(),
                         [f"{PREFIX}] ERROR: conductor error in list AKS extension rollout (1196) runs in progress"])

        real = Ado.active_builds

        def failing(ado, definition, page=100):
            if int(definition) == 978:
                raise HttpError(500, "GET", "https://dev.azure.com/github-private/azure/_apis/build/builds", "down")
            return real(ado, definition, page)

        d.later(minutes=15)
        with mock.patch.object(Ado, "active_builds", failing):
            self.assertGreaterEqual(w.tick(), 1)
        st = d.st()
        self.assertEqual((st["phase"], w.ado.runs(978)), ("RELEASE_HOLD", []))
        self.assertIn("queued outside it (couldn't list the Release (978) runs in progress); it checks again",
                      st["phaseNote"])
        d.later(minutes=15)
        self.assertEqual(d.tick()["phase"], "RELEASE")
        self.assertEqual(len(w.ado.runs(978)), 1)

    def test_a_run_still_in_progress_doesnt_pause_the_train_again_once_its_record_is_pruned(self):
        d = Drive(self).go_live().prep()
        w = d.w
        d.at(2027, 1, 6, 15, 0)
        hotfix = w.ado.add_build(440, number="7.6.1-main-01-05-2027-0badc0de", status="completed")
        key = f"978:{w.ado.add_build(978, pin=hotfix['id'])['id']}"
        # Records are pruned after 2 hours instead of 30 days; the scan window stays shorter than that.
        with mock.patch.multiple(machine, FOREIGN_WINDOW=timedelta(hours=1), FOREIGN_RETENTION=timedelta(hours=2),
                                 ACTIVE_REFRESH=timedelta(minutes=30)):
            d.later(minutes=15)
            d.tick()
            self.assertEqual(w.control_state()["stopped"]["source"], "auto")
            d.comment("/release resume")
            for _ in range(7):
                d.later(minutes=30)
                d.tick()
        st = w.control_state()
        self.assertNotIn("stopped", st)
        self.assertNotIn(key, st["foreign"])
        self.assertIn(key, st["activeRuns"])
        self.assertEqual(len(w.subjects("STOPPED")), 1)
        self.assertEqual(d.phase(), "PREGATE")

    def test_a_skipped_cycles_run_still_in_progress_stays_known_once_its_issue_is_no_longer_read(self):
        d = Drive(self).go_live().prep().cutoff().bump().merge_bump().candidate().release()
        w = d.w
        key = f"978:{d.rel['id']}"
        d.comment("/release skip", n=w.cycle_issue(CY)["number"])
        d.later(minutes=15)
        self.assertEqual(d.tick()["phase"], "SKIPPED")
        self.assertEqual(w.cycle_issue(CY)["state"], "closed")
        # The next cycle's prep, with closed issues read for 2 hours instead of 30 days (the scan window stays
        # shorter than that): the skipped cycle's issue isn't read, and its 978 run is still waiting for approval.
        d.at(2027, 1, 19, 14, 0)
        with mock.patch.multiple(machine, CLOSED_WINDOW=timedelta(hours=2), FOREIGN_WINDOW=timedelta(hours=1)):
            d.tick()
        self.assertNotIn(CY, w.last_train.cycle_states)
        st = w.control_state()
        self.assertNotIn("stopped", st)
        self.assertNotIn(key, st["foreign"])
        self.assertIn(key, st["activeRuns"])
        self.assertEqual(d.phase(NEXT_CY), "PREGATE")

    def test_a_release_run_queued_for_the_candidate_before_dev_validation_passed_is_held(self):
        d = Drive(self).go_live().prep().cutoff().bump().merge_bump().candidate(phase=None)
        w = d.w
        n = d.control_n()
        d.new_subjects()
        run = w.ado.add_build(978, pin=d.cand["id"], requested_for="Pat Doe")
        rid, key = run["id"], f"978:{run['id']}"
        d.approval_timeline(rid)
        d.tick()  # Sat 03:00 UTC: the dev verdict is READY, but the scan runs first
        st = w.control_state()
        self.assertEqual(st["stopped"]["reason"], f"Release (978) run {rid} ({d.tag}) was queued outside the train "
                                                  f"before cycle {CY}'s dev validation passed")
        self.assertEqual((st["foreign"][key]["action"], st["foreign"][key]["pinned"]), ("held", d.cand["id"]))
        self.assertIn(STOP_LABEL, labels(w.gh.items[n]))
        self.assertEqual(d.phase(), "VALIDATE_DEV")
        self.assertEqual(d.new_subjects(), [f"{PREFIX}] STOPPED: release train stopped by auto-pause"])
        body = html.unescape(w.emails[-1]["htmlBody"])
        self.assertIn(f"Release (978) run {rid} was queued by Pat Doe at ", body)
        self.assertIn(f"the release candidate of cycle {CY} (v7.7.0), before the cycle's dev validation passed", body)

        d.comment("/release resume")
        d.later(minutes=15)
        st = d.tick()
        self.assertEqual((st["phase"], st["release"]["runId"]), ("RELEASE", rid))
        self.assertTrue(st["release"].get("adopted"))
        self.assertIn(f"RELEASE_HOLD -> RELEASE: following release run {rid}, queued outside the train", history(st))
        self.assertEqual(w.control_state()["foreign"][key]["action"], "adopted")
        self.assertIn(f"{PREFIX} v7.7.0] APPROVAL NEEDED: Release (978) Deploy_to_Prod_Clusters", d.new_subjects())
        d.at(2027, 1, 11, 6, 0)
        d.tick()
        self.assertEqual([b["id"] for b in w.ado.runs(978)], [rid])
        self.assertEqual(w.subjects("SUPERSEDED"), [])

    def test_a_held_release_run_cancelled_before_the_train_resumes_is_dropped(self):
        d = Drive(self).go_live().prep().cutoff().bump().merge_bump().candidate(phase=None)
        w = d.w
        rid = w.ado.add_build(978, pin=d.cand["id"])["id"]
        d.tick()
        self.assertEqual(w.control_state()["foreign"][f"978:{rid}"]["action"], "held")
        w.ado.complete(rid, result="canceled")
        d.comment("/release resume")
        d.later(minutes=15)
        st = d.tick()
        self.assertEqual(st["phase"], "RELEASE_HOLD")
        self.assertIn("the release pipeline is queued at", st["phaseNote"])
        self.assertEqual(w.control_state()["foreign"][f"978:{rid}"]["action"], "noted")
        d.at(2027, 1, 11, 6, 0)
        self.assertEqual(d.tick()["phase"], "RELEASE")
        own = w.ado.last(978)["id"]
        self.assertEqual([b["id"] for b in w.ado.runs(978)], [rid, own])
        self.assertEqual((d.st()["release"]["runId"], pinned_to(w, own)), (own, d.cand["id"]))

    def test_a_held_release_run_cancelled_and_then_rerun_is_followed_by_its_cycle(self):
        d = Drive(self).go_live().prep().cutoff().bump().merge_bump().candidate(phase=None)
        w = d.w
        rid = w.ado.add_build(978, pin=d.cand["id"])["id"]
        key = f"978:{rid}"
        d.tick()
        w.ado.complete(rid, result="canceled")
        d.comment("/release resume")
        d.later(minutes=15)
        self.assertEqual(d.tick()["phase"], "RELEASE_HOLD")
        self.assertTrue(w.control_state()["foreign"][key].get("endedBadly"))
        w.ado.start(rid)  # a maintainer reruns its stages before the cycle queues its own release run
        w.ado.builds[rid].update(result=None, finishTime=None)
        d.approval_timeline(rid)
        d.later(minutes=15)
        st = d.tick()
        self.assertEqual((st["phase"], st["release"]["runId"]), ("RELEASE", rid))
        self.assertNotIn("stopped", w.control_state())
        rec = w.control_state()["foreign"][key]
        self.assertEqual((rec["action"], "endedBadly" in rec), ("adopted", False))
        d.at(2027, 1, 11, 6, 0)
        d.tick()
        self.assertEqual([b["id"] for b in w.ado.runs(978)], [rid])

    def test_a_rollout_run_queued_for_the_candidate_before_prod_validation_passed_is_held(self):
        d = Drive(self).go_live().prep().cutoff().bump().merge_bump().candidate().release().prod_deployed()
        d.images_published()
        w = d.w
        rid = w.ado.add_build(1196, pin=d.cand["id"], params=ROLLOUT_PARAMS)["id"]
        d.later(minutes=15)
        self.assertEqual(d.tick()["phase"], "SOAK")
        st = w.control_state()
        self.assertEqual(st["stopped"]["reason"], f"AKS extension rollout (1196) run {rid} ({d.tag}) was queued "
                                                  f"outside the train before cycle {CY}'s prod validation passed")
        self.assertEqual(st["foreign"][f"1196:{rid}"]["action"], "held")
        d.comment("/release resume")
        d.later(minutes=15)
        self.assertEqual(d.tick()["phase"], "SOAK")
        d.prod_validated()
        d.later(minutes=15)
        st = d.tick()  # 17:00 UTC: the prod verdict is READY
        self.assertEqual((st["phase"], st["aks"]["runId"]), ("ROLLOUT_AKS", rid))
        self.assertTrue(st["aks"].get("adopted"))
        self.assertEqual(w.control_state()["foreign"][f"1196:{rid}"]["action"], "adopted")
        d.later(minutes=15)
        d.tick()
        self.assertEqual([b["id"] for b in w.ado.runs(1196)], [rid])

    def test_a_held_run_stays_known_while_its_cycle_may_still_follow_it(self):
        d = Drive(self).go_live().prep().cutoff().bump().merge_bump().candidate(phase=None)
        w = d.w
        key = f"1196:{w.ado.add_build(1196, pin=d.cand['id'])['id']}"
        # Records are pruned after 2 hours instead of 30 days; the scan window stays shorter than that.
        with mock.patch.multiple(machine, FOREIGN_WINDOW=timedelta(hours=1), FOREIGN_RETENTION=timedelta(hours=2),
                                 ACTIVE_REFRESH=timedelta(minutes=30)):
            d.tick()
            d.comment("/release resume")
            for _ in range(7):
                d.later(minutes=30)
                d.tick()
        self.assertEqual(d.phase(), "RELEASE_HOLD")
        self.assertEqual(w.control_state()["foreign"][key]["action"], "held")

    def test_a_retarget_waits_until_a_held_run_for_the_candidate_is_cancelled(self):
        d = Drive(self).go_live().prep().cutoff().bump().merge_bump().candidate(phase=None)
        w = d.w
        rid = w.ado.add_build(1196, pin=d.cand["id"])["id"]
        d.tick()
        d.comment("/release resume")
        d.later(minutes=15)
        self.assertEqual(d.tick()["phase"], "RELEASE_HOLD")
        tag = f"7.7.0-main-01-09-2027-{d.sha[:8]}"
        new = w.ado.add_build(440, number=tag, sha=d.sha, status="completed")
        n = w.cycle_issue(CY)["number"]
        d.comment(f"/release retarget {new['id']}", n=n)
        d.later(minutes=15)
        self.assertEqual(d.tick()["candidate"]["buildId"], d.cand["id"])
        self.assertIn(f"AKS extension rollout (1196) run {rid}, queued outside the train for the current candidate, "
                      "is still in progress: cancel it in ADO first", w.bot_comments(n)[-1])

        w.ado.complete(rid, result="canceled")
        d.comment(f"/release retarget {new['id']}", n=n)
        d.later(minutes=15)
        st = d.tick()
        self.assertIn(f"Build {new['id']} (`{tag}`, commit {d.sha[:8]}) is the release candidate now.",
                      w.bot_comments(n)[-1])
        self.assertEqual((st["candidate"]["buildId"], st["phase"]), (new["id"], "CANDIDATE"))
        self.assertEqual(w.control_state()["foreign"][f"1196:{rid}"]["action"], "noted")

    def test_a_retarget_is_refused_once_a_release_run_for_the_candidate_is_followed(self):
        d = Drive(self).go_live().prep().cutoff().bump().merge_bump().candidate()
        w = d.w
        rid = w.ado.add_build(978, pin=d.cand["id"])["id"]
        new = w.ado.add_build(440, number=f"7.7.0-main-01-09-2027-{d.sha[:8]}", sha=d.sha, status="completed")
        n = w.cycle_issue(CY)["number"]
        d.comment(f"/release retarget {new['id']}", n=n)  # handled on the tick whose scan adopts the run
        d.later(minutes=15)
        st = d.tick()
        self.assertIn("The release pipeline already runs for the current candidate, so it can't be retargeted.",
                      w.bot_comments(n)[-1])
        self.assertEqual((st["phase"], st["release"]["runId"], st["candidate"]["buildId"]),
                         ("RELEASE", rid, d.cand["id"]))

    def test_a_retarget_to_a_run_or_commit_ado_or_github_doesnt_know_is_answered(self):
        d = Drive(self).go_live().prep().cutoff().bump().merge_bump().candidate()
        w = d.w
        n = w.cycle_issue(CY)["number"]
        d.comment("/release retarget 99999", n=n)
        d.later(minutes=15)
        d.tick()
        self.assertIn("ADO has no run 99999 (HTTP 404). Usage: `/release retarget <440 runId>`", w.bot_comments(n)[-1])
        lost = w.ado.add_build(440, number="7.7.0-main-01-09-2027-0badc0de", sha="0badc0de" * 5, status="completed")
        d.comment(f"/release retarget {lost['id']}", n=n)
        d.later(minutes=15)
        d.tick()
        self.assertIn(f"Build {lost['id']} can't be the release candidate: GitHub can't compare its commit 0badc0de "
                      f"with the version bump commit {d.sha[:8]} (HTTP 404", w.bot_comments(n)[-1])
        replies = len(w.bot_comments(n))
        d.later(minutes=15)
        st = d.tick()
        self.assertEqual((len(w.bot_comments(n)), st["candidate"]["buildId"]), (replies, d.cand["id"]))

    def test_a_retarget_is_retried_after_a_github_or_ado_error(self):
        d = Drive(self).go_live().prep().cutoff().bump().merge_bump().candidate()
        w = d.w
        tag = f"7.7.0-main-01-09-2027-{d.sha[:8]}"
        new = w.ado.add_build(440, number=tag, sha=d.sha, status="completed")
        n = w.cycle_issue(CY)["number"]
        d.comment(f"/release retarget {new['id']}", n=n)
        replies = len(w.bot_comments(n))
        w.ado.fail("GET", rf"/build/builds/{new['id']}$", status=503)
        d.later(minutes=15)
        self.assertEqual(w.tick(), 1)
        self.assertEqual((len(w.bot_comments(n)), d.st()["candidate"]["buildId"]), (replies, d.cand["id"]))
        w.gh.fail("GET", rf"/compare/{d.sha}\.\.\.{d.sha}$", status=502)
        d.later(minutes=15)
        self.assertEqual(w.tick(), 1)
        self.assertEqual((len(w.bot_comments(n)), d.st()["candidate"]["buildId"]), (replies, d.cand["id"]))
        d.later(minutes=15)
        st = d.tick()
        self.assertEqual((st["candidate"]["buildId"], st["phase"]), (new["id"], "CANDIDATE"))
        self.assertEqual(len(w.bot_comments(n)), replies + 1)
        self.assertIn(f"Build {new['id']} (`{tag}`, commit {d.sha[:8]}) is the release candidate now.",
                      w.bot_comments(n)[-1])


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
        self.assertEqual(d.st()["gating"]["prs"][0]["needs"], ["approval"])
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
        self.assertEqual((dev["configTestsRunId"], dev["configTestsOverride"]), (w.ado.last(979)["id"], None))

        d.release()
        self.assertEqual(pinned_to(w, d.rel["id"]), d.cand["id"])
        self.assertEqual(sorted(d.new_subjects()), [
            f"{PREFIX} v7.7.0] APPROVAL NEEDED: Release (978) Deploy_to_Prod_Clusters",
            f"{PREFIX} v7.7.0] APPROVAL NEEDED: Release (978) Push_Images"])
        # The release-notes branch is committed now; its PR opens once the images are on MCR.
        self.assertEqual(w.open_bot_pulls(), [])
        branch = d.st()["releaseNotes"]["branch"]
        self.assertEqual(branch, "bot/release-notes-7.7.0")
        text = w.gh.read(branch, NOTES_PATH)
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
        (notes_n,) = w.open_bot_pulls()
        self.assertEqual(d.new_subjects(), [f"{PREFIX} v7.7.0] APPROVAL NEEDED: release-notes PR #{notes_n}"])
        self.assertEqual(w.gh.items[notes_n]["title"], "docs(release-notes): fill image tags for v7.7.0")
        self.assertEqual(w.gh.pulls[notes_n]["head"], branch)
        self.assertFalse(w.gh.pulls[notes_n]["draft"])
        self.assertEqual(w.gh.pr_files(notes_n), [NOTES_PATH])
        self.assertEqual(w.bot_comments(notes_n),
                         [f"All four `{d.tag}` images resolve on MCR, so the tags in this PR are final."])
        # The train squash-merges its own PR once a maintainer approves it and its checks are green.
        d.later(minutes=15)
        d.tick()
        self.assertEqual(w.gh.merges, [])
        w.gh.approve(notes_n)
        d.later(minutes=15)
        d.tick()
        self.assertTrue(w.gh.pulls[notes_n]["merged"])
        self.assertEqual([(n, body["merge_method"]) for n, body in w.gh.merges], [(notes_n, "squash")])
        self.assertEqual(w.gh.commits[w.gh.refs["main"]]["message"],
                         f"docs(release-notes): fill image tags for v7.7.0 (#{notes_n})")
        self.assertIn(f"merged #{notes_n} as {w.gh.refs['main'][:8]}", history(d.st()))
        self.assertIn("merged", d.st()["releaseNotes"])

        d.finish_release()
        # The prod skill computes the soak end with bash arithmetic, so soakHours must be a JSON integer.
        prod = dict(w.skills.handled)["prodValidation"]
        self.assertEqual(json.dumps(prod["soakHours"]), "24")
        self.assertEqual((prod["configTestsRunId"], prod["configTestsOverride"]), (w.ado.last(979)["id"], None))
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
        self.assertEqual(w.requests(), [])
        self.assertEqual(w.cycle_issue(CY)["state"], "closed")

    def test_a_restarted_no_op_cycle_lets_the_bump_skill_release_without_new_commits(self):
        d = Drive(self)
        w = d.w
        bump = w.gh.push_main({VERSION_PATH: "7.6.1\n"}, "chore: release 7.6.1 (#1900)")
        d.go_live()
        d.at(2027, 1, 5, 14, 0)
        d.tick()
        d.at(2027, 1, 8, 21, 0)
        self.assertEqual(d.tick().get("phase"), "SKIPPED")
        d.comment("/release restart", n=int(w.cycle_issue(CY)["number"]))
        d.later(minutes=15)
        self.assertEqual(d.tick().get("phase"), "BUMP_SKILL")
        [req] = w.requests("bump")
        self.assertEqual((req["inputs"]["previousVersion"], req["inputs"]["baseSha"]), ("7.6.1", bump))
        self.assertIs(req["inputs"]["allowNoCommits"], True)

        def no_commits(inputs):
            # What the skill writes for an empty range: the heading and the four image tags, no entries.
            notes = w.gh.read(bump, NOTES_PATH)
            at = notes.index("## Release ")
            section = "\n".join(release_section(inputs["version"], inputs["releaseDate"]).splitlines()[:5])
            patch = (unified_patch(VERSION_PATH, w.gh.read(bump, VERSION_PATH), f"{inputs['version']}\n")
                     + unified_patch(NOTES_PATH, notes, notes[:at] + section + "\n\n" + notes[at:]))
            return dict(w.skills.outputs("bump", req["skill"], inputs), **{"changes.patch": patch})
        w.skills.verdicts["bump"] = no_commits
        self.assertEqual(w.skills.run_pending(), 1)
        d.later(minutes=15)
        self.assertEqual(d.tick().get("phase"), "BUMP_PR")
        section = releasenotes.section(w.gh.read("bot/release-7.7.0", NOTES_PATH), "7.7.0")
        self.assertEqual(section.splitlines()[0], "## Release 01-08-2027")
        self.assertEqual(len(section.splitlines()), 5)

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
        [req] = w.requests("bump")
        self.assertNotIn("allowNoCommits", req["inputs"])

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
        section = releasenotes.section(w.gh.read(d.st()["releaseNotes"]["branch"], NOTES_PATH), "7.7.0")
        self.assertIn(f"  + fix: merged while the bump PR was open ({w.gh.items[fix]['html_url']})", section)
        self.assertEqual(section.count(feat), 1)
        d.prod_deployed().images_published()
        (notes_n,) = w.open_bot_pulls()
        self.assertIn("listed 1 PR(s) that ship in this release", w.gh.items[notes_n]["body"])

    def test_a_bump_retried_on_the_skills_older_base_never_reverts_main(self):
        d = Drive(self).go_live().prep().cutoff()
        w = d.w
        w.gh.approve(d.dep)
        w.gh.merge_pr(d.dep)
        d.later(minutes=15)
        d.tick()
        d.later(minutes=15)
        d.tick()
        self.assertEqual(w.skills.run_pending(), 1)
        w.gh.push_main({"docs/after-the-skill.md": "kept\n"})
        w.gh.fail("POST", r"/pulls$", 502)  # the branch is committed on the newer main, then opening its PR fails
        d.later(minutes=15)
        self.assertGreaterEqual(w.tick(), 1)
        branch = "bot/release-7.7.0"
        head = w.gh.refs[branch]
        self.assertEqual(w.gh.read(branch, "docs/after-the-skill.md"), "kept\n")
        notes = w.gh.read("main", NOTES_PATH)
        w.gh.push_main({NOTES_PATH: notes.replace("for AKS clusters", "for AKS and Arc clusters", 1)},
                       "docs: retitle the release notes")  # the skill's patch now applies only to its own base
        d.new_subjects()
        d.later(minutes=15)
        d.tick()
        failed = f"{PREFIX} v7.7.0] FAILED: version bump PR could not be prepared"
        self.assertIn(failed, d.new_subjects())
        self.assertIn("would revert", html.unescape(next(e["htmlBody"] for e in w.emails if e["subject"] == failed)))
        self.assertEqual(w.gh.refs[branch], head)
        self.assertEqual(w.open_bot_pulls(), [])
        self.assertIn("failed", d.st()["bump"])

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

    def test_a_release_hold_is_checked_again_with_the_current_time_right_before_queueing(self):
        """A tick's checks use the time it started. One that starts on a business day and reaches 978's queue request
        after midnight PT, on a weekend or holiday, doesn't queue it, and the refused queue isn't counted."""
        d = Drive(self).go_live().prep().cutoff().bump().merge_bump().candidate().release()
        w = d.w
        w.ado.complete(d.rel["id"], result="failed")
        d.at(2027, 1, 16, 7, 58)  # Fri Jan 15 23:58 PST; the queue request is reached at Sat 00:01. Mon is MLK Day.
        d.comment("/release retry", n=w.cycle_issue(CY)["number"])
        w.lag = timedelta(minutes=3)
        st = d.tick()
        self.assertEqual((st.get("phase"), len(w.ado.runs(978))), ("RELEASE_HOLD", 1))
        self.assertEqual(st["phaseNote"], "not queueing Release (978): the PT business day ended while this tick ran; "
                                          "it waits until Mon Jan 18 2027 22:00 PST (06:00 UTC)")
        self.assertEqual([a for a in w.last_train.guard.actions if a.startswith("queue ")], [])
        w.lag = timedelta(0)
        d.at(2027, 1, 18, 18, 0)
        self.assertEqual(d.tick()["phaseNote"], "the release pipeline is queued at Mon Jan 18 2027 22:00 PST (06:00 UTC)")
        d.at(2027, 1, 19, 6, 0)
        self.assertEqual((d.tick().get("phase"), len(w.ado.runs(978))), ("RELEASE", 2))

    def test_a_canary_hold_is_checked_again_with_the_current_time_right_before_queueing(self):
        d = Drive(self).go_live().prep().cutoff().bump().merge_bump().candidate().release().prod_deployed()
        d.images_published().finish_release()
        w = d.w
        w.ado.complete(d.aks["id"], result="failed")
        d.at(2027, 1, 16, 7, 58)  # Fri Jan 15 23:58 PST; the queue request is reached at Sat 00:01. Mon is MLK Day.
        d.comment("/release retry", n=w.cycle_issue(CY)["number"])
        w.lag = timedelta(minutes=3)
        st = d.tick()
        self.assertEqual((st.get("phase"), len(w.ado.runs(1196))), ("CANARY_HOLD", 1))
        self.assertEqual(st["phaseNote"], "not queueing AKS extension rollout (1196): the PT business day ended while "
                                          "this tick ran; it waits until Mon Jan 18 2027 22:00 PST (06:00 UTC)")
        w.lag = timedelta(0)
        d.at(2027, 1, 19, 6, 0)
        self.assertEqual((d.tick().get("phase"), len(w.ado.runs(1196))), ("ROLLOUT_AKS", 2))

    def test_force_step_skips_a_hold_at_its_last_check_too(self):
        """--force-step RELEASE_HOLD skips the hold at both checks; the history says the time gate was skipped only
        when it was."""
        d = Drive(self).go_live().prep().cutoff().bump().merge_bump().candidate().release()
        w = d.w
        n, skipped = w.cycle_issue(CY)["number"], "time gate skipped (--force-step RELEASE_HOLD)"
        w.ado.complete(d.rel["id"], result="failed")
        d.at(2027, 1, 16, 7, 58)  # Fri Jan 15 23:58 PST; the queue request is reached at Sat 00:01
        d.comment("/release retry", n=n)
        w.lag = timedelta(minutes=3)
        st = d.tick(force_step="RELEASE_HOLD")
        self.assertEqual((st.get("phase"), len(w.ado.runs(978)), history(st).count(skipped)), ("RELEASE", 2, 1))
        w.lag = timedelta(0)
        w.ado.complete(w.ado.last(978)["id"], result="failed")
        d.at(2027, 1, 19, 18, 0)  # Tue 10:00 PST: neither check holds the queue
        d.comment("/release retry", n=n)
        st = d.tick(force_step="RELEASE_HOLD")
        self.assertEqual((st.get("phase"), len(w.ado.runs(978)), history(st).count(skipped)), ("RELEASE", 3, 1))

    def test_a_cycle_ready_before_its_canary_day_queues_1196_that_morning(self):
        d = Drive(self).go_live().prep().cutoff().bump().merge_bump().candidate().release().prod_deployed()
        d.images_published().prod_validated(at=(2027, 1, 12, 7, 0))  # Mon 23:00 PST, just after the soak
        w = d.w
        d.later(minutes=15)
        st = d.tick()  # 07:30 UTC: the prod verdict is READY
        self.assertEqual((st["phase"], w.ado.runs(1196)), ("CANARY_HOLD", []))
        self.assertIn("the AKS rollout is queued at Tue Jan 12 2027 06:00 PST (14:00 UTC) (the cycle's canary day)",
                      st["phaseNote"])
        d.at(2027, 1, 12, 13, 45)
        d.tick()
        self.assertEqual(w.ado.runs(1196), [])
        d.at(2027, 1, 12, 14, 0)
        self.assertEqual(d.tick().get("phase"), "ROLLOUT_AKS")
        self.assertEqual(len(w.ado.runs(1196)), 1)

    def test_a_config_test_waiver_reaches_both_validation_skills(self):
        d = Drive(self).go_live().prep().cutoff().bump().merge_bump().candidate(config_result="failed")
        w = d.w
        config = w.ado.last(979)
        d.comment("/release override-validation 979 hit a known flaky scenario", n=w.cycle_issue(CY)["number"])
        d.later(minutes=15)
        d.tick()
        d.later(minutes=15)
        d.tick()
        self.assertEqual(w.skills.run_pending(), 1)
        waiver = {"by": "alice", "reason": "979 hit a known flaky scenario", "runId": config["id"]}
        dev = dict(w.skills.handled)["devValidation"]
        self.assertEqual((dev["configTestsRunId"], dev["configTestsOverride"]), (None, waiver))
        d.later(minutes=15)
        self.assertEqual(d.tick().get("phase"), "RELEASE_HOLD")
        d.release().prod_deployed().images_published().prod_validated()
        prod = dict(w.skills.handled)["prodValidation"]
        self.assertEqual((prod["configTestsRunId"], prod["configTestsOverride"]), (None, waiver))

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


class CandidateSearchTest(unittest.TestCase):
    """CANDIDATE looks for the bump merge commit's 440 run among the runs on main queued since an hour before the
    merge, a page at a time."""

    def test_the_candidate_is_the_commits_newest_main_run_even_behind_a_page_of_newer_runs(self):
        d = Drive(self).go_live().prep().cutoff().bump().merge_bump()
        w = d.w
        merged = parse_iso(d.st()["bump"]["mergedAt"])
        # ADO's clock runs behind GitHub's: the commit's CI run and a later manual run of it look queued before it
        # merged. Then 150 runs of other commits, and a newer run of the same commit on another branch.
        w.ado.add_build(440, number=d.tag, sha=d.sha, queued=merged - timedelta(minutes=10))
        newest = w.ado.add_build(440, number=d.tag, sha=d.sha, reason="manual", queued=merged - timedelta(minutes=5))
        for i in range(150):
            w.ado.add_build(440, queued=merged + timedelta(seconds=i))
        w.ado.add_build(440, number=d.tag, branch="refs/heads/sre-agent/fix", sha=d.sha,
                        queued=merged + timedelta(minutes=5))
        d.new_subjects()
        d.later(hours=2)
        st = d.tick()
        self.assertEqual((st["candidate"].get("buildId"), st["candidate"].get("tag")), (newest["id"], d.tag))
        self.assertEqual([s for s in d.new_subjects() if "ACTION REQUIRED" in s], [])

    def test_a_search_that_cant_read_every_run_says_so_and_never_reports_no_build(self):
        d = Drive(self).go_live().prep().cutoff().bump().merge_bump()
        w = d.w
        self.assertEqual(d.st()["phaseNote"], f"waiting for the 440 build of {d.sha[:8]}")
        self.assertEqual([s for s in d.new_subjects() if "version bump commit" in s], [])
        merged = parse_iso(d.st()["bump"]["mergedAt"])
        w.ado.add_build(440, number=d.tag, sha=d.sha, queued=merged + timedelta(minutes=1))
        for i in range(25):
            w.ado.add_build(440, queued=merged + timedelta(minutes=2, seconds=i))
        with mock.patch.multiple(cycle, CANDIDATE_PAGE=10, CANDIDATE_PAGES=2):
            d.later(minutes=15)
            st = d.tick()
            self.assertEqual(d.new_subjects(),
                             [f"{PREFIX} v7.7.0] ACTION REQUIRED: couldn't find the build of the version bump commit"])
            # Two pages of 10 overlap where runs share a second, so it reads more than one page and at most two.
            since = fmt_pt(merged - timedelta(hours=1))
            self.assertRegex(html.unescape(w.emails[-1]["htmlBody"]),
                             rf"among the runs on main queued since {re.escape(since)}\. It read only the newest "
                             r"(1[1-9]|20) of them, and none of those is a run of that commit; an older one may exist\.")
            self.assertRegex(st["phaseNote"], rf"^couldn't read every Build \(440\) run on main queued since "
                                              rf"{re.escape(since)}, only the newest (1[1-9]|20), and none of them is "
                                              rf"a run of {d.sha[:8]}$")
            d.later(hours=2)
            d.tick()
            self.assertEqual(d.new_subjects(), [])
            # A new run of the commit is the newest, so the next tick finds it.
            new = w.ado.add_build(440, number=d.tag, sha=d.sha, reason="manual")
            d.later(minutes=30)
            self.assertEqual(d.tick()["candidate"].get("buildId"), new["id"])
            self.assertEqual(d.new_subjects(), [])


class DeployWindowTest(unittest.TestCase):
    """The dev skill's deployWindows when other main 440 runs deploy to the dev clusters around the candidate."""

    def windows(self, budget: int, *runs, prs: int = 0) -> tuple:
        """Drive to dev validation with extra main 440 runs, each (queued, deploying[, finished]) relative to t0, when
        the candidate (queued 10 minutes before) starts deploying, and `prs` running PR builds. Returns the skill's
        deployWindows, t0 and the extra runs; the candidate's deploys finish at t0+3h (Arc t0+3h04)."""
        d = Drive(self).go_live().prep().cutoff().bump().merge_bump()
        w = d.w
        w.cfg["ado"]["maxWindowBuilds"] = budget
        t0, added = w.now, []
        for queued, deploying, *finished in runs:
            b = w.ado.add_build(440, queued=t0 + queued)
            tl = Timeline()
            stage = tl.stage("Deploy", start=t0 + deploying)
            for job in w.cfg["ado"]["candidateJobs"].values():
                tl.job(job, stage, start=t0 + deploying, finish=t0 + deploying + timedelta(minutes=5))
            w.ado.set_timeline(b["id"], tl)
            if finished:
                w.ado.complete(b["id"], when=t0 + finished[0])
            added.append(b)
        for _ in range(prs):
            w.ado.add_build(440, branch="refs/pull/1900/merge", reason="pullRequest")
        d.candidate()
        return dict(w.skills.handled)["devValidation"]["deployWindows"], t0, added

    def test_the_earliest_deploy_after_the_candidate_ends_the_window_whatever_the_queue_order(self):
        # a was queued before b but deployed after it. c was queued after b deployed, so it can't have deployed
        # before b and isn't read: a budget of 2 timelines is enough.
        windows, t0, (a, b, c) = self.windows(2, (timedelta(minutes=-5), timedelta(hours=4)),
                                              (timedelta(minutes=-2), timedelta(hours=3, minutes=30)),
                                              (timedelta(hours=3, minutes=45), timedelta(hours=4, minutes=10)))
        for cluster, win in windows.items():
            self.assertEqual((win["to"], win["replacedBy"], win["complete"]),
                             (iso(t0 + timedelta(hours=3, minutes=30)), {"buildId": b["id"], "tag": b["buildNumber"]},
                              True), cluster)

    def test_a_run_queued_before_the_candidate_can_end_its_window(self):
        # b was queued before the candidate and deployed after it. a finished before the candidate deployed, so it
        # isn't read: a budget of 1 timeline is enough.
        windows, t0, (a, b) = self.windows(1, (timedelta(hours=-5), timedelta(hours=-2), timedelta(hours=-1)),
                                           (timedelta(minutes=-30), timedelta(hours=3, minutes=20)))
        for cluster, win in windows.items():
            self.assertEqual((win["to"], win["replacedBy"], win["complete"]),
                             (iso(t0 + timedelta(hours=3, minutes=20)), {"buildId": b["id"], "tag": b["buildNumber"]},
                              True), cluster)

    def test_a_window_is_incomplete_when_the_timeline_budget_runs_out(self):
        # The budget ran out after a, before b, which deployed first: a's deploy is only an upper bound.
        windows, t0, (a, b) = self.windows(1, (timedelta(minutes=-5), timedelta(hours=4)),
                                           (timedelta(minutes=-2), timedelta(hours=3, minutes=30)))
        for cluster, win in windows.items():
            self.assertEqual((win["to"], win["replacedBy"], win["complete"]),
                             (iso(t0 + timedelta(hours=4)), {"buildId": a["id"], "tag": a["buildNumber"]}, False),
                             cluster)

    def test_a_window_is_incomplete_when_an_ado_build_list_is_full(self):
        windows, _, _ = self.windows(15, prs=100)
        self.assertEqual({(win["to"], win["complete"]) for win in windows.values()}, {(None, False)})


class MergeTest(unittest.TestCase):
    """The train squash-merges the bot PRs that gate the release or are its own, once approved and green."""

    def test_the_train_merges_its_version_bump_pr_once_approved_and_green(self):
        d = Drive(self).go_live().prep().cutoff().bump()
        w, n = d.w, d.bump_pr
        d.new_subjects()
        d.later(minutes=15)
        self.assertEqual(d.tick().get("phase"), "BUMP_PR")
        w.gh.approve(n)
        d.later(minutes=15)
        st = d.tick()
        main = w.gh.refs["main"]
        self.assertEqual((st["phase"], st["bump"]["mergedSha"]), ("CANDIDATE", main))
        self.assertEqual(w.gh.commits[main]["message"], f"chore: release 7.7.0 (#{n})")
        self.assertEqual(w.gh.merges, [(n, {"merge_method": "squash", "sha": w.gh.pulls[n]["head_sha"],
                                            "commit_title": f"chore: release 7.7.0 (#{n})"})])
        self.assertIn(f"merged #{n} as {main[:8]}", history(st))
        self.assertEqual(d.new_subjects(), [])

    def test_the_train_merges_an_approved_green_gating_dependabot_pr(self):
        d = Drive(self).go_live().prep().cutoff()
        w = d.w
        w.gh.approve(d.dep)
        d.later(minutes=15)
        st = d.tick()
        main = w.gh.refs["main"]
        self.assertTrue(w.gh.pulls[d.dep]["merged"])
        self.assertEqual(w.gh.commits[main]["message"], f"{w.gh.items[d.dep]['title']} (#{d.dep})")
        self.assertIn(f"merged #{d.dep} as {main[:8]}", history(st))
        self.assertEqual(st["gating"]["prs"], [])
        d.later(minutes=15)
        d.tick()
        self.assertEqual(w.skills.run_pending(), 1, "nothing gates the release, so the version bump starts")

    def test_a_pr_with_more_reviews_than_the_train_reads_is_never_merged(self):
        d = Drive(self).go_live().prep().cutoff()
        w = d.w
        w.gh.approve(d.dep)
        head = w.gh.head_sha(d.dep)

        def review(i, login, state):
            return {"id": i, "user": {"login": login, "type": "User"}, "state": state, "commit_id": head}

        # The head's approval and 999 comments fill the 10 pages the train reads; the request for changes is 1,001st.
        w.gh.pulls[d.dep]["reviews"] = ([review(1, "bob", "APPROVED")]
                                        + [review(i, "bob", "COMMENTED") for i in range(2, 1001)]
                                        + [review(1001, "alice", "CHANGES_REQUESTED")])
        d.later(minutes=15)
        st = d.tick()
        self.assertFalse(w.gh.pulls[d.dep]["merged"])
        self.assertEqual(w.gh.called("PUT", r"/merge$"), [])
        self.assertEqual([p["needs"] for p in st["gating"]["prs"] if p["number"] == d.dep],
                         [["merge by hand once approved (too many reviews for the train to read)"]])

    def test_human_prs_are_never_merged(self):
        d = Drive(self).go_live().prep()
        w = d.w
        n = w.gh.add_pr("fix: a gating fix", author="carol", labels=[GATING_LABEL])
        for pr in (n, d.feat):
            w.gh.approve(pr)
        d.later(minutes=15)
        st = d.tick()
        self.assertEqual({p["number"]: p["needs"] for p in st["gating"]["prs"]},
                         {d.dep: ["approval"], n: ["merge (approved, checks green)"]})
        self.assertEqual((w.gh.pulls[n]["merged"], w.gh.pulls[d.feat]["merged"]), (False, False))
        self.assertEqual(w.gh.called("PUT", r"/merge$"), [])

    def test_only_an_approval_from_someone_with_write_access_lets_the_train_merge(self):
        d = Drive(self).go_live().prep().cutoff()
        w = d.w
        d.new_subjects()
        w.gh.approve(d.dep, by="mallory")  # read access
        d.later(minutes=15)
        st = d.tick()
        self.assertEqual({p["number"]: p["needs"] for p in st["gating"]["prs"]}, {d.dep: ["approval"]})
        w.gh.approve(d.dep)  # bob: admin
        w.gh.fail("GET", r"/collaborators/bob/permission$", 502, times=2)
        for _ in range(2):
            d.later(minutes=15)
            self.assertGreaterEqual(w.tick(), 1)
        self.assertEqual(w.gh.called("PUT", r"/merge$"), [], "merged although the approver's access couldn't be read")
        self.assertEqual(d.new_subjects(), [f"{PREFIX}] ERROR: conductor error in cycle {CY} GATE"])
        d.later(minutes=15)
        d.tick()
        self.assertTrue(w.gh.pulls[d.dep]["merged"])

    def test_an_approval_of_an_earlier_commit_doesnt_let_the_train_merge(self):
        d = Drive(self).go_live().prep().cutoff()
        w = d.w
        w.gh.approve(d.dep)
        # Dependabot pushes to the branch after the approval, and CI on the new commit passes.
        w.gh.commit_on(w.gh.pulls[d.dep]["head"], {"otelcollector/fluent-bit/src/go.mod": "module z\n"}, "Bump again")
        w.gh.checks[w.gh.head_sha(d.dep)] = "SUCCESS"
        d.later(minutes=15)
        st = d.tick()
        self.assertEqual(w.gh.called("PUT", r"/merge$"), [])
        self.assertEqual({p["number"]: p["needs"] for p in st["gating"]["prs"]},
                         {d.dep: ["re-approval (new commits since the last approval)"]})
        w.gh.approve(d.dep)
        d.later(minutes=15)
        d.tick()
        self.assertTrue(w.gh.pulls[d.dep]["merged"])

    def test_the_checklist_never_promises_a_merge_the_train_wont_make(self):
        d = Drive(self).go_live().prep().cutoff()
        w = d.w
        w.gh.approve(d.dep)
        head = w.gh.head_sha(d.dep)
        del w.gh.checks[head]  # no check has reported on the head commit, which GitHub still calls clean
        self.assertEqual(w.gh.merge_state(d.dep), "clean")
        d.later(minutes=15)
        st = d.tick()
        self.assertEqual(w.gh.called("PUT", r"/merge$"), [])
        self.assertEqual({p["number"]: p["needs"] for p in st["gating"]["prs"]},
                         {d.dep: ["checks: none has reported on the head commit (start CI, or merge by hand)"]})
        # Checks pass, but GitHub doesn't count the approval (for example, the approver isn't a code owner).
        w.gh.checks[head] = "SUCCESS"
        blocked, merge_state = {d.dep}, w.gh.merge_state
        w.gh.merge_state = lambda n: "blocked" if n in blocked else merge_state(n)
        d.later(minutes=15)
        st = d.tick()
        self.assertEqual(w.gh.called("PUT", r"/merge$"), [])
        self.assertEqual({p["number"]: p["needs"] for p in st["gating"]["prs"]},
                         {d.dep: ["an approval main's rules count (GitHub reports it blocked: a code owner must "
                                  "approve, and not the person who pushed last)"]})
        blocked.clear()
        d.later(minutes=15)
        d.tick()
        self.assertTrue(w.gh.pulls[d.dep]["merged"])

    def test_a_merge_github_refuses_is_retried_on_the_next_tick(self):
        d = Drive(self).go_live().prep().cutoff().bump()
        w, n = d.w, d.bump_pr
        d.new_subjects()
        w.gh.approve(n)
        w.gh.fail("PUT", rf"/pulls/{n}/merge$", 405)
        w.gh.fail("PUT", rf"/pulls/{n}/merge$", 409)
        for code in (405, 409):
            d.later(minutes=15)
            self.assertEqual(d.tick().get("phase"), "BUMP_PR")
            self.assertTrue(any(line.endswith(f"#{n} wasn't merged (HTTP {code}); retrying next tick")
                                for line in w.logs))
        d.later(minutes=15)
        self.assertEqual(d.tick().get("phase"), "CANDIDATE")
        self.assertEqual(len(w.gh.called("PUT", rf"/pulls/{n}/merge$")), 3)
        self.assertEqual(d.new_subjects(), [])

    def test_a_dry_run_lists_every_merge_and_goes_on_to_the_gate(self):
        d = Drive(self).go_live()
        w = d.w
        other = w.gh.add_pr("Bump golang.org/x/text from 0.23.0 to 0.25.0 in /otelcollector/fluent-bit/src",
                            head="dependabot/go_modules/otelcollector/fluent-bit/src/golang.org/x/text-0.25.0",
                            author="dependabot[bot]", author_type="Bot",
                            files={"otelcollector/fluent-bit/src/go.mod": "module y\n"})
        d.prep()
        d.at(2027, 1, 7, 21, 0)
        d.tick()
        for n in (d.dep, other):
            w.gh.approve(n)
        d.at(2027, 1, 8, 21, 0)
        self.assertEqual(d.tick(dry_run=True)["phase"], "PREGATE", "a dry run saves nothing")
        actions = w.last_train.guard.actions
        self.assertCountEqual([a for a in actions if a.startswith("squash-merge ")],
                              [f"squash-merge PR #{n} at {w.gh.head_sha(n)[:8]}" for n in (d.dep, other)])
        self.assertEqual(w.gh.called("PUT", r"/merge$"), [])
        self.assertFalse(any("wasn't merged" in line for line in w.logs))
        # The tick goes on past the scan: the cutoff moves the cycle to GATE, where both PRs still block the bump.
        self.assertEqual(w.last_train.runners[CY].st["phase"], "GATE")
        self.assertTrue(any("ACTION REQUIRED: version bump blocked: 2 gating PR(s) open" in a for a in actions))


class WindowsRehostTest(unittest.TestCase):
    """A Windows ME/MA bump waits for a maintainer to upload the feed package to the draft release the train made."""

    ME, MA = "2.2026.1211.1000", "47.16.2"

    def drive(self, latest: dict) -> Drive:
        """Before go-live: main has the real pin files and the feeds offer `latest`."""
        d = Drive(self)
        w = d.w
        w.cfg["memdsd"]["enabled"] = True
        w.gh.push_main(pin_files(), "chore: pin the ME/mdsd/MA versions")
        patcher = mock.patch.object(memdsd, "discover", return_value=dict(CURRENT, **latest))
        patcher.start()
        self.addCleanup(patcher.stop)
        return d

    @staticmethod
    def feed_package(w: World, component: str, version: str) -> tuple:
        """(tag, asset, bytes) of a Windows package on the msazure feed."""
        names = memdsd.rehost_names(memdsd.REHOST_KINDS[component], version)
        data = f"{names['asset']} from the feed".encode()
        w.feed[memdsd.feed_package_url(names["feedId"], version)] = data
        return names["tag"], names["asset"], data

    def test_waits_for_the_upload_then_requests_the_upgrade(self):
        d = self.drive({"mdsd": "1.47.0", "meWindows": self.ME})
        w = d.w
        tag, asset, data = self.feed_package(w, "meWindows", self.ME)
        sha = hashlib.sha256(data).hexdigest()
        d.go_live().prep()
        md = d.st()["memdsd"]
        self.assertEqual((md["status"], md["windowsDeadline"]), ("windows-wait", "2027-01-07T14:00:00Z"))
        rel = w.gh.releases[tag]
        self.assertEqual((rel["draft"], rel["prerelease"], rel["assets"]), (True, True, []))
        self.assertIn(f"SHA256: `{sha}`", rel["body"])
        upload = f"{PREFIX} v7.7.0] ACTION REQUIRED: upload {asset} to draft release {tag}"
        self.assertEqual(w.subjects(tag), [upload])
        body = html.unescape(next(e["htmlBody"] for e in w.emails if e["subject"] == upload))
        for step in (f"gh release upload {tag} {asset} --repo Azure/prometheus-collector",
                     f"gh release edit {tag} --draft=false --repo Azure/prometheus-collector", sha):
            self.assertIn(step, body)
        self.assertEqual(w.requests(), [])

        d.later(minutes=15)
        d.tick()
        self.assertEqual(w.subjects(tag), [upload], "the upload email is sent once")
        w.gh.upload_asset(tag, asset, b"not the feed package")
        d.later(minutes=15)
        d.tick()
        mismatch = f"{PREFIX} v7.7.0] ACTION REQUIRED: {asset} on release {tag} doesn't match the feed package"
        self.assertEqual(w.subjects(tag), [upload, mismatch])
        body = html.unescape(w.emails[-1]["htmlBody"])
        self.assertIn(hashlib.sha256(b"not the feed package").hexdigest(), body)
        self.assertIn(sha, body)

        w.gh.upload_asset(tag, asset, data)
        d.later(minutes=15)
        d.tick()
        self.assertEqual(d.st()["memdsd"]["status"], "windows-wait", "the release is still a draft")
        w.gh.publish_release(tag)
        d.later(minutes=15)
        d.tick()
        self.assertEqual(d.st()["memdsd"]["status"], "pending")
        self.assertEqual(w.skills.run_pending(), 1)
        inputs = dict(w.skills.handled)["memdsd"]
        self.assertEqual(inputs["targets"], {"mdsd": "1.47.0", "meWindows": self.ME})
        rehosted = inputs["rehosted"]["meWindows"]
        self.assertEqual((rehosted["tag"], rehosted["sha256"], rehosted["feed"]["url"]),
                         (tag, sha, memdsd.feed_package_url("mdmmetricsextension", self.ME)))
        self.assertEqual(w.subjects(tag), [upload, mismatch])
        self.assertEqual([c for c in w.gh.calls if "/assets" in c[1]], [], "the train never uploads")

    def test_packages_not_published_by_the_deadline_move_to_the_next_cycle(self):
        d = self.drive({"mdsd": "1.47.0", "meWindows": self.ME, "maWindows": self.MA})
        w = d.w
        me_tag = self.feed_package(w, "meWindows", self.ME)[0]
        ma_tag, ma_asset, ma_data = self.feed_package(w, "maWindows", self.MA)
        d.go_live().prep()
        w.gh.upload_asset(ma_tag, ma_asset, ma_data)
        w.gh.publish_release(ma_tag)
        d.at(2027, 1, 7, 13, 45)
        d.tick()
        self.assertEqual(d.st()["memdsd"]["status"], "windows-wait")
        d.at(2027, 1, 7, 14, 0)
        d.tick()
        md = d.st()["memdsd"]
        self.assertEqual((md["status"], md["deferred"]), ("pending", ["meWindows"]))
        deferred = [f"{PREFIX} v7.7.0] ACTION REQUIRED: Windows ME/MA bump moved to the next cycle"]
        self.assertEqual(w.subjects("Windows ME/MA"), deferred)
        self.assertEqual(w.skills.run_pending(), 1)
        inputs = dict(w.skills.handled)["memdsd"]
        self.assertEqual(inputs["targets"], {"mdsd": "1.47.0", "maWindows": self.MA})
        self.assertEqual(sorted(inputs["rehosted"]), ["maWindows"])
        self.assertTrue(w.gh.releases[me_tag]["draft"], "the next cycle reuses the draft")
        d.later(minutes=15)
        d.tick()
        self.assertEqual(w.subjects("Windows ME/MA"), deferred)

    def test_a_restart_after_its_skill_request_expired_runs_the_upgrade_step_again(self):
        d = self.drive({"mdsd": "1.47.0", "meWindows": self.ME})
        w = d.w
        tag, asset, data = self.feed_package(w, "meWindows", self.ME)
        d.go_live().prep()
        w.gh.upload_asset(tag, asset, data)
        w.gh.publish_release(tag)
        d.later(minutes=15)
        d.tick()
        self.assertEqual(d.st()["memdsd"]["status"], "pending")
        n = int(w.cycle_issue(CY)["number"])
        d.comment("/release skip", n=n)
        d.later(minutes=15)
        self.assertEqual(d.tick().get("phase"), "SKIPPED")
        self.assertEqual([r["status"] for r in w.requests("memdsd")], ["expired"])
        d.comment("/release restart", n=n)
        d.later(minutes=15)
        self.assertEqual(d.tick().get("phase"), "PREGATE")
        self.assertEqual(w.subjects("ME/mdsd/MA upgrade step"), [], "the expired request isn't a failure")
        old, new = w.requests("memdsd")
        md = d.st()["memdsd"]
        self.assertEqual((old["status"], new["status"], md["status"], md["requestId"], md["retries"]),
                         ("expired", "pending", "pending", new["id"], 1))
        self.assertEqual(new["inputs"]["targets"], {"mdsd": "1.47.0", "meWindows": self.ME})
        self.assertEqual(len(w.subjects(tag)), 1, "the published release is reused")
        [reply] = [c for c in w.bot_comments(n) if c.startswith("> /release restart")]
        self.assertTrue(reply.endswith(" The ME/mdsd/MA upgrade step runs again on the next tick."), reply)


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
        self.assertNotIn("doneRequestId", d.st()["devValidation"])
        self.assertEqual(d.new_subjects(), [])
        d.later(minutes=15)
        d.tick()
        self.assertEqual(d.new_subjects(), [f"{PREFIX} v7.7.0] ACTION REQUIRED: dev validation NOT_READY for {d.tag}"])
        dv = d.st()["devValidation"]
        self.assertEqual(dv["doneRequestId"], dv["requestId"])
        d.later(minutes=15)
        self.assertEqual(d.tick().get("phase"), "VALIDATE_DEV")
        self.assertEqual(d.new_subjects(), [])
        self.assertEqual(w.ado.runs(978), [])

    def test_release_notes_emails_are_retried_without_repeating_the_pr_changes(self):
        d = Drive(self).go_live().prep().cutoff().bump().merge_bump().candidate().release().prod_deployed()
        w = d.w
        self.assertEqual(w.open_bot_pulls(), [])
        d.new_subjects()
        w.fail_email("APPROVAL NEEDED: release-notes PR")
        w.publish_images(d.tag)
        d.later(minutes=15)
        self.assertGreaterEqual(w.tick(), 1)
        (notes_n,) = w.open_bot_pulls()

        def mcr_comments():
            return [c for c in w.bot_comments(notes_n) if "images resolve on MCR" in c]
        rn = d.st()["releaseNotes"]
        self.assertEqual(rn["verified"], d.tag)
        self.assertNotIn("ready", rn)
        self.assertEqual(len(mcr_comments()), 1)
        self.assertEqual(d.new_subjects(), [])
        d.later(minutes=15)
        d.tick()
        self.assertEqual(d.new_subjects(), [f"{PREFIX} v7.7.0] APPROVAL NEEDED: release-notes PR #{notes_n}"])
        self.assertIn("ready", d.st()["releaseNotes"])
        self.assertEqual(len(mcr_comments()), 1)
        self.assertEqual(w.open_bot_pulls(), [notes_n])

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

    def drive(self, api, configured: bool = True, submit: bool = False) -> Drive:
        """The first cycle up to 978 publishing its images, with SafeFly calls going to `api`."""
        cfg = load_cfg()
        if configured:
            cfg["safefly"].update(serviceId="11111111-2222-4333-8444-555555555555",
                                  changeTypeId="66666666-7777-4888-9999-aaaaaaaaaaaa", leaseIds=["lease-1"],
                                  extraAnswers={"core.anticipated_start": "{start}", "core.anticipated_end": "{end}"})
        cfg["safefly"]["submit"] = submit
        d = Drive(self, cfg=cfg)
        w = d.w
        w.safefly_factory = lambda guard: SafeFly(w.cfg, lambda: "sf-token", guard, w.log, request=api)
        return d.go_live().prep().cutoff().bump().merge_bump().candidate().release().prod_deployed().images_published()

    def queue_rollout(self, api: FakeSafeFlyApi, configured: bool = True, submit: bool = False) -> Drive:
        """The first cycle up to 1196 being queued (Tue Jan 12), with SafeFly calls going to `api`."""
        return self.drive(api, configured, submit).finish_release()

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
        self.assertEqual(api.submits, [], "safefly.submit is off")

    def test_submits_the_saved_draft_when_submit_is_on(self):
        api = FakeSafeFlyApi(questions=self.FORM)
        d = self.queue_rollout(api, submit=True)
        rid, sf = d.aks["id"], d.st()["aks"]["safefly"]
        (submit,) = api.submits
        self.assertEqual(submit["url"], "https://safeflyv2.live.azure.com/api/v1.0/requests/submit")
        self.assertEqual(submit["body"], api.saves[1]["body"])
        self.assertEqual((sf["submitted"], sf.get("submitError")), ("2027-01-12T17:00:00Z", None))
        self.assertIn(f"SafeFly request SF-1001 submitted for AKS rollout run {rid}", history(d.st()))
        self.assertIn(f"<li>The SafeFly request <a href=\"{sf['url']}\">SafeFly SF-1001</a> for this run is submitted "
                      "for its reviewers; SafeFly doesn't gate the EV2 approval.</li>", self.canary_steps(d))
        self.assertEqual(len(api.submits), 1)

    def test_a_failed_submit_is_not_retried_and_the_email_asks_for_it(self):
        api = FakeSafeFlyApi(questions=self.FORM, fail_submit=500)
        d = self.queue_rollout(api, submit=True)
        sf = d.st()["aks"]["safefly"]
        self.assertEqual((sf["submitError"], sf.get("submitted")), ("SafeFly submit failed: HTTP 500", None))
        self.assertIn("SafeFly request SF-1001 wasn't submitted: SafeFly submit failed: HTTP 500", history(d.st()))
        self.assertIn(f"<li>Submit the SafeFly draft <a href=\"{sf['url']}\">SafeFly SF-1001</a> for this run. The "
                      "train couldn't submit it. SafeFly doesn't gate the EV2 approval.</li>", self.canary_steps(d))
        self.assertEqual(len(api.submits), 1, "a failed submit is never retried")
        self.assertEqual(d.phase(), "ROLLOUT_ARC")

    def test_a_submit_the_guard_holds_back_is_not_recorded(self):
        api = FakeSafeFlyApi(questions=self.FORM)
        with mock.patch.object(SafeFly, "submit", return_value=None) as submit:
            d = self.queue_rollout(api, submit=True)
        sf = d.st()["aks"]["safefly"]
        self.assertEqual(submit.call_count, 1)
        self.assertEqual((sf.get("submitted"), sf.get("submitError")), (None, None))
        self.assertFalse([e for e in history(d.st()) if "submitted for AKS rollout run" in e])
        self.assertIn(f"<li>Submit the SafeFly draft <a href=\"{sf['url']}\">SafeFly SF-1001</a> for this run. SafeFly "
                      "doesn't gate the EV2 approval.</li>", self.canary_steps(d))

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
