"""conductor.py: the command line, its JSON document and exit codes, the runtimes, the lease and skill requests.

Each test runs conductor.main against tests/fakes.py's World (GitHub's JSON API and ADO) and test_lease's FakeRest
(the lease and heartbeat refs), with the Azure login and tokens, git clones and the log and request directories
replaced by fakes.
"""
from __future__ import annotations

import ast
import contextlib
import html
import io
import json
import os
import re
import shutil
import sys
import tempfile
import time
import unittest
from datetime import timedelta
from unittest import mock
from urllib.parse import unquote, urlsplit

import conductor
from release_train import agentwork
from release_train import lease as lease_mod
from release_train import state as state_mod
from release_train.ado import Ado
from release_train.github import GitHub
from release_train.machine import Train
from release_train.net import HttpError
from release_train.tz import iso, parse_iso
from tests.fakes import BOT, OWNER, REPO, World
from tests.test_agentwork import FAILED
from tests.test_lease import BASE, OTHER, FakeClock, FakeRest
from tests.test_machine import CY, START, Drive, runs_outside_the_train

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
URL = "https://prod-00.westus2.logic.azure.com/workflows/abc/triggers/manual/paths/invoke?api-version=2016-10-01"
SHA = "4dbb8a7f0123456789abcdef0123456789abcdef"
USAGE = [{"where": "usage", "class": "UsageError"}]


class Rest(FakeRest):
    """test_lease's FakeRest, with GitHub's clock at the World's time plus the fake monotonic clock."""

    def __init__(self, world, clock):
        self.world = world
        super().__init__(clock)

    @property
    def skew(self):
        return (self.world.now - BASE).total_seconds()

    @skew.setter
    def skew(self, _value):
        pass


class Result:
    def __init__(self, test, code: int, out: str, err: str):
        self.test, self.code, self.out, self.err = test, code, out, err

    @property
    def doc(self) -> dict:
        """The JSON document: exactly one line on stdout."""
        lines = self.out.splitlines()
        self.test.assertEqual(len(lines), 1, self.out)
        return json.loads(lines[0])


class Harness:
    """conductor.main against a World. GitHub's JSON API and contents go to the World's fake GitHub, the git refs of
    the lease and the heartbeat to a FakeRest, and the preflight probes to canned answers."""

    def __init__(self, test: unittest.TestCase, world: World | None = None):
        self.test = test
        self.w = world or World(START)
        self.w.gh.calls.clear()  # the GitHub calls of this harness's runs only
        self.tmp = tempfile.mkdtemp(prefix="rt-conductor-")
        test.addCleanup(shutil.rmtree, self.tmp, True)
        self.skills_dir = os.path.join(self.tmp, "skills")
        self.requests_root = os.path.join(self.tmp, "requests")
        for name, value in (("LOG_ROOT", os.path.join(self.tmp, "logs")), ("SKILLS_DIR", self.skills_dir)):
            patcher = mock.patch.object(conductor, name, value)
            patcher.start()
            test.addCleanup(patcher.stop)
        self.cfg = self.w.cfg
        self.cfg["email"]["logicAppUrl"] = URL
        self.cfg["agentwork"]["requestsRoot"] = self.requests_root
        self.clock = FakeClock()
        self.rest = Rest(self.w, self.clock)
        self.rest.before = self._lease_call
        self.rate_limit, self.repo_status, self.probe_status = 5000, 200, 422
        self.preflight: list = []  # (method, path) of the preflight probes
        self.headers: list = []  # the headers of every GitHub request
        self.logins: list = []
        self.tokens: list = []
        self.clones: list = []
        self.patch_checks: list = []
        self.patch_error = None
        self.login_error = None
        self.clone_error = None
        self._steal = None

    # --- the services -----------------------------------------------------------------------------------------
    def services(self) -> conductor.Services:
        s = conductor.Services()
        s.login = self._login
        s.token = self._token
        s.now = lambda: self.w.now
        s.github = lambda cfg, token, guard, log, actor: GitHub(token, cfg["repo"]["owner"], cfg["repo"]["name"],
                                                                guard, log, request=self._request, raw=self._raw,
                                                                actor=actor)
        s.ado = lambda cfg, token_fn, guard, log: Ado(cfg, token_fn, guard, log, request=self.w.ado.request)
        s.safefly = self._safefly
        s.post = self.w.post
        s.fetch = self.w.fetch
        s.clone = self._clone
        s.apply_check = self._apply_check
        s.lease_options = {"clock": self.clock, "sleep": self.clock.sleep, "jitter": lambda low, high: 20.0}
        return s

    def _login(self, uami):
        self.logins.append(uami)
        if self.login_error:
            raise self.login_error

    def _token(self, resource):
        self.tokens.append(resource)
        return "azure-token"

    def _safefly(self, *args):
        raise AssertionError("SafeFly isn't configured in these tests")

    def _clone(self, url, repo_dir, sha):
        self.clones.append((url, sha))
        if self.clone_error:
            raise self.clone_error
        os.mkdir(repo_dir)

    def _apply_check(self, repo_dir, patch):
        self.patch_checks.append((repo_dir, patch))
        return self.patch_error

    def _request(self, method, url, headers=None, body=None, **kwargs):
        self.headers.append(dict(headers or {}))
        if self._steal == "next":
            self._steal = None
            self.clock.t += 61  # past lease.reReadSeconds: the next lease check reads the refs again
            self.other_lease(max(lease_epochs(self.rest)) + 1, seconds=1200)
        return self.w.gh.request(method, url, headers, body, **kwargs)

    def _raw(self, method, url, headers=None, body=None, **kwargs):
        self.headers.append(dict(headers or {}))
        path = unquote(urlsplit(url).path)
        prefix = f"/repos/{OWNER}/{REPO}"
        rel = path[len(prefix):] if path.startswith(prefix) else None
        limit = {"X-RateLimit-Limit": str(self.rate_limit)}
        if rel == "" and method == "GET":
            self.preflight.append((method, rel))
            return self._reply(method, url, self.repo_status, {"full_name": f"{OWNER}/{REPO}"}, limit)
        if rel == "/issues" and method == "POST":
            self.preflight.append((method, rel))
            self.test.assertEqual(body, {})
            return self._reply(method, url, self.probe_status, {"message": "Validation Failed"}, limit)
        if rel is not None and rel.startswith("/git/"):
            status, data, reply_headers = self.rest(method, rel, None if body is None else json.loads(json.dumps(body)))
            return self._reply(method, url, status, data, reply_headers)
        return self.w.gh.raw(method, url, headers, body, **kwargs)

    @staticmethod
    def _reply(method, url, status, data, headers):
        text = "" if data is None else json.dumps(data)
        if status >= 400:
            raise HttpError(status, method, url, text, dict(headers))
        return status, dict(headers), text.encode("utf-8")

    # --- the lease ----------------------------------------------------------------------------------------------
    def github_now(self):
        return self.w.now + timedelta(seconds=self.clock.t)

    def other_lease(self, epoch: int = 1, seconds: float = 600, holder: str = "tick"):
        """Another run's lease at `epoch`, expiring `seconds` from GitHub's now."""
        now = self.github_now()
        self.rest.seed(epoch, json.dumps({"acquiredAt": iso(now - timedelta(minutes=1)),
                                          "expiresAt": iso(now + timedelta(seconds=seconds)), "holder": holder,
                                          "run": OTHER}, sort_keys=True, separators=(",", ":")))

    def steal_lease(self):
        """Another run takes the lease over right after this run acquires it, as if this run had stalled past its
        TTL: this run's next lease check (before its next write) finds the newer epoch."""
        self._steal = "armed"

    def _lease_call(self, method, path, body):
        if self._steal == "armed" and method == "POST" and path == "/git/refs" and "/lease/" in body["ref"]:
            self._steal = "next"

    def heartbeat(self) -> dict | None:
        return lease_mod.read_heartbeat(self.rest)

    def lease_writes(self) -> list:
        return self.rest.writes()

    # --- runs ---------------------------------------------------------------------------------------------------
    def run(self, *argv, env: dict | None = None, config: bool = True) -> Result:
        args = list(argv)
        if config:
            path = os.path.join(self.tmp, "config.json")
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(self.cfg, fh)
            args += ["--config", path]
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = conductor.main(args, env=dict(env or {}), services=self.services(), stdout=out, stderr=err)
        return Result(self.test, code, out.getvalue(), err.getvalue())

    def github_writes(self) -> list:
        return [c[:2] for c in self.w.gh.calls if c[0] != "GET"]

    def request_dirs(self) -> list:
        return sorted(os.listdir(self.requests_root)) if os.path.isdir(self.requests_root) else []

    def write_outputs(self, directory: str, files: dict):
        for name, content in files.items():
            with open(os.path.join(directory, "out", name), "wb") as fh:
                fh.write(content if isinstance(content, bytes) else content.encode("utf-8"))


