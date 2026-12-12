"""Tests for release_train.gating.

fixtures/gating/pr-<n>.json are real Azure/prometheus-collector PRs in the conductor's GraphQL node
shape (bodies trimmed and scrubbed, human logins replaced with octocat). Merged/closed PRs are treated as open.
alerts-synthetic.json holds synthetic Dependabot alerts in the REST shape: #101 is the public advisory
that PR 1879 fixes, #102-#104 put the same package in a parent, prefix-sharing sibling and child
directory, and #105 is another package in the same directory.
"""
from __future__ import annotations

import copy
import json
import re
import unittest
from pathlib import Path

from release_train.gating import (
    DEFAULTS,
    classify_pr,
    decide_gating_set,
    freeze_set,
    normalize_pr_graphql,
    parse_dependabot_title,
    pr_needs,
)

FIXTURES = Path(__file__).parent / "fixtures" / "gating"
REPO_ROOT = Path(__file__).resolve().parents[3]
LABEL = "release-gating"
T0 = "2026-12-01T22:00:00Z"
NOW = "2026-12-10T21:15:00Z"
LATER = "2026-12-10T21:30:00Z"


def load_node(n: int) -> dict:
    return json.loads((FIXTURES / f"pr-{n}.json").read_text(encoding="utf-8"))


def load_pr(n: int, **overrides) -> dict:
    return {**normalize_pr_graphql(load_node(n)), **overrides}


ALERTS = json.loads((FIXTURES / "alerts-synthetic.json").read_text(encoding="utf-8"))
FIXTURE_NUMBERS = sorted(int(p.stem[len("pr-"):]) for p in FIXTURES.glob("pr-*.json"))


def make_pr(**overrides) -> dict:
    pr = {
        "number": 9001,
        "title": "fix: tidy something",
        "body": "",
        "url": "https://github.com/Azure/prometheus-collector/pull/9001",
        "draft": False,
        "createdAt": "2026-12-01T00:00:00Z",
        "author": "octocat",
        "authorIsBot": False,
        "headRef": "octocat/tidy",
        "baseRef": "main",
        "labels": [],
        "assignees": [],
        "reviewDecision": "APPROVED",
        "mergeable": "MERGEABLE",
        "autoMerge": False,
        "files": ["README.md"],
        "headSha": "0" * 40,
        "checks": "SUCCESS",
    }
    pr.update(overrides)
    return pr


def dependabot_pr(pkg: str, directory: str, files: list[str] | None, body: str = "", **overrides) -> dict:
    return make_pr(
        author="dependabot",
        authorIsBot=True,
        headRef=f"dependabot/go_modules/{directory}/{pkg}-1.0.1",
        title=f"build(deps): bump {pkg} from 1.0.0 to 1.0.1 in /{directory}",
        body=body,
        files=files,
        **overrides,
    )


def alert(number: int, pkg: str, manifest: str, ghsa: str, cve: str | None, state: str = "open") -> dict:
    return {
        "number": number,
        "state": state,
        "dependency": {"package": {"ecosystem": "go", "name": pkg}, "manifest_path": manifest},
        "security_advisory": {"ghsa_id": ghsa, "cve_id": cve, "severity": "high"},
    }


# number: (gating, categories, ids, closeSuggested, consolidate)
EXPECTED = {
    706: (True, ["otel-upgrade"], [], False, False),
    1657: (True, ["cve"], ["CVE-2026-39822", "CVE-2026-39824", "CVE-2026-42505", "CVE-2026-46600"], False, False),
    1718: (True, ["cve"], [], False, False),
    1766: (False, ["cve", "dependabot"], ["CVE-2026-46680", "CVE-2026-47262", "CVE-2026-61801", "GHSA-MJCV-P78Q-W5FW"], True, False),
    1790: (True, ["otel-upgrade"], [], False, False),
    1814: (True, ["cve"], ["CVE-2026-111497", "GHSA-P3JP-9V83-76W9"], False, False),
    1832: (
        True,
        ["cve", "memdsd-upgrade"],
        ["CVE-2018-25032", "CVE-2022-37434", "CVE-2024-9143", "CVE-2026-27171", "CVE-2026-85091"],
        False,
        False,
    ),
    1833: (False, [], [], False, False),
    1834: (False, [], [], False, False),
    1841: (True, ["otel-upgrade"], [], False, False),
    1848: (False, [], [], False, False),
    1852: (True, ["dependabot"], [], False, False),
    1853: (True, ["dependabot"], [], False, False),
    1865: (False, [], [], False, False),
    1868: (True, ["cve"], ["GO-2026-6860", "GO-2026-6866", "QID-5020108", "QID-5020109"], False, False),
    1879: (True, ["cve", "dependabot"], ["CVE-2026-116591", "GHSA-FPMH-FRQ8-7RJ8"], False, True),
}
CLASS_KEYS = {"number", "gating", "categories", "cve", "ids", "closeSuggested", "consolidate", "notes"}
RESULT_KEYS = {"gating", "toLabel", "manual", "newlyWaived", "rolledOver", "closeSuggested", "reminders", "consolidate"}


