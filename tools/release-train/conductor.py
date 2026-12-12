#!/usr/bin/env python3
"""prometheus-collector release-train conductor.

Run from the repository root:

  conductor.py tick [--dry-run] [--now ISO] [--force-step STEP]
      One scheduled tick (every 15 minutes): commands, stop state, cycles, approval emails.
  conductor.py control --action stop|resume [--reason TEXT] [--cancel-pending] [--dry-run] [--by NAME]
      An action=stop/resume pipeline run: changes the stop state right away (no tick lock). --reason and
      --cancel-pending apply to stop only.
  conductor.py calendar [--from YYYY-MM-DD] [--count N]
      Print the upcoming cycles (prep, final reminder, cutoff, 978 slot, target canary).
  conductor.py validate-config
      Check config.json.

Exit codes: 0 done; 1 errors (the pipeline run fails so they are visible); 2 usage or configuration errors.

Credentials come from the environment: GITHUB_TOKEN or RT_GITHUB_APP_ID / RT_GITHUB_APP_INSTALLATION_ID /
RT_GITHUB_APP_KEY_ID (Key Vault key); SYSTEM_ACCESSTOKEN or RT_ADO_TOKEN, else the Azure CLI login; RT_LOGICAPP_URL
for email. RT_EMAIL_OVERRIDE sends every email to other addresses instead (testing).
"""
from __future__ import annotations

import argparse
import os
import re
import sys
import traceback
import urllib.parse
from datetime import date, datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from release_train import azcli  # noqa: E402
from release_train import config as config_mod  # noqa: E402
from release_train import ghapp  # noqa: E402
from release_train.ado import Ado  # noqa: E402
from release_train.github import GitHub  # noqa: E402
from release_train.guard import Guard  # noqa: E402
from release_train.machine import FORCE_STEPS, Train  # noqa: E402
from release_train.safefly import SafeFly  # noqa: E402
from release_train.schedule import Calendar  # noqa: E402
from release_train.skills import SkillRunner  # noqa: E402
from release_train.tz import UTC, fmt_date, fmt_pt, pacific_date, parse_iso  # noqa: E402

EXIT_OK, EXIT_ERRORS, EXIT_USAGE = 0, 1, 2
_VSO = re.compile(r"##(vso)?\[", re.IGNORECASE)


class UsageError(Exception):
    pass


def defuse(text: str) -> str:
    """Log text can quote PR titles, comments and API errors: agent logging commands in it must not run."""
    return _VSO.sub(lambda m: "##" + (m.group(1) or "") + "_[", text)


def make_logger(stream=None):
    def log(msg):
        out = stream or sys.stdout
        stamp = datetime.now(UTC).strftime("%H:%M:%S")
        for line in defuse(str(msg)).splitlines() or [""]:
            print(f"{stamp} {line}", file=out, flush=True)
    return log


def logissue(kind: str, text: str, stream=None):
    """A pipeline warning or error annotation. `text` must be the conductor's own words, never quoted input."""
    print(f"##vso[task.logissue type={kind}]{defuse(text)}", file=stream or sys.stdout, flush=True)


def email_url(env: dict) -> str | None:
    url = (env.get("RT_LOGICAPP_URL") or "").strip()
    # An undefined pipeline variable reaches the step as the literal macro text, e.g. "$(rt-logicapp-url)".
    return None if not url or url.startswith("$(") else url


def run_url(env: dict) -> str | None:
    base, project, build = (env.get(k) for k in ("SYSTEM_COLLECTIONURI", "SYSTEM_TEAMPROJECT", "BUILD_BUILDID"))
    if not (base and project and build):
        return None
    return f"{base.rstrip('/')}/{urllib.parse.quote(project)}/_build/results?buildId={build}"