def lease_epochs(rest) -> list:
    return [int(ref.rsplit("/", 1)[1]) for ref in rest.refs if ref.startswith("refs/release-train/lease/")]


def at_the_bump(test) -> tuple:
    """The first cycle at its version bump step, the bump skill request pending (as test_machine's Drive.bump)."""
    d = Drive(test).go_live().prep().cutoff()
    d.w.gh.approve(d.dep)
    d.w.gh.merge_pr(d.dep)
    d.later(minutes=15)
    d.tick()
    d.later(minutes=15)
    d.tick()
    h = Harness(test, world=d.w)
    (rec,) = d.w.requests("bump")
    test.assertEqual(rec["status"], "pending")
    return d, h, rec


class UsageTest(unittest.TestCase):
    def test_usage_errors_exit_2_with_one_document(self):
        local = ["--runtime", "local"]
        cases = {
            "--now without --dry-run": (["tick", "--now", "2027-01-05T14:00:00Z"],
                                        "--now simulates the time and needs --dry-run"),
            "bad --now": (["tick", "--dry-run", "--now", "Tuesday"],
                          "--now must be an ISO 8601 time such as 2027-01-05T14:00:00Z, not 'Tuesday'"),
            "unknown force step": (["tick", "--dry-run", "--force-step", "soon"],
                                   "--force-step must be one of PREP, GATE, RELEASE_HOLD, SOAK, CANARY_HOLD"),
            "bad --count": (["calendar", "--count", "0"], "--count must be at least 1"),
            "bad --from": (["calendar", "--from", "2027-13-01"], "--from must be a date, YYYY-MM-DD"),
            "bad --email-to": (["tick", "--dry-run", "--email-to", "alice, not an address"],
                               "--email-to needs one or more email addresses, separated by commas"),
            "local live tick": (local + ["tick"], "tick needs --dry-run in the local runtime"),
            "local live claim": (local + ["claim-skill"], "claim-skill needs --dry-run in the local runtime"),
            "local live result": (local + ["skill-result", "--id", "rq-0a1b2c3d", "--dir", "x"],
                                  "skill-result needs --dry-run in the local runtime"),
            "local test email": (local + ["test-email", "--dry-run"], "test-email runs in the agent runtime only"),
            "local tick without a token": (local + ["tick", "--dry-run"],
                                           "set GITHUB_TOKEN: tick reads GitHub, and the local runtime needs a token"),
            "bad request id": (["skill-result", "--dry-run", "--id", "rq-xyz", "--dir", "x"],
                               "--id must be a skill request id"),
            "synthetic claim, partly": (["claim-skill", "--dry-run", "--skill", "bump"],
                                        "--skill, --inputs and --base go together"),
            "synthetic claim, live": (["claim-skill", "--skill", "bump", "--inputs", "x", "--base", SHA],
                                      "--skill, --inputs and --base need --dry-run"),
            "synthetic claim, unknown kind": (["claim-skill", "--dry-run", "--skill", "deploy", "--inputs", "x",
                                               "--base", SHA], "--skill must be one of bump, devValidation, memdsd, "
                                                               "prodValidation"),
            "synthetic claim, bad base": (["claim-skill", "--dry-run", "--skill", "bump", "--inputs", "x", "--base",
                                           "main"], "--base must be a commit SHA (7 to 40 hex characters)"),
        }
        for name, (argv, why) in cases.items():
            with self.subTest(name):
                h = Harness(self)
                r = h.run(*argv, "--json")
                self.assertEqual(r.code, 2)
                doc = r.doc
                self.assertEqual((doc["status"], doc["errors"]), ("failed", USAGE))
                self.assertIn(f"ERROR: usage: {why}", r.err)
                self.assertNotIn("Traceback", r.err)
                self.assertEqual((h.w.gh.calls, h.rest.calls, h.preflight, h.logins), ([], [], [], []))

    def test_a_live_tick_skill_result_or_test_email_needs_the_logic_app_url(self):
        for argv in (["tick"], ["skill-result", "--id", "rq-0a1b2c3d", "--dir", "x"], ["test-email"]):
            with self.subTest(argv[0]):
                h = Harness(self)
                h.cfg["email"]["logicAppUrl"] = None
                r = h.run(*argv, "--json")
                self.assertEqual((r.code, r.doc["errors"]), (2, USAGE))
                self.assertIn(f"ERROR: usage: email.logicAppUrl is null in the configuration: a live {argv[0]} "
                              "can't send email", r.err)
                self.assertEqual((h.preflight, h.logins), ([], []))

    def test_argparse_errors_exit_2_without_a_document(self):
        h = Harness(self)
        for argv in (["tick", "--bogus"], [], ["control", "--action", "stop"], ["skill-result", "--id", "rq-0a1b2c3d"],
                     ["--runtime", "pipeline", "tick"]):
            with self.subTest(argv=argv):
                r = h.run(*argv, "--json", config=False)
                self.assertEqual((r.code, r.out), (2, ""))
        r = h.run("--help", config=False)
        self.assertEqual(r.code, 0)
        self.assertIn("claim-skill", r.out)

    def test_a_config_that_doesnt_load_or_validate_exits_2(self):
        h = Harness(self)
        h.cfg["calendar"]["anchorTarget"] = "2027-01-11"
        bad = h.run("calendar", "--json")
        missing = h.run("calendar", "--json", "--config", os.path.join(h.tmp, "missing.json"), config=False)
        for r, why in ((bad, "ERROR: invalid configuration: calendar.anchorTarget must be a Tuesday"),
                       (missing, "ERROR: can't read the configuration")):
            with self.subTest(why):
                self.assertEqual(r.code, 2)
                self.assertEqual((r.doc["status"], r.doc["errors"]), ("failed", [{"where": "config",
                                                                                 "class": "ConfigError"}]))
                self.assertIn(why, r.err)