def classes_for(prs: list[dict], alerts: list | None = None) -> dict:
    return {pr["number"]: classify_pr(pr, ALERTS if alerts is None else alerts) for pr in prs}


class NormalizeTests(unittest.TestCase):
    def test_dependabot_node(self):
        node = load_node(1879)
        pr = normalize_pr_graphql(node)
        self.assertEqual(
            set(pr),
            {"number", "title", "body", "url", "draft", "createdAt", "author", "authorIsBot", "headRef", "baseRef",
             "labels", "assignees", "reviewDecision", "mergeable", "autoMerge", "files", "headSha", "checks"},
        )
        self.assertEqual(pr["number"], 1879)
        self.assertEqual(pr["author"], "dependabot")
        self.assertTrue(pr["authorIsBot"])
        self.assertEqual(pr["headRef"], node["headRefName"])
        self.assertEqual(pr["baseRef"], "main")
        self.assertEqual(pr["labels"], ["size/XS", "go", "dependencies"])
        self.assertEqual(pr["assignees"], [])
        self.assertEqual(pr["reviewDecision"], "REVIEW_REQUIRED")
        self.assertEqual(pr["mergeable"], "MERGEABLE")
        self.assertFalse(pr["autoMerge"])
        self.assertEqual(
            pr["files"],
            ["otelcollector/shared/configmap/mp/go.mod", "otelcollector/shared/configmap/mp/go.sum"],
        )
        self.assertEqual(pr["headSha"], node["headRefOid"])
        self.assertEqual(pr["checks"], "FAILURE")
        self.assertFalse(pr["draft"])

    def test_truncated_file_list_and_missing_rollup(self):
        pr = load_pr(706)  # 509 changed files, only the first 100 returned
        self.assertIsNone(pr["files"])
        self.assertIsNone(pr["checks"])
        self.assertEqual(pr["mergeable"], "UNKNOWN")

    def test_human_author_with_auto_merge(self):
        pr = load_pr(1814)
        self.assertEqual(pr["author"], "octocat")
        self.assertFalse(pr["authorIsBot"])
        self.assertTrue(pr["autoMerge"])
        self.assertEqual(pr["assignees"], [])

    def test_login_normalization_and_null_fields(self):
        node = {
            "number": 7,
            "title": "t",
            "body": None,
            "isDraft": True,
            "author": {"login": "app/Dependabot[bot]", "__typename": "Bot"},
            "headRefName": "dependabot/x",
            "baseRefName": "main",
            "labels": {"nodes": [{"name": LABEL}]},
            "assignees": {"nodes": [{"login": "octocat"}]},
            "reviewDecision": None,
            "mergeable": None,
            "autoMergeRequest": {"enabledAt": "2026-12-01T00:00:00Z"},
            "files": {"totalCount": 0, "nodes": []},
            "commits": {"nodes": [{"commit": {"statusCheckRollup": None}}]},
        }
        pr = normalize_pr_graphql(node)
        self.assertEqual(pr["author"], "dependabot")
        self.assertTrue(pr["authorIsBot"])
        self.assertEqual(pr["body"], "")
        self.assertTrue(pr["draft"])
        self.assertEqual(pr["labels"], [LABEL])
        self.assertEqual(pr["assignees"], ["octocat"])
        self.assertIsNone(pr["reviewDecision"])
        self.assertEqual(pr["mergeable"], "UNKNOWN")
        self.assertTrue(pr["autoMerge"])
        self.assertEqual(pr["files"], [])
        self.assertIsNone(pr["checks"])

        ghost = normalize_pr_graphql({**node, "author": None, "files": None, "commits": {"nodes": []}})
        self.assertEqual(ghost["author"], "ghost")
        self.assertFalse(ghost["authorIsBot"])
        self.assertIsNone(ghost["files"])
        self.assertIsNone(ghost["checks"])


