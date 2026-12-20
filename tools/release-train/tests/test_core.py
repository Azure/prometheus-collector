import io
import json
import os
import re
import unittest
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from unittest import mock

from release_train import commands, net, state, tz
from release_train import github as github_mod
from release_train.ado import Ado, NotCancelled, NotQueued
from release_train.cycle import fill_template
from release_train.github import ActorMismatch, GitHub, IncompleteListing, StaleBase
from release_train.guard import CONFIRM_ROUNDS, DryRunStop, Guard, Stopped, StopUnknown
from release_train.lease import LeaseLost
from release_train.notifier import ApprovalTracker, Email, Link, Notifier, Table, approval_email
from release_train.schedule import Calendar

CONFIG = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "config.json")


def load_cfg():
    with open(CONFIG, encoding="utf-8") as fh:
        return json.load(fh)


def utc(*args):
    return datetime(*args, tzinfo=tz.UTC)


class FakeClock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


class FillTemplateTests(unittest.TestCase):
    TEMPLATE = "# PR Description\r\n\r\n# Tests Checklist\r\n\r\n- [ ] Have new tests been added?\r\n  - [ ] `windows`\r\n"

    def test_description_goes_under_the_heading_once(self):
        body = fill_template(self.TEMPLATE, "# PR Description\r\n\r\nBumps ME.\r\n", "Opened by the release train.")
        self.assertEqual(body.count("# PR Description"), 1, body)
        self.assertTrue(body.startswith("# PR Description\n\nBumps ME.\n"), body)
        self.assertNotIn("\r", body)
        self.assertIn("\n  - [ ] `windows` _(N/A: automated release-train PR)_\n", body)
        self.assertTrue(body.endswith("\n\n---\nOpened by the release train.\n"), body)


class GuardTests(unittest.TestCase):
    def test_dry_run_logs_and_blocks(self):
        logs = []
        g = Guard(dry_run=True, log=logs.append)
        self.assertFalse(g.permit("comment on #1"))
        self.assertEqual(logs, ["DRY-RUN: would comment on #1"])
        with self.assertRaises(DryRunStop):
            g.permit("open PR", needs_result=True)
        self.assertEqual(g.actions, ["comment on #1", "open PR"])

    def test_stop_check_is_rechecked_with_throttle_and_bypass(self):
        clock = FakeClock()
        reason = {"value": None}
        calls = []

        def check():
            calls.append(clock.t)
            return reason["value"]

        g = Guard(dry_run=False, log=lambda _m: None, stop_check=check, recheck_seconds=20, clock=clock)
        self.assertTrue(g.permit("a"))
        reason["value"] = "emergency"
        clock.t = 5
        self.assertTrue(g.permit("b"))  # within the recheck interval
        self.assertTrue(g.permit("bookkeeping", bypass=True))
        clock.t = 25
        with self.assertRaises(Stopped):
            g.permit("c")
        with self.assertRaises(Stopped):  # sticky once stopped
            g.permit("d")
        self.assertTrue(g.permit("state write", bypass=True))
        self.assertEqual(calls, [0, 25])
        g.clear_stopped()
        reason["value"] = None
        self.assertTrue(g.permit("e"))

    def test_the_lease_is_checked_before_every_live_write_even_with_bypass(self):
        calls = []

        def lease_check():
            calls.append(len(calls))
            if len(calls) == 3:
                raise Stopped("the release-train lease is no longer held")

        live = Guard(dry_run=False, log=lambda _m: None, lease_check=lease_check)
        self.assertTrue(live.permit("a"))
        self.assertTrue(live.permit("state write", bypass=True))
        with self.assertRaises(Stopped):
            live.permit("b", bypass=True)
        self.assertEqual((live.actions, len(calls)), (["a", "state write"], 3))
        dry = Guard(dry_run=True, log=lambda _m: None, lease_check=lambda: self.fail("a dry run holds no lease"))
        self.assertFalse(dry.permit("c"))

    def test_the_stop_state_is_read_again_when_the_lease_check_outlasts_the_recheck_interval(self):
        """A lease check can be slow (a re-read of the lease refs or a renewal). When it takes the last stop read past
        the interval, the stop state is read again, unless bypassed, and the lease is still checked last: a stop that
        arrived meanwhile blocks the write. A fast lease check reads nothing more, and a lost lease raises at once."""

        def permit(lease_seconds, stop_at=None, bypass=False):
            clock, calls, steps = FakeClock(), [], list(lease_seconds)

            def stop_check():
                calls.append("stop")
                return "@bob stopped the train" if stop_at is not None and clock.t >= stop_at else None

            def lease_check():
                calls.append("lease")
                step = steps.pop(0)
                clock.t += 25.0 if step == "lost" else step
                if step == "lost":
                    raise LeaseLost("another run holds the lease")

            guard = Guard(False, lambda _m: None, stop_check=stop_check, clock=clock, lease_check=lease_check)
            try:
                outcome = guard.permit("write", bypass=bypass)
            except Stopped as exc:
                outcome = type(exc).__name__
            return outcome, calls, guard.actions

        self.assertEqual(permit([25.0], stop_at=25), ("Stopped", ["stop", "lease", "stop"], []))
        self.assertEqual(permit([25.0, 0.0]), (True, ["stop", "lease", "stop", "lease"], ["write"]))
        self.assertEqual(permit([25.0, "lost"]), ("LeaseLost", ["stop", "lease", "stop", "lease"], []))
        self.assertEqual(permit([25.0], stop_at=25, bypass=True), (True, ["lease"], ["write"]))
        self.assertEqual(permit([5.0]), (True, ["stop", "lease"], ["write"]))
        self.assertEqual(permit(["lost"], stop_at=25), ("LeaseLost", ["stop", "lease"], []))

    def test_a_write_is_refused_while_every_lease_check_outlasts_the_recheck_interval(self):
        """Fail closed: when each lease check leaves the last stop read stale, the write is refused after
        CONFIRM_ROUNDS rounds, and so are later ones, without reading anything, until the stop state is evaluated
        again. A bypassed write still needs only its lease check."""
        clock, calls, slow = FakeClock(), [], [25.0]

        def lease_check():
            calls.append("lease")
            clock.t += slow[0]

        guard = Guard(False, lambda _m: None, stop_check=lambda: calls.append("stop"), clock=clock,
                      lease_check=lease_check)
        for desc in ("a", "b"):
            with self.subTest(desc=desc), self.assertRaises(StopUnknown):
                guard.permit(desc)
        self.assertEqual(calls, ["stop", "lease"] * CONFIRM_ROUNDS)
        self.assertTrue(guard.permit("c", bypass=True))
        self.assertEqual((calls[2 * CONFIRM_ROUNDS:], guard.actions), (["lease"], ["c"]))
        guard.clear_stopped()
        slow[0] = 0.0
        self.assertTrue(guard.permit("d"))
        self.assertEqual((calls[2 * CONFIRM_ROUNDS + 1:], guard.actions), (["stop", "lease"], ["c", "d"]))