class DocumentTest(unittest.TestCase):
    def test_every_document_has_every_key_and_global_options_go_before_or_after_the_command(self):
        h = Harness(self)
        before = h.run("--json", "--runtime", "local", "calendar", "--from", "2027-01-05", "--count", "3")
        after = h.run("calendar", "--from", "2027-01-05", "--count", "3", "--runtime", "local", "--json")
        for r in (before, after):
            doc = r.doc
            self.assertEqual(r.code, 0)
            self.assertEqual(list(doc), list(conductor.KEYS))
            self.assertEqual({k: doc[k] for k in ("schema", "command", "status", "dryRun", "runtime", "actions",
                                                  "errors")},
                             {"schema": 1, "command": "calendar", "status": "ok", "dryRun": False,
                              "runtime": "local", "actions": {}, "errors": []})
            self.assertRegex(doc["run"], r"^[0-9a-f]{12}$")
            self.assertEqual(doc["now"], iso(START))
            for key in ("skillRequests", "stopped", "lease", "heartbeat", "nextMilestone", "request", "validation",
                        "leaseStatus", "email"):
                self.assertIsNone(doc[key], key)
            self.assertEqual(doc["calendar"]["cycles"][0],
                             {"cycle": "2027-01-12", "shiftDays": 0, "prep": "2027-01-05T14:00:00Z",
                              "finalReminder": "2027-01-07T21:00:00Z", "cutoff": "2027-01-08T21:00:00Z",
                              "releaseEarliest": "2027-01-11T06:00:00Z", "canary": "2027-01-12"})
            self.assertEqual(len(doc["calendar"]["cycles"]), 3)
            self.assertRegex(os.path.basename(doc["log"]), rf"^\d{{8}}T\d{{6}}Z-calendar-{doc['run'][:8]}\.log$")
            with open(doc["log"], encoding="utf-8") as fh:
                self.assertIn("calendar ok: 0 action(s), 0 error(s), exit 0", fh.read())
        self.assertNotEqual(before.doc["run"], after.doc["run"])

    def test_calendar_prints_the_cycle_dates(self):
        r = Harness(self).run("calendar", "--from", "2027-01-01", "--count", "2")
        self.assertEqual(r.code, 0)
        self.assertIn("cycle 2027-01-12\n"
                      "  prep                            Tue Jan 5 2027 06:00 PST (14:00 UTC)\n"
                      "  final reminder + freeze         Thu Jan 7 2027 13:00 PST (21:00 UTC)\n"
                      "  cutoff + version bump PR        Fri Jan 8 2027 13:00 PST (21:00 UTC)\n"
                      "  release 978 queued (earliest)   Sun Jan 10 2027 22:00 PST (06:00 UTC)\n"
                      "  target canary                   Tue Jan 12 2027\n"
                      "cycle 2027-01-26\n", r.out)
        self.assertEqual(r.err, "")

    def test_old_log_files_are_pruned(self):
        h = Harness(self)
        logs = os.path.join(h.tmp, "logs")
        os.makedirs(logs)
        old, recent, other = (os.path.join(logs, name) for name in ("20261201T000000Z-tick-0a1b2c3d.log",
                                                                     "20270104T000000Z-tick-0a1b2c3e.log", "notes.txt"))
        for path in (old, recent, other):
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("x\n")
        stale = time.time() - 15 * 86400
        for path in (old, other):
            os.utime(path, (stale, stale))
        self.assertEqual(h.run("calendar").code, 0)
        self.assertEqual([os.path.exists(p) for p in (old, recent, other)], [False, True, True])


