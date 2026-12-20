import copy
import json
import os
import re
import unittest
from pathlib import Path

from release_train.memdsd import COMPONENTS
from release_train.timeline import Timeline
from release_train import verdict

FIXTURES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "timelines")
SKILLS = Path(__file__).resolve().parents[3] / ".github" / "skills"
BASE = "https://dev.azure.com/github-private/azure"


def load(name):
    with open(os.path.join(FIXTURES, name), encoding="utf-8") as fh:
        return json.load(fh)["records"]


def make_waiting(records, stage):
    """Turn a granted EV2 approval back into a pending one."""
    records = copy.deepcopy(records)
    by_id = {r["id"]: r for r in records}
    job = next(r for r in records if r.get("identifier") == f"{stage}.approval.__default")
    phase = by_id[job["parentId"]]
    records = [r for r in records if not (r["parentId"] == job["id"] and r["name"] == "Request Approved")]
    for r in records:
        if r["id"] in (job["id"], phase["id"]) or (r["parentId"] == job["id"] and r["name"] == "ApprovalTask"):
            r.update(state="inProgress", result=None, finishTime=None)
    return records


class TimelineTests(unittest.TestCase):
    def test_978_environment_approval_pending(self):
        tl = Timeline(load("978-135327.json"), 978, 135327, f"{BASE}/_build/results?buildId=135327")
        waits = tl.waits()
        self.assertEqual(len(waits), 1)
        w = waits[0]
        self.assertEqual((w.kind, w.stage, w.stage_name), ("environment", "Deploy_to_Prod_Clusters", "Deploy to Prod Clusters"))
        self.assertEqual(w.key, "978:135327:Deploy_to_Prod_Clusters:env:085c7163-4854-43a3-9c55-37b1a5d6417e")
        self.assertTrue(w.since.startswith("2026-12-11T00:54:30"))
        self.assertTrue(w.link.endswith("buildId=135327&view=results"))
        self.assertTrue(tl.approval_ever_granted())  # Push_Images EV2 approval was granted

    def test_1196_granted_ev2_approval_is_not_a_wait(self):
        tl = Timeline(load("1196-135420.json"), 1196, 135420, f"{BASE}/_build/results?buildId=135420")
        self.assertEqual(tl.waits(), [])
        self.assertEqual(tl.failures(), [])
        self.assertTrue(tl.approval_ever_granted())

    def test_1196_pending_ev2_approval(self):
        records = make_waiting(load("1196-135420.json"), "PROD_Managed_SDP")
        tl = Timeline(records, 1196, 135420, f"{BASE}/_build/results?buildId=135420")
        waits = tl.waits()
        self.assertEqual([(w.kind, w.stage, w.attempt) for w in waits], [("ev2", "PROD_Managed_SDP", 1)])
        self.assertEqual(waits[0].key, "1196:135420:PROD_Managed_SDP:ev2:1")
        self.assertIn("&view=logs&j=0cef9fbb", waits[0].link)
        self.assertFalse(tl.approval_ever_granted())

    def test_stage_rerun_is_a_new_wait(self):
        records = make_waiting(load("1196-135420.json"), "PROD_Managed_SDP")
        for r in records:
            if r.get("identifier") == "PROD_Managed_SDP.approval.__default":
                r["attempt"] = 2
        waits = Timeline(records, 1196, 135420, "x").waits()
        self.assertEqual(waits[0].key, "1196:135420:PROD_Managed_SDP:ev2:2")

    def test_failure_with_conflict_hint(self):
        records = copy.deepcopy(load("1196-135420.json"))
        for r in records:
            if r.get("identifier") == "PROD_Managed_SDP.PROD_Managed_SDP_ev2_rollout.__default":
                r.update(result="failed", issues=[{"type": "error", "message": "Rollout conflict: another rollout is already in progress for this service group"}])
            if r.get("identifier") == "PROD_Managed_SDP":
                r.update(state="completed", result="failed")
        failures = Timeline(records, 1196, 135420, "u").failures()
        self.assertEqual(len(failures), 1)
        f = failures[0]
        self.assertEqual(f.key, "1196:135420:PROD_Managed_SDP:fail:1")
        self.assertEqual(f.jobs, ["PROD: Managed SDP Ev2 Rollout"])
        self.assertTrue(any("conflicting rollout" in h for h in f.hints))

    def test_candidate_jobs(self):
        tl = Timeline(load("440-135293.json"), 440, 135293, "u")
        self.assertTrue(Timeline.succeeded(tl.job("Deploy.Deploy_AKS_Chart.Deploy_AKS_Chart")))
        self.assertTrue(Timeline.succeeded(tl.job("Deploy.Deploy_AKS_Chart_Test_Cluster.Deploy_AKS_Chart_Test_Cluster")))
        testkube = tl.job("Deploy.Testkube.Testkube")
        self.assertTrue(Timeline.failed(testkube))
        self.assertEqual(testkube["attempt"], 2)
        self.assertEqual(tl.finish_time("Deploy.Deploy_AKS_Chart.Deploy_AKS_Chart").isoformat(), "2026-12-10T21:37:08.253333+00:00")


