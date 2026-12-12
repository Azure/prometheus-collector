"""conductor.py: the command line, its exit codes and what it writes to the pipeline log."""
from __future__ import annotations

import ast
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

import conductor
from release_train import config as config_mod
from tests.test_core import utc

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOKENS = {"GITHUB_TOKEN": "gh-token", "SYSTEM_ACCESSTOKEN": "ado-token"}
USAGE = "##vso[task.logissue type=error]Usage or configuration error; see the log."


def run(argv: list, env: dict | None = None) -> tuple:
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
        code = conductor.main(argv, env=dict(env or {}))
    return code, out.getvalue()


class LogTest(unittest.TestCase):
    def test_logging_commands_in_quoted_text_are_defused(self):
        self.assertEqual(conductor.defuse("title ##vso[task.setvariable variable=RELEASE_TRAIN_ENABLED]true, "
                                          "##[error]x, ##VSO[task.complete]"),
                         "title ##vso_[task.setvariable variable=RELEASE_TRAIN_ENABLED]true, ##_[error]x, "
                         "##VSO_[task.complete]")

    def test_every_line_of_a_message_is_stamped_and_defused(self):
        out = io.StringIO()
        conductor.make_logger(out)("PR #1879 failed:\n##vso[task.setvariable variable=x]1")
        self.assertRegex(out.getvalue(), r"^\d\d:\d\d:\d\d PR #1879 failed:\n"
                                         r"\d\d:\d\d:\d\d ##vso_\[task\.setvariable variable=x\]1\n$")


class EnvTest(unittest.TestCase):
    def test_email_url(self):
        for value, want in (("", None), ("  ", None), ("$(rt-logicapp-url)", None),
                            (" https://logic.example/invoke?sig=s ", "https://logic.example/invoke?sig=s")):
            with self.subTest(value=value):
                self.assertEqual(conductor.email_url({"RT_LOGICAPP_URL": value}), want)
        self.assertIsNone(conductor.email_url({}))

    def test_run_url(self):
        env = {"SYSTEM_COLLECTIONURI": "https://dev.azure.com/github-private/", "SYSTEM_TEAMPROJECT": "my project",
               "BUILD_BUILDID": "136100"}
        self.assertEqual(conductor.run_url(env),
                         "https://dev.azure.com/github-private/my%20project/_build/results?buildId=136100")
        self.assertIsNone(conductor.run_url(dict(env, BUILD_BUILDID="")))


