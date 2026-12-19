"""SafeFly V2 client: the anticipated window, the draft's two saves, the submit, their failures and dry runs."""
from __future__ import annotations

import json
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from release_train.guard import DryRunStop, Guard, Stopped
from release_train.lease import LeaseLost
from release_train.safefly import SafeFly, SafeFlyError, fmt_time, window
from tests.fakes import FakeSafeFlyApi
from tests.test_core import FakeClock, load_cfg, utc

PST = timezone(timedelta(hours=-8))
RUN_ID = 135500
RUN_URL = f"https://dev.azure.com/github-private/azure/_build/results?buildId={RUN_ID}"
SERVICE_ID, CHANGE_TYPE_ID = "11111111-2222-4333-8444-555555555555", "66666666-7777-4888-9999-aaaaaaaaaaaa"
VALUES = {"start": "2027-01-12T18:00:00", "end": "2027-01-22T18:00:00", "tag": "7.7.0-main-01-08-2027-0123abcd",
          "empty": ""}
# The form asks everything the train answers except core.health_monitoring and core.notes. It also asks core.blank,
# whose answer is empty and so never sent, and core.unrelated, which the train has no answer for.
FORM = ("core.sdp", "core.orchestrator_name", "core.rollback_strategy", "ado.build_na", "ev2.servicegroup",
        "core.team_assessed_risk", "core.team_risk.justification", "ev2.build", "ado.build", "core.window",
        "core.blank", "core.unrelated")


class WindowTest(unittest.TestCase):
    def test_starts_at_the_next_whole_hour(self):
        self.assertEqual(window(utc(2027, 1, 12, 17, 15), 240), (utc(2027, 1, 12, 18), utc(2027, 1, 22, 18)))
        self.assertEqual(window(utc(2027, 1, 12, 18, 0, 1), 1), (utc(2027, 1, 12, 19), utc(2027, 1, 12, 20)))
        self.assertEqual(window(utc(2027, 1, 12, 18), 2), (utc(2027, 1, 12, 18), utc(2027, 1, 12, 20)),
                         "a queue time on the hour is kept")

    def test_is_in_utc(self):
        start, end = window(datetime(2027, 1, 12, 9, 15, tzinfo=PST), 1.5)
        self.assertEqual((start, end), (utc(2027, 1, 12, 18), utc(2027, 1, 12, 19, 30)))
        self.assertEqual((start.utcoffset(), end.utcoffset()), (timedelta(0), timedelta(0)))

    def test_time_format_is_utc_without_a_suffix(self):
        self.assertEqual(fmt_time(datetime(2027, 1, 12, 10, 0, 5, 123456, tzinfo=PST)), "2027-01-12T18:00:05")