class ClassifyFixtureTests(unittest.TestCase):
    def test_every_fixture_has_an_expectation(self):
        self.assertEqual(FIXTURE_NUMBERS, sorted(EXPECTED))

    def test_fixture_classifications(self):
        for n, (gating, categories, ids, close, consolidate) in EXPECTED.items():
            with self.subTest(pr=n):
                c = classify_pr(load_pr(n), ALERTS)
                self.assertEqual(set(c), CLASS_KEYS)
                self.assertEqual(c["number"], n)
                self.assertEqual(c["gating"], gating)
                self.assertEqual(c["categories"], categories)
                self.assertEqual(c["cve"], "cve" in categories)
                self.assertEqual(c["ids"], ids)
                self.assertEqual(c["closeSuggested"], close)
                self.assertEqual(c["consolidate"], consolidate)
                self.assertTrue(all(isinstance(note, str) for note in c["notes"]))

    def test_upgrade_notes(self):
        self.assertIn(
            "otelcollector upgrade (branch bot/otelcollector-upgrade-v0.165.0)",
            classify_pr(load_pr(1841), ALERTS)["notes"],
        )
        self.assertIn(
            "otelcollector upgrade (title matches otelTitleRegex)", classify_pr(load_pr(706), ALERTS)["notes"]
        )
        self.assertIn("ME/mdsd upgrade (title matches memdsdTitleRegex)", classify_pr(load_pr(1832), ALERTS)["notes"])

    def test_dependabot_titles_under_otelcollector_are_not_otel_upgrades(self):
        # "... in /otelcollector/shared/configmap/mp" would otherwise match otelTitleRegex.
        pr = load_pr(1879)
        self.assertRegex(pr["title"], DEFAULTS["otelTitleRegex"])
        self.assertNotIn("otel-upgrade", classify_pr(pr, ALERTS)["categories"])

    def test_sre_agent_pr_without_ids_is_explained(self):
        c = classify_pr(load_pr(1834), ALERTS)
        self.assertFalse(c["gating"])
        self.assertTrue(any("SRE agent PR without" in note for note in c["notes"]))

    def test_drafts_never_gate(self):
        c = classify_pr(load_pr(1841, draft=True), ALERTS)
        self.assertFalse(c["gating"])
        self.assertEqual(c["categories"], ["otel-upgrade"])
        self.assertTrue(any("Draft" in note for note in c["notes"]))
        self.assertFalse(classify_pr(load_pr(1868, draft=True), ALERTS)["gating"])

    def test_non_main_base_never_gates(self):
        self.assertFalse(classify_pr(load_pr(1841, baseRef="release/7.6"), ALERTS)["gating"])
        c = classify_pr(load_pr(1879, baseRef="release/7.6"), ALERTS)
        self.assertFalse(c["gating"])
        self.assertNotIn("dependabot", c["categories"])

    def test_memdsd_branch_prefix(self):
        c = classify_pr(make_pr(headRef="bot/me-mdsd-upgrade-2026.12", title="chore: refresh agents"), [])
        self.assertTrue(c["gating"])
        self.assertEqual(c["categories"], ["memdsd-upgrade"])
        self.assertIn("ME/mdsd upgrade (branch bot/me-mdsd-upgrade-2026.12)", c["notes"])

    def test_title_regex_variants(self):
        cases = {
            "Bump opentelemetry-collector to v0.166.0": ["otel-upgrade"],
            "chore: upgrade otel-allocator image": ["otel-upgrade"],
            "Upgrade Target Allocator to 0.140.0": ["otel-upgrade"],
            "upgrade GenevaMonitoringAgent to 47.15.1": ["memdsd-upgrade"],
            "fix: target allocator job-list errors": [],
        }
        for title, categories in cases.items():
            with self.subTest(title=title):
                self.assertEqual(classify_pr(make_pr(title=title), [])["categories"], categories)

    def test_gcfg_overrides_are_shallow_merged(self):
        gcfg = {"memdsdTitleRegex": r"(?i)(upgrade|bump).*\b(AMA|MetricsExtension|mdsd)\b"}
        c = classify_pr(load_pr(1814), ALERTS, gcfg)
        self.assertEqual(c["categories"], ["cve", "memdsd-upgrade"])
        self.assertEqual(classify_pr(load_pr(1841), ALERTS, gcfg)["categories"], ["otel-upgrade"])


