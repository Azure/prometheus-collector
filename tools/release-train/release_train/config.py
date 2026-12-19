"""Load and validate the release-train configuration."""
from __future__ import annotations

import json
import os
import re
import urllib.parse
from datetime import date

from .schedule import Calendar

DEFAULT_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "config.json")
SKILL_KINDS = ("bump", "devValidation", "prodValidation", "memdsd")
_GUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def load(path: str | None = None) -> dict:
    with open(path or DEFAULT_PATH, encoding="utf-8") as fh:
        return json.load(fh)


def _number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _integer(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _logic_app_url_ok(url) -> bool:
    if not isinstance(url, str) or not url.startswith("https://"):
        return False
    parts = urllib.parse.urlsplit(url)
    host = (parts.hostname or "").lower()
    return host.endswith(".logic.azure.com") and "sig" not in urllib.parse.parse_qs(parts.query, keep_blank_values=True)


def validate(cfg: dict) -> list[str]:
    errors: list[str] = []

    def need(obj, key, where):
        if not isinstance(obj, dict) or key not in obj:
            errors.append(f"missing {where}.{key}")
            return None
        return obj[key]

    for key in ("repo", "agent", "email", "labels", "calendar", "ado", "skills", "guardrails", "safefly", "lease",
                "agentwork", "limits"):
        need(cfg, key, "config")
    if errors:
        return errors
    to = cfg["email"].get("to")
    if not isinstance(to, list) or not to or not all(isinstance(a, str) and _EMAIL.match(a) for a in to):
        errors.append("email.to must be a non-empty list of email addresses")
    url = cfg["email"].get("logicAppUrl")
    if url is not None and not _logic_app_url_ok(url):
        errors.append("email.logicAppUrl must be null or an https:// URL on *.logic.azure.com without a sig parameter")
    if not isinstance(cfg["email"].get("tokenResource"), str) or not cfg["email"]["tokenResource"].strip():
        errors.append("email.tokenResource is required")
    agent = cfg["agent"] if isinstance(cfg["agent"], dict) else {}
    if not isinstance(agent.get("uamiClientId"), str) or not _GUID.match(agent["uamiClientId"]):
        errors.append("agent.uamiClientId must be a GUID")
    if not isinstance(agent.get("githubActor"), str) or not agent["githubActor"].strip():
        errors.append("agent.githubActor is required")
    if not isinstance(agent.get("portalUrl"), str) or not agent["portalUrl"].startswith("https://"):
        errors.append("agent.portalUrl must start with https://")
    try:
        cal = Calendar(cfg["calendar"])
        if cal.anchor.weekday() != 1:
            errors.append("calendar.anchorTarget must be a Tuesday")
        for d in cfg["calendar"].get("holidays", []):
            date.fromisoformat(d)
    except (AttributeError, KeyError, ValueError, TypeError) as exc:
        errors.append(f"calendar: {exc}")
    pipelines = cfg["ado"].get("pipelines", {})
    for key in ("build", "configTests", "release", "aksRollout", "arcRollout"):
        if not isinstance(pipelines.get(key), int):
            errors.append(f"ado.pipelines.{key} must be an integer pipeline id")
    rollout = cfg["ado"].get("rolloutParameters", {})
    if rollout.get("releaseTrain") not in ("stable", "preview"):
        errors.append("ado.rolloutParameters.releaseTrain must be stable or preview")
    if rollout.get("rolloutType") not in ("normal", "emergency", "globaloutage"):
        errors.append("ado.rolloutParameters.rolloutType must be normal, emergency or globaloutage")
    for key in SKILL_KINDS:
        if not cfg["skills"].get(key):
            errors.append(f"skills.{key} is required")
    errors += _lease_errors(cfg["lease"]) + _agentwork_errors(cfg["agentwork"], cfg["skills"])
    sf = cfg["safefly"]
    if sf.get("enabled"):
        for key in ("franchiseId", "serviceId", "changeTypeId"):
            value = sf.get(key) or ""
            if value and not _GUID.match(value):
                errors.append(f"safefly.{key} must be a GUID")
    if not isinstance(sf.get("submit", False), bool):
        errors.append("safefly.submit must be true or false")
    merge = cfg.get("merge") or {}
    if "botAuthors" in merge:
        authors = merge["botAuthors"]
        if not isinstance(authors, list) or not authors or not all(isinstance(a, str) and a.strip() for a in authors):
            errors.append("merge.botAuthors must be a non-empty list of GitHub logins")
    hours = (cfg.get("memdsd") or {}).get("windowsUploadHours", 48)
    if isinstance(hours, bool) or not isinstance(hours, (int, float)) or hours <= 0:
        errors.append("memdsd.windowsUploadHours must be a positive number")
    return errors


def _lease_errors(lease) -> list[str]:
    lease = lease if isinstance(lease, dict) else {}
    errors = []
    times = [lease.get(k) for k in ("minRemainingMinutes", "renewBelowMinutes", "ttlMinutes")]
    if not all(_number(t) for t in times) or not 0 < times[0] < times[1] < times[2]:
        errors.append("lease needs 0 < minRemainingMinutes < renewBelowMinutes < ttlMinutes")
    if not _integer(lease.get("keepEpochs")) or lease["keepEpochs"] < 1:
        errors.append("lease.keepEpochs must be an integer >= 1")
    if not _number(lease.get("reReadSeconds", 0)) or lease.get("reReadSeconds", 0) < 0:
        errors.append("lease.reReadSeconds must be a number >= 0")
    if not _number(lease.get("waitLockSeconds")) or lease["waitLockSeconds"] < 0:
        errors.append("lease.waitLockSeconds must be a number >= 0")
    return errors


def _agentwork_errors(aw, skills) -> list[str]:
    aw = aw if isinstance(aw, dict) else {}
    errors = []
    hours = aw.get("deadlineHours")
    if (not isinstance(hours, dict) or sorted(hours) != sorted(skills if isinstance(skills, dict) else {})
            or not all(_number(h) and h > 0 for h in hours.values())):
        errors.append("agentwork.deadlineHours must give a positive number of hours for exactly the skills keys")
    if not _integer(aw.get("maxAttempts")) or aw["maxAttempts"] < 1:
        errors.append("agentwork.maxAttempts must be an integer >= 1")
    if not _number(aw.get("claimMinutes")) or aw["claimMinutes"] <= 0:
        errors.append("agentwork.claimMinutes must be a positive number")
    if not isinstance(aw.get("requestsRoot"), str) or not aw["requestsRoot"].strip():
        errors.append("agentwork.requestsRoot is required")
    if not _number(aw.get("retainDays")) or aw["retainDays"] < 1:
        errors.append("agentwork.retainDays must be a number >= 1")
    return errors


def safefly_ready(cfg: dict) -> bool:
    sf = cfg.get("safefly") or {}
    return bool(sf.get("enabled")) and all(
        _GUID.match(sf.get(key) or "") and not (sf.get(key) or "").startswith("00000000")
        for key in ("franchiseId", "serviceId", "changeTypeId")
    )