class NotifierTests(unittest.TestCase):
    URL = "https://prod-00.westus2.logic.azure.com/workflows/abc/triggers/manual/paths/invoke"

    def setUp(self):
        self.cfg = load_cfg()
        self.posts = []
        self.gstate = {}
        self.now = utc(2027, 1, 11, 18, 0)

    def notifier(self, dry_run=False, now=None):
        g = Guard(dry_run=dry_run, log=lambda _m: None)
        return Notifier(self.cfg, g, self.gstate, now or self.now, lambda _m: None, post=self.posts.append)

    def test_payload_escaping_and_dedup(self):
        n = self.notifier()
        email = Email(subject="s <1>", title="Build <failed> & more", what="x<script>",
                      steps=[["Open ", Link("run \"1\"", "https://e/?a=1&b=<2>")]],
                      sections=[("Table", Table(["h<"], [["<v>"]]))])
        self.assertTrue(n.send(email, key="k"))
        self.assertFalse(n.send(email, key="k"))
        self.assertEqual(len(self.posts), 1)
        payload = self.posts[0]
        self.assertEqual(payload["to"], "ci-prometheus-aks-addons@microsoft.com")
        self.assertEqual(payload["subject"], "s <1>")
        body = payload["htmlBody"]
        self.assertIn("Build &lt;failed&gt; &amp; more", body)
        self.assertIn("x&lt;script&gt;", body)
        self.assertIn("href=\"https://e/?a=1&amp;b=&lt;2&gt;\"", body)
        self.assertIn("run &quot;1&quot;", body)
        self.assertIn("<td>&lt;v&gt;</td>", body)
        self.assertNotIn("<script>", body)

    def test_repeat_interval_and_prune(self):
        n = self.notifier()
        email = Email(subject="s", title="t")
        self.assertTrue(n.send(email, key="daily", repeat=timedelta(days=1)))
        n.now = self.now + timedelta(hours=23)
        self.assertFalse(n.send(email, key="daily", repeat=timedelta(days=1)))
        n.now = self.now + timedelta(hours=24)
        self.assertTrue(n.send(email, key="daily", repeat=timedelta(days=1)))
        self.assertEqual(self.gstate["emails"]["daily"]["count"], 2)
        n.now = self.now + timedelta(days=30)
        n.prune()
        self.assertEqual(self.gstate["emails"], {})

    def test_dry_run_sends_nothing_and_records_nothing(self):
        n = self.notifier(dry_run=True)
        self.assertFalse(n.send(Email(subject="s", title="t"), key="k"))
        self.assertEqual(self.posts, [])
        self.assertEqual(self.gstate["emails"], {})

    def test_the_logic_app_gets_a_bearer_token_and_a_401_is_retried_once_with_a_new_token(self):
        self.cfg["email"]["logicAppUrl"] = self.URL
        tokens = iter(["t1", "t2", "t3"])
        calls, logs = [], []

        def request(method, url, headers=None, body=None, **_kwargs):
            calls.append((method, url, dict(headers or {}), body))
            if len(calls) == 2:
                raise net.HttpError(401, method, url, "expired")
            return 202, {}, b""

        n = Notifier(self.cfg, Guard(False, lambda _m: None), self.gstate, self.now, logs.append,
                     token_fn=lambda: next(tokens))
        with mock.patch.object(net, "request", request):
            self.assertTrue(n.send(Email(subject="one", title="t")))
            self.assertTrue(n.send(Email(subject="two", title="t")))
        self.assertEqual([c[2]["Authorization"] for c in calls], ["Bearer t1", "Bearer t1", "Bearer t2"])
        self.assertEqual({c[1] for c in calls}, {self.cfg["email"]["logicAppUrl"]})
        self.assertEqual([c[3]["subject"] for c in calls], ["one", "two", "two"])
        self.assertEqual(sorted(calls[0][3]), ["htmlBody", "importance", "subject", "to"])
        self.assertIn("email: the Logic App refused the token (HTTP 401); retrying once with a new token", logs)

        def refused(method, url, headers=None, body=None, **_kwargs):
            calls.append(headers["Authorization"])
            raise net.HttpError(401, method, url, "no")

        calls.clear()
        with mock.patch.object(net, "request", refused), self.assertRaises(net.HttpError):
            n.send(Email(subject="three", title="t"))
        self.assertEqual(calls, ["Bearer t2", "Bearer t3"], "a second 401 is not retried")

    def test_a_resend_with_a_new_token_needs_the_guards_permission_again(self):
        """A slow 401 and the token refresh can outlast the guard's stop-check interval: the resend is checked like
        the first send (the stop state unless bypassed, and the lease)."""
        self.cfg["email"]["logicAppUrl"] = self.URL

        def send(stop=False, lose_lease=False, bypass=False):
            clock, checks, posts, gstate = FakeClock(), [], [], {}

            def stop_check():
                checks.append("stop")
                return "@bob stopped the train" if stop and clock.t else None

            def lease_check():
                checks.append("lease")
                if lose_lease and clock.t:
                    raise LeaseLost("another run holds the lease")

            def request(method, url, headers=None, body=None, **_kwargs):
                posts.append(headers["Authorization"])
                if len(posts) == 1:
                    clock.t = 25.0  # the refused request is slow
                    raise net.HttpError(401, method, url, "expired")
                return 202, {}, b""

            guard = Guard(False, lambda _m: None, stop_check=stop_check, clock=clock, lease_check=lease_check)
            tokens = iter(["t1", "t2"])
            n = Notifier(self.cfg, guard, gstate, self.now, lambda _m: None, token_fn=lambda: next(tokens))
            with mock.patch.object(net, "request", request):
                try:
                    outcome = n.send(Email(subject="s", title="t"), key="k", bypass=bypass)
                except Stopped as exc:
                    outcome = type(exc).__name__
            return outcome, posts, checks, sorted(gstate["emails"])

        self.assertEqual(send(stop=True), ("Stopped", ["Bearer t1"], ["stop", "lease", "lease", "stop"], []))
        self.assertEqual(send(lose_lease=True),
                         ("LeaseLost", ["Bearer t1"], ["stop", "lease", "lease", "stop", "lease"], []))
        self.assertEqual(send(stop=True, bypass=True),
                         (True, ["Bearer t1", "Bearer t2"], ["lease", "lease", "lease"], ["k"]))
        self.assertEqual(send(), (True, ["Bearer t1", "Bearer t2"], ["stop", "lease", "lease", "stop", "lease"],
                                  ["k"]))

    def test_a_send_is_checked_again_once_its_first_token_is_here(self):
        """Getting the first token can outlast the guard's stop-check interval: once it is here, the send is checked
        again like the permit before it (the stop state unless bypassed, and the lease), before anything is posted.
        The check records no second action; a send with the token already in hand isn't checked twice."""
        self.cfg["email"]["logicAppUrl"] = self.URL

        def send(stop=False, lose_lease=False, bypass=False):
            clock, checks, posts, gstate = FakeClock(), [], [], {}

            def stop_check():
                checks.append("stop")
                return "@bob stopped the train" if stop and clock.t else None

            def lease_check():
                checks.append("lease")
                if lose_lease and clock.t:
                    raise LeaseLost("another run holds the lease")

            def token():
                checks.append("token")
                clock.t += 25.0  # a slow token
                return "t1"

            def request(method, url, headers=None, body=None, **_kwargs):
                posts.append(body["subject"])
                return 202, {}, b""

            guard = Guard(False, lambda _m: None, stop_check=stop_check, clock=clock, lease_check=lease_check)
            n = Notifier(self.cfg, guard, gstate, self.now, lambda _m: None, token_fn=token)
            outcomes = []
            with mock.patch.object(net, "request", request):
                for subject in ("one", "two"):
                    try:
                        outcomes.append(n.send(Email(subject=subject, title="t"), key=subject, bypass=bypass))
                    except Stopped as exc:
                        outcomes.append(type(exc).__name__)
                        break
            return outcomes, posts, checks, sorted(gstate["emails"]), len(guard.actions)

        self.assertEqual(send(stop=True), (["Stopped"], [], ["stop", "lease", "token", "stop"], [], 1))
        self.assertEqual(send(lose_lease=True),
                         (["LeaseLost"], [], ["stop", "lease", "token", "stop", "lease"], [], 1))
        self.assertEqual(send(stop=True, bypass=True),
                         ([True, True], ["one", "two"], ["lease", "token", "lease", "lease"], ["one", "two"], 2))
        self.assertEqual(send(), ([True, True], ["one", "two"], ["stop", "lease", "token", "stop", "lease", "lease"],
                                  ["one", "two"], 2))

    def test_the_engine_waits_longer_for_the_logic_app_than_it_takes_to_answer(self):
        """An email the workflow is still sending when the engine stops waiting isn't marked as sent, so a later tick
        sends it again: both POSTs wait longer than the send action's timeout and the 120-second synchronous limit."""
        with open(os.path.join(os.path.dirname(CONFIG), "infra", "logic-app.bicep"), encoding="utf-8") as fh:
            send = re.search(r"Send_email: \{.*?timeout: 'PT(\d+)S'", fh.read(), re.S)
        self.assertIsNotNone(send, "the Send_email action in logic-app.bicep has a timeout")
        self.cfg["email"]["logicAppUrl"] = self.URL
        timeouts = []

        def request(method, url, headers=None, body=None, timeout=None, **_kwargs):
            timeouts.append(timeout)
            if len(timeouts) == 1:
                raise net.HttpError(401, method, url, "expired")
            return 202, {}, b""

        n = Notifier(self.cfg, Guard(False, lambda _m: None), self.gstate, self.now, lambda _m: None,
                     token_fn=lambda: "t")
        with mock.patch.object(net, "request", request):
            self.assertTrue(n.send(Email(subject="s", title="t")))
        self.assertEqual(len(timeouts), 2)
        self.assertTrue(all(t > max(int(send[1]), 120) for t in timeouts), timeouts)

    def test_an_email_without_a_logic_app_url_fails(self):
        self.assertIsNone(self.cfg["email"]["logicAppUrl"])
        n = Notifier(self.cfg, Guard(False, lambda _m: None), self.gstate, self.now, lambda _m: None,
                     token_fn=lambda: self.fail("no token without a URL"))
        with mock.patch.object(net, "request", lambda *_a, **_k: self.fail("nothing is posted")):
            with self.assertRaisesRegex(RuntimeError, "email.logicAppUrl"):
                n.send(Email(subject="s", title="t"), key="k")
        self.assertEqual(self.gstate["emails"], {}, "an email that wasn't sent isn't recorded")