class ValidateTest(unittest.TestCase):
    def skills(self, h, names: dict):
        for folder, name in names.items():
            os.makedirs(os.path.join(h.skills_dir, folder))
            with open(os.path.join(h.skills_dir, folder, "SKILL.md"), "w", encoding="utf-8", newline="\r\n") as fh:
                fh.write(f"---\nname: {name}\ndescription: a skill\n---\n\n# {folder}\n")

    def test_the_skill_names_must_match_skill_front_matter(self):
        h = Harness(self)
        self.skills(h, {"create-release-version-pr": "create-release-version-pr",
                        "validate-release-ready-image-ci-dev": "validate-release-ready-image-cidev",
                        "validate-release-ready-image-ci-prod": "validate-release-ready-image-ciprod",
                        "upgrade-me-mdsd-old": "upgrade-me-mdsd-v1"})
        r = h.run("validate", "--json", config=False)
        self.assertEqual((r.code, r.doc["status"]), (2, "failed"))
        self.assertEqual(r.doc["validation"]["errors"],
                         ["skills.memdsd is 'upgrade-me-mdsd', but no .github/skills/*/SKILL.md has that name in its "
                          "front matter"])
        self.skills(h, {"upgrade-me-mdsd": '"upgrade-me-mdsd"'})
        r = h.run("validate", "--json", config=False)
        self.assertEqual((r.code, r.doc["status"], r.doc["errors"]), (0, "ok", []))
        self.assertEqual(r.doc["validation"]["errors"], [])
        warnings = r.doc["validation"]["warnings"]
        for text in ("SafeFly drafting is off", "SafeFly requests are drafted, not submitted (safefly.submit is false)",
                     "email.logicAppUrl is null"):
            self.assertTrue(any(w.startswith(text) for w in warnings), (text, warnings))
        self.assertIn("configuration OK", r.err)

    def test_validate_always_prints_a_document(self):
        h = Harness(self)
        r = h.run("validate", "--json", "--config", os.path.join(h.tmp, "missing.json"), config=False)
        self.assertEqual((r.code, r.doc["status"], r.doc["errors"]), (2, "failed", []))
        self.assertEqual(len(r.doc["validation"]["errors"]), 1)
        self.assertTrue(r.doc["validation"]["errors"][0].startswith("the configuration can't be read"))
        r = h.run("validate", "--json")  # no skills directory: a warning
        self.assertEqual((r.code, r.doc["status"]), (0, "ok"))
        self.assertIn(f"{h.skills_dir} isn't there: the skill names aren't checked", r.doc["validation"]["warnings"])


class RuntimeTest(unittest.TestCase):
    def test_a_dry_run_tick_in_the_agent_runtime(self):
        h = Harness(self)
        r = h.run("tick", "--dry-run", "--json", "--now", "2027-01-05T14:00:00Z")
        doc = r.doc
        self.assertEqual((r.code, doc["status"], doc["errors"], doc["dryRun"]), (0, "ok", [], True))
        self.assertEqual(doc["now"], "2027-01-05T14:00:00Z")
        self.assertEqual(h.logins, [h.cfg["agent"]["uamiClientId"]])
        self.assertFalse(any("Authorization" in headers for headers in h.headers))
        self.assertEqual(h.preflight, [("GET", "")])
        self.assertEqual((h.github_writes(), h.lease_writes(), h.w.emails), ([], [], []))
        self.assertEqual((doc["lease"], doc["heartbeat"]), ({"held": False, "epoch": None, "released": False},
                                                            "skipped"))
        self.assertGreater(sum(doc["actions"].values()), 0)
        self.assertTrue(all(re.fullmatch(r"[A-Za-z0-9_.-]+", word) for word in doc["actions"]), doc["actions"])
        self.assertEqual(doc["nextMilestone"], {"cycle": CY, "step": "finalReminder", "at": "2027-01-07T21:00:00Z"})
        self.assertEqual((doc["skillRequests"], doc["stopped"]), ({"pending": 0, "claimed": 0, "ids": []}, False))
        self.assertIn("DRY-RUN: would take lease epoch 1", r.err)
        r = h.run("tick", "--dry-run", "--force-step", "gate")
        self.assertEqual(r.code, 0)
        self.assertIn("tick at Tue Jan 5 2027 05:45 PST (13:45 UTC) (dry run), force step GATE", r.out)

    def test_the_local_runtime_uses_github_token_and_your_own_az_login(self):
        h = Harness(self)
        r = h.run("--runtime", "local", "tick", "--dry-run", "--json", env={"GITHUB_TOKEN": " gh-token "})
        self.assertEqual((r.code, r.doc["status"], r.doc["runtime"]), (0, "ok", "local"))
        self.assertEqual(h.logins, [])
        self.assertTrue(h.headers)
        self.assertTrue(all(headers.get("Authorization") == "Bearer gh-token" for headers in h.headers))
        r = h.run("--runtime", "local", "lease-status", "--json")  # read-only: the token is optional
        self.assertEqual((r.code, r.doc["status"]), (0, "ok"))

    def test_a_failed_managed_identity_login_fails_the_run(self):
        h = Harness(self)
        h.login_error = RuntimeError("az: identity not found")
        r = h.run("tick", "--json")
        self.assertEqual((r.code, r.doc["status"], r.doc["errors"]), (1, "failed", [{"where": "login",
                                                                                   "class": "AzLoginFailed"}]))
        self.assertEqual((h.preflight, h.w.gh.calls, h.rest.calls), ([], [], []))