def make_train(cfg: dict, env: dict, log, now: datetime, dry_run: bool, force_step: str | None = None) -> Train:
    guard = Guard(dry_run, log, recheck_seconds=float(cfg["limits"].get("stopRecheckSeconds", 20)))
    try:
        gh_token = ghapp.resolve_token(env)
    except RuntimeError as exc:
        if "credentials missing" in str(exc):
            raise UsageError(str(exc)) from exc
        raise
    gh = GitHub(gh_token, cfg["repo"]["owner"], cfg["repo"]["name"], guard, log)
    ado = Ado(cfg, azcli.ado_token(env), guard, log)
    pipeline_id = cfg["ado"].get("releaseTrainPipelineId") or env.get("SYSTEM_DEFINITIONID")
    skills = SkillRunner(cfg, ado, int(pipeline_id) if pipeline_id else None, log)
    safefly = None
    if config_mod.safefly_ready(cfg):
        safefly = SafeFly(cfg, lambda: azcli.access_token(cfg["safefly"]["tokenResource"]), guard, log)

    def feed_headers() -> dict:
        return {"Authorization": f"Bearer {azcli.access_token(cfg['memdsd']['feedTokenResource'])}"}

    return Train(cfg, gh, ado, guard, now, log, env=env, skills=skills, safefly=safefly, email_url=email_url(env),
                 feed_headers=feed_headers, force_step=force_step, run_url=run_url(env))


def load_config(args, env: dict) -> dict:
    try:
        cfg = config_mod.load(args.config, env)
    except (OSError, ValueError) as exc:
        raise UsageError(f"can't read the configuration: {exc}") from exc
    errors = config_mod.validate(cfg)
    if errors:
        raise UsageError("invalid configuration: " + "; ".join(errors))
    return cfg


def cmd_tick(args, env: dict, log) -> int:
    if args.now and not args.dry_run:
        raise UsageError("--now simulates the time and needs --dry-run")
    step = (args.force_step or "").strip().upper() or None
    if step and step not in FORCE_STEPS:
        raise UsageError(f"--force-step must be one of {', '.join(FORCE_STEPS)}")
    try:
        now = parse_iso(args.now) if args.now else datetime.now(UTC)
    except ValueError as exc:
        raise UsageError(str(exc)) from exc
    cfg = load_config(args, env)
    if not args.dry_run and not email_url(env):
        raise UsageError("RT_LOGICAPP_URL is not set: a live tick can't report failures or approval waits")
    log(f"tick at {fmt_pt(now)}{' (dry run)' if args.dry_run else ''}"
        + (f", force step {step}" if step else "") + (", email override" if cfg["email"].get("overridden") else ""))
    train = make_train(cfg, env, log, now, args.dry_run, step)
    errors = train.tick()
    actions = train.guard.actions
    log(f"tick done: {len(actions)} action(s), {errors} error(s)")
    for action in actions:
        log(f"  - {action}")
    if errors:
        logissue("error", f"The tick hit {errors} error(s); see the ERROR lines in this log.")
        return EXIT_ERRORS
    return EXIT_OK


def cmd_control(args, env: dict, log) -> int:
    cfg = load_config(args, env)
    if not args.dry_run and not email_url(env):
        logissue("warning", "RT_LOGICAPP_URL is not set: the stop state changes, but no confirmation email is sent.")
    if args.action == "resume" and (args.reason.strip() or args.cancel_pending):
        logissue("warning", "The reason and cancel-pending options apply to stop only; this resume ignores them.")
    requester = (args.by or env.get("BUILD_REQUESTEDFOR") or "").strip() or None
    train = make_train(cfg, env, log, datetime.now(UTC), args.dry_run)
    code = train.control(args.action, args.reason or "", args.cancel_pending, requester)
    if code:
        logissue("error", f"The {args.action} didn't fully complete; see the log.")
    return code


