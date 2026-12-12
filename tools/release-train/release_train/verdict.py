"""Fail-closed parsing of skill verdict.json files."""
from __future__ import annotations

import json
from dataclasses import dataclass, field

STATUSES = ("READY", "NOT_READY", "UNVERIFIED")
_PASS = {"pass", "passed", "ok", "success", "succeeded", "ready", "green"}
_WARN = {"warn", "warning"}
_SKIP = {"skip", "skipped", "n/a", "na", "not_applicable", "notapplicable", "info"}

# Checks a READY verdict must report as pass or warn, from the REQUIRED list in each skill's SKILL.md, keyed like
# config.json "skills". Any other check is optional and may be skipped.
_MEMDSD_ALWAYS = ("inputs", "embedded-libs", "release-notes", "guardrail-paths", "patch-written")
REQUIRED = {
    "bump": ("inputs", "previous-release-boundary", "commit-inventory", "release-notes-format", "guardrail-paths",
             "patch-written"),
    "devValidation": ("inputs", "candidate-build", "deploy-window", "deploy-ci-dev-aks-mac-eus",
                      "deploy-ci-dev-aks-tests", "deploy-ciprom-dev-aks-otlp", "deploy-ci-dev-arc-wcus",
                      "testkube-aks", "testkube-otel", "testkube-arc", "config-processing-979", "pod-status",
                      "pod-restarts", "container-logs", "probes", "config-sources", "replicaset-config",
                      "daemonset-config", "metrics-ingestion", "grafana-data"),
    "prodValidation": ("inputs", "release-run-978", "deploy-window", "soak-window", "config-processing-979",
                       "pod-status", "pod-restarts", "container-logs", "probes", "config-sources",
                       "replicaset-config", "daemonset-config", "metrics-ingestion", "amw-platform-metrics",
                       "grafana-data"),
    "memdsd": _MEMDSD_ALWAYS,
}


def memdsd_required(targets) -> tuple:
    """upgrade-me-mdsd's required checks, which depend on the components it upgrades."""
    targets = set(targets or ())
    return (_MEMDSD_ALWAYS + (("pmc-packages", "dt-needed") if targets & {"mdsd", "metricsext2"} else ())
            + (("windows-assets",) if targets & {"meWindows", "maWindows"} else ()))


@dataclass
class Verdict:
    status: str
    checks: list = field(default_factory=list)
    blockers: list = field(default_factory=list)
    unblock_steps: list = field(default_factory=list)
    problems: list = field(default_factory=list)
    raw: dict | None = None

    @property
    def ready(self) -> bool:
        return self.status == "READY"

    def failing_checks(self) -> list:
        return [c for c in self.checks if c["outcome"] == "fail"]

    def summary(self) -> str:
        passed = sum(1 for c in self.checks if c["outcome"] == "pass")
        text = f"{self.status} ({passed}/{len(self.checks)} checks passed)"
        if self.problems:
            text += f"; {len(self.problems)} verdict problem(s)"
        return text


def _check_outcome(check: dict) -> str:
    for key in ("status", "result", "outcome", "state"):
        if key in check:
            value = str(check[key]).strip().lower()
            if value in _PASS:
                return "pass"
            if value in _WARN:
                return "warn"
            if value in _SKIP:
                return "skip"
            return "fail"
    if isinstance(check.get("passed"), bool):
        return "pass" if check["passed"] else "fail"
    return "fail"


def _strings(value) -> list:
    if value is None:
        return []
    if isinstance(value, str):
        return [value] if value.strip() else []
    if isinstance(value, list):
        out = []
        for item in value:
            if isinstance(item, str):
                if item.strip():
                    out.append(item)
            elif isinstance(item, dict):
                out.append(item.get("message") or item.get("summary") or item.get("name") or json.dumps(item))
            elif item is not None:
                out.append(str(item))
        return out
    return [str(value)]


def parse(data, expected_skill: str | None = None, expected: dict | None = None, required=()) -> Verdict:
    """Parse verdict JSON (text or object). Anything malformed or inconsistent is NOT_READY, and so is a READY
    verdict that lacks a `required` check or reports one as skipped."""
    problems: list = []
    if isinstance(data, (bytes, str)):
        try:
            data = json.loads(data)
        except (ValueError, UnicodeDecodeError) as exc:
            return Verdict("NOT_READY", problems=[f"verdict.json is not valid JSON: {exc}"])
    if not isinstance(data, dict):
        return Verdict("NOT_READY", problems=["verdict.json is missing or not a JSON object"])
    version = data.get("schemaVersion")
    if type(version) is not int or version != 1:
        problems.append(f"unsupported schemaVersion {version!r}")
    status = str(data.get("verdict", data.get("status", ""))).strip().upper().replace("-", "_").replace(" ", "_")
    if status not in STATUSES:
        problems.append(f"unknown verdict {status!r}")
        status = "NOT_READY"
    skill = data.get("skill")
    if expected_skill and skill != expected_skill:
        problems.append(f"verdict is for skill {skill!r}, expected {expected_skill!r}" if skill
                        else f"verdict does not name its skill (expected {expected_skill!r})")
    # Skills echo inputs at the top level, under "inputs", or both; every echo must match.
    inputs = data.get("inputs") if isinstance(data.get("inputs"), dict) else {}
    for key, want in (expected or {}).items():
        if want is None:
            continue
        echoed = [src[key] for src in (data, inputs) if src.get(key) is not None]
        wrong = [got for got in echoed if str(got) != str(want)]
        if not echoed:
            problems.append(f"verdict does not echo {key} (expected {want!r})")
        elif wrong:
            problems.append(f"verdict {key} is {wrong[0]!r}, expected {want!r}")
    checks = []
    raw_checks = data.get("checks")
    if raw_checks is not None and not isinstance(raw_checks, list):
        problems.append("checks must be a list")
        raw_checks = []
    for item in raw_checks or []:
        if not isinstance(item, dict):
            problems.append("check entries must be objects")
            continue
        checks.append({
            "name": str(item.get("name") or item.get("id") or item.get("title") or "unnamed check"),
            "outcome": _check_outcome(item),
            "detail": str(item.get("details") or item.get("detail") or item.get("evidence") or item.get("message") or "")[:500],
        })
    blockers = _strings(data.get("blockers"))
    unblock = _strings(data.get("unblockSteps", data.get("unblock_steps")))
    if status == "READY":
        if not any(c["outcome"] == "pass" for c in checks):
            problems.append("READY verdict has no passing check")
        if any(c["outcome"] == "fail" for c in checks):
            problems.append("READY verdict contains failing checks")
        if blockers:
            problems.append("READY verdict lists blockers")
        outcomes: dict = {}
        for c in checks:
            outcomes.setdefault(c["name"], set()).add(c["outcome"])
        missing = [name for name in required or () if name not in outcomes]
        skipped = [name for name in required or () if "skip" in outcomes.get(name, ())]
        if missing:
            problems.append(f"READY verdict lacks required check(s): {', '.join(missing)}")
        if skipped:
            problems.append(f"READY verdict skipped required check(s): {', '.join(skipped)}")
    if problems:
        status = "NOT_READY"
    return Verdict(status, checks, blockers, unblock, problems, data)