class DependabotRuleTests(unittest.TestCase):
    def test_ignored_module_is_close_suggested_not_gating(self):
        c = classify_pr(load_pr(1766), ALERTS)
        self.assertTrue(c["closeSuggested"])
        self.assertFalse(c["gating"])
        self.assertIn(
            "Dependabot PR only touches upstream-regenerated module otelcollector/prometheusreceiver; "
            "close it (upgrade.sh regenerates it)",
            c["notes"],
        )

    def test_ignored_module_subdirectory_is_covered(self):
        pr = dependabot_pr(
            "github.com/x/y",
            "otelcollector/otel-allocator/apis",
            ["otelcollector/otel-allocator/apis/go.mod", "otelcollector/otel-allocator/apis/go.sum"],
        )
        c = classify_pr(pr, [])
        self.assertTrue(c["closeSuggested"])
        self.assertFalse(c["gating"])

    def test_non_go_ignored_dir(self):
        pr = dependabot_pr("github.com/x/y", "mixins/kubernetes/scripts", ["mixins/kubernetes/scripts/go.mod"])
        c = classify_pr(pr, [])
        self.assertTrue(c["closeSuggested"])
        self.assertTrue(any(".github/dependabot.yml" in note for note in c["notes"]))

    def test_ignored_dir_prefix_respects_path_components(self):
        pr = dependabot_pr("github.com/x/y", "otelcollector/otel-allocatorx", ["otelcollector/otel-allocatorx/x.go"])
        c = classify_pr(pr, [])
        self.assertFalse(c["closeSuggested"])
        self.assertTrue(c["gating"])

    def test_mixed_ignored_and_shipped_files_still_gate(self):
        files = ["otelcollector/otel-allocator/go.mod", "otelcollector/shared/go.mod"]
        c = classify_pr(dependabot_pr("github.com/x/y", "otelcollector/shared", files), [])
        self.assertFalse(c["closeSuggested"])
        self.assertTrue(c["gating"])

    def test_unknown_files_are_not_close_suggested(self):
        c = classify_pr(dependabot_pr("github.com/x/y", "otelcollector/prometheusreceiver", None), [])
        self.assertFalse(c["closeSuggested"])
        self.assertTrue(c["gating"])

    def test_ignored_dirs_mirror_dependabot_yml(self):
        path = REPO_ROOT / ".github" / "dependabot.yml"
        if not path.exists():
            self.skipTest("dependabot.yml not found")
        ignore_all = _ignore_all_dirs(path.read_text(encoding="utf-8"))
        defaults = DEFAULTS["ignoredDependabotDirs"]
        self.assertTrue(ignore_all)
        for d in ignore_all:
            with self.subTest(dependabot_yml=d):
                self.assertTrue(any(d == x or d.startswith(x + "/") for x in defaults))
        for d in defaults:
            with self.subTest(default=d):
                self.assertIn(d, ignore_all)

    def test_single_opt_main_module_consolidates_and_still_gates(self):
        files = ["otelcollector/shared/go.mod", "otelcollector/shared/go.sum"]
        c = classify_pr(dependabot_pr("golang.org/x/net", "otelcollector/shared", files), [])
        self.assertTrue(c["consolidate"])
        self.assertTrue(c["gating"])
        self.assertIn(
            "Single-module bump of /opt/main module otelcollector/shared; repo convention bumps otelcollector, "
            "shared, shared/configmap/mp and shared/configmap/ccp together",
            c["notes"],
        )

    def test_root_opt_main_module_matches_exactly(self):
        c = classify_pr(dependabot_pr("golang.org/x/net", "otelcollector", ["otelcollector/go.mod", "otelcollector/go.sum"]), [])
        self.assertTrue(c["consolidate"])
        self.assertTrue(any("module otelcollector;" in note for note in c["notes"]))

    def test_nested_module_is_not_opt_main(self):
        files = ["otelcollector/fluent-bit/src/go.mod", "otelcollector/fluent-bit/src/go.sum"]
        c = classify_pr(dependabot_pr("golang.org/x/net", "otelcollector/fluent-bit/src", files), [])
        self.assertFalse(c["consolidate"])
        self.assertTrue(c["gating"])

    def test_multi_module_bump_does_not_consolidate(self):
        files = [f"otelcollector/{m}go.{ext}" for m in ("", "shared/") for ext in ("mod", "sum")]
        c = classify_pr(dependabot_pr("golang.org/x/net", "otelcollector", files), [])
        self.assertFalse(c["consolidate"])

    def test_consolidate_falls_back_to_title_directory(self):
        c = classify_pr(dependabot_pr("golang.org/x/net", "otelcollector/shared/configmap/ccp", None), [])
        self.assertTrue(c["consolidate"])

    def test_human_pr_touching_one_module_does_not_consolidate(self):
        files = ["otelcollector/shared/go.mod", "otelcollector/shared/go.sum"]
        self.assertFalse(classify_pr(make_pr(files=files, title="bump x/net in shared"), [])["consolidate"])