def wait_entry(run, stage="Deploy_to_Prod_Clusters", since="2027-01-11T06:02:00Z", cycle="2027-01-12", kind="environment",
               pipeline=978):
    return {
        "kind": kind, "pipeline": pipeline, "run": run, "stage": stage, "stageName": stage, "since": since,
        "link": f"https://ado/_build/results?buildId={run}&view=results", "runUrl": f"https://ado/_build/results?buildId={run}",
        "pipelineName": "Release (978)", "cycle": cycle, "version": "7.7.0", "issueUrl": "https://github.com/x/y/issues/9",
    }


class ApprovalTrackerTests(unittest.TestCase):
    def setUp(self):
        self.cfg = load_cfg()
        self.cal = Calendar(self.cfg["calendar"])
        self.gstate = {}
        self.posts = []

    def tick(self, now, current, checked=None, closed=()):
        n = Notifier(self.cfg, Guard(False, lambda _m: None), self.gstate, now, lambda _m: None,
                     post=self.posts.append)
        tracker = ApprovalTracker(n, self.cal, self.gstate, lambda _m: None)
        if checked is None:
            checked = {(int(e["pipeline"]), int(e["run"])) for e in current.values()}
        tracker.process(now, current, set(checked), set(closed))
        return [p["subject"] for p in self.posts[-(len(n.sent)):]] if n.sent else []

    def test_first_email_any_hour_then_hourly_reminders_in_window(self):
        a = {"978:1:Deploy:env:x": wait_entry(1, since="2027-01-11T06:02:00Z")}
        # Sun Jan 10 22:05 PST (Mon 06:05 UTC): first email goes out immediately.
        sent = self.tick(utc(2027, 1, 11, 6, 5), a)
        self.assertEqual(len(sent), 1)
        self.assertIn("APPROVAL NEEDED: Release (978) Deploy_to_Prod_Clusters", sent[0])
        # Still outside the window at 06:45 PST.
        self.assertEqual(self.tick(utc(2027, 1, 11, 14, 45), a), [])
        # 07:00 PST Monday: first combined reminder.
        sent = self.tick(utc(2027, 1, 11, 15, 0), a)
        self.assertEqual(sent, ["[prometheus-collector release] REMINDER: 1 approval pending"])
        # 15/30/45 minutes later: nothing; 60 minutes later: next reminder (min gap 50m).
        for minutes in (15, 30, 45):
            self.assertEqual(self.tick(utc(2027, 1, 11, 15, minutes), a), [])
        self.assertEqual(len(self.tick(utc(2027, 1, 11, 16, 0), a)), 1)
        # Jittered tick 52 minutes later still reminds.
        self.assertEqual(len(self.tick(utc(2027, 1, 11, 16, 52), a)), 1)
        # After 19:00 PST: no reminders.
        self.assertEqual(self.tick(utc(2027, 1, 12, 3, 30), a), [])

    def test_combined_reminder_skips_fresh_waits_and_holidays(self):
        a = {"a": wait_entry(1, since="2027-01-11T06:02:00Z")}
        self.tick(utc(2027, 1, 11, 6, 5), a)
        both = dict(a, b=wait_entry(2, stage="Push_Images", kind="ev2", since="2027-01-11T16:40:00Z"))
        # b is first seen at 08:45 PST: its own email, and the reminder lists only a (b was emailed < 50m ago).
        sent = self.tick(utc(2027, 1, 11, 16, 45), both)
        self.assertEqual(len(sent), 2)
        self.assertIn("APPROVAL NEEDED: Release (978) Push_Images", sent[0])
        self.assertIn("REMINDER: 1 approval pending", sent[1])
        sent = self.tick(utc(2027, 1, 11, 17, 45), both)
        self.assertEqual(sent, ["[prometheus-collector release] REMINDER: 2 approvals pending"])
        body = self.posts[-1]["htmlBody"]
        self.assertIn("Push_Images", body)
        self.assertIn("Deploy_to_Prod_Clusters", body)
        # MLK Day (Mon Jan 18 2027) 10:00 PST is a holiday: no reminder.
        self.assertEqual(self.tick(utc(2027, 1, 18, 18, 0), both), [])

    def test_waits_end_when_run_checked_or_cycle_closed(self):
        a = {"a": wait_entry(1), "b": wait_entry(2, cycle="2027-01-26")}
        self.tick(utc(2027, 1, 11, 6, 5), a)
        self.assertEqual(set(self.gstate["approvals"]), {"a", "b"})
        # Run 1 could not be read this tick: its wait is kept and still reminded.
        sent = self.tick(utc(2027, 1, 11, 16, 0), {"b": a["b"]}, checked={(978, 2)})
        self.assertEqual(set(self.gstate["approvals"]), {"a", "b"})
        self.assertIn("REMINDER: 2 approvals pending", sent[0])
        # Run 1 read and no longer waiting: dropped.
        self.tick(utc(2027, 1, 11, 16, 15), {"b": a["b"]}, checked={(978, 1), (978, 2)})
        self.assertEqual(set(self.gstate["approvals"]), {"b"})
        # Cycle closed (skipped/stopped): dropped even if the run is unreadable.
        self.tick(utc(2027, 1, 11, 16, 30), {}, checked=set(), closed={"2027-01-26"})
        self.assertEqual(self.gstate["approvals"], {})
        self.assertEqual(self.tick(utc(2027, 1, 11, 17, 30), {}), [])

    def test_rerun_is_a_new_wait(self):
        first = {"978:1:Push_Images:ev2:1": wait_entry(1, stage="Push_Images", kind="ev2")}
        self.tick(utc(2027, 1, 11, 6, 5), first)
        rerun = {"978:1:Push_Images:ev2:2": wait_entry(1, stage="Push_Images", kind="ev2", since="2027-01-11T20:00:00Z")}
        sent = self.tick(utc(2027, 1, 11, 20, 5), rerun)
        self.assertTrue(any("APPROVAL NEEDED" in s for s in sent))
        self.assertEqual(list(self.gstate["approvals"]), ["978:1:Push_Images:ev2:2"])

    def test_approval_email_content(self):
        email = approval_email(wait_entry(7, stage="Push_Images", kind="ev2"))
        html = email.html()
        self.assertIn("EV2 Approval Service", html)
        self.assertEqual(email.importance, "High")
        self.assertIn("buildId=7", html)