def cmd_calendar(args, env: dict, log) -> int:
    cfg = load_config(args, env)
    cal = Calendar(cfg["calendar"])
    try:
        start = date.fromisoformat(args.start) if args.start else pacific_date(datetime.now(UTC))
    except ValueError as exc:
        raise UsageError(f"--from: {exc}") from exc
    if args.count < 1:
        raise UsageError("--count must be at least 1")
    for cyc in cal.upcoming(start, args.count):
        shifted = f" (holiday shift: {cyc.shift_days} day(s) earlier)" if cyc.shift_days else ""
        print(f"cycle {cyc.id}{shifted}")
        for name, when in (("prep", cyc.prep), ("final reminder + freeze", cyc.final_reminder),
                           ("cutoff + version bump PR", cyc.cutoff), ("release 978 queued (earliest)",
                                                                       cyc.release_target)):
            print(f"  {name:31} {fmt_pt(when)}")
        print(f"  {'target canary':31} {fmt_date(cyc.canary_date)}")
    gap = cal.holiday_coverage_gap(datetime.now(UTC))
    if gap:
        print(f"warning: calendar.holidays doesn't cover through {gap.isoformat()}; extend the list and "
              "holidaysCoverThrough")
    return EXIT_OK


def cmd_validate(args, env: dict, log) -> int:
    cfg = load_config(args, env)
    warnings = []
    if not config_mod.safefly_ready(cfg):
        warnings.append("SafeFly drafting is off: set safefly.serviceId and safefly.changeTypeId (GUIDs) to enable it")
    if not cfg["ado"].get("releaseTrainPipelineId"):
        warnings.append("ado.releaseTrainPipelineId is null: skill runs are queued on SYSTEM_DEFINITIONID")
    gap = Calendar(cfg["calendar"]).holiday_coverage_gap(datetime.now(UTC))
    if gap:
        warnings.append(f"calendar.holidays doesn't cover through {gap.isoformat()}")
    for w in warnings:
        print(f"warning: {w}")
    print("config OK")
    return EXIT_OK


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="conductor.py", description="prometheus-collector release-train conductor")
    p.add_argument("--config", help="config.json path (default: next to this script)")
    sub = p.add_subparsers(dest="command", required=True)
    tick = sub.add_parser("tick", help="run one scheduled tick")
    tick.add_argument("--dry-run", action="store_true", help="read everything, change nothing, log what would happen")
    tick.add_argument("--now", help="simulated current time, ISO 8601 (needs --dry-run)")
    tick.add_argument("--force-step", help="skip a wait: " + ", ".join(FORCE_STEPS))
    tick.set_defaults(fn=cmd_tick)
    control = sub.add_parser("control", help="stop or resume the train right away")
    control.add_argument("--action", required=True, choices=("stop", "resume"))
    control.add_argument("--reason", default="", help="why the train is stopped (stop only)")
    control.add_argument("--cancel-pending", action="store_true",
                         help="stop only: also cancel the train's runs that are only waiting for an approval")
    control.add_argument("--dry-run", action="store_true")
    control.add_argument("--by", help="who asked (named in the email only; default BUILD_REQUESTEDFOR)")
    control.set_defaults(fn=cmd_control)
    cal = sub.add_parser("calendar", help="print the upcoming cycles")
    cal.add_argument("--from", dest="start", help="first target canary on or after this date (default today PT)")
    cal.add_argument("--count", type=int, default=6)
    cal.set_defaults(fn=cmd_calendar)
    val = sub.add_parser("validate-config", help="check config.json")
    val.set_defaults(fn=cmd_validate)
    return p


def main(argv: list | None = None, env: dict | None = None) -> int:
    env = dict(os.environ if env is None else env)
    try:
        args = parser().parse_args(argv)
    except SystemExit as exc:
        return EXIT_USAGE if exc.code else EXIT_OK
    log = make_logger()
    try:
        return args.fn(args, env, log)
    except UsageError as exc:
        log(f"ERROR: {exc}")
        logissue("error", "Usage or configuration error; see the log.")
        return EXIT_USAGE
    except Exception as exc:  # noqa: BLE001 - always end with a readable log line and a failing exit code
        log(f"ERROR: {type(exc).__name__}: {exc}\n{traceback.format_exc()}")
        logissue("error", f"The conductor failed with {type(exc).__name__}; see the log.")
        return EXIT_ERRORS


if __name__ == "__main__":
    sys.exit(main())