class AlertLinkTests(unittest.TestCase):
    def test_alert_links_by_manifest_directory(self):
        c = classify_pr(load_pr(1879), ALERTS)
        self.assertIn("CVE-2026-116591", c["ids"])  # only the alert carries the CVE id
        linked = [note for note in c["notes"] if note.startswith("Linked to")]
        self.assertEqual(len(linked), 1, linked)
        self.assertTrue(linked[0].startswith("Linked to open Dependabot alert #101 "))

    def test_same_package_in_other_directories_does_not_link(self):
        others = [a for a in ALERTS if a["number"] != 101]
        self.assertTrue(any(a["dependency"]["package"]["name"] == "github.com/klauspost/compress" for a in others))
        c = classify_pr(load_pr(1879), others)
        self.assertEqual(c["ids"], ["GHSA-FPMH-FRQ8-7RJ8"])  # from the body only
        self.assertFalse(any(note.startswith("Linked to") for note in c["notes"]))

    def test_alert_must_be_open(self):
        closed = [dict(a, state="fixed") if a["number"] == 101 else a for a in ALERTS]
        self.assertNotIn("CVE-2026-116591", classify_pr(load_pr(1879), closed)["ids"])

    def test_unknown_files_use_title_directory(self):
        self.assertIn("CVE-2026-116591", classify_pr(load_pr(1879, files=None), ALERTS)["ids"])
        moved = load_pr(1879, files=None, title=load_pr(1879)["title"].replace("/configmap/mp", "/configmap/xx"))
        self.assertNotIn("CVE-2026-116591", classify_pr(moved, ALERTS)["ids"])

    def test_alert_without_cve_id_adds_ghsa_only(self):
        pkg, directory = "example.com/synthetic/websocket", "tools/example"
        pr = dependabot_pr(pkg, directory, [f"{directory}/go.mod", f"{directory}/go.sum"])
        c = classify_pr(pr, [alert(7, pkg, f"{directory}/go.mod", "GHSA-cfgh-jmpq-rvwx", None)])
        self.assertTrue(c["cve"])
        self.assertEqual(c["ids"], ["GHSA-CFGH-JMPQ-RVWX"])

    def test_package_name_must_match_as_a_whole_path(self):
        manifest = "internal/referenceapp/golang/go.mod"
        parent = [alert(1, "go.opentelemetry.io/otel", manifest, "GHSA-aaaa-bbbb-cccc", "CVE-2026-0001")]
        self.assertFalse(classify_pr(load_pr(1852), parent)["cve"])
        exact = [alert(2, "go.opentelemetry.io/otel/metric", manifest, "GHSA-dddd-eeee-ffff", None)]
        self.assertEqual(classify_pr(load_pr(1852), exact)["ids"], ["GHSA-DDDD-EEEE-FFFF"])
        self.assertFalse(classify_pr(load_pr(1853), exact)["cve"])  # otel/sdk/metric

    def test_alerts_only_link_dependabot_prs(self):
        files = ["otelcollector/shared/configmap/mp/go.mod"]
        pr = make_pr(title="bump github.com/klauspost/compress in /otelcollector/shared/configmap/mp", files=files)
        self.assertFalse(classify_pr(pr, ALERTS)["cve"])


class IdDetectionTests(unittest.TestCase):
    def test_qid_variants(self):
        body = "Fixes Qualys QID 5020108, QID:5020109, qid#123456 and QID-5020110; QID 1234 is too short."
        self.assertEqual(
            classify_pr(make_pr(body=body), [])["ids"], ["QID-123456", "QID-5020108", "QID-5020109", "QID-5020110"]
        )

    def test_qid_table_column(self):
        body = (
            "| Package | **Qualys QID** |\n"
            "|:--|--:|\n"
            "| golang.org/x/net | 5020108 |\n"
            "| golang.org/x/crypto | `5020111` |\n"
            "\n"
            "| Build | Count |\n|---|---|\n| 134903 | 12345 |\n"
        )
        c = classify_pr(make_pr(body=body), [])
        self.assertTrue(c["gating"])
        self.assertEqual(c["ids"], ["QID-5020108", "QID-5020111"])

    def test_go_ghsa_and_lowercase_ids(self):
        c = classify_pr(make_pr(title="fix: go-2026-1234", body="cve-2026-12345 / ghsa-2345-6789-cfgh, GO-2025-99999"), [])
        self.assertEqual(c["ids"], ["CVE-2026-12345", "GHSA-2345-6789-CFGH", "GO-2025-99999", "GO-2026-1234"])
        self.assertEqual(c["categories"], ["cve"])

    def test_cve_remediation_phrase(self):
        c = classify_pr(make_pr(body="Routine cve remediation for the shared modules."), [])
        self.assertTrue(c["cve"])
        self.assertEqual(c["ids"], [])
        self.assertFalse(classify_pr(make_pr(body="CVE scanning is noisy; no remediation needed."), [])["cve"])