def good_verdict(**overrides):
    data = {
        "schemaVersion": 1,
        "skill": "validate-release-ready-image-cidev",
        "verdict": "READY",
        "inputs": {"imageTag": "7.7.0-main-01-09-2027-abcdef12"},
        "checks": [{"name": "pods healthy", "status": "pass"}, {"name": "grafana", "status": "skipped"}],
        "blockers": [],
        "unblockSteps": [],
    }
    data.update(overrides)
    return data


class VerdictTests(unittest.TestCase):
    def test_ready(self):
        v = verdict.parse(json.dumps(good_verdict()), "validate-release-ready-image-cidev",
                          {"imageTag": "7.7.0-main-01-09-2027-abcdef12"})
        self.assertTrue(v.ready, v.problems)
        self.assertEqual(v.summary(), "READY (1/2 checks passed)")

    def test_fail_closed_cases(self):
        cases = [
            "not json",
            json.dumps([1, 2]),
            json.dumps(good_verdict(schemaVersion=2)),
            json.dumps(good_verdict(verdict="LGTM")),
            json.dumps(good_verdict(checks=[])),
            json.dumps(good_verdict(checks=[{"name": "pods", "status": "fail"}])),
            json.dumps(good_verdict(checks=[{"name": "pods"}])),
            json.dumps(good_verdict(blockers=["ama-metrics crashlooping"])),
            json.dumps(good_verdict(skill="create-release-version-pr")),
            json.dumps(good_verdict(inputs={"imageTag": "7.6.0-main-12-10-2026-4dbb8a7f"})),
            json.dumps({k: v for k, v in good_verdict().items() if k != "skill"}),
            json.dumps(good_verdict(schemaVersion=True)),
            json.dumps(good_verdict(checks=[{"name": "grafana", "status": "skipped"}])),
            json.dumps(good_verdict(inputs=["7.7.0-main-01-09-2027-abcdef12"])),
            json.dumps(good_verdict(imageTag="7.6.0-main-12-10-2026-4dbb8a7f")),
        ]
        for text in cases:
            v = verdict.parse(text, "validate-release-ready-image-cidev", {"imageTag": "7.7.0-main-01-09-2027-abcdef12"})
            self.assertEqual(v.status, "NOT_READY", text)
            self.assertTrue(v.problems, text)

    def test_unverified_and_not_ready_pass_through(self):
        v = verdict.parse(good_verdict(verdict="UNVERIFIED", blockers=["candidate replaced on ci-dev-aks-mac-eus"]))
        self.assertEqual(v.status, "UNVERIFIED")
        self.assertEqual(v.blockers, ["candidate replaced on ci-dev-aks-mac-eus"])
        v = verdict.parse(good_verdict(verdict="not-ready", checks=[{"name": "x", "result": "failed"}],
                                       unblockSteps=["rerun TestKube"]))
        self.assertEqual(v.status, "NOT_READY")
        self.assertEqual(len(v.failing_checks()), 1)
        self.assertEqual(v.unblock_steps, ["rerun TestKube"])

    def test_a_ready_verdict_needs_every_required_check_passed_or_warned(self):
        required = ("pods healthy", "metrics ingestion")
        checks = [{"name": "pods healthy", "status": "pass"}, {"name": "metrics ingestion", "status": "warn"},
                  {"name": "grafana", "status": "skipped"}]
        v = verdict.parse(good_verdict(checks=checks), required=required)
        self.assertTrue(v.ready, v.problems)
        for changed, problem in (
                ([checks[0], checks[2]], "READY verdict lacks required check(s): metrics ingestion"),
                ([checks[0], {"name": "metrics ingestion", "status": "n/a"}],
                 "READY verdict skipped required check(s): metrics ingestion")):
            v = verdict.parse(good_verdict(checks=changed), required=required)
            self.assertEqual((v.status, v.problems), ("NOT_READY", [problem]))

    def test_required_checks_match_the_skills_verdict_commands(self):
        def required_lists(skill):
            text = (SKILLS / skill / "SKILL.md").read_text(encoding="utf-8")
            return text, [json.loads(m) for m in re.findall(r"REQUIRED=(?:\$\(jq -c )?'(\[[^\]']*\])", text)]

        for key, skill in (("bump", "create-release-version-pr"),
                           ("devValidation", "validate-release-ready-image-ci-dev"),
                           ("prodValidation", "validate-release-ready-image-ci-prod")):
            self.assertEqual(required_lists(skill)[1], [list(verdict.REQUIRED[key])], skill)
        text, (always, every) = required_lists("upgrade-me-mdsd")
        self.assertEqual(list(verdict.memdsd_required({})), always)
        conditions = re.findall(r'has\("(\w+)"\) or has\("(\w+)"\) then (\[[^\]]*\])', text)
        self.assertEqual(len(conditions), 2)
        for first, second, extra in conditions:
            for target in (first, second):
                self.assertEqual(list(verdict.memdsd_required({target: "1"})), always + json.loads(extra), target)
        self.assertEqual(set(verdict.memdsd_required(dict.fromkeys(COMPONENTS, "1"))), set(every))


if __name__ == "__main__":
    unittest.main()
