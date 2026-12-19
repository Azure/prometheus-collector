"""release_train/agentwork.py: skill requests and their claims, expiry and results, and the request directories."""
from __future__ import annotations

import copy
import html
import json
import os
import shlex
import shutil
import tempfile
import time
import unittest
from datetime import timedelta

from release_train import agentwork
from release_train import verdict as verdict_mod
from release_train.guard import Guard
from release_train.tz import iso, parse_iso
from tests.fakes import NOTES_PATH, OWNER, REPO, VERSION_PATH, unified_patch
from tests.test_core import FakeClock, load_cfg, utc
from tests.test_machine import CY, NEXT_CY, PREFIX, Drive

NOW = utc(2027, 1, 8, 21, 30)
SHA = "4dbb8a7f0123456789abcdef0123456789abcdef"
RID, OTHER_RID = "rq-0a1b2c3d", "rq-4e5f6a7b"
TAG = "7.7.0-main-01-08-2027-4dbb8a7f"
FAILED = f"{PREFIX} v7.7.0] FAILED: version bump PR could not be prepared"


def record(kind: str = "bump", **fields) -> dict:
    rec = {"kind": kind, "skill": load_cfg()["skills"][kind],
           "inputs": {"version": "7.7.0"} if kind == "bump" else {"candidateTag": TAG}, "baseSha": SHA,
           "requestedAt": iso(NOW - timedelta(hours=1)), "deadline": iso(NOW + timedelta(hours=7)),
           "attempts": 0, "maxAttempts": 3, "status": "pending", "claim": None, "doneAt": None, "outcome": None}
    rec.update(fields)
    return rec


def claim(attempt: int, until) -> dict:
    return {"run": "0a1b2c3d4e5f", "attempt": attempt, "at": iso(until - timedelta(minutes=90)), "until": iso(until)}


def bump_state(**fields) -> dict:
    """A cycle at its version bump step, waiting for request RID."""
    return {"cycle": CY, "phase": "BUMP_SKILL", "bump": {"requestId": RID}, "requests": {RID: record(**fields)}}


def verdict_json(kind: str, echo: dict, status: str = "READY") -> str:
    ready = status == "READY"
    return json.dumps({"schemaVersion": 1, "skill": load_cfg()["skills"][kind], "verdict": status, "inputs": echo,
                       "summary": f"{kind}: {status}",
                       "checks": [{"name": name, "status": "pass" if ready else "fail",
                                   "evidence": "https://example.com/evidence"} for name in verdict_mod.REQUIRED[kind]],
                       "blockers": [] if ready else ["a check failed"], "unblockSteps": []})


BUMP_PATCH = (unified_patch(VERSION_PATH, "7.6.0\n", "7.7.0\n")
              + unified_patch(NOTES_PATH, "# Release notes\n", "# Release notes\n\n## v7.7.0\n"))