class StateTests(unittest.TestCase):
    def test_round_trip_with_markup_in_values(self):
        st = {"phase": "GATE", "note": "a --> b <!-- c", "history": [{"at": "2027-01-08T21:00:00Z", "event": "<x>"}]}
        body = state.render("visible text", st)
        self.assertNotIn("--> b", body.split("<!-- release-train-state", 1)[1].rsplit("-->", 1)[0])
        self.assertEqual(state.extract(body), st)
        self.assertIsNone(state.extract("no state"))
        self.assertIsNone(state.extract("<!-- release-train-state {bad json} -->"))

    def test_render_trims_history_then_text(self):
        st = {"phase": "SOAK", "history": [{"at": "2027-01-08T21:00:00Z", "event": "e" * 200} for _ in range(400)]}
        body = state.render("v" * 1000, st, max_chars=20000)
        self.assertLessEqual(len(body), 20000)
        out = state.extract(body)
        self.assertEqual(out["phase"], "SOAK")
        self.assertLess(len(out["history"]), 400)
        self.assertEqual(out["history"][-1], st["history"][-1])
        body = state.render("v" * 50000, {"phase": "SOAK"}, max_chars=20000)
        self.assertLessEqual(len(body), 20000)
        self.assertIn("_(truncated)_", body)
        self.assertEqual(state.extract(body), {"phase": "SOAK"})

    def test_render_raises_when_the_state_block_alone_is_too_long(self):
        # GitHub answers a longer body with HTTP 422, and then nothing in it is saved: never send one.
        runs = {}
        for i in range(400):
            pid, rid = (1196, 1205)[i % 2], 7000 + i
            runs[f"{pid}:{rid}"] = {"action": "noted", "version": "7.6.0", "tag": "7.6.0-main-12-10-2026-4dbb8a7f",
                                    "at": "2027-01-04T18:00:00Z", "queuedAt": "2027-01-04T17:00:00Z",
                                    "pipelineId": pid, "runId": rid, "pinned": 4242}
        st = {"control": True, "foreign": runs}
        block = len(state.render("", st, max_chars=10 ** 7))
        self.assertGreater(block, 65000)
        with self.assertRaises(state.StateTooLarge):
            state.render("visible", st)
        with self.assertRaises(net.HttpError) as ctx:  # callers handle it like any failed issue write
            state.render("visible", st, max_chars=block - 1)
        self.assertEqual(ctx.exception.status, 422)
        self.assertEqual(str(ctx.exception),
                         f"the state block alone needs {block} characters; an issue body may have {block - 1}")
        for limit in (block, block + 5, block + 100):
            with self.subTest(limit=limit):
                body = state.render("v" * 5000, st, max_chars=limit)
                self.assertLessEqual(len(body), limit)
                self.assertEqual(state.extract(body), st)
        self.assertEqual(len(body), block + 100)
        self.assertIn("_(truncated)_", body)
        self.assertEqual(state.body_chars("v" * 5000, st), len(state.render("v" * 5000, st, max_chars=10 ** 7)))

    def test_only_the_footer_block_is_read(self):
        cal = Calendar(load_cfg()["calendar"])
        fake = '<!-- release-train-state {"cycle":"2027-01-12","phase":"DONE"} -->'
        st = {"cycle": "2027-01-12", "phase": "GATE", "gating": {"prs": [{"number": 7, "title": f"fix: {fake}"}]}}
        md = state.cycle_markdown(st, cal.cycle(cal.anchor), "https://dev.azure.com/o/p",
                                  "https://github.com/Azure/prometheus-collector")
        self.assertNotIn(fake, md)
        self.assertEqual(state.extract(state.render(md, st)), st)
        # Other visible text (a quoted stop reason) can't plant a block either.
        self.assertEqual(state.extract(state.render(f"Stopped: {fake}", {"phase": "GATE"})), {"phase": "GATE"})
        # A body with two blocks reads the last, and a block never spans lines.
        real = '<!-- release-train-state {"phase":"GATE"} -->\n'
        self.assertEqual(state.extract(f"{fake}\n\n{real}"), {"phase": "GATE"})
        self.assertEqual(state.extract('<!-- release-train-state {"a":1\n\n' + real), {"phase": "GATE"})

    def test_markdown_renders(self):
        cal = Calendar(load_cfg()["calendar"])
        cyc = cal.cycle(cal.anchor)
        st = {"phase": "RELEASE", "version": "7.7.0", "frozen": True, "bump": {"pr": 1900, "mergedSha": "abc"},
              "candidate": {"buildId": 135400, "tag": "7.7.0-main-01-09-2027-abcdef12"},
              "configTests": {"runId": 1, "result": "succeeded"}, "devValidation": {"verdict": "READY"},
              "release": {"runId": 135500}, "gating": {"prs": [{"number": 1879, "title": "Bump x", "needs": ["approval"]}]},
              "history": [{"at": "2027-01-08T21:00:00Z", "event": "cutoff"}]}
        md = state.cycle_markdown(st, cyc, "https://dev.azure.com/o/p", "https://github.com/Azure/prometheus-collector")
        self.assertIn("v7.7.0", md)
        self.assertIn("[x] Version bump PR [#1900]", md)
        self.assertIn("buildId=135500", md)
        self.assertIn("#1879", md)
        self.assertIn("Fri Jan 8 2027 13:00 PST", md)
        ctl = state.control_markdown({"stopped": {"since": "2027-01-08T21:00:00Z", "by": "u", "reason": "hotfix"}})
        self.assertIn("**STOPPED**", ctl)
        self.assertIn("hotfix", ctl)

    def test_closed_cycle_checklist_stops_where_it_closed(self):
        cal = Calendar(load_cfg()["calendar"])
        st = {"phase": "SKIPPED", "closedFrom": "GATE"}
        md = state.cycle_markdown(st, cal.cycle(cal.anchor), "https://dev.azure.com/o/p",
                                  "https://github.com/Azure/prometheus-collector", extra=["Skipped by @alice: no changes"])
        self.assertIn("## Release train v? — canary target", md)
        self.assertIn("- [x] Prep", md)
        self.assertIn("- [ ] Cutoff and gate", md)
        self.assertIn("- [ ] Done", md)
        self.assertIn("### Status\n\n- Skipped by @alice: no changes\n", md)


class NetTests(unittest.TestCase):
    def test_redirects_drop_credentials_when_leaving_the_origin(self):
        handler = next(h for h in net._OPENER.handlers if isinstance(h, urllib.request.HTTPRedirectHandler))

        def follow(target):
            req = urllib.request.Request("https://api.github.com/a", headers={"Authorization": "Bearer t", "Accept": "x"})
            return handler.redirect_request(req, None, 302, "Found", {}, target)

        self.assertEqual(follow("https://API.github.com/b").get_header("Authorization"), "Bearer t")
        for target in ("https://objects.githubusercontent.com/b", "http://api.github.com/b",
                       "https://api.github.com:8443/b"):
            with self.subTest(target=target):
                moved = follow(target)
                self.assertFalse(moved.has_header("Authorization"))
                self.assertEqual(moved.get_header("Accept"), "x")

    def throttled_once(self):
        """An opener whose first answer is a 429 asking for 30 seconds; later answers are 200 'ok'."""
        calls, test = [], self

        class Reply(io.BytesIO):
            status, headers = 200, {}

        class Opener:
            def open(self, req, timeout=None):
                calls.append(req.get_method())
                if len(calls) > 1:
                    return Reply(b"ok")
                err = urllib.error.HTTPError(req.full_url, 429, "Too Many Requests", {"Retry-After": "30"},
                                             io.BytesIO(b"slow down"))
                test.addCleanup(err.close)
                raise err

        return Opener(), calls

    def test_writes_are_sent_once_even_after_a_429(self):
        for method, kwargs in (("POST", {}), ("POST", {"retries": 2}), ("PATCH", {})):
            with self.subTest(method=method, **kwargs):
                opener, calls = self.throttled_once()
                slept = []
                with mock.patch.object(net, "_OPENER", opener), self.assertRaises(net.HttpError) as caught:
                    net.request(method, "https://example.test/x", body={"a": 1}, sleep=slept.append, **kwargs)
                self.assertEqual((caught.exception.status, calls, slept), (429, [method], []))

    def test_reads_wait_out_a_429(self):
        opener, calls = self.throttled_once()
        slept = []
        with mock.patch.object(net, "_OPENER", opener):
            status, _, raw = net.request("GET", "https://example.test/x", sleep=slept.append)
        self.assertEqual((status, raw, calls, slept), (200, b"ok", ["GET", "GET"], [30.0]))