class LiveTickTest(unittest.TestCase):
    def test_a_live_tick_takes_the_lease_writes_the_heartbeat_and_releases_the_lease(self):
        h = Harness(self)
        r = h.run("tick", "--json")
        doc = r.doc
        self.assertEqual((r.code, doc["status"], doc["errors"]), (0, "ok", []))
        self.assertEqual(h.preflight, [("GET", ""), ("POST", "/issues")])
        self.assertIsNotNone(h.w.control_issue())
        self.assertEqual(doc["lease"], {"held": True, "epoch": 1, "released": True})
        record = h.rest.record(1)
        self.assertEqual((record["holder"], record["run"], record["expiresAt"]),
                         ("tick", doc["run"], iso(h.github_now())))
        self.assertEqual(doc["heartbeat"], "written")
        beat = h.heartbeat()
        self.assertEqual(beat["lastTick"], {"at": iso(h.github_now()), "run": doc["run"], "command": "tick",
                                            "status": "ok", "errors": []})
        self.assertEqual((beat["schema"], beat["stopped"], beat["lastError"]), (1, False, None))
        self.assertEqual(doc["nextMilestone"], {"cycle": CY, "step": "prep", "at": "2027-01-05T14:00:00Z"})

    def test_a_heartbeat_that_cant_be_written_doesnt_fail_the_tick(self):
        h = Harness(self)
        h.rest.fail("POST", "/git/trees", 500, skip=1)  # the lease's tree goes through; the heartbeat's doesn't
        r = h.run("tick", "--json")
        self.assertEqual((r.code, r.doc["status"], r.doc["heartbeat"], r.doc["lease"]["released"]),
                         (0, "ok", "failed", True))
        self.assertIn("WARN: can't write the heartbeat: HttpError", r.err)
        self.assertIsNone(h.heartbeat())

    def test_a_control_state_that_cant_be_saved_writes_no_heartbeat(self):
        # The error records weren't saved, so the next tick can't tell the errors recur and email: the watchdog does,
        # once the heartbeat is 2 hours old.
        w, _, _ = runs_outside_the_train(self, (978,), 280, 60, result="failed")
        h = Harness(self, world=w)
        r = h.run("tick", "--json")
        self.assertEqual((r.code, r.doc["status"], r.doc["heartbeat"], r.doc["lease"]["released"]),
                         (1, "failed", "skipped", True))
        self.assertIn({"where": "save control state", "class": "StateTooLarge"}, r.doc["errors"])
        self.assertIn({"where": "save", "class": "StateTooLarge"}, r.doc["errors"])
        self.assertIn("WARN: the control state wasn't saved, so no heartbeat is written", r.err)
        self.assertIsNone(h.heartbeat())

    def test_github_must_answer_as_an_authenticated_caller_with_write_access(self):
        cases = (("anonymous", dict(rate_limit=60), "GitHubUnauthenticated"),
                 ("read only", dict(probe_status=403), "GitHubNoWriteAccess"),
                 ("server error", dict(probe_status=502), "HttpError"),
                 ("repository unreadable", dict(repo_status=404), "HttpError"))
        for name, settings, cls in cases:
            with self.subTest(name):
                h = Harness(self)
                for key, value in settings.items():
                    setattr(h, key, value)
                r = h.run("tick", "--json")
                self.assertEqual((r.code, r.doc["status"], r.doc["errors"]),
                                 (1, "failed", [{"where": "preflight", "class": cls}]))
                self.assertEqual((r.doc["lease"], r.doc["heartbeat"]), (None, None))
                self.assertEqual((h.rest.calls, h.w.gh.calls, h.w.emails), ([], [], []))

    def test_another_runs_lease_makes_the_tick_locked_unless_it_waits(self):
        h = Harness(self)
        h.other_lease(seconds=50)
        r = h.run("tick", "--json")
        doc = r.doc
        self.assertEqual((r.code, doc["status"], doc["errors"]), (0, "locked", []))
        self.assertEqual((doc["lease"], doc["heartbeat"]), ({"held": False, "epoch": None, "released": False}, None))
        self.assertEqual((h.w.gh.calls, h.lease_writes()), ([], []))
        r = h.run("tick", "--json", "--wait-lock")
        self.assertEqual((r.code, r.doc["status"], r.doc["lease"]),
                         (0, "ok", {"held": True, "epoch": 2, "released": True}))
        self.assertEqual(h.clock.sleeps, [20.0, 20.0, 20.0])

    def test_a_lost_lease_halts_the_tick_without_a_heartbeat(self):
        h = Harness(self)
        h.steal_lease()
        r = h.run("tick", "--json")
        doc = r.doc
        self.assertEqual((r.code, doc["status"]), (1, "failed"))
        self.assertIn({"where": "lease", "class": "LeaseLost"}, doc["errors"])
        self.assertEqual((doc["lease"], doc["heartbeat"]), ({"held": True, "epoch": 1, "released": False}, None))
        self.assertEqual((h.github_writes(), h.w.emails, h.heartbeat()), ([], [], None))
        self.assertEqual(h.rest.record(2)["run"], OTHER)
        self.assertIn("lease epoch 2 replaced epoch 1", r.err)

    def test_a_write_answered_as_another_account_halts_the_tick(self):
        h = Harness(self)
        h.cfg["agent"]["githubActor"] = "another-app[bot]"
        r = h.run("tick", "--json")
        doc = r.doc
        self.assertEqual((r.code, doc["status"]), (1, "failed"))
        self.assertIn({"where": "github", "class": "ActorMismatch"}, doc["errors"])
        self.assertEqual((doc["heartbeat"], h.heartbeat(), h.w.emails), (None, None, []))
        writes = h.github_writes()  # labels name no author; the control issue does, and nothing is written after it
        self.assertEqual(writes[-1], ("POST", f"/repos/{OWNER}/{REPO}/issues"))
        self.assertEqual({path for _, path in writes[:-1]}, {f"/repos/{OWNER}/{REPO}/labels"})

    def test_a_crash_in_the_tick_is_a_conductor_error_with_the_traceback_in_the_log_file(self):
        h = Harness(self)
        with mock.patch.object(Train, "tick", side_effect=RuntimeError("boom")):
            r = h.run("tick", "--json")
        doc = r.doc
        self.assertEqual((r.code, doc["status"], doc["errors"]), (1, "failed", [{"where": "conductor",
                                                                               "class": "RuntimeError"}]))
        self.assertEqual((doc["heartbeat"], doc["lease"]["released"]), (None, True))
        self.assertIn("ERROR: the tick failed: RuntimeError: boom", r.err)
        self.assertNotIn("Traceback", r.err)
        with open(doc["log"], encoding="utf-8") as fh:
            self.assertIn("Traceback", fh.read())

    def test_email_to_replaces_the_recipients_of_the_runs_emails(self):
        h = Harness(self)
        h.w.at(START + timedelta(minutes=15))  # prep
        r = h.run("tick", "--json", "--email-to", "alice@example.com, bob@example.com")
        self.assertEqual((r.code, r.doc["status"]), (0, "ok"))
        self.assertTrue(h.w.emails)
        self.assertEqual({e["to"] for e in h.w.emails}, {"alice@example.com;bob@example.com"})
        self.assertIn("emails go to alice@example.com, bob@example.com (--email-to)", r.err)

    def test_the_last_check_before_queueing_reads_the_current_time(self):
        """The tick's checks use the time it started; the hold's last check, right before the queue request, reads
        the clock again. This tick starts Friday 23:58 PST and gets there at Saturday 00:01 (Monday is MLK Day)."""
        d = Drive(self).go_live().prep().cutoff().bump().merge_bump().candidate().release()
        w = d.w
        w.ado.complete(d.rel["id"], result="failed")
        d.at(2027, 1, 16, 7, 58)
        d.comment("/release retry", n=w.cycle_issue(CY)["number"])
        h = Harness(self, world=w)
        services, reads = h.services, []

        def lagging() -> conductor.Services:
            s = services()

            def now():
                reads.append(w.now)
                return w.now + (timedelta(minutes=3) if len(reads) > 1 else timedelta(0))
            s.now = now
            return s

        h.services = lagging
        r = h.run("tick", "--json")
        self.assertEqual((r.code, r.doc["status"], r.doc["now"]), (0, "ok", iso(w.now)))
        st = w.cycle_state(CY)
        self.assertEqual((st["phase"], len(w.ado.runs(978))), ("RELEASE_HOLD", 1))
        self.assertEqual(st["phaseNote"], "not queueing Release (978): the PT business day ended while this tick ran; "
                                          "it waits until Mon Jan 18 2027 22:00 PST (06:00 UTC)")


