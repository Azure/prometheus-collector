#!/usr/bin/env python3
"""Render a review link and current pipeline evidence without approving a PR."""

import argparse
import json
import re
from pathlib import Path
from urllib.parse import urlparse


SCOPES = (
    ("Linux Trivy", "Linux/amd64 collector HIGH/CRITICAL/MEDIUM findings with fixes; not full image clearance"),
    ("Linux Qualys", "Linux/amd64 collector Qualys QIDs; not full image clearance"),
    ("Windows 2019 Qualys", "Windows Server 2019/amd64 collector Qualys QIDs; not full image clearance"),
    ("Windows 2022 Qualys", "Windows Server 2022/amd64 collector Qualys QIDs; not full image clearance"),
)
NATIVE = {
    "linux-amd64.json": "Linux amd64",
    "linux-arm64.json": "Linux arm64",
    "windows-2019.json": "Windows 2019",
    "windows-2022.json": "Windows 2022",
}


def load(path):
    with path.open(encoding="utf-8") as source:
        return json.load(source)


def https_url(value):
    url = urlparse(value)
    if url.scheme != "https" or not url.netloc or any(c in value for c in "\r\n <>|[]()\\"):
        raise ValueError("Expected a valid HTTPS link")
    return value


def status(records, name):
    matches = [record for record in records if record.get("type") == "Stage" and record.get("name") == name]
    if len(matches) != 1:
        return "NOT REPORTED" if not matches else "AMBIGUOUS"
    record = matches[0]
    if record.get("state") != "completed":
        return {"pending": "PENDING", "inProgress": "IN PROGRESS"}.get(record.get("state"), "UNKNOWN")
    return {
        "succeeded": "PASSED",
        "succeededWithIssues": "PASSED WITH ISSUES",
        "failed": "FAILED",
        "skipped": "SKIPPED",
        "canceled": "CANCELED",
    }.get(record.get("result"), "UNKNOWN")


def comparisons(evidence, build_id):
    results = {scope: [] for _, scope in SCOPES}
    native = {label: [] for label in NATIVE.values()}
    errors = []
    if evidence is None:
        return results, native, errors
    for artifact in evidence.glob(f"vulnerability-*-{build_id}-*"):
        if not artifact.is_dir():
            continue
        for path in artifact.rglob("comparison.json"):
            try:
                comparison = load(path)
            except (OSError, json.JSONDecodeError):
                errors.append(str(path.relative_to(evidence)))
                continue
            if not isinstance(comparison, dict) or not isinstance(comparison.get("scope"), str):
                errors.append(str(path.relative_to(evidence)))
                continue
            if comparison["scope"] in results:
                results[comparison["scope"]].append(comparison.get("verdict"))
        for path in artifact.glob("**/native-advisories/*.json"):
            if path.name not in NATIVE:
                continue
            try:
                advisory = load(path)
            except (OSError, json.JSONDecodeError):
                errors.append(str(path.relative_to(evidence)))
                continue
            if not isinstance(advisory, dict):
                errors.append(str(path.relative_to(evidence)))
                continue
            native[NATIVE[path.name]].append(advisory)
    return results, native, errors


def render(build, timeline, matrix, pr_url, pr_head, evidence):
    build_id = str(build.get("id", ""))
    source = build.get("sourceVersion", "")
    if not build_id.isdecimal() or not re.fullmatch(r"[0-9a-f]{40,64}", source):
        raise ValueError("Build ID and full source SHA are required")
    if not re.fullmatch(r"[0-9a-f]{40,64}", pr_head):
        raise ValueError("Full PR head SHA is required")
    pr_url = https_url(pr_url)
    run_url = https_url(build["_links"]["web"]["href"])
    records = timeline["records"]
    scenarios = matrix["scenarios"]
    if not isinstance(records, list) or not isinstance(scenarios, list):
        raise ValueError("Timeline and scenario matrix must contain lists")
    names = [row["id"] for row in scenarios if not row.get("blockedReason")]
    if not names or len(set(names)) != len(names) or any(
        not isinstance(name, str) or not re.fullmatch(r"[a-z0-9-]+", name) for name in names
    ):
        raise ValueError("Scenario IDs must be unique and valid")

    lines = [
        "## Validation results",
        "",
        f"- [Pipeline run {build_id}]({run_url}) (source `{source}`).",
        f"- [Review the pull request]({pr_url}) (PR head `{pr_head}`). Human approval is required; this report does not record approval or merge.",
    ]
    if source != pr_head:
        lines.append("- The pipeline source differs from the PR head; this run is not exact-PR-head validation.")
    lines.extend(["", "| Scenario | Pipeline stage |", "|---|---|"])
    for name in names:
        lines.append(f"| {name} | {status(records, 'Scenario ' + name)} |")
    lines.extend([
        "",
        f"Scanner stage: **{status(records, 'Compare build and baseline vulnerabilities')}**.",
        "Scanner execution failures and missing evidence are not vulnerability findings or clearance.",
        "",
        "| Comparison | Verdict |",
        "|---|---|",
    ])
    findings, native, errors = comparisons(evidence, build_id)
    for label, scope in SCOPES:
        matches = findings[scope]
        verdict = ("NOT REPORTED" if not matches else "AMBIGUOUS" if len(matches) > 1
                   else matches[0] if isinstance(matches[0], str) and matches[0] in {"PASS", "COMPLETE", "FINDINGS", "BLOCKED"}
                   else "INVALID")
        lines.append(f"| {label} | {verdict} |")
    lines.extend(["", "| Native advisory coverage | Verdict | Coverage gaps | Confirmed findings |", "|---|---|---|---|"])
    for label, matches in native.items():
        if len(matches) != 1:
            verdict = gaps = confirmed = "NOT REPORTED" if not matches else "AMBIGUOUS"
        else:
            report = matches[0]
            verdict = report.get("verdict")
            if not isinstance(verdict, str) or verdict not in {"PASS", "FAIL", "BLOCKED"}:
                verdict = "INVALID"
            gaps, confirmed = (
                len(report[key]) if isinstance(report.get(key), list) else "NOT REPORTED"
                for key in ("coverageGaps", "confirmed")
            )
        lines.append(f"| {label} | {verdict} | {gaps} | {confirmed} |")
    if errors:
        lines.extend(["", f"Unreadable or malformed scan reports: {len(errors)}."])
    lines.extend([
        "",
        f"Aggregate evidence stage: **{status(records, 'Verify aggregate scenario evidence')}**.",
        "Skipped or missing aggregate evidence is not approval; scanner comparisons do not establish full image clearance.",
        "",
    ])
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--build", required=True, type=Path)
    parser.add_argument("--timeline", required=True, type=Path)
    parser.add_argument("--matrix", required=True, type=Path)
    parser.add_argument("--pr-url", required=True)
    parser.add_argument("--pr-head", required=True)
    parser.add_argument("--evidence", type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    text = render(load(args.build), load(args.timeline), load(args.matrix), args.pr_url, args.pr_head, args.evidence)
    args.output.write_text(text, encoding="utf-8")


if __name__ == "__main__":
    main()