class ParseDependabotTitleTests(unittest.TestCase):
    def test_variants(self):
        cases = {
            "Bump github.com/x/y from 1.0.0 to 1.1.0 in /otelcollector/shared": ("github.com/x/y", "otelcollector/shared"),
            "build(deps): bump go.opentelemetry.io/otel/metric from 1.47.0 to 1.48.0 in /internal/referenceapp/golang": (
                "go.opentelemetry.io/otel/metric",
                "internal/referenceapp/golang",
            ),
            "build(deps-dev): bump typescript from 5.4.5 to 5.5.2 in /tools/az-prom-rules-converter": (
                "typescript",
                "tools/az-prom-rules-converter",
            ),
            "[Security] Bump lodash from 4.17.15 to 4.17.21 in /tools/az-prom-rules-converter": (
                "lodash",
                "tools/az-prom-rules-converter",
            ),
            "Bump actions/checkout from 4 to 5 in /": ("actions/checkout", ""),
            "Bump actions/checkout from 4 to 5": ("actions/checkout", ""),
            "Bump golang.org/x/net from 0.61.0 to 0.62.0 in /otelcollector in the go_modules group": (
                "golang.org/x/net",
                "otelcollector",
            ),
            "Bump the go group across 2 directories with 3 updates": (None, None),
            "build(deps): bump the go_modules group in /otelcollector with 2 updates": (None, None),
            "fix(rbac): restrict monitor permissions to read-only": (None, None),
            "": (None, None),
        }
        for title, expected in cases.items():
            with self.subTest(title=title):
                self.assertEqual(parse_dependabot_title(title), expected)
        self.assertEqual(parse_dependabot_title(None), (None, None))

    def test_real_titles(self):
        self.assertEqual(
            parse_dependabot_title(load_pr(1879)["title"]),
            ("github.com/klauspost/compress", "otelcollector/shared/configmap/mp"),
        )
        self.assertEqual(
            parse_dependabot_title(load_pr(1766)["title"]),
            ("github.com/moby/sys/user", "otelcollector/prometheusreceiver"),
        )


class PrNeedsTests(unittest.TestCase):
    def test_ready_states(self):
        self.assertEqual(pr_needs(make_pr()), ["merge (approved, checks green)"])
        self.assertEqual(pr_needs(make_pr(autoMerge=True)), ["auto-merge pending"])
        self.assertEqual(pr_needs(make_pr(checks=None)), ["merge (approved, checks green)"])

    def test_everything_outstanding_in_stable_order(self):
        pr = make_pr(draft=True, mergeable="CONFLICTING", checks="FAILURE", reviewDecision="REVIEW_REQUIRED", autoMerge=True)
        self.assertEqual(pr_needs(pr), ["mark ready for review", "resolve merge conflicts", "fix failing checks", "approval"])

    def test_check_and_review_states(self):
        cases = [
            ({"checks": "ERROR"}, ["fix failing checks"]),
            ({"checks": "PENDING"}, ["wait for checks"]),
            ({"checks": "EXPECTED", "reviewDecision": "CHANGES_REQUESTED"}, ["wait for checks", "address requested changes"]),
            ({"reviewDecision": None, "autoMerge": True}, ["approval"]),
            ({"mergeable": "UNKNOWN"}, ["merge (approved, checks green)"]),
        ]
        for overrides, expected in cases:
            with self.subTest(**{k: str(v) for k, v in overrides.items()}):
                self.assertEqual(pr_needs(make_pr(**overrides)), expected)

    def test_real_prs(self):
        cases = {
            1766: ["resolve merge conflicts (comment `@dependabot rebase`)", "approval"],
            1657: ["resolve merge conflicts", "fix failing checks"],
            1879: ["fix failing checks", "approval"],
            1841: ["merge (approved, checks green)"],
            1833: ["auto-merge pending"],
            1865: ["mark ready for review", "approval"],
        }
        for n, expected in cases.items():
            with self.subTest(pr=n):
                self.assertEqual(pr_needs(load_pr(n)), expected)


