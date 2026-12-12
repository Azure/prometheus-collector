"""Load and validate the release-train configuration."""
from __future__ import annotations

import json
import os
import re
from datetime import date

from .schedule import Calendar

DEFAULT_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "config.json")
_GUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def load(path: str | None = None, env: dict | None = None) -> dict:
    env = os.environ if env is None else env
    with open(path or DEFAULT_PATH, encoding="utf-8") as fh:
        cfg = json.load(fh)
    override = (env.get("RT_EMAIL_OVERRIDE") or "").strip()
    if override:
        cfg["email"]["to"] = [addr.strip() for addr in override.split(",") if addr.strip()]
        cfg["email"]["overridden"] = True
    return cfg


def validate(cfg: dict) -> list[str]:
    errors: list[str] = []

    def need(obj, key, where):
        if not isinstance(obj, dict) or key not in obj:
            errors.append(f"missing {where}.{key}")
            return None
        return obj[key]

    for key in ("repo", "email", "labels", "calendar", "ado", "skills", "guardrails", "safefly", "limits"):
        need(cfg, key, "config")
    if errors:
        return errors
    to = cfg["email"].get("to")
    if not isinstance(to, list) or not to or not all(isinstance(a, str) and _EMAIL.match(a) for a in to):
        errors.append("email.to must be a non-empty list of email addresses")
    try:
        cal = Calendar(cfg["calendar"])
        if cal.anchor.weekday() != 1:
            errors.append("calendar.anchorTarget must be a Tuesday")
        for d in cfg["calendar"].get("holidays", []):
            date.fromisoformat(d)
    except (KeyError, ValueError, TypeError) as exc:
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
    for key in ("bump", "devValidation", "prodValidation", "memdsd"):
        if not cfg["skills"].get(key):
            errors.append(f"skills.{key} is required")
    sf = cfg["safefly"]
    if sf.get("enabled"):
        for key in ("franchiseId", "serviceId", "changeTypeId"):
            value = sf.get(key) or ""
            if value and not _GUID.match(value):
                errors.append(f"safefly.{key} must be a GUID")
    return errors


def safefly_ready(cfg: dict) -> bool:
    sf = cfg.get("safefly") or {}
    return bool(sf.get("enabled")) and all(
        _GUID.match(sf.get(key) or "") and not (sf.get(key) or "").startswith("00000000")
        for key in ("franchiseId", "serviceId", "changeTypeId")
    )