class LeaseStatusTest(unittest.TestCase):
    def test_lease_status_reads_the_lease_and_the_heartbeat(self):
        h = Harness(self)
        r = h.run("lease-status", "--json")
        self.assertEqual((r.code, r.doc["status"]), (0, "ok"))
        self.assertEqual(r.doc["leaseStatus"], {"lease": {"top": None, "holder": None, "run": None, "acquiredAt": None,
                                                          "expiresAt": None, "expired": True}, "heartbeat": None})
        tick = h.run("tick", "--json").doc
        writes = len(h.lease_writes())
        r = h.run("lease-status", "--json")
        status = r.doc["leaseStatus"]
        self.assertEqual((status["lease"]["top"], status["lease"]["holder"], status["lease"]["run"],
                          status["lease"]["expired"]), (1, "tick", tick["run"], True))
        self.assertEqual((status["heartbeat"]["lastTick"]["run"], status["heartbeat"]["lastTick"]["status"]),
                         (tick["run"], "ok"))
        self.assertEqual((len(h.lease_writes()), h.logins, r.doc["lease"]), (writes, [h.cfg["agent"]["uamiClientId"]],
                                                                            None))
        h.rest.fail("GET", r"/git/matching-refs/.*", 500)
        r = h.run("lease-status", "--json")
        self.assertEqual((r.code, r.doc["errors"]), (1, [{"where": "lease-status", "class": "HttpError"}]))


class TestEmailTest(unittest.TestCase):
    def test_a_dry_run_only_prints_the_email(self):
        h = Harness(self)
        h.cfg["email"]["logicAppUrl"] = None
        r = h.run("test-email", "--dry-run", "--json")
        doc = r.doc
        self.assertEqual((r.code, doc["status"]), (0, "ok"))
        self.assertEqual(doc["email"], {"to": h.cfg["email"]["to"], "subject": doc["email"]["subject"], "sent": False})
        self.assertIn("TEST", doc["email"]["subject"])
        self.assertIn("DRY-RUN: the email body would be: <p>This is a delivery test", r.err)
        self.assertEqual((h.w.emails, h.logins), ([], []))

    def test_one_email_goes_to_the_alias_or_to_email_to(self):
        h = Harness(self)
        r = h.run("test-email", "--json")
        self.assertEqual((r.code, r.doc["status"], r.doc["email"]["sent"]), (0, "ok", True))
        (email,) = h.w.emails
        self.assertEqual((email["to"], email["subject"]), (";".join(h.cfg["email"]["to"]), r.doc["email"]["subject"]))
        self.assertEqual(h.logins, [h.cfg["agent"]["uamiClientId"]])
        r = h.run("test-email", "--json", "--email-to", "alice@example.com")
        self.assertEqual((r.doc["email"]["to"], h.w.emails[-1]["to"]), (["alice@example.com"], "alice@example.com"))
        self.assertEqual((h.rest.calls, h.preflight), ([], []))

    def test_a_failed_send_is_reported_by_class(self):
        h = Harness(self)
        h.w.fail_email()
        r = h.run("test-email", "--json")
        self.assertEqual((r.code, r.doc["status"], r.doc["errors"], r.doc["email"]["sent"]),
                         (1, "failed", [{"where": "test-email", "class": "HttpError"}], False))