class DraftTest(unittest.TestCase):
    def setUp(self):
        self.cfg = load_cfg()
        self.sf = self.cfg["safefly"]
        self.sf.update(serviceId=SERVICE_ID, changeTypeId=CHANGE_TYPE_ID, baseUrl="https://safefly.example/api/v1.0/",
                       leaseIds=["lease-1", " ", "", "lease-2"],
                       extraAnswers={"core.window": "{start} to {end}", "core.notes": "build {tag} {unknown}",
                                     "core.blank": "{empty}"})
        self.logs: list = []
        self.tokens: list = []
        self.guard = Guard(False, self.logs.append)

    def client(self, request, guard: Guard | None = None) -> SafeFly:
        def token():
            self.tokens.append(1)
            return "sf-token"

        return SafeFly(self.cfg, token, guard or self.guard, self.logs.append, request=request)

    def draft(self, request, guard: Guard | None = None):
        return self.client(request, guard).draft(RUN_ID, RUN_URL, "the title", "the description", VALUES)

    def portal(self, display_id: str) -> str:
        return ("https://ms.portal.azure.com/#view/Microsoft_SafeflyV2/ChangeRequestView.ReactView/requestId/"
                + display_id)

    def test_saves_a_draft_then_its_answers(self):
        api = FakeSafeFlyApi(questions=FORM)
        draft = self.draft(api)
        (req_id, saved), = api.drafts.items()
        self.assertEqual(draft, {"id": req_id, "displayId": "SF-1001", "url": self.portal("SF-1001"), "answered": 10,
                                 "missing": ["core.health_monitoring", "core.notes"]})
        self.assertEqual([(s["method"], s["url"], s["headers"]) for s in api.saves],
                         [("POST", "https://safefly.example/api/v1.0/requests/save",
                           {"Authorization": "Bearer sf-token"})] * 2)
        self.assertEqual(len(self.tokens), 1)
        first, second = (s["body"] for s in api.saves)
        self.assertEqual(first, {
            "changeTitle": "the title", "changeDescription": "the description", "franchiseId": self.sf["franchiseId"],
            "changeTypeId": CHANGE_TYPE_ID, "serviceId": SERVICE_ID, "answers": [],
            "requestExceptions": [{"requestExceptionId": "lease-1", "exceptionType": 1},
                                  {"requestExceptionId": "lease-2", "exceptionType": 1}]})
        self.assertEqual(dict(second, requestId=None, answers=[]), dict(first, requestId=None))
        self.assertEqual(second["requestId"], req_id)
        fixed = {k: v for k, v in self.sf["fixedAnswers"].items() if k != "core.health_monitoring"}
        self.assertEqual(saved["answers"], dict(fixed, **{
            "core.team_assessed_risk": "Low", "core.team_risk.justification": self.sf["riskJustification"],
            "ev2.build": str(RUN_ID), "ado.build": RUN_URL,
            "core.window": "2027-01-12T18:00:00 to 2027-01-22T18:00:00"}))
        self.assertIn("SafeFly form has no question(s) core.health_monitoring, core.notes; left unanswered", self.logs)
        self.assertEqual(self.guard.actions, [f"save a SafeFly V2 draft for AKS rollout run {RUN_ID}",
                                              f"save the answers of SafeFly draft SF-1001 for AKS rollout run {RUN_ID}"])

    def test_answers_fill_placeholders_and_drop_empty_values(self):
        self.sf.update(teamRisk="", riskJustification="")
        answers = self.client(FakeSafeFlyApi()).answers(RUN_ID, RUN_URL, VALUES)
        self.assertEqual(answers["core.notes"], "build 7.7.0-main-01-08-2027-0123abcd {unknown}")
        self.assertEqual(answers["core.team_assessed_risk"], "Low")
        self.assertNotIn("core.blank", answers)
        self.assertNotIn("core.team_risk.justification", answers)

    def test_a_failed_first_save_leaves_no_draft(self):
        api = FakeSafeFlyApi(questions=FORM, fail={1: 403})
        with self.assertRaises(SafeFlyError) as ctx:
            self.draft(api)
        self.assertEqual(str(ctx.exception), "SafeFly draft creation failed: HTTP 403: the request failed")
        self.assertIsNone(ctx.exception.draft)
        self.assertEqual((len(api.saves), api.drafts), (1, {}))

    def test_a_reply_without_the_draft_ids_is_an_error(self):
        for reply in (None, {}, {"id": "req-1"}, {"displayId": "SF-1"}):
            with self.subTest(reply=reply):
                bodies = []

                def request(method, url, headers, body):
                    bodies.append(body)
                    return reply

                with self.assertRaises(SafeFlyError) as ctx:
                    self.draft(request)
                self.assertEqual(str(ctx.exception), "SafeFly did not return a request id and displayId")
                self.assertIsNone(ctx.exception.draft)
                self.assertEqual(len(bodies), 1, "no answers are saved without a draft")

    def test_a_failed_answer_save_hands_back_the_draft(self):
        api = FakeSafeFlyApi(questions=FORM, fail={2: 500})
        with self.assertRaises(SafeFlyError) as ctx:
            self.draft(api)
        (req_id, saved), = api.drafts.items()
        self.assertEqual(ctx.exception.draft, {"id": req_id, "displayId": "SF-1001", "url": self.portal("SF-1001"),
                                               "answered": 10, "missing": ["core.health_monitoring", "core.notes"]})
        self.assertEqual(str(ctx.exception), "SafeFly draft SF-1001 was created but saving its answers failed: "
                                             "HTTP 500: the request failed")
        self.assertEqual(saved["answers"], {})

    def test_a_non_http_answer_save_failure_also_hands_back_the_draft(self):
        api = FakeSafeFlyApi(questions=FORM)

        def request(method, url, headers, body):
            reply = api(method, url, headers, body)
            if body.get("requestId"):
                json.loads("<html>")  # a 2xx reply that isn't JSON
            return reply

        with self.assertRaises(SafeFlyError) as ctx:
            self.draft(request)
        self.assertEqual(ctx.exception.draft["displayId"], "SF-1001")
        self.assertEqual(str(ctx.exception), "SafeFly draft SF-1001 was created but saving its answers failed: "
                                             "JSONDecodeError: Expecting value: line 1 column 1 (char 0)")

    def test_a_stop_before_the_answers_hands_back_the_draft_to_finish_later(self):
        # The stop state is read before the draft's POST, again once its token is here, and before the answers.
        api, stops = FakeSafeFlyApi(questions=FORM), iter((None, None, "stopped by @bob"))
        with self.assertRaises(Stopped) as ctx:
            self.draft(api, Guard(False, self.logs.append, stop_check=lambda: next(stops), recheck_seconds=0))
        (req_id, saved), = api.drafts.items()
        created = ctx.exception.draft
        self.assertEqual(created, {"id": req_id, "displayId": "SF-1001", "url": self.portal("SF-1001"),
                                   "questions": {q["name"]: q["id"] for q in api.questions}, "answered": 10,
                                   "missing": ["core.health_monitoring", "core.notes"]})
        self.assertEqual((len(api.saves), saved["answers"]), (1, {}))

        created = json.loads(json.dumps(created))  # as the tracking issue keeps it
        draft = self.client(api).draft(RUN_ID, RUN_URL, "the title", "the description", VALUES, created=created)
        self.assertEqual(draft, {k: v for k, v in created.items() if k != "questions"})
        self.assertEqual((len(api.saves), len(api.drafts), api.saves[1]["body"]["requestId"]), (2, 1, req_id))
        self.assertEqual((len(saved["answers"]), saved["answers"]["ev2.build"]), (10, str(RUN_ID)))
        self.assertEqual(self.guard.actions, [f"save the answers of SafeFly draft SF-1001 for AKS rollout run {RUN_ID}"])

    def test_a_dry_run_sends_nothing(self):
        api = FakeSafeFlyApi(questions=FORM)
        with self.assertRaises(DryRunStop):
            self.draft(api, Guard(True, self.logs.append))
        self.assertEqual((api.saves, self.tokens), ([], []))
        self.assertEqual(self.logs, [f"DRY-RUN: would save a SafeFly V2 draft for AKS rollout run {RUN_ID}"])
        created = {"id": "req-7", "displayId": "SF-7", "url": self.portal("SF-7"), "questions": {"ev2.build": "q1"}}
        with self.assertRaises(DryRunStop) as ctx:
            self.client(api, Guard(True, self.logs.append)).draft(RUN_ID, RUN_URL, "t", "d", VALUES, created=created)
        self.assertEqual((ctx.exception.draft["id"], api.saves, self.tokens), ("req-7", [], []))

    def test_submit_sends_the_body_the_answers_were_saved_with(self):
        api = FakeSafeFlyApi(questions=FORM)
        client = self.client(api)
        draft = client.draft(RUN_ID, RUN_URL, "the title", "the description", VALUES)
        self.assertIs(client.submit(draft, RUN_ID), True)
        (submit,) = api.submits
        self.assertEqual((submit["method"], submit["url"], submit["headers"]),
                         ("POST", "https://safefly.example/api/v1.0/requests/submit",
                          {"Authorization": "Bearer sf-token"}))
        self.assertEqual(submit["body"], api.saves[1]["body"])
        self.assertTrue(api.drafts[draft["id"]]["submitted"])
        self.assertEqual(self.guard.actions[-1], f"submit SafeFly request SF-1001 for AKS rollout run {RUN_ID}")

    def test_a_rejected_submit_is_a_short_error(self):
        api = FakeSafeFlyApi(questions=FORM, fail_submit=500)
        client = self.client(api)
        draft = client.draft(RUN_ID, RUN_URL, "the title", "the description", VALUES)
        with self.assertRaises(SafeFlyError) as ctx:
            client.submit(draft, RUN_ID)
        self.assertEqual(str(ctx.exception), "SafeFly submit failed: HTTP 500")
        self.assertEqual(len(api.submits), 1)

    def test_a_submit_the_guard_doesnt_permit_sends_nothing(self):
        api = FakeSafeFlyApi(questions=FORM)
        client = self.client(api)
        draft = client.draft(RUN_ID, RUN_URL, "the title", "the description", VALUES)
        with mock.patch.object(self.guard, "permit", return_value=False):
            self.assertIsNone(client.submit(draft, RUN_ID))
        self.assertEqual(api.submits, [])

    def test_only_a_draft_saved_by_the_same_client_is_submitted(self):
        api = FakeSafeFlyApi(questions=FORM)
        draft = self.draft(api)
        with self.assertRaises(SafeFlyError) as ctx:
            self.client(api).submit(draft, RUN_ID)
        self.assertEqual(str(ctx.exception), "SafeFly draft SF-1001 wasn't saved in this run, so it can't be submitted")
        self.assertEqual(api.submits, [])

    def test_submit_rechecks_the_stop(self):
        # Three reads while drafting (the second once the token is here), then the one before the submit.
        api, stops = FakeSafeFlyApi(questions=FORM), iter((None, None, None, "stopped by @bob"))
        client = self.client(api, Guard(False, self.logs.append, stop_check=lambda: next(stops), recheck_seconds=0))
        draft = client.draft(RUN_ID, RUN_URL, "the title", "the description", VALUES)
        with self.assertRaises(Stopped):
            client.submit(draft, RUN_ID)
        self.assertEqual(api.submits, [])

    def test_each_post_is_checked_again_once_its_token_is_here(self):
        """Getting a token can outlast the guard's stop-check interval: once it is here, the guard checks the stop
        state and the lease again, and a stop or a lost lease sends nothing. A resumed draft keeps its questions, so
        a later tick can still save its answers."""
        created = {"id": "req-7", "displayId": "SF-7", "url": self.portal("SF-7"), "questions": {"ev2.build": "q1"}}

        def run(step, lose):
            clock, slow, lost = FakeClock(), [step != "submit"], []

            def token():
                if slow[0]:
                    clock.t += 25.0
                    lost.append(lose)
                return "sf-token"

            def lease_check():
                if "lease" in lost:
                    raise LeaseLost("another run holds the lease")

            api = FakeSafeFlyApi(questions=FORM)
            api.drafts["req-7"] = {"displayId": "SF-7", "answers": {}}
            guard = Guard(False, self.logs.append, stop_check=lambda: "stopped by @bob" if "stop" in lost else None,
                          clock=clock, lease_check=lease_check)
            client = SafeFly(self.cfg, token, guard, self.logs.append, request=api)
            try:
                if step == "create":
                    client.draft(RUN_ID, RUN_URL, "the title", "the description", VALUES)
                elif step == "resume":
                    client.draft(RUN_ID, RUN_URL, "the title", "the description", VALUES, created=dict(created))
                else:
                    draft = client.draft(RUN_ID, RUN_URL, "the title", "the description", VALUES)
                    slow[0] = True
                    client.submit(draft, RUN_ID)
            except Stopped as exc:
                return (type(exc).__name__, (getattr(exc, "draft", None) or {}).get("questions"), len(api.saves),
                        api.submits, api.drafts["req-7"]["answers"])
            self.fail(f"the {step} POST was sent")

        for lose, name in (("stop", "Stopped"), ("lease", "LeaseLost")):
            with self.subTest(lose=lose):
                self.assertEqual(run("create", lose), (name, None, 0, [], {}))
                self.assertEqual(run("resume", lose), (name, created["questions"], 0, [], {}))
                self.assertEqual(run("submit", lose), (name, None, 2, [], {}))


if __name__ == "__main__":
    unittest.main()