class GitHubClientTests(unittest.TestCase):
    ROOT = "/repos/Azure/prometheus-collector"
    SHA = "b" * 40

    def client(self, routes=None) -> GitHub:
        """A client whose replies come from `routes` (URL path -> reply, an exception to raise, or a function of the
        query parameters that returns either)."""
        def request(method, url, headers=None, body=None, **_kwargs):
            parts = urllib.parse.urlsplit(url)
            reply = (routes or {})[parts.path]
            if callable(reply):
                reply = reply(dict(urllib.parse.parse_qsl(parts.query)))
            if isinstance(reply, Exception):
                raise reply
            return json.loads(json.dumps(reply))

        return GitHub(None, "Azure", "prometheus-collector", Guard(False, lambda _m: None), lambda _m: None,
                      request=request)

    @staticmethod
    def paged(items, wrap=None):
        """A listing GitHub serves a page at a time; `wrap` turns a page into the reply."""
        def reply(query):
            size, page = int(query["per_page"]), int(query["page"])
            rows = list(items[(page - 1) * size:page * size])
            return wrap(rows) if wrap else rows
        return reply

    def status(self, reviews=(), runs=(), combined=None, roles=None) -> dict:
        """PR 7's status. `roles` maps a reviewer to its role, or to the HTTP status its permission read fails with;
        everyone else has write access."""
        reviews, runs = list(reviews), list(runs)
        routes = {
            f"{self.ROOT}/pulls/7/reviews": self.paged(reviews),
            f"{self.ROOT}/commits/{self.SHA}/check-runs":
                self.paged(runs, lambda rows: {"total_count": len(runs), "check_runs": rows}),
            f"{self.ROOT}/commits/{self.SHA}/status": combined or {"state": "pending", "total_count": 0},
        }
        for login in {r["user"]["login"] for r in reviews}:
            path, role = f"{self.ROOT}/collaborators/{login}/permission", (roles or {}).get(login, "write")
            routes[path] = (net.HttpError(role, "GET", path, "{}") if isinstance(role, int) else
                            {"permission": {"maintain": "write", "triage": "read"}.get(role, role), "role_name": role,
                             "user": {"login": login}})
        return self.client(routes).pr_status(7, {"state": "open", "head": {"sha": self.SHA}})

    def test_only_this_repository_is_reachable(self):
        gh = self.client()
        self.assertEqual(gh._url(f"{self.ROOT}/pulls", {"state": "open"}),
                         f"https://api.github.com{self.ROOT}/pulls?state=open")
        for path in ("/graphql", "/search/issues", "/rate_limit", "/user", "/app/installations",
                     "/repos/Azure/prometheus-collector-fork/pulls", f"{self.ROOT}/../other/pulls",
                     f"{self.ROOT}/%2E%2E/other/pulls", f"{self.ROOT}\\..\\other", f"@evil.example{self.ROOT}",
                     f"https://uploads.github.com{self.ROOT}/releases/1/assets"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                gh._url(path)
        for dry_run in (True, False):
            with self.subTest(dry_run=dry_run):
                logs: list = []
                gh = GitHub(None, "Azure", "prometheus-collector", Guard(dry_run, logs.append), logs.append,
                            request=lambda *_a, **_k: self.fail("a refused path is never requested"))
                with self.assertRaises(ValueError):
                    gh.mutate("PUT", "/repos/Azure/other/pulls/1/merge", {}, "squash-merge PR #1 at 0123abcd")
                self.assertEqual((gh.guard.actions, logs), ([], []), "a refused path is no action")

    def test_the_review_is_each_humans_last_deciding_review(self):
        def review(login, state, kind="User"):
            return {"user": {"login": login, "type": kind}, "state": state, "commit_id": self.SHA}

        for reviews, want in (
                ([], "REVIEW_REQUIRED"),
                ([review("alice", "APPROVED"), review("alice", "COMMENTED")], "APPROVED"),
                ([review("alice", "APPROVED"), review("alice", "DISMISSED")], "REVIEW_REQUIRED"),
                ([review("alice", "DISMISSED"), review("Alice", "APPROVED")], "APPROVED"),
                ([review("alice", "CHANGES_REQUESTED"), review("alice", "APPROVED")], "APPROVED"),
                ([review("alice", "APPROVED"), review("bob", "CHANGES_REQUESTED")], "CHANGES_REQUESTED"),
                ([review("Copilot", "APPROVED", "Bot")], "REVIEW_REQUIRED"),
                ([review("alice", "APPROVED"), review("Copilot", "CHANGES_REQUESTED", "Bot")], "APPROVED")):
            with self.subTest(reviews=reviews):
                self.assertEqual(self.status(reviews=reviews)["review"], want)

    def test_only_reviewers_with_write_access_decide_the_review(self):
        def review(login, state):
            return {"user": {"login": login, "type": "User"}, "state": state, "commit_id": self.SHA}

        approve, block = review("alice", "APPROVED"), review("bob", "CHANGES_REQUESTED")
        for reviews, roles, want in (
                ([approve], {"alice": "read"}, "REVIEW_REQUIRED"),
                ([approve], {"alice": "triage"}, "REVIEW_REQUIRED"),
                ([approve], {"alice": 404}, "REVIEW_REQUIRED"),
                ([approve], {"alice": "maintain"}, "APPROVED"),
                ([approve], {"alice": "admin"}, "APPROVED"),
                ([approve, block], {"bob": "read"}, "APPROVED"),
                ([approve, block], {"bob": 404}, "APPROVED"),
                ([approve, block], {"alice": "read"}, "CHANGES_REQUESTED")):
            with self.subTest(reviews=reviews, roles=roles):
                self.assertEqual(self.status(reviews=reviews, roles=roles)["review"], want)
        for roles in ({"alice": 502}, {"bob": 500}):
            with self.subTest(roles=roles), self.assertRaises(net.HttpError):
                self.status(reviews=[approve, block], roles=roles)
        with self.subTest("a dismissed review needs no permission read"):
            self.assertEqual(self.status(reviews=[review("alice", "DISMISSED")], roles={"alice": 502})["review"],
                             "REVIEW_REQUIRED")

    def test_only_an_approval_of_the_head_commit_approves(self):
        old = "a" * 40

        def review(login, state, commit=old):
            return {"user": {"login": login, "type": "User"}, "state": state, "commit_id": commit}

        for reviews, roles, want in (
                ([review("alice", "APPROVED")], {}, "STALE_APPROVAL"),
                ([review("alice", "APPROVED", None)], {}, "STALE_APPROVAL"),
                ([review("alice", "APPROVED"), review("alice", "APPROVED", self.SHA)], {}, "APPROVED"),
                ([review("alice", "APPROVED"), review("bob", "APPROVED", self.SHA)], {}, "APPROVED"),
                ([review("alice", "APPROVED", self.SHA), review("bob", "CHANGES_REQUESTED")], {},
                 "CHANGES_REQUESTED"),
                ([review("alice", "APPROVED"), review("alice", "DISMISSED")], {}, "REVIEW_REQUIRED"),
                ([review("alice", "APPROVED")], {"alice": "read"}, "REVIEW_REQUIRED")):
            with self.subTest(reviews=reviews, roles=roles):
                self.assertEqual(self.status(reviews=reviews, roles=roles)["review"], want)
        with self.subTest("a PR whose head commit isn't known has no approval of it"):
            gh = self.client({f"{self.ROOT}/pulls/7/reviews": [review("alice", "APPROVED", None)],
                              f"{self.ROOT}/collaborators/alice/permission": {"permission": "write"}})
            self.assertEqual(gh.pr_status(7, {"state": "open", "head": {}})["review"], "STALE_APPROVAL")

    def test_checks_combine_check_runs_and_commit_statuses(self):
        def run(status, conclusion=None):
            return {"status": status, "conclusion": conclusion}

        ok = run("completed", "success")
        for runs, combined, want in (
                ([], None, None),
                ([ok, run("completed", "neutral"), run("completed", "skipped")], None, "SUCCESS"),
                ([ok, run("queued")], None, "PENDING"),
                ([run("in_progress"), run("completed", "cancelled")], None, "FAILURE"),
                ([], {"state": "pending", "total_count": 1}, "PENDING"),
                ([], {"state": "success", "total_count": 2}, "SUCCESS"),
                ([ok], {"state": "error", "total_count": 1}, "FAILURE")):
            with self.subTest(runs=runs, combined=combined):
                self.assertEqual(self.status(runs=runs, combined=combined)["checks"], want)

    def test_reviews_past_the_listing_limit_never_approve(self):
        def review(login, state):
            return {"user": {"login": login, "type": "User"}, "state": state, "commit_id": self.SHA}

        approvals, block = [review("alice", "APPROVED")] * 1000, review("bob", "CHANGES_REQUESTED")
        for reviews, want in (
                (approvals[:949] + [block], "CHANGES_REQUESTED"),
                (approvals + [block], "REVIEWS_UNREAD"),
                (approvals, "REVIEWS_UNREAD")):  # exactly 10 full pages: whether more follow is unknown
            with self.subTest(reviews=len(reviews), last=reviews[-1]["state"]):
                self.assertEqual(self.status(reviews=reviews)["review"], want)

    def test_check_runs_past_the_listing_limit_are_never_green(self):
        ok, failed = {"status": "completed", "conclusion": "success"}, {"status": "completed", "conclusion": "failure"}
        for runs, want in (([ok] * 1000, "SUCCESS"), ([ok] * 1000 + [failed], "CHECKS_UNREAD")):
            with self.subTest(runs=len(runs)):
                self.assertEqual(self.status(runs=runs)["checks"], want)

    def test_open_prs_past_the_listing_limit_raise(self):
        pulls = [{"number": n} for n in range(1, 1002)]
        for count in (999, 1000, 1001):
            with self.subTest(count=count):
                gh = self.client({f"{self.ROOT}/pulls": self.paged(pulls[:count])})
                if count < 1000:
                    self.assertEqual(len(gh.open_pulls("main")), count)
                    continue
                with self.assertRaises(IncompleteListing) as raised:
                    gh.open_pulls("main")
                self.assertEqual(raised.exception.items, pulls[:1000])

    def test_branch_writes_only_fast_forward(self):
        from tests.fakes import OWNER, REPO, VERSION_PATH, FakeGitHub

        fake = FakeGitHub(lambda: utc(2027, 1, 8, 21))
        fake.seed()
        gh = GitHub("t", OWNER, REPO, Guard(False, lambda _m: None), lambda _m: None, request=fake.request,
                    raw=fake.raw)
        base, branch = fake.refs["main"], "bot/release-7.7.0"

        def write(version, base_sha):
            return gh.commit_files(branch, base_sha, {VERSION_PATH: version}, "chore: release 7.7.0", upstream="main")

        first = write("7.7.0\n", base)
        self.assertEqual(fake.commits[first]["parents"], [base])
        self.assertEqual(write("7.7.0\n", base), first, "the same content adds no commit")
        second = write("7.7.1\n", base)
        self.assertEqual(fake.commits[second]["parents"], [first])
        new_base = fake.push_main()
        third = write("7.7.1\n", new_base)
        self.assertEqual(fake.commits[third]["parents"], [second, new_base], "diverged: a merge commit")
        self.assertEqual(fake.files_at(third),
                         dict(fake.files_at(new_base), **{VERSION_PATH: fake.files_at(second)[VERSION_PATH]}))
        fake.refs[branch] = base
        fourth = write("7.7.1\n", new_base)
        self.assertEqual(fake.commits[fourth]["parents"], [new_base], "behind: the commit goes on the new base")
        self.assertEqual(fake.refs[branch], fourth)

    def test_a_write_never_reverts_main_commits_the_branch_already_has(self):
        from tests.fakes import OWNER, REPO, VERSION_PATH, FakeGitHub

        fake = FakeGitHub(lambda: utc(2027, 1, 8, 21))
        fake.seed()
        old, branch = fake.refs["main"], "bot/release-7.7.0"

        def write(base_sha, version="7.7.0\n", dry_run=False):
            gh = GitHub("t", OWNER, REPO, Guard(dry_run, lambda _m: None), lambda _m: None, request=fake.request,
                        raw=fake.raw)
            return gh.commit_files(branch, base_sha, {VERSION_PATH: version}, "chore: release 7.7.0", upstream="main")

        def refused(base_sha):
            for dry_run in (False, True):
                with self.subTest(base=base_sha[:8], dry_run=dry_run):
                    head, objects, calls = fake.refs[branch], len(fake.commits), len(fake.calls)
                    with self.assertRaisesRegex(StaleBase, "would revert"):
                        write(base_sha, "7.7.9\n", dry_run)
                    self.assertEqual((fake.refs[branch], len(fake.commits)), (head, objects))
                    self.assertEqual([c[:2] for c in fake.calls[calls:] if c[0] != "GET"], [], "nothing written")

        first = write(old)
        new = fake.push_main({"docs/new.md": "new\n"})
        on_new = write(new)
        self.assertEqual(fake.commits[on_new]["parents"], [first, new])
        refused(old)  # a fallback to an older base after the branch got a newer main

        update = fake.put_commit(fake.put_tree(dict(fake.files_at(new), **{VERSION_PATH: fake.files_at(first)[
            VERSION_PATH]})), [first, new], "Merge branch 'main' into bot/release-7.7.0")
        fake.refs[branch] = update  # "Update branch" on the PR: main is the merge's second parent
        refused(old)
        child = write(new, "7.7.1\n")
        self.assertEqual(fake.commits[child]["parents"], [update], "the base the branch has is fine")
        newer = fake.push_main()
        last = write(newer, "7.7.2\n")
        self.assertEqual(fake.commits[last]["parents"], [child, newer], "a newer base is merged in")
        self.assertEqual(fake.read(branch, "docs/new.md"), "new\n")

    @staticmethod
    def commented(per_second):
        """A repository with one issue and per_second[i] comments in the i-th second: (fake, client, ids, clock)."""
        from tests.fakes import OWNER, REPO, FakeGitHub

        clock = {"t": utc(2027, 1, 8, 12)}
        fake = FakeGitHub(lambda: clock["t"])
        n, ids = fake.add_issue("a busy discussion"), []
        for count in per_second:
            clock["t"] += timedelta(seconds=1)
            ids += [fake.add_comment(n, f"comment {len(ids) + i}")["id"] for i in range(count)]
        gh = GitHub("t", OWNER, REPO, Guard(False, lambda _m: None), lambda _m: None,
                    request=lambda *a, **k: fake.request(*a, **k), raw=fake.raw)
        return fake, gh, ids, clock

    def test_the_comment_listing_is_read_to_its_end(self):
        for per_second in ([1] * 1050, [30, 250, 30]):
            with self.subTest(comments=sum(per_second), seconds=len(per_second)):
                fake, gh, ids, _clock = self.commented(per_second)
                self.assertEqual([c["id"] for c in gh.comments_since(None)], ids)
                since = fake.comments[ids[500 if len(ids) > 500 else 40]]["updated_at"]
                self.assertEqual([c["id"] for c in gh.comments_since(since)],
                                 [i for i in ids if fake.comments[i]["updated_at"] >= since])

    def test_a_comment_edited_while_the_listing_is_read_is_neither_lost_nor_read_twice(self):
        """An edit moves the comment to the end of the listing, which shifts every later page by one."""
        fake, gh, ids, clock = self.commented([1] * 250)
        real, edited = fake.request, []

        def request(method, url, *args, **kwargs):
            out = real(method, url, *args, **kwargs)
            if not edited and method == "GET" and urllib.parse.urlsplit(url).path.endswith("/issues/comments"):
                clock["t"] += timedelta(minutes=5)
                fake.comments[ids[5]].update(body="edited", updated_at=fake.now())
                edited.append(ids[5])
            return out

        fake.request = request
        got = gh.comments_since(None)
        self.assertEqual(len(edited), 1)
        self.assertEqual([c["id"] for c in got], ids[:5] + ids[6:] + [ids[5]])
        self.assertEqual(got[-1]["body"], "edited")

    def test_a_comment_listing_that_doesnt_end_raises_with_the_comments_read(self):
        _fake, gh, ids, _clock = self.commented([1] * 250)
        with mock.patch.object(github_mod, "MAX_COMMENT_REQUESTS", 2), \
                self.assertRaisesRegex(IncompleteListing, "didn't end within 2 requests") as caught:
            gh.comments_since(None)
        got = [c["id"] for c in caught.exception.items]
        self.assertTrue(100 < len(got) < len(ids), len(got))
        self.assertEqual(got, ids[:len(got)], "the start of the listing, oldest update first")

    def test_rest_raw_returns_every_http_status_unguarded(self):
        seen = []

        def raw(method, url, headers=None, body=None, **_kwargs):
            path = urllib.parse.urlsplit(url).path
            seen.append((method, path, body, headers.get("Authorization")))
            if path == self.ROOT:
                return 200, {"X-RateLimit-Limit": "5000"}, b'{"permissions": {"push": true}}'
            if path.endswith("/git/ref/heads/missing"):
                raise net.HttpError(404, method, url, '{"message": "Not Found"}', {"X-GitHub-Request-Id": "r1"})
            if path.endswith("/git/refs"):
                return 201, {}, b""
            if path.endswith("/git/trees"):
                raise net.HttpError(502, method, url, "<html>bad gateway</html>")
            raise net.HttpError(0, method, url, "connection reset")

        # A dry-run guard whose log fails the test: rest_raw never asks the guard.
        gh = GitHub("t", "Azure", "prometheus-collector", Guard(True, self.fail), self.fail, raw=raw)
        self.assertEqual(gh.rest_raw("get", ""), (200, {"permissions": {"push": True}}, {"x-ratelimit-limit": "5000"}))
        self.assertEqual(gh.rest_raw("GET", "/git/ref/heads/missing"),
                         (404, {"message": "Not Found"}, {"x-github-request-id": "r1"}))
        self.assertEqual(gh.rest_raw("POST", "/git/refs", {"ref": "refs/x", "sha": self.SHA}), (201, None, {}))
        self.assertEqual(gh.rest_raw("POST", "/git/trees", {"tree": []}), (502, None, {}))
        with self.assertRaises(net.HttpError):
            gh.rest_raw("GET", "/git/ref/heads/other")
        with self.assertRaises(ValueError):
            gh.rest_raw("GET", "/../other/git/refs")
        self.assertEqual([(s[0], s[1][len(self.ROOT):]) for s in seen], [
            ("GET", ""), ("GET", "/git/ref/heads/missing"), ("POST", "/git/refs"), ("POST", "/git/trees"),
            ("GET", "/git/ref/heads/other")])
        self.assertEqual((seen[2][2], seen[2][3]), ({"ref": "refs/x", "sha": self.SHA}, "Bearer t"))

    def test_a_write_made_as_another_account_stops_every_later_write(self):
        calls, login = [], {"value": "Release-Bot[bot]"}

        def request(method, url, headers=None, body=None, **_kwargs):
            calls.append(method)
            if method == "POST":
                return {"id": len(calls), "user": {"login": login["value"]}}
            return {"number": 7, "user": {"login": "a-human"}}

        def client(actor):
            return GitHub("t", "Azure", "prometheus-collector", Guard(False, lambda _m: None), lambda _m: None,
                          request=request, actor=actor)

        gh = client("release-bot[bot]")
        gh.comment(7, "hello")  # the login is compared without case
        gh.update_issue(7, title="x")  # an update names the issue's creator, so it isn't checked
        login["value"] = "someone-else"
        with self.assertRaisesRegex(ActorMismatch, "someone-else"):
            gh.comment(7, "again")
        self.assertTrue(gh.actor_mismatch)
        with self.assertRaises(ActorMismatch):
            gh.update_issue(7, bypass=True, title="y")
        self.assertEqual(calls, ["POST", "PATCH", "POST"], "nothing is written after the mismatch")
        self.assertIsNotNone(client(None).comment(7, "a run without an actor checks nothing"))


class AdoClientTests(unittest.TestCase):
    def test_a_write_gets_its_token_before_the_guards_checks(self):
        """Getting a token can outlast the guard's stop-check interval, so a queue or a cancel gets its token first and
        the guard checks the stop state and the lease after it: a stop or a lost lease while the token was on its way
        sends nothing."""

        def write(call, lose=None):
            clock, lost, sent = FakeClock(), [], []

            def token():
                clock.t += 25.0  # a slow token
                if lose:
                    lost.append(lose)
                return "ado-token"

            def lease_check():
                if "lease" in lost:
                    raise LeaseLost("another run holds the lease")

            guard = Guard(False, lambda _m: None, stop_check=lambda: "stopped by @bob" if "stop" in lost else None,
                          clock=clock, lease_check=lease_check)
            ado = Ado(load_cfg(), token, guard, lambda _m: None,
                      request=lambda method, _url, headers, _body=None: sent.append((method, headers)) or {"id": 1})
            try:
                if call == "queue":
                    ado.queue(978, "queue Release (978)", pin_run=135000)
                else:
                    ado.cancel(135001, "cancel run 135001")
            except Stopped as exc:
                return type(exc).__name__, sent, guard.actions
            return None, sent, guard.actions

        for call, method, desc in (("queue", "POST", "queue Release (978)"), ("cancel", "PATCH", "cancel run 135001")):
            with self.subTest(call=call):
                self.assertEqual(write(call, "stop"), ("Stopped", [], []))
                self.assertEqual(write(call, "lease"), ("LeaseLost", [], []))
                self.assertEqual(write(call), (None, [(method, {"Authorization": "Bearer ado-token"})], [desc]))

    def test_a_write_checks_the_guard_again_after_its_last_check(self):
        """A queue's or a cancel's `recheck` runs after the token and the guard's checks. It can be slow (a cancel's
        reads the run again), so the guard's checks run once more after it, with the same bypass: a lease lost, or a
        stop issued (unless bypass), meanwhile sends nothing. A write the recheck refuses is neither sent nor logged
        nor counted as an action, and a dry run, which sends nothing, makes no recheck."""
        writes = {"queue": (NotQueued, "POST", "queue Release (978)"),
                  "cancel": (NotCancelled, "PATCH", "cancel run 135001")}

        def write(call, during=None, bypass=False, why=None, dry_run=False):
            clock, lost, sent, logs, order = FakeClock(), set(), [], [], []

            def recheck():
                order.append("recheck")
                clock.t += 25.0  # past the guard's stop-read interval
                if during:
                    lost.add(during)
                return why

            def stop_check():
                order.append("stop")
                return "stopped by @bob" if "stop" in lost else None

            def lease_check():
                order.append("lease")
                if "lease" in lost:
                    raise LeaseLost("another run holds the lease")

            guard = Guard(dry_run, logs.append, stop_check=stop_check, clock=clock, lease_check=lease_check)
            ado = Ado(load_cfg(), "ado-token", guard, lambda _m: None,
                      request=lambda method, _url, _headers, _body=None: sent.append(method) or {"id": 1})
            desc = writes[call][2]
            try:
                if call == "queue":
                    ado.queue(978, desc, pin_run=135000, bypass=bypass, recheck=recheck)
                else:
                    ado.cancel(135001, desc, bypass=bypass, recheck=recheck)
                outcome = None
            except (Stopped, NotQueued, NotCancelled, DryRunStop) as exc:
                outcome = type(exc).__name__
            return outcome, sent, guard.actions, logs, order

        checks, bypassed = ["stop", "lease"], ["lease"]
        for call, (refusal, method, desc) in writes.items():
            with self.subTest(call=call):
                allowed = (None, [method], [desc], [f"ACTION: {desc}"])
                self.assertEqual(write(call), allowed + (checks + ["recheck"] + checks,))
                self.assertEqual(write(call, why="the run started deploying"),
                                 (refusal.__name__, [], [], [], checks + ["recheck"]))
                self.assertEqual(write(call, "lease"), ("LeaseLost", [], [], [], checks + ["recheck"] + checks))
                self.assertEqual(write(call, "lease", bypass=True),
                                 ("LeaseLost", [], [], [], bypassed + ["recheck"] + bypassed))
                self.assertEqual(write(call, "stop"), ("Stopped", [], [], [], checks + ["recheck", "stop"]))
                self.assertEqual(write(call, "stop", bypass=True), allowed + (bypassed + ["recheck"] + bypassed,))
                self.assertEqual(write(call, dry_run=True, why="never asked"),
                                 ("DryRunStop" if call == "queue" else None, [], [desc], [f"DRY-RUN: would {desc}"],
                                  ["stop"]))


class ConfigTests(unittest.TestCase):
    def test_merge_safefly_submit_and_windows_upload_settings_are_checked(self):
        from release_train import config

        self.assertEqual(config.validate(load_cfg()), [])
        logins = "merge.botAuthors must be a non-empty list of GitHub logins"
        hours = "memdsd.windowsUploadHours must be a positive number"
        for section, key, value, error in (
                ("safefly", "submit", "yes", "safefly.submit must be true or false"),
                ("merge", "botAuthors", [], logins),
                ("merge", "botAuthors", "dependabot[bot]", logins),
                ("merge", "botAuthors", ["dependabot[bot]", " "], logins),
                ("memdsd", "windowsUploadHours", 0, hours),
                ("memdsd", "windowsUploadHours", True, hours),
                ("memdsd", "windowsUploadHours", "48", hours)):
            with self.subTest(key=key, value=value):
                cfg = load_cfg()
                cfg[section][key] = value
                self.assertEqual(config.validate(cfg), [error])

    def test_agent_email_lease_and_skill_request_settings_are_checked(self):
        from release_train import config

        url = "email.logicAppUrl must be null or an https:// URL on *.logic.azure.com without a sig parameter"
        lease = "lease needs 0 < minRemainingMinutes < renewBelowMinutes < ttlMinutes"
        deadlines = "agentwork.deadlineHours must give a positive number of hours for exactly the skills keys"
        logic_app = "https://prod-00.westus2.logic.azure.com:443/workflows/abc/triggers/manual/paths/invoke"
        for section, key, value, errors in (
                ("email", "logicAppUrl", logic_app + "?api-version=2016-10-01", []),
                ("email", "logicAppUrl", "https://logic.example.com/x", [url]),
                ("email", "logicAppUrl", "http://prod-00.westus2.logic.azure.com/x", [url]),
                ("email", "logicAppUrl", logic_app + "?api-version=2016-10-01&sig=abc", [url]),
                ("email", "tokenResource", " ", ["email.tokenResource is required"]),
                ("agent", "uamiClientId", "not-a-guid", ["agent.uamiClientId must be a GUID"]),
                ("agent", "githubActor", "", ["agent.githubActor is required"]),
                ("agent", "portalUrl", "http://portal.example", ["agent.portalUrl must start with https://"]),
                ("lease", "renewBelowMinutes", 30, [lease]),
                ("lease", "minRemainingMinutes", 0, [lease]),
                ("lease", "keepEpochs", 0, ["lease.keepEpochs must be an integer >= 1"]),
                ("lease", "waitLockSeconds", -1, ["lease.waitLockSeconds must be a number >= 0"]),
                ("agentwork", "deadlineHours", {"bump": 8, "devValidation": 8, "prodValidation": 8}, [deadlines]),
                ("agentwork", "deadlineHours", {"bump": 8, "devValidation": 8, "prodValidation": 8, "memdsd": 0},
                 [deadlines]),
                ("agentwork", "maxAttempts", 1.5, ["agentwork.maxAttempts must be an integer >= 1"]),
                ("agentwork", "claimMinutes", 0, ["agentwork.claimMinutes must be a positive number"]),
                ("agentwork", "requestsRoot", "", ["agentwork.requestsRoot is required"]),
                ("agentwork", "retainDays", 0, ["agentwork.retainDays must be a number >= 1"]),
                ("skills", "memdsd", "", ["skills.memdsd is required"])):
            with self.subTest(key=f"{section}.{key}", value=value):
                cfg = load_cfg()
                cfg[section][key] = value
                self.assertEqual(config.validate(cfg), errors)
        cfg = load_cfg()
        del cfg["agentwork"], cfg["lease"]
        self.assertEqual(config.validate(cfg), ["missing config.lease", "missing config.agentwork"])

    def test_a_bad_canary_time_is_a_calendar_error(self):
        from release_train import config

        for value in ("06:00", None, {"timePT": "6am"}, {"timePT": "24:00"}, {"timePT": 6}):
            with self.subTest(canary=value):
                cfg = load_cfg()
                cfg["calendar"]["canary"] = value
                errors = config.validate(cfg)
                self.assertEqual(len(errors), 1, errors)
                self.assertTrue(errors[0].startswith("calendar: "), errors)

    def test_a_cadence_that_isnt_a_positive_whole_number_of_days_is_a_calendar_error(self):
        from release_train import config

        for value in (0, -14, 14.5, "14", True, None):
            with self.subTest(cadenceDays=value):
                cfg = load_cfg()
                cfg["calendar"]["cadenceDays"] = value
                self.assertEqual(config.validate(cfg),
                                 [f"calendar: cadenceDays must be a positive whole number of days, not {value!r}"])


def comment(body, login="alice", issue=42, cid=1, user_type="User"):
    return {"id": cid, "body": body, "user": {"login": login, "type": user_type},
            "issue_url": f"https://api.github.com/repos/Azure/prometheus-collector/issues/{issue}",
            "created_at": "2027-01-08T22:00:00Z", "html_url": "https://github.com/x"}


class CommandTests(unittest.TestCase):
    def test_parse(self):
        cmd = commands.parse(comment("Heads up\n/release stop --cancel-pending hotfix 7.6.1 needed"))
        self.assertEqual((cmd.name, cmd.cancel_pending, cmd.reason, cmd.issue_number), ("stop", True, "hotfix 7.6.1 needed", 42))
        cmd = commands.parse(comment("/release stop because --cancel-pending-later"))
        self.assertFalse(cmd.cancel_pending)
        self.assertEqual(commands.parse(comment("/Release SKIP")).name, "skip")
        self.assertEqual(commands.parse(comment("/release frobnicate")).name, "unknown:frobnicate")
        self.assertIsNone(commands.parse(comment("please /release stop")))
        self.assertIsNone(commands.parse(comment("nothing here")))
        self.assertEqual(commands.retarget_run_id(commands.parse(comment("/release retarget 135293"))), 135293)
        self.assertIsNone(commands.retarget_run_id(commands.parse(comment("/release retarget latest"))))

    def test_authorization_and_bots(self):
        self.assertTrue(commands.authorized({"permission": "write", "role_name": "write"}))
        self.assertTrue(commands.authorized({"permission": "admin", "role_name": "admin"}))
        self.assertTrue(commands.authorized({"permission": "write", "role_name": "maintain"}))
        self.assertFalse(commands.authorized({"permission": "read", "role_name": "triage"}))
        self.assertFalse(commands.authorized({"permission": "read", "role_name": "read"}))
        self.assertFalse(commands.authorized(None))
        self.assertTrue(commands.is_bot(comment("x", login="dependabot[bot]", user_type="Bot")))
        self.assertFalse(commands.is_bot(comment("x")))


if __name__ == "__main__":
    unittest.main()