class SkillRequestTest(unittest.TestCase):
    def test_claim_then_hand_in_the_outputs(self):
        d, h, rec = at_the_bump(self)
        w, rid = h.w, rec["id"]
        r = h.run("claim-skill", "--dry-run", "--json")
        self.assertEqual((r.code, r.doc["status"], r.doc["skillRequests"]),
                         (0, "claimed", {"pending": 1, "claimed": 0, "ids": [rid]}))
        self.assertEqual(r.doc["request"], {"id": rid, "kind": "bump", "skill": "create-release-version-pr",
                                            "attempt": 1, "deadline": rec["deadline"]})
        self.assertEqual((h.rest.calls, h.github_writes(), os.path.exists(h.requests_root)), ([], [], False))
        self.assertEqual(w.requests("bump")[0]["status"], "pending")

        r = h.run("claim-skill", "--json")
        doc = r.doc
        self.assertEqual((r.code, doc["status"], doc["errors"]), (0, "claimed", []))
        directory = os.path.join(h.requests_root, f"{rid}-a1")
        self.assertEqual(doc["request"], {"id": rid, "kind": "bump", "skill": "create-release-version-pr",
                                          "attempt": 1, "deadline": rec["deadline"], "dir": directory,
                                          "env": os.path.join(directory, "env.sh")})
        self.assertEqual(sorted(os.listdir(directory)), ["env.sh", "inputs.json", "out", "repo", "request.json",
                                                         "work"])
        with open(os.path.join(directory, "inputs.json"), encoding="utf-8") as fh:
            self.assertEqual(json.load(fh), rec["inputs"])
        self.assertEqual(h.clones, [(f"https://github.com/{OWNER}/{REPO}.git", rec["baseSha"])])
        claimed = w.requests("bump")[0]
        self.assertEqual((claimed["status"], claimed["attempts"]), ("claimed", 1))
        self.assertEqual(claimed["claim"], {"run": doc["run"], "attempt": 1, "at": iso(w.now),
                                            "until": iso(w.now + timedelta(minutes=90))})
        self.assertEqual((doc["actions"], doc["lease"], doc["heartbeat"]),
                         ({"claim": 1}, {"held": True, "epoch": 1, "released": True}, None))
        self.assertEqual(doc["skillRequests"], {"pending": 0, "claimed": 1, "ids": [rid]})
        self.assertEqual(h.logins, [h.cfg["agent"]["uamiClientId"]])
        self.assertEqual(h.run("claim-skill", "--json").doc["status"], "none")  # the claim is live

        h.write_outputs(directory, w.skills.outputs("bump", rec["skill"], rec["inputs"]))
        r = h.run("skill-result", "--dry-run", "--json", "--id", rid, "--dir", directory)
        self.assertEqual((r.code, r.doc["status"], r.doc["request"]),
                         (0, "ok", {"id": rid, "outcome": "READY", "problems": 0}))
        self.assertEqual([(path, bool(patch)) for path, patch in h.patch_checks], [(os.path.join(directory, "repo"),
                                                                                   True)])

        r = h.run("skill-result", "--json", "--id", rid, "--dir", directory)
        doc = r.doc
        self.assertEqual((r.code, doc["status"], doc["errors"]), (0, "ok", []))
        self.assertEqual(doc["request"], {"id": rid, "consumed": True, "outcome": "READY"})
        self.assertEqual((doc["lease"], doc["heartbeat"]), ({"held": True, "epoch": 2, "released": True}, "written"))
        self.assertEqual(h.heartbeat()["lastTick"]["command"], "skill-result")
        self.assertEqual(d.st()["phase"], "BUMP_PR")
        self.assertEqual(w.requests("bump")[0]["status"], "done")

        r = h.run("skill-result", "--json", "--id", rid, "--dir", directory)  # the outputs were used
        self.assertEqual((r.code, r.doc["status"], r.doc["request"]),
                         (0, "stale", {"id": rid, "consumed": False, "outcome": None}))

    def test_a_soft_stop_claims_nothing_and_holds_the_outputs(self):
        d, h, rec = at_the_bump(self)
        rid = rec["id"]
        d.comment("/release stop investigating a regression")
        r = h.run("claim-skill", "--json")
        self.assertEqual((r.code, r.doc["status"], r.doc["stopped"]), (0, "stopped", True))
        self.assertEqual((h.lease_writes(), h.request_dirs()), ([], []))
        d.comment("/release resume")
        r = h.run("claim-skill", "--json")
        self.assertEqual(r.doc["status"], "claimed")
        directory = r.doc["request"]["dir"]
        h.write_outputs(directory, h.w.skills.outputs("bump", rec["skill"], rec["inputs"]))
        d.comment("/release stop again")
        r = h.run("skill-result", "--json", "--id", rid, "--dir", directory)
        self.assertEqual((r.code, r.doc["status"], r.doc["request"]),
                         (0, "stopped", {"id": rid, "consumed": False, "outcome": None}))
        self.assertEqual(h.w.requests("bump")[0]["status"], "claimed")

    def test_outputs_handed_in_at_the_deadline_expire_the_request_instead(self):
        d, h, rec = at_the_bump(self)
        rid = rec["id"]
        directory = h.run("claim-skill", "--json").doc["request"]["dir"]
        h.write_outputs(directory, h.w.skills.outputs("bump", rec["skill"], rec["inputs"]))
        d.new_subjects()
        h.w.at(parse_iso(rec["deadline"]))  # no tick expired the request first
        r = h.run("skill-result", "--json", "--id", rid, "--dir", directory)
        self.assertEqual((r.code, r.doc["status"], r.doc["errors"], r.doc["request"]),
                         (0, "stale", [], {"id": rid, "consumed": False, "outcome": None}))
        self.assertEqual((h.w.requests("bump")[0]["status"], h.patch_checks, d.phase()), ("expired", [], "BUMP_SKILL"))
        problem = f"deadline passed: the skill request wasn't completed by {rec['deadline']}"
        self.assertTrue(d.st()["bump"]["failed"].startswith("NOT_READY"))
        self.assertEqual(d.new_subjects(), [FAILED])
        self.assertIn(html.escape(problem), h.w.emails[-1]["htmlBody"])

    def test_a_request_in_an_issue_the_train_didnt_open_is_never_claimed(self):
        h = Harness(self)
        w, rid = h.w, "rq-0badc0de"
        rec = {"kind": "bump", "skill": "create-release-version-pr", "inputs": {}, "baseSha": "0badc0de" * 5,
               "requestedAt": iso(w.now), "deadline": iso(w.now + timedelta(days=1)), "attempts": 0,
               "maxAttempts": 3, "status": "pending"}
        st = {"schemaVersion": 1, "cycle": CY, "phase": "BUMP_SKILL", "bump": {"requestId": rid},
              "requests": {rid: rec}}
        self.assertEqual(agentwork.pick({CY: st}, w.now), (CY, rid, rec), "a request a worker would claim")
        body = state_mod.render("x", st)
        n = w.gh.add_issue(f"Release train {CY}", body, labels=[w.cfg["labels"]["train"]], user="mallory")
        r = h.run("claim-skill", "--json")
        self.assertEqual((r.code, r.doc["status"]), (0, "none"))
        self.assertEqual((h.request_dirs(), h.clones, w.gh.items[n]["body"]), ([], [], body))
        self.assertEqual([c for c in h.github_writes() if c[1].endswith(f"/issues/{n}")], [])

    def test_newer_issues_others_label_dont_hide_a_pending_request(self):
        """The worker lists only the train's own issues, so others' can't push the tracking issue out of the listing.
        When the train's own don't fit in it, one beyond it could hold a request: nothing is claimed."""
        d, h, rec = at_the_bump(self)
        w = h.w
        label = w.cfg["labels"]["train"]
        for i in range(500):
            w.gh.add_issue(f"Question {i}", labels=[label], user="mallory")
        r = h.run("claim-skill", "--dry-run", "--json")
        self.assertEqual((r.code, r.doc["status"], (r.doc["request"] or {}).get("id")), (0, "claimed", rec["id"]))

        for i in range(500):
            w.gh.add_issue(f"Old note {i}", labels=[label], user=BOT, user_type="Bot")
        r = h.run("claim-skill", "--json")
        self.assertEqual((r.code, r.doc["status"], r.doc["errors"], r.doc["request"]),
                         (1, "failed", [{"where": "conductor", "class": "IncompleteListing"}], None))
        self.assertIn(f"the train opened 500 or more open `{label}` issues", r.err)
        self.assertEqual((h.request_dirs(), h.github_writes(), w.requests("bump")[0]["status"]), ([], [], "pending"))

    def test_a_claim_that_cant_take_or_keep_the_lease_claims_nothing(self):
        d, h, rec = at_the_bump(self)
        h.other_lease(seconds=300, holder="skill-result")
        r = h.run("claim-skill", "--json")
        self.assertEqual((r.code, r.doc["status"]), (0, "locked"))
        self.assertEqual((h.request_dirs(), h.w.requests("bump")[0]["status"]), ([], "pending"))
        h.clock.t += 301
        h.steal_lease()
        r = h.run("claim-skill", "--json")
        doc = r.doc
        self.assertEqual((r.code, doc["status"]), (1, "failed"))
        self.assertIn({"where": "lease", "class": "LeaseLost"}, doc["errors"])
        self.assertEqual((doc["lease"], doc["request"]), ({"held": True, "epoch": 2, "released": False}, None))
        self.assertEqual((h.request_dirs(), h.w.requests("bump")[0]["status"]), ([], "pending"))
        self.assertEqual(h.github_writes(), [])

    def test_a_request_whose_directory_cant_be_prepared_isnt_claimed(self):
        d, h, rec = at_the_bump(self)
        h.clone_error = agentwork.CloneError("git clone failed: the network is down")
        r = h.run("claim-skill", "--json")
        self.assertEqual((r.code, r.doc["status"], r.doc["errors"], r.doc["request"]),
                         (1, "failed", [{"where": "claim-skill", "class": "CloneError"}], None))
        self.assertEqual((h.request_dirs(), h.rest.calls, h.github_writes()), ([], [], []))
        self.assertEqual(h.w.requests("bump")[0]["status"], "pending")

    def test_outputs_handed_in_with_the_wrong_directory_are_refused(self):
        d, h, rec = at_the_bump(self)
        directory = h.run("claim-skill", "--json").doc["request"]["dir"]
        r = h.run("skill-result", "--json", "--id", "rq-0a1b2c3d", "--dir", directory)
        self.assertEqual((r.code, r.doc["status"], r.doc["errors"]),
                         (1, "failed", [{"where": "skill-result", "class": "ResultDirError"}]))
        self.assertEqual(r.doc["request"], {"id": "rq-0a1b2c3d", "consumed": False, "outcome": None})
        self.assertIn("isn't the directory of rq-0a1b2c3d: request.json is for a different request", r.err)
        self.assertEqual(h.logins, [h.cfg["agent"]["uamiClientId"]])  # the claim's login; skill-result stopped first

    def test_no_request_to_claim(self):
        h = Harness(self)
        for argv in (["claim-skill", "--dry-run"], ["claim-skill"]):
            with self.subTest(argv=argv):
                r = h.run(*argv, "--json")
                self.assertEqual((r.code, r.doc["status"], r.doc["request"]), (0, "none", None))
                self.assertEqual(r.doc["skillRequests"], {"pending": 0, "claimed": 0, "ids": []})
        self.assertEqual((h.rest.calls, h.github_writes()), ([], []))

    def test_a_synthetic_request_for_shadow_runs_and_skill_tests(self):
        h = Harness(self)
        inputs = {"candidateTag": "7.7.0-main-01-08-2027-4dbb8a7f", "notes": "it's \"quoted\""}
        path = os.path.join(h.tmp, "inputs.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(inputs, fh)
        r = h.run("claim-skill", "--dry-run", "--json", "--skill", "devValidation", "--inputs", path, "--base",
                  SHA.upper())
        doc = r.doc
        self.assertEqual((r.code, doc["status"]), (0, "claimed"))
        rid = doc["request"]["id"]
        self.assertRegex(rid, r"^rq-dry[0-9a-f]{6}$")
        directory = os.path.join(h.requests_root, f"{rid}-a1")
        self.assertEqual(doc["request"], {"id": rid, "kind": "devValidation",
                                          "skill": "validate-release-ready-image-cidev", "attempt": 1,
                                          "deadline": iso(START + timedelta(hours=8)), "dir": directory,
                                          "env": os.path.join(directory, "env.sh")})
        with open(os.path.join(directory, "request.json"), encoding="utf-8") as fh:
            self.assertEqual(json.load(fh), {"id": rid, "kind": "devValidation",
                                             "skill": "validate-release-ready-image-cidev", "attempt": 1,
                                             "baseSha": SHA, "deadline": doc["request"]["deadline"], "cycle": None})
        with open(os.path.join(directory, "inputs.json"), encoding="utf-8") as fh:
            self.assertEqual(json.load(fh), inputs)
        self.assertEqual((h.w.gh.calls, h.rest.calls, h.preflight, h.logins), ([], [], [], []))

        h.write_outputs(directory, h.w.skills.outputs("devValidation", doc["request"]["skill"], inputs))
        r = h.run("skill-result", "--dry-run", "--json", "--id", rid, "--dir", directory)
        self.assertEqual((r.code, r.doc["status"], r.doc["request"]),
                         (0, "ok", {"id": rid, "outcome": "READY", "problems": 0}))
        h.write_outputs(directory, h.w.skills.outputs("devValidation", doc["request"]["skill"],
                                                      dict(inputs, candidateTag="7.6.0"), "NOT_READY"))
        r = h.run("skill-result", "--dry-run", "--json", "--id", rid, "--dir", directory)
        self.assertEqual((r.code, r.doc["status"], r.doc["request"]),
                         (1, "failed", {"id": rid, "outcome": "NOT_READY", "problems": 1}))
        self.assertIn("problem: verdict candidateTag is '7.6.0', expected '7.7.0-main-01-08-2027-4dbb8a7f'", r.err)
        self.assertEqual((h.w.gh.calls, h.rest.calls, h.patch_checks), ([], [], []))


class StdlibOnlyTest(unittest.TestCase):
    @unittest.skipUnless(hasattr(sys, "stdlib_module_names"), "needs Python 3.10 or later")
    def test_the_conductor_imports_only_the_standard_library(self):
        """The agent runs the conductor with the terminal's Python and installs nothing."""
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