class DecideGatingSetTests(unittest.TestCase):
    def test_full_fixture_set_before_freeze(self):
        prs = [load_pr(n) for n in FIXTURE_NUMBERS]
        result, state = decide_gating_set(prs, classes_for(prs), {}, frozen=False, now_iso=NOW)
        gating = [706, 1657, 1718, 1790, 1814, 1832, 1841, 1852, 1853, 1868, 1879]
        self.assertEqual(set(result), RESULT_KEYS)
        self.assertEqual(result["gating"], gating)
        self.assertEqual(result["toLabel"], gating)
        self.assertEqual(result["manual"], [])
        self.assertEqual(result["newlyWaived"], [])
        self.assertEqual(result["rolledOver"], [])
        self.assertEqual(result["closeSuggested"], [1766])
        self.assertEqual(result["reminders"], [1833, 1834, 1848])  # 1865 is a draft
        self.assertEqual(result["consolidate"], [1879])
        self.assertEqual(state, {"labeled": {}, "waived": {}, "rolled": [], "frozenSet": None})
        self.assertEqual(freeze_set(result), gating)

    def test_labeled_pr_is_not_relabeled(self):
        prs = [load_pr(1841, labels=["size/XXL", LABEL])]
        result, _ = decide_gating_set(prs, classes_for(prs), {"labeled": {"1841": T0}}, frozen=False, now_iso=NOW)
        self.assertEqual(result["gating"], [1841])
        self.assertEqual(result["toLabel"], [])
        self.assertEqual(result["manual"], [])

    def test_freeze_rolls_over_new_non_cve_but_keeps_cve_and_manual(self):
        prs = [
            load_pr(1841, labels=[LABEL]),  # labeled before the freeze
            load_pr(1852),  # new non-CVE Dependabot PR after the freeze
            load_pr(1853),  # in the frozen set, label not applied yet
            load_pr(1868),  # CVE
            load_pr(1879),  # CVE via alert
            load_pr(1833, labels=[LABEL]),  # labeled by a human after the freeze
        ]
        gstate = {"labeled": {"1841": T0}, "waived": {}, "frozenSet": [1841, 1853], "rolled": []}
        result, state = decide_gating_set(prs, classes_for(prs), gstate, frozen=True, now_iso=NOW)
        self.assertEqual(result["gating"], [1833, 1841, 1853, 1868, 1879])
        self.assertEqual(result["toLabel"], [1853, 1868, 1879])
        self.assertEqual(result["manual"], [1833])
        self.assertEqual(result["rolledOver"], [1852])
        self.assertEqual(result["reminders"], [1852])
        self.assertEqual(result["consolidate"], [1879])
        self.assertEqual(state["rolled"], [1852])
        self.assertEqual(state["frozenSet"], [1841, 1853])
        self.assertEqual(state["labeled"], {"1841": T0})

        again, state2 = decide_gating_set(prs, classes_for(prs), state, frozen=True, now_iso=LATER)
        self.assertEqual(again["rolledOver"], [1852])
        self.assertEqual(state2["rolled"], [1852])

    def test_freeze_without_frozen_set_rolls_over_all_new_non_cve(self):
        prs = [load_pr(1841), load_pr(1657), load_pr(1848, labels=[LABEL])]
        result, state = decide_gating_set(prs, classes_for(prs), {"frozenSet": None}, frozen=True, now_iso=NOW)
        self.assertEqual(result["gating"], [1657, 1848])
        self.assertEqual(result["manual"], [1848])
        self.assertEqual(result["rolledOver"], [1841])
        self.assertEqual(state["rolled"], [1841])

    def test_rolled_pr_gates_again_when_not_frozen(self):
        prs = [load_pr(1852)]
        result, state = decide_gating_set(prs, classes_for(prs), {"rolled": [1852]}, frozen=False, now_iso=NOW)
        self.assertEqual(result["gating"], [1852])
        self.assertEqual(state["rolled"], [])

    def test_waiver_is_detected_once_and_never_relabeled(self):
        prs = [load_pr(1852), load_pr(1879)]  # the release train labeled both; a team member removed the labels
        gstate = {"labeled": {"1852": T0, "1879": T0}}
        result, state = decide_gating_set(prs, classes_for(prs), gstate, frozen=False, now_iso=NOW)
        self.assertEqual(result["newlyWaived"], [1852, 1879])
        self.assertEqual(result["gating"], [])
        self.assertEqual(result["toLabel"], [])
        self.assertEqual(result["reminders"], [1852, 1879])
        self.assertEqual(state["waived"], {"1852": NOW, "1879": NOW})
        self.assertEqual(state["labeled"], gstate["labeled"])

        for frozen in (False, True):
            with self.subTest(frozen=frozen):
                again, state2 = decide_gating_set(prs, classes_for(prs), state, frozen=frozen, now_iso=LATER)
                self.assertEqual(again["newlyWaived"], [])
                self.assertEqual(again["gating"], [])
                self.assertEqual(again["toLabel"], [])
                self.assertEqual(state2["waived"], {"1852": NOW, "1879": NOW})

    def test_relabel_after_waiver_gates_again(self):
        prs = [load_pr(1852, labels=[LABEL])]
        gstate = {"labeled": {"1852": T0}, "waived": {"1852": NOW}}
        result, state = decide_gating_set(prs, classes_for(prs), gstate, frozen=True, now_iso=LATER)
        self.assertEqual(result["gating"], [1852])
        self.assertEqual(result["manual"], [])
        self.assertEqual(state["waived"], {})

    def test_drafts_non_main_and_duplicates_are_skipped(self):
        prs = [load_pr(1865, labels=[LABEL]), load_pr(1841, baseRef="release/7.6"), load_pr(1833), load_pr(1833)]
        result, _ = decide_gating_set(prs, classes_for(prs), {}, frozen=False, now_iso=NOW)
        self.assertEqual(result["gating"], [])
        self.assertEqual(result["reminders"], [1833])

    def test_classes_keyed_by_string(self):
        prs = [load_pr(1841)]
        classes = {str(n): c for n, c in classes_for(prs).items()}
        result, _ = decide_gating_set(prs, classes, {}, frozen=False, now_iso=NOW)
        self.assertEqual(result["toLabel"], [1841])

    def test_custom_label(self):
        prs = [load_pr(1833, labels=["Block-Release"])]
        result, _ = decide_gating_set(prs, classes_for(prs), {}, frozen=False, now_iso=NOW, label="block-release")
        self.assertEqual(result["manual"], [1833])