class MainTest(unittest.TestCase):
    def test_usage_errors_exit_2(self):
        cases = {
            "--now without --dry-run": (["tick", "--now", "2027-01-05T14:00:00Z"],
                                        "--now simulates the time and needs --dry-run"),
            "unknown force step": (["tick", "--dry-run", "--force-step", "soon"],
                                   "--force-step must be one of PREP, GATE, RELEASE_HOLD, SOAK, CANARY_HOLD"),
            "bad --now": (["tick", "--dry-run", "--now", "Tuesday"], "ERROR: not an ISO-8601 timestamp: 'Tuesday'"),
            "bad --count": (["calendar", "--count", "0"], "--count must be at least 1"),
        }
        for name, (argv, why) in cases.items():
            with self.subTest(name):
                code, out = run(argv, TOKENS)
                self.assertEqual(code, 2)
                self.assertIn(why, out)
                self.assertIn(USAGE, out)
        for argv in (["tick", "--bogus"], [], ["control", "--action", "pause"]):
            with self.subTest(argv=argv):
                self.assertEqual(run(argv, TOKENS)[0], 2)

    def test_a_live_tick_needs_the_email_url(self):
        for env in (TOKENS, dict(TOKENS, RT_LOGICAPP_URL="$(rt-logicapp-url)")):
            with self.subTest(env=env), mock.patch.object(conductor, "make_train") as make:
                code, out = run(["tick"], env)
                self.assertEqual(code, 2)
                self.assertIn("ERROR: RT_LOGICAPP_URL is not set: a live tick can't report failures or approval "
                              "waits", out)
                make.assert_not_called()

    def test_missing_github_credentials_are_a_usage_error(self):
        code, out = run(["tick", "--dry-run"], {"SYSTEM_ACCESSTOKEN": "ado-token"})
        self.assertEqual(code, 2)
        self.assertIn("ERROR: GitHub credentials missing: set GITHUB_TOKEN or RT_GITHUB_APP_ID, "
                      "RT_GITHUB_APP_INSTALLATION_ID, RT_GITHUB_APP_KEY_ID", out)

    def test_a_bad_config_is_a_usage_error(self):
        cfg = config_mod.load(env={})
        cfg["calendar"]["anchorTarget"] = "2027-01-11"
        with tempfile.TemporaryDirectory() as tmp:
            bad = os.path.join(tmp, "config.json")
            with open(bad, "w", encoding="utf-8") as fh:
                json.dump(cfg, fh)
            for path, why in ((bad, "invalid configuration: calendar.anchorTarget must be a Tuesday"),
                              (os.path.join(tmp, "missing.json"), "can't read the configuration")):
                with self.subTest(why):
                    code, out = run(["--config", path, "validate-config"])
                    self.assertEqual(code, 2)
                    self.assertIn(why, out)

    def test_a_tick_passes_the_simulated_time_and_fails_on_errors(self):
        train = mock.Mock()
        train.tick.return_value = 2
        train.guard.actions = ["DRY-RUN: would comment on PR #1879"]
        with mock.patch.object(conductor, "make_train", return_value=train) as make:
            code, out = run(["tick", "--dry-run", "--now", "2027-01-05T14:00:00Z", "--force-step", "prep"], TOKENS)
        self.assertEqual(code, 1)
        cfg, env, _, now, dry_run, step = make.call_args.args
        self.assertEqual((env, now, dry_run, step), (TOKENS, utc(2027, 1, 5, 14), True, "PREP"))
        self.assertIn("tick at Tue Jan 5 2027 06:00 PST (14:00 UTC) (dry run), force step PREP", out)
        self.assertIn("tick done: 1 action(s), 2 error(s)\n", out)
        self.assertIn("  - DRY-RUN: would comment on PR #1879\n", out)
        self.assertIn("##vso[task.logissue type=error]The tick hit 2 error(s); see the ERROR lines in this log.", out)

    def test_an_unexpected_failure_exits_1(self):
        with mock.patch.object(conductor, "make_train", side_effect=RuntimeError("boom")):
            code, out = run(["tick", "--dry-run"], TOKENS)
        self.assertEqual(code, 1)
        self.assertIn("ERROR: RuntimeError: boom", out)
        self.assertIn("##vso[task.logissue type=error]The conductor failed with RuntimeError; see the log.", out)

    def test_a_stop_works_without_the_email_url(self):
        train = mock.Mock()
        train.control.return_value = 0
        with mock.patch.object(conductor, "make_train", return_value=train):
            code, out = run(["control", "--action", "stop", "--reason", "hotfix 7.6.1", "--cancel-pending"],
                            dict(TOKENS, BUILD_REQUESTEDFOR="Jane Doe"))
        self.assertEqual(code, 0)
        train.control.assert_called_once_with("stop", "hotfix 7.6.1", True, "Jane Doe")
        self.assertIn("##vso[task.logissue type=warning]RT_LOGICAPP_URL is not set: the stop state changes, but no "
                      "confirmation email is sent.", out)
        self.assertNotIn("apply to stop only", out)

    def test_a_resume_warns_that_stop_options_are_ignored(self):
        env = dict(TOKENS, RT_LOGICAPP_URL="https://logic.example/invoke?sig=s")
        for argv, warned in ((["--reason", "all clear"], True), (["--cancel-pending"], True), ([], False),
                             (["--reason", "  "], False)):
            with self.subTest(argv=argv):
                train = mock.Mock()
                train.control.return_value = 0
                with mock.patch.object(conductor, "make_train", return_value=train):
                    code, out = run(["control", "--action", "resume"] + argv, env)
                self.assertEqual(code, 0)
                self.assertEqual("##vso[task.logissue type=warning]The reason and cancel-pending options apply to "
                                 "stop only; this resume ignores them." in out, warned)

    def test_calendar_prints_the_cycle_dates(self):
        code, out = run(["calendar", "--from", "2027-01-01", "--count", "2"])
        self.assertEqual(code, 0)
        self.assertIn("cycle 2027-01-12\n"
                      "  prep                            Tue Jan 5 2027 06:00 PST (14:00 UTC)\n"
                      "  final reminder + freeze         Thu Jan 7 2027 13:00 PST (21:00 UTC)\n"
                      "  cutoff + version bump PR        Fri Jan 8 2027 13:00 PST (21:00 UTC)\n"
                      "  release 978 queued (earliest)   Sun Jan 10 2027 22:00 PST (06:00 UTC)\n"
                      "  target canary                   Tue Jan 12 2027\n"
                      "cycle 2027-01-26\n", out)


class StdlibOnlyTest(unittest.TestCase):
    @unittest.skipUnless(hasattr(sys, "stdlib_module_names"), "needs Python 3.10 or later")
    def test_the_conductor_imports_only_the_standard_library(self):
        """The pipeline runs the conductor with the agent's Python and installs nothing."""
        package = os.path.join(ROOT, "release_train")
        paths = [os.path.join(ROOT, "conductor.py")] + [os.path.join(package, name)
                                                       for name in sorted(os.listdir(package)) if name.endswith(".py")]
        allowed = set(sys.stdlib_module_names) | {"release_train"}
        scanned, outside = [], {}
        for path in paths:
            with open(path, encoding="utf-8") as fh:
                tree = ast.parse(fh.read(), path)
            scanned.append(os.path.basename(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    names = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom) and not node.level:
                    names = [node.module]
                else:
                    continue
                bad = [name for name in names if name.split(".")[0] not in allowed]
                if bad:
                    outside.setdefault(scanned[-1], []).extend(bad)
        self.assertTrue({"conductor.py", "cycle.py", "machine.py"} <= set(scanned), scanned)
        self.assertEqual(outside, {})


if __name__ == "__main__":
    unittest.main()
