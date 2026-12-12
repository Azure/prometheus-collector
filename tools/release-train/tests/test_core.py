import json
import os
import unittest
import urllib.request
from datetime import datetime, timedelta

from release_train import commands, net, state, tz
from release_train.cycle import fill_template
from release_train.guard import DryRunStop, Guard, Stopped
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


class NotifierTests(unittest.TestCase):
    def setUp(self):
        self.cfg = load_cfg()
        self.posts = []
        self.gstate = {}
        self.now = utc(2027, 1, 11, 18, 0)

    def notifier(self, dry_run=False, now=None):
        g = Guard(dry_run=dry_run, log=lambda _m: None)
        return Notifier(self.cfg, "https://logic.example/x", g, self.gstate, now or self.now, lambda _m: None,
                        post=self.posts.append)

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

    def test_email_override(self):
        from release_train import config

        cfg = config.load(CONFIG, env={"RT_EMAIL_OVERRIDE": "a@example.com, b@example.com"})
        self.assertEqual(cfg["email"]["to"], ["a@example.com", "b@example.com"])
        n = Notifier(cfg, "u", Guard(False, lambda _m: None), {}, self.now, lambda _m: None, post=self.posts.append)
        n.send(Email(subject="s", title="t"))
        self.assertEqual(self.posts[0]["to"], "a@example.com;b@example.com")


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
        n = Notifier(self.cfg, "u", Guard(False, lambda _m: None), self.gstate, now, lambda _m: None,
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