class PurityTests(unittest.TestCase):
    def test_inputs_are_not_mutated(self):
        node = load_node(1879)
        node_before = copy.deepcopy(node)
        pr = normalize_pr_graphql(node)
        self.assertEqual(node, node_before)

        alerts_before = copy.deepcopy(ALERTS)
        gcfg = {"optMainModules": ["otelcollector/shared/configmap/mp"]}
        gcfg_before = copy.deepcopy(gcfg)
        pr_before = copy.deepcopy(pr)
        classify_pr(pr, ALERTS, gcfg)
        pr_needs(pr)
        self.assertEqual(pr, pr_before)
        self.assertEqual(ALERTS, alerts_before)
        self.assertEqual(gcfg, gcfg_before)

        prs = [load_pr(1841, labels=[LABEL]), load_pr(1852), load_pr(1853), load_pr(1879), load_pr(1833, labels=[LABEL])]
        classes = classes_for(prs)
        gstate = {
            "labeled": {"1841": T0, "1853": T0},
            "waived": {"1700": T0},
            "frozenSet": [1841],
            "rolled": [1699],
            "trainId": "2026-12-15",
        }
        before = copy.deepcopy((prs, classes, gstate))
        result, state = decide_gating_set(prs, classes, gstate, frozen=True, now_iso=NOW)
        self.assertEqual((prs, classes, gstate), before)
        self.assertEqual(result["newlyWaived"], [1853])
        self.assertEqual(state["trainId"], "2026-12-15")
        self.assertEqual(state["rolled"], [1699, 1852])
        self.assertEqual(state["waived"], {"1700": T0, "1853": NOW})

        frozen = freeze_set(result)
        frozen.append(1)
        self.assertNotIn(1, result["gating"])


def _ignore_all_dirs(text: str) -> list[str]:
    """Directories of .github/dependabot.yml update entries that ignore every dependency."""
    blocks: list[dict] = []
    current: dict | None = None
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].rstrip()
        if not line.strip():
            continue
        if re.match(r"^\s*-\s+package-ecosystem:", line):
            current = {"dirs": [], "all": False, "restricted": False, "listing": False}
            blocks.append(current)
            continue
        if current is None:
            continue
        m = re.match(r'^\s*directory:\s*"?([^"]+?)"?\s*$', line)
        if m:
            current["dirs"].append(m.group(1))
            continue
        if re.match(r"^\s*directories:\s*$", line):
            current["listing"] = True
            continue
        m = re.match(r'^\s*-\s+"?(/[^"]*?)"?\s*$', line)
        if current["listing"] and m:
            current["dirs"].append(m.group(1))
            continue
        current["listing"] = False
        if re.match(r'^\s*-?\s*dependency-name:\s*"\*"\s*$', line):
            current["all"] = True
        if "update-types" in line or "versions:" in line:
            current["restricted"] = True
    return sorted({d.strip("/") for b in blocks if b["all"] and not b["restricted"] for d in b["dirs"]})


if __name__ == "__main__":
    unittest.main()