class Base(unittest.TestCase):
    def setUp(self):
        self.cfg = load_cfg()
        self.logs: list = []
        self.tmp = tempfile.mkdtemp(prefix="rt-agentwork-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.clones: list = []

    def work(self, now=NOW, dry_run: bool = False, injected: dict | None = None) -> agentwork.AgentWork:
        return agentwork.AgentWork(self.cfg, Guard(dry_run, self.logs.append, clock=FakeClock()), now,
                                   self.logs.append, injected=injected)

    def clone(self, url, repo_dir, sha):
        self.clones.append((url, repo_dir, sha))
        os.mkdir(repo_dir)

    def prepare(self, rec: dict, rid: str = RID, attempt: int = 1, root: str | None = None) -> str:
        return agentwork.prepare_dir(self.cfg, root or self.tmp, rid, rec, attempt, CY, clone=self.clone)["dir"]

    @staticmethod
    def write(directory: str, files: dict):
        for name, content in files.items():
            with open(os.path.join(directory, name), "wb") as fh:
                fh.write(content if isinstance(content, bytes) else content.encode("utf-8"))


class RequestTest(Base):
    def test_a_request_is_recorded_pending_with_its_kinds_deadline(self):
        st, inputs = {}, {"version": "7.7.0", "notes": ["a"]}
        rid = self.work().request(st, "bump", inputs, SHA)
        self.assertRegex(rid, r"^rq-[0-9a-f]{8}$")
        inputs["notes"].append("b")
        self.assertEqual(st["requests"], {rid: {
            "kind": "bump", "skill": "create-release-version-pr", "inputs": {"version": "7.7.0", "notes": ["a"]},
            "baseSha": SHA, "requestedAt": iso(NOW), "deadline": iso(NOW + timedelta(hours=8)), "attempts": 0,
            "maxAttempts": 3, "status": "pending", "claim": None, "doneAt": None, "outcome": None}})
        memdsd = self.work().request(st, "memdsd", {"baseSha": SHA}, SHA)
        self.assertEqual(st["requests"][memdsd]["deadline"], iso(NOW + timedelta(hours=12)))
        self.assertIn(f"skill request {rid}: bump (create-release-version-pr) at 4dbb8a7f", self.logs)

    def test_a_dry_run_requests_nothing(self):
        st = {}
        self.assertIsNone(self.work(dry_run=True).request(st, "devValidation", {"candidateTag": TAG}, SHA))
        self.assertEqual(st, {})
        self.assertIn("DRY-RUN: would request devValidation skill validate-release-ready-image-cidev at 4dbb8a7f",
                      self.logs)


class ResultTest(Base):
    def test_a_pending_or_live_claimed_request_waits(self):
        for fields in ({}, {"status": "claimed", "attempts": 1, "claim": claim(1, NOW + timedelta(minutes=1))}):
            with self.subTest(fields.get("status", "pending")):
                st = bump_state(**fields)
                before = copy.deepcopy(st)
                self.assertIsNone(self.work().result(st, RID, "bump"))
                self.assertEqual(st, before)

    def test_a_claim_that_ran_out_returns_the_request_to_pending(self):
        st = bump_state(status="claimed", attempts=1, claim=claim(1, NOW - timedelta(seconds=1)))
        self.assertIsNone(self.work().result(st, RID, "bump"))
        rec = st["requests"][RID]
        self.assertEqual((rec["status"], rec["claim"], rec["attempts"]), ("pending", None, 1))
        self.assertIn(f"skill request {RID}: the claim of attempt 1 ran out; back to pending", self.logs)

    def test_a_request_out_of_attempts_or_past_its_deadline_expires_not_ready(self):
        cases = (
            ("attempts", dict(status="claimed", attempts=3, claim=claim(3, NOW - timedelta(seconds=1))),
             "skill request expired after 3 attempts"),
            ("deadline", dict(attempts=1, deadline=iso(NOW)),
             f"deadline passed: the skill request wasn't completed by {iso(NOW)}"),
            ("deadline, live claim", dict(status="claimed", attempts=2, claim=claim(2, NOW + timedelta(minutes=30)),
                                          deadline=iso(NOW - timedelta(minutes=1))),
             f"deadline passed: the skill request wasn't completed by {iso(NOW - timedelta(minutes=1))}"),
        )
        for name, fields, problem in cases:
            with self.subTest(name):
                st = bump_state(**fields)
                out = self.work().result(st, RID, "bump")
                self.assertEqual((out.run_id, out.verdict.status, out.verdict.problems, out.files, out.link),
                                 (RID, "NOT_READY", [problem], {}, self.cfg["agent"]["portalUrl"]))
                rec = st["requests"][RID]
                self.assertEqual((rec["status"], rec["outcome"], rec["claim"], rec["doneAt"]),
                                 ("expired", "expired", None, iso(NOW)))
                later = self.work(now=NOW + timedelta(minutes=15)).result(st, RID, "bump")  # the email is retried
                self.assertEqual((later.verdict.status, later.verdict.problems), ("NOT_READY", [problem]))

    def test_the_first_result_handed_in_wins_and_is_used_once(self):
        st = bump_state(attempts=1)  # attempt 1's claim ran out, but its worker still hands its outputs in
        directory = self.prepare(st["requests"][RID])
        self.write(os.path.join(directory, "out"), {"verdict.json": verdict_json("bump", {"candidateTag": "7.7.0"}),
                                                    "changes.patch": BUMP_PATCH, "pr-title.txt": "chore: v7.7.0\n",
                                                    "notes.txt": "not a result file"})
        work = self.work(injected={RID: directory})
        out = work.result(st, RID, "bump", {"candidateTag": "7.7.0"})
        self.assertEqual((out.run_id, out.verdict.status, out.verdict.problems), (RID, "READY", []))
        self.assertEqual(sorted(out.files), ["changes.patch", "pr-title.txt", "verdict.json"])
        self.assertEqual(out.text("changes.patch"), BUMP_PATCH)
        rec = st["requests"][RID]
        self.assertEqual((rec["status"], rec["outcome"], rec["doneAt"], work.consumed), ("done", "READY", iso(NOW),
                                                                                        {RID: "READY"}))
        again = self.work(injected={RID: directory}).result(st, RID, "bump", {"candidateTag": "7.7.0"})
        self.assertEqual((again.verdict.status, again.verdict.problems),
                         ("NOT_READY", [f"the outputs of skill request {RID} were already used"]))

    def test_a_result_handed_in_at_or_after_the_deadline_is_not_used(self):
        cases = (("at the deadline", dict(attempts=1, deadline=iso(NOW))),
                 ("live claim, past the deadline", dict(status="claimed", attempts=1,
                                                        claim=claim(1, NOW + timedelta(minutes=30)),
                                                        deadline=iso(NOW - timedelta(minutes=1)))))
        for name, fields in cases:
            with self.subTest(name):
                st = bump_state(**fields)
                directory = self.prepare(st["requests"][RID], attempt=len(self.clones) + 1)
                self.write(os.path.join(directory, "out"),
                           {"verdict.json": verdict_json("bump", {"candidateTag": "7.7.0"})})
                work = self.work(injected={RID: directory})
                out = work.result(st, RID, "bump", {"candidateTag": "7.7.0"})
                problem = f"deadline passed: the skill request wasn't completed by {fields['deadline']}"
                self.assertEqual((out.verdict.status, out.verdict.problems, out.files, work.consumed),
                                 ("NOT_READY", [problem], {}, {}))
                self.assertEqual(st["requests"][RID]["status"], "expired")

    def test_an_older_attempts_result_is_used_before_the_deadline_with_no_attempts_left(self):
        st = bump_state(status="claimed", attempts=3, claim=claim(3, NOW - timedelta(seconds=1)))
        directory = self.prepare(st["requests"][RID], attempt=1)
        self.write(os.path.join(directory, "out"), {"verdict.json": verdict_json("bump", {"candidateTag": "7.7.0"})})
        work = self.work(injected={RID: directory})
        out = work.result(st, RID, "bump", {"candidateTag": "7.7.0"})
        self.assertEqual((out.verdict.status, work.consumed, st["requests"][RID]["status"]),
                         ("READY", {RID: "READY"}, "done"))

    def test_outputs_that_fail_their_checks_are_used_as_not_ready(self):
        cases = (
            ("echo", {"candidateTag": "7.6.0"}, None, "verdict candidateTag is '7.6.0', expected '7.7.0'"),
            ("other request", {"candidateTag": "7.7.0"}, {"id": OTHER_RID, "kind": "bump"},
             "request.json is for a different request"),
            ("other kind", {"candidateTag": "7.7.0"}, {"id": RID, "kind": "devValidation"},
             "request.json is for 'devValidation', not 'bump'"),
        )
        for name, echo, meta, problem in cases:
            with self.subTest(name):
                st = bump_state(status="claimed", attempts=1, claim=claim(1, NOW + timedelta(minutes=30)))
                directory = self.prepare(st["requests"][RID], attempt=len(self.clones) + 1)
                self.write(os.path.join(directory, "out"), {"verdict.json": verdict_json("bump", echo)})
                if meta:
                    self.write(directory, {"request.json": json.dumps(meta)})
                out = self.work(injected={RID: directory}).result(st, RID, "bump", {"candidateTag": "7.7.0"})
                self.assertEqual(out.verdict.status, "NOT_READY")
                self.assertIn(problem, out.verdict.problems)
                self.assertEqual(st["requests"][RID]["outcome"], "NOT_READY")

    def test_a_request_the_call_site_cant_use_is_not_ready(self):
        st = bump_state()
        before = copy.deepcopy(st)
        for rid, kind, problem in ((OTHER_RID, "bump", f"skill request {OTHER_RID} isn't in the cycle state"),
                                   (RID, "devValidation", f"skill request {RID} is for 'bump', not 'devValidation'")):
            with self.subTest(rid=rid, kind=kind):
                out = self.work().result(st, rid, kind)
                self.assertEqual((out.verdict.status, out.verdict.problems), ("NOT_READY", [problem]))
        self.assertEqual(st, before)

    def test_rollback_restores_the_requests_of_a_failed_advance(self):
        st = bump_state(status="claimed", attempts=1, claim=claim(1, NOW - timedelta(minutes=1)))
        st["requests"][OTHER_RID] = record("devValidation", status="claimed", attempts=1,
                                           claim=claim(1, NOW + timedelta(minutes=5)))
        directory = self.prepare(st["requests"][RID])
        self.write(os.path.join(directory, "out"), {"verdict.json": verdict_json("bump", {"candidateTag": "7.7.0"})})
        before = copy.deepcopy(st)
        work = self.work(injected={RID: directory})
        work.begin()
        self.assertTrue(work.result(st, RID, "bump", {"candidateTag": "7.7.0"}).verdict.ready)
        self.assertEqual((st["requests"][RID]["status"], work.consumed), ("done", {RID: "READY"}))
        work.rollback()  # the cycle's advance failed after the outputs were used: the next skill-result reuses them
        self.assertEqual((st, work.consumed), (before, {}))
        self.assertTrue(work.result(st, RID, "bump", {"candidateTag": "7.7.0"}).verdict.ready)
        work.begin()  # the next cycle's advance: a rollback there keeps this one's changes
        work.rollback()
        self.assertEqual((st["requests"][RID]["status"], work.consumed), ("done", {RID: "READY"}))

    def test_sweep_expires_the_open_requests_no_step_waits_for(self):
        st = bump_state()
        st["bump"]["requestId"] = OTHER_RID  # a retry made a fresh request
        st["requests"].update({OTHER_RID: record(), "rq-5a5a5a5a": record(status="done", outcome="READY"),
                               "rq-6b6b6b6b": record("devValidation", status="claimed", attempts=1,
                                                     claim=claim(1, NOW + timedelta(minutes=30)))})
        self.assertEqual(self.work().sweep(st), 2)
        self.assertEqual({rid: (rec["status"], rec["outcome"]) for rid, rec in st["requests"].items()},
                         {RID: ("expired", "expired"), OTHER_RID: ("pending", None),
                          "rq-5a5a5a5a": ("done", "READY"), "rq-6b6b6b6b": ("expired", "expired")})
        self.assertIn(f"skill request {RID} (bump): expired; the release step no longer needs it", self.logs)
        out = self.work().result(st, RID, "bump")
        self.assertEqual(out.verdict.problems, ["skill request expired: the release step no longer needed it"])


class ClaimTest(Base):
    def test_claimable_requests(self):
        cases = (
            ("pending", record(), True),
            ("live claim", record(status="claimed", attempts=1, claim=claim(1, NOW + timedelta(seconds=1))), False),
            ("claim ran out", record(status="claimed", attempts=1, claim=claim(1, NOW)), True),
            ("no attempts left", record(status="claimed", attempts=3, claim=claim(3, NOW)), False),
            ("past its deadline", record(deadline=iso(NOW)), False),
            ("done", record(status="done"), False),
            ("expired", record(status="expired"), False),
            ("not a record", None, False),
        )
        for name, rec, want in cases:
            with self.subTest(name):
                self.assertIs(agentwork.claimable(rec, NOW), want)

    def test_a_request_is_wanted_only_by_the_step_that_waits_for_it(self):
        def state(kind, phase, slot):
            return {"phase": phase, agentwork.CALL_SITES[kind][1]: slot, "requests": {RID: record(kind)}}
        cases = (
            (state("bump", "BUMP_SKILL", {"requestId": RID}), True),
            (state("bump", "BUMP_PR", {"requestId": RID}), False),
            (state("bump", "BUMP_SKILL", {"requestId": OTHER_RID}), False),
            (state("bump", "BUMP_SKILL", {"requestId": RID, "failed": "NOT_READY"}), False),
            (state("devValidation", "VALIDATE_DEV", {"requestId": RID}), True),
            (state("devValidation", "VALIDATE_DEV", {"requestId": RID, "doneRequestId": RID}), False),
            (state("devValidation", "VALIDATE_DEV", {"requestId": RID, "override": {"by": "alice"}}), False),
            (state("prodValidation", "VALIDATE_DEV", {"requestId": RID}), False),
            (state("memdsd", "PREGATE", {"requestId": RID, "status": "pending"}), True),
            (state("memdsd", "PREGATE", {"requestId": RID, "status": "failed"}), False),
        )
        for st, want in cases:
            with self.subTest(st=st):
                self.assertIs(agentwork.wanted(st, RID), want)

    def test_a_worker_claims_the_oldest_request_any_cycle_waits_for(self):
        bump = bump_state(requestedAt=iso(NOW - timedelta(hours=2)))
        dev = {"cycle": NEXT_CY, "phase": "VALIDATE_DEV", "devValidation": {"requestId": OTHER_RID},
               "requests": {OTHER_RID: record("devValidation", requestedAt=iso(NOW - timedelta(hours=1)))}}
        states = {CY: bump, NEXT_CY: dev}
        self.assertEqual(agentwork.pick(states, NOW), (CY, RID, bump["requests"][RID]))
        bump["requests"][RID].update(status="claimed", attempts=1, claim=claim(1, NOW + timedelta(minutes=5)))
        self.assertEqual(agentwork.pick(states, NOW), (NEXT_CY, OTHER_RID, dev["requests"][OTHER_RID]))
        self.assertEqual(agentwork.summary(states.values()), {"pending": 1, "claimed": 1, "ids": [RID, OTHER_RID]})
        dev["requests"][OTHER_RID]["baseSha"] = "main"
        self.assertIsNone(agentwork.pick(states, NOW))
        bump["requests"]["rq-ZZ"] = bump["requests"].pop(RID)
        bump["bump"]["requestId"] = "rq-ZZ"
        bump["requests"]["rq-ZZ"]["claim"] = None
        bump["requests"]["rq-ZZ"]["status"] = "pending"
        self.assertIsNone(agentwork.pick(states, NOW))


class DirectoryTest(Base):
    def test_a_request_directory_holds_the_request_its_inputs_env_sh_and_a_checkout(self):
        rec = record("devValidation", inputs={"candidateTag": TAG, "note": "it's \"quoted\""})
        root = os.path.join(self.tmp, "the worker's requests")
        prepared = agentwork.prepare_dir(self.cfg, root, RID, rec, 2, CY, clone=self.clone)
        directory = os.path.join(root, f"{RID}-a2")
        self.assertEqual(prepared, {"dir": directory, "env": os.path.join(directory, "env.sh")})
        self.assertEqual(sorted(os.listdir(directory)), ["env.sh", "inputs.json", "out", "repo", "request.json",
                                                         "work"])
        self.assertEqual((os.listdir(os.path.join(directory, "out")), os.listdir(os.path.join(directory, "work"))),
                         ([], []))
        with open(os.path.join(directory, "request.json"), encoding="utf-8") as fh:
            self.assertEqual(json.load(fh), {"id": RID, "kind": "devValidation",
                                             "skill": "validate-release-ready-image-cidev", "attempt": 2,
                                             "baseSha": SHA, "deadline": rec["deadline"], "cycle": CY})
        with open(os.path.join(directory, "inputs.json"), encoding="utf-8") as fh:
            self.assertEqual(json.load(fh), rec["inputs"])
        self.assertEqual(self.clones, [(f"https://github.com/{OWNER}/{REPO}.git", os.path.join(directory, "repo"),
                                        SHA)])
        with open(prepared["env"], encoding="utf-8", newline="") as fh:
            lines = fh.read().split("\n")
        self.assertEqual(lines[-1], "")
        exported = {}
        for line in lines[:-1]:
            self.assertTrue(line.startswith("export "), line)
            name, _, value = line[len("export "):].partition("=")
            (exported[name],) = shlex.split(value)
        self.assertEqual(exported, {
            "RELEASE_TRAIN_NONINTERACTIVE": "1", "RELEASE_TRAIN_REQUEST_ID": RID,
            "RELEASE_TRAIN_INPUTS": os.path.join(directory, "inputs.json"),
            "RELEASE_TRAIN_OUTPUT_DIR": os.path.join(directory, "out"),
            "RELEASE_TRAIN_REPO": os.path.join(directory, "repo"),
            "RELEASE_TRAIN_WORK_DIR": os.path.join(directory, "work"),
            "RELEASE_TRAIN_UAMI_CLIENT_ID": self.cfg["agent"]["uamiClientId"]})

    def test_a_failed_clone_leaves_no_directory(self):
        def clone(url, repo_dir, sha):
            os.mkdir(repo_dir)
            raise agentwork.CloneError("git clone failed: could not resolve host")
        with self.assertRaises(agentwork.CloneError):
            agentwork.prepare_dir(self.cfg, self.tmp, RID, record(), 1, CY, clone=clone)
        self.assertEqual(os.listdir(self.tmp), [])

    def test_a_directory_left_by_a_crashed_claim_is_replaced_but_a_concurrent_claims_is_not(self):
        path = agentwork.make_dir(self.tmp, f"{RID}-a1", 3600)
        self.write(path, {"request.json": "{}"})
        with self.assertRaises(FileExistsError):
            agentwork.make_dir(self.tmp, f"{RID}-a1", 3600)
        old = time.time() - 3601
        os.utime(path, (old, old))
        self.assertEqual(agentwork.make_dir(self.tmp, f"{RID}-a1", 3600), path)
        self.assertEqual(os.listdir(path), [])

    def test_prune_deletes_old_request_directories_only(self):
        old = time.time() - 8 * 86400
        for name in (f"{RID}-a1", f"{OTHER_RID}-a1", "notes"):
            os.makedirs(os.path.join(self.tmp, name, "out"))
        self.write(self.tmp, {"rq-list.txt": "x"})
        for name in (f"{RID}-a1", "notes", "rq-list.txt"):
            os.utime(os.path.join(self.tmp, name), (old, old))
        self.assertEqual(agentwork.prune(self.tmp, 7), 1)
        self.assertEqual(sorted(os.listdir(self.tmp)), ["notes", f"{OTHER_RID}-a1", "rq-list.txt"])
        self.assertEqual(agentwork.prune(os.path.join(self.tmp, "missing"), 7), 0)


class OutputsTest(Base):
    def test_only_regular_result_files_directly_in_out_are_read(self):
        directory = self.prepare(record())
        out = os.path.join(directory, "out")
        self.write(out, {"verdict.json": "{}", "pr-body.md": "body", "transcript.md": "ignored"})
        os.makedirs(os.path.join(out, "nested"))
        self.write(os.path.join(out, "nested"), {"changes.patch": "ignored"})
        self.write(os.path.join(directory, "work"), {"pr-title.txt": "ignored"})
        self.assertEqual(agentwork.read_outputs(directory), ({"verdict.json": b"{}", "pr-body.md": b"body"}, []))

    def test_a_symlink_in_out_is_ignored(self):
        directory = self.prepare(record())
        try:
            os.symlink(os.path.join(directory, "inputs.json"), os.path.join(directory, "out", "verdict.json"))
        except (OSError, NotImplementedError):
            self.skipTest("this account can't create symlinks")
        self.assertEqual(agentwork.read_outputs(directory), ({}, []))

    def test_outputs_over_the_limits_are_problems(self):
        directory = self.prepare(record())
        out = os.path.join(directory, "out")
        self.write(out, {"verdict.json": b" " * (agentwork.MAX_FILE_BYTES + 1), "pr-title.txt": "t" * 257 + "\nok",
                         "pr-body.md": "b" * 60001, "changes.patch": "x" * 10})
        files, problems = agentwork.read_outputs(directory)
        self.assertEqual(files, {"changes.patch": b"x" * 10})
        self.assertEqual(problems, ["out/verdict.json is larger than 1 MB",
                                    "the first line of out/pr-title.txt is longer than 256 characters",
                                    "out/pr-body.md is longer than 60000 characters"])
        self.write(out, {"pr-title.txt": "t" * 256 + "\n" + "longer second line " * 20})
        self.assertIn("pr-title.txt", agentwork.read_outputs(directory)[0])
        shutil.rmtree(out)
        self.assertEqual(agentwork.read_outputs(directory), ({}, ["the request directory has no out/ directory"]))

    def test_request_json_must_be_for_the_request(self):
        directory = self.prepare(record())
        self.assertEqual(agentwork.read_request(directory, RID)["kind"], "bump")
        with self.assertRaisesRegex(agentwork.ResultDirError, "^request.json is for a different request$"):
            agentwork.read_request(directory, OTHER_RID)
        os.remove(os.path.join(directory, "request.json"))
        with self.assertRaisesRegex(agentwork.ResultDirError, "^request.json is missing or unreadable$"):
            agentwork.read_request(directory, RID)


class CheckResultTest(Base):
    """skill-result --dry-run: the checks a live tick makes, without a tick."""

    def setUp(self):
        super().setUp()
        self.applied: list = []
        self.apply_error = None

    def apply_check(self, repo_dir, patch):
        self.applied.append((repo_dir, patch))
        return self.apply_error

    def check(self, kind: str, files: dict, inputs: dict | None = None) -> dict:
        directory = self.prepare(record(kind, **({"inputs": inputs} if inputs else {})),
                                 attempt=len(self.clones) + 1)
        self.write(os.path.join(directory, "out"), files)
        self.directory = directory
        return agentwork.check_result(self.cfg, RID, directory, apply_check=self.apply_check)

    def test_a_ready_bump_passes_when_its_patch_stays_in_the_guardrail_and_applies(self):
        ready = verdict_json("bump", {"candidateTag": "7.7.0"})
        self.assertEqual(self.check("bump", {"verdict.json": ready, "changes.patch": BUMP_PATCH}),
                         {"kind": "bump", "outcome": "READY", "problems": []})
        self.assertEqual(self.applied, [(os.path.join(self.directory, "repo"), BUMP_PATCH.encode("utf-8"))])

        self.apply_error = "error: patch failed: otelcollector/VERSION:1"
        self.assertEqual(self.check("bump", {"verdict.json": ready, "changes.patch": BUMP_PATCH})["problems"],
                         ["changes.patch doesn't apply at the base commit: " + self.apply_error])
        self.apply_error = None
        outside = BUMP_PATCH + unified_patch("otelcollector/go.mod", "module a\n", "module b\n")
        result = self.check("bump", {"verdict.json": ready, "changes.patch": outside})
        self.assertEqual(result["outcome"], "NOT_READY")
        self.assertTrue(result["problems"][0].startswith("path otelcollector/go.mod is outside the allowed set"),
                        result)
        applied = len(self.applied)
        self.assertEqual(self.check("bump", {"verdict.json": ready})["problems"],
                         ["a READY version bump has no changes.patch"])
        self.assertEqual(len(self.applied), applied)

    def test_a_validation_verdict_must_echo_its_inputs_and_its_patch_is_not_checked(self):
        files = {"verdict.json": verdict_json("devValidation", {"candidateTag": "7.6.0"}), "changes.patch": BUMP_PATCH}
        self.assertEqual(self.check("devValidation", files),
                         {"kind": "devValidation", "outcome": "NOT_READY",
                          "problems": [f"verdict candidateTag is '7.6.0', expected '{TAG}'"]})
        self.assertEqual(self.applied, [])
        files["verdict.json"] = verdict_json("devValidation", {"candidateTag": TAG})
        self.assertEqual(self.check("devValidation", files)["outcome"], "READY")
        self.assertEqual(self.check("devValidation", {})["problems"],
                         ["verdict.json is missing or not a JSON object"])

    def test_a_directory_for_an_unknown_kind_is_refused(self):
        self.check("bump", {})
        self.write(self.directory, {"request.json": json.dumps({"id": RID, "kind": "deploy"})})
        with self.assertRaisesRegex(agentwork.ResultDirError, "^request.json names an unknown skill kind$"):
            agentwork.check_result(self.cfg, RID, self.directory, apply_check=self.apply_check)


class ExpiryTest(unittest.TestCase):
    """A skill request no worker finishes expires, and its step's usual skill-failure email goes out."""

    def at_the_bump(self) -> Drive:
        d = Drive(self).go_live().prep().cutoff()
        d.w.gh.approve(d.dep)
        d.w.gh.merge_pr(d.dep)
        d.later(minutes=15)
        d.tick()
        d.later(minutes=15)
        d.tick()
        d.new_subjects()
        return d

    def test_a_request_whose_claims_all_run_out_expires_and_a_retry_makes_a_new_one(self):
        d = self.at_the_bump()
        w = d.w
        w.skills.verdicts["bump"] = "CRASH"
        (first,) = w.requests("bump")
        for attempt in (1, 2, 3):
            self.assertEqual(w.skills.run_pending(), 1)
            self.assertEqual((w.requests("bump")[0]["status"], w.requests("bump")[0]["attempts"]),
                             ("claimed", attempt))
            d.later(minutes=45)
            d.tick()
            self.assertEqual(w.requests("bump")[0]["status"], "claimed")
            d.later(minutes=46)
            d.tick()
        (rec,) = w.requests("bump")
        self.assertEqual((rec["status"], rec["outcome"], rec["attempts"]), ("expired", "expired", 3))
        self.assertEqual(d.new_subjects(), [FAILED])
        self.assertIn("skill request expired after 3 attempts", w.emails[-1]["htmlBody"])
        self.assertIn("failed", d.st()["bump"])
        d.later(minutes=15)
        d.tick()
        self.assertEqual((d.new_subjects(), w.skills.run_pending()), ([], 0))

        d.comment("/release retry", n=w.cycle_issue(CY)["number"])
        d.tick()
        w.skills.verdicts["bump"] = "READY"
        self.assertEqual(w.skills.run_pending(), 1)
        second = [r for r in w.requests("bump") if r["id"] != first["id"]]
        self.assertEqual([r["status"] for r in second], ["claimed"])
        d.later(minutes=15)
        self.assertEqual(d.tick().get("phase"), "BUMP_PR")
        self.assertEqual({r["id"]: r["status"] for r in w.requests("bump")},
                         {first["id"]: "expired", second[0]["id"]: "done"})

    def test_a_request_no_worker_claims_expires_at_its_deadline(self):
        d = self.at_the_bump()
        w = d.w
        (rec,) = w.requests("bump")
        deadline = parse_iso(rec["deadline"])
        self.assertEqual(deadline, parse_iso(rec["requestedAt"]) + timedelta(hours=8))
        d.w.at(deadline - timedelta(minutes=15))
        d.tick()
        self.assertEqual((w.requests("bump")[0]["status"], d.new_subjects()), ("pending", []))
        d.later(minutes=15)
        d.tick()
        self.assertEqual(w.requests("bump")[0]["status"], "expired")
        self.assertEqual(d.new_subjects(), [FAILED])
        self.assertIn(html.escape(f"deadline passed: the skill request wasn't completed by {rec['deadline']}"),
                      w.emails[-1]["htmlBody"])
        self.assertEqual(w.skills.run_pending(), 0)


if __name__ == "__main__":
    unittest.main()
