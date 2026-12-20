#!/usr/bin/env python3
"""prometheus-collector release-train conductor: the engine the release-train agent runs.

  conductor.py [global options] tick [--force-step STEP]
      One engine tick over every open cycle: commands, stop state, cycles, approval emails (the agent's scheduled
      task). --force-step makes this tick skip that step's time gate.
  conductor.py [global options] claim-skill [--skill KIND --inputs FILE --base SHA]
      Claim the oldest skill request the cycles wait for and prepare its directory (the skill worker). With
      --dry-run, --skill, --inputs and --base prepare a synthetic request directory instead.
  conductor.py [global options] skill-result --id RQ --dir DIR
      A full tick that hands the request directory's outputs to the step waiting for them. With --dry-run it only
      validates the outputs.
  conductor.py [global options] lease-status
      The newest lease record and the heartbeat (read-only).
  conductor.py [global options] calendar [--from YYYY-MM-DD] [--count N]
      The upcoming cycles: prep, final reminder, cutoff, earliest release, target canary.
  conductor.py [global options] validate
      Check config.json and the skill names (offline).
  conductor.py [global options] test-email
      Send one test email through the email workflow (agent runtime).

Global options, before or after the command: --runtime agent|local (default agent), --config PATH, --json,
--dry-run, --now ISO8601 (with --dry-run only), --email-to ADDR[,ADDR], --wait-lock.

Runtimes: `agent` sends GitHub requests without credentials (the agent platform adds them) and gets Azure tokens
for the agent's managed identity; `local` reads GITHUB_TOKEN, uses the developer's own `az login`, and runs tick,
claim-skill and skill-result as dry runs only.

The human log goes to ~/release-train/logs/<time>-<command>-<run>.log and to stdout, or to stderr with --json, when
stdout carries exactly one JSON document. Exit codes: 0 done; 1 failed; 2 usage, configuration or validation errors.
"""
from __future__ import annotations

import argparse
import collections
import html
import json
import os
import re
import secrets
import sys
import time
import traceback
from datetime import date, datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from release_train import agentwork  # noqa: E402
from release_train import azcli  # noqa: E402
from release_train import config as config_mod  # noqa: E402
from release_train import lease as lease_mod  # noqa: E402
from release_train import state as state_mod  # noqa: E402
from release_train.ado import Ado  # noqa: E402
from release_train.github import GitHub  # noqa: E402
from release_train.guard import Guard, Stopped, StopUnknown  # noqa: E402
from release_train.machine import FORCE_STEPS, Train  # noqa: E402
from release_train.net import HttpError  # noqa: E402
from release_train.notifier import Notifier, subject  # noqa: E402
from release_train.safefly import SafeFly  # noqa: E402
from release_train.schedule import Calendar  # noqa: E402
from release_train.tz import UTC, fmt_date, fmt_pt, iso, pacific_date, parse_iso  # noqa: E402

EXIT_OK, EXIT_FAILED, EXIT_USAGE = 0, 1, 2
LOG_ROOT = None  # tests point this at a scratch directory; otherwise ~/release-train/logs
LOG_RETAIN_DAYS = 14
LOG_NAME = re.compile(r"^\d{8}T\d{6}Z-[a-z-]+-[0-9a-f]{8}\.log$")
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
SKILLS_DIR = os.path.join(REPO_ROOT, ".github", "skills")  # tests point this at a scratch directory
KEYS = ("schema", "command", "status", "dryRun", "runtime", "now", "run", "actions", "errors", "skillRequests",
        "stopped", "lease", "heartbeat", "nextMilestone", "log", "request", "calendar", "validation", "leaseStatus",
        "email")
LOCAL_DRY_RUN_ONLY = ("tick", "claim-skill", "skill-result")
EMAIL_COMMANDS = ("tick", "skill-result", "test-email")
ANONYMOUS_RATE_LIMIT = 60  # GitHub's hourly limit without credentials
_ADDRESS = re.compile(r"^[^@\s,;]+@[^@\s,;]+\.[^@\s,;]+$")
_BASE = re.compile(r"^[0-9a-f]{7,40}$")


class UsageError(Exception):
    """A command line the conductor won't run (exit 2)."""


class ConfigError(Exception):
    """config.json doesn't load or validate (exit 2)."""


class Failed(Exception):
    """The run ends with status failed; `where` and `cls` are its entry in the document's errors."""

    def __init__(self, where: str, cls: str):
        super().__init__(f"{where}: {cls}")
        self.where = where
        self.cls = cls


class Services:
    """What a run uses outside this process; tests replace them."""

    def __init__(self):
        self.login = azcli.login_identity  # (uami client id)
        self.token = azcli.access_token  # (resource) -> bearer token
        self.now = lambda: datetime.now(UTC)
        self.github = lambda cfg, token, guard, log, actor: GitHub(token, cfg["repo"]["owner"], cfg["repo"]["name"],
                                                                   guard, log, actor=actor)
        self.ado = lambda cfg, token, guard, log: Ado(cfg, token, guard, log)
        self.safefly = lambda cfg, token_fn, guard, log: SafeFly(cfg, token_fn, guard, log)
        self.post = None  # the email POST (None: Notifier's own, to email.logicAppUrl)
        self.fetch = None  # Train.fetch replacement (None: plain HTTPS GET)
        self.clone = None  # agentwork.prepare_dir's clone (None: git)
        self.apply_check = None  # skill-result --dry-run's patch check (None: git apply --check)
        self.lease_options: dict = {}  # extra Lease arguments (clock, sleep, jitter)


def _write(stream, text: str):
    try:
        stream.write(text)
    except UnicodeEncodeError:
        encoding = getattr(stream, "encoding", None) or "ascii"
        stream.write(text.encode(encoding, "replace").decode(encoding))
    try:
        stream.flush()
    except (AttributeError, OSError, ValueError):
        pass


def _prune_logs(root: str):
    cutoff = time.time() - LOG_RETAIN_DAYS * 86400
    for entry in os.scandir(root):
        try:
            if (LOG_NAME.match(entry.name) and entry.is_file(follow_symlinks=False)
                    and entry.stat(follow_symlinks=False).st_mtime < cutoff):
                os.remove(entry.path)
        except OSError:
            continue


def _action_word(desc: str) -> str:
    """The first word of a guard action ("comment on PR #1879" -> "comment"): an engine verb, never quoted text."""
    word = (str(desc).split() or [""])[0]
    return re.sub(r"[^A-Za-z0-9_.-]", "", word)[:40] or "other"


def _int_or_none(value) -> int | None:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def frontmatter_name(text: str) -> str | None:
    """The `name:` of a SKILL.md front matter block (between the leading `---` lines), or None."""
    lines = text.replace("\r\n", "\n").split("\n")
    if not lines or lines[0].strip() != "---":
        return None
    for line in lines[1:]:
        if line.strip() == "---":
            break
        m = re.match(r"^name:\s*(.*?)\s*$", line)
        if m:
            return m.group(1).strip("'\"") or None
    return None


def skill_names(skills_dir: str) -> dict | None:
    """{front matter name: folder} of every <skills_dir>/*/SKILL.md; None when the directory isn't there."""
    if not os.path.isdir(skills_dir):
        return None
    names: dict = {}
    for folder in sorted(os.listdir(skills_dir)):
        try:
            with open(os.path.join(skills_dir, folder, "SKILL.md"), encoding="utf-8-sig") as fh:
                name = frontmatter_name(fh.read())
        except (OSError, UnicodeDecodeError):
            continue
        if name:
            names.setdefault(name, folder)
    return names


def add_global_options(parser: argparse.ArgumentParser, suppress: bool):
    """The global options. Subparsers get them too, with SUPPRESS defaults, so an option given before the command
    keeps its value."""
    def default(value):
        return argparse.SUPPRESS if suppress else value

    parser.add_argument("--runtime", choices=("agent", "local"), default=default("agent"),
                        help="agent (default): credentials from the agent platform and its managed identity; "
                             "local: GITHUB_TOKEN and your own az login, dry runs only")
    parser.add_argument("--config", default=default(None), metavar="PATH",
                        help="config.json path (default: next to this script)")
    parser.add_argument("--json", action="store_true", default=default(False),
                        help="print one JSON document on stdout; the log goes to stderr and the log file")
    parser.add_argument("--dry-run", action="store_true", default=default(False),
                        help="read everything, change nothing, log what would happen")
    parser.add_argument("--now", default=default(None), metavar="ISO8601",
                        help="simulated current time (with --dry-run only)")
    parser.add_argument("--email-to", default=default(None), metavar="ADDR[,ADDR]",
                        help="send this run's emails to these addresses instead of email.to")
    parser.add_argument("--wait-lock", action="store_true", default=default(False),
                        help="when another run holds the lease, wait for it (up to lease.waitLockSeconds)")


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="conductor.py", description="prometheus-collector release-train conductor")
    add_global_options(p, suppress=False)
    sub = p.add_subparsers(dest="command", metavar="COMMAND")
    sub.required = True

    def command(name: str, text: str) -> argparse.ArgumentParser:
        sp = sub.add_parser(name, help=text, description=text)
        add_global_options(sp, suppress=True)
        return sp

    tick = command("tick", "one engine tick over every open cycle")
    tick.add_argument("--force-step", metavar="STEP",
                      help="this tick skips that step's time gate: " + ", ".join(FORCE_STEPS))
    claim = command("claim-skill", "claim the oldest skill request and prepare its directory")
    claim.add_argument("--skill", metavar="KIND", help="with --dry-run: a synthetic request of this kind")
    claim.add_argument("--inputs", metavar="FILE", help="with --dry-run: the synthetic request's inputs (JSON)")
    claim.add_argument("--base", metavar="SHA", help="with --dry-run: the synthetic request's base commit")
    result = command("skill-result", "hand a skill request's outputs to the step waiting for them")
    result.add_argument("--id", required=True, metavar="RQ", help="the skill request id")
    result.add_argument("--dir", required=True, metavar="DIR", help="the request directory")
    command("lease-status", "the newest lease record and the heartbeat (read-only)")
    cal = command("calendar", "the upcoming cycles")
    cal.add_argument("--from", dest="start", metavar="DATE",
                     help="first target canary on or after this date, YYYY-MM-DD (default: today, Pacific time)")
    cal.add_argument("--count", type=int, default=6, help="how many cycles (default 6)")
    command("validate", "check config.json and the skill names (offline)")
    command("test-email", "send one test email through the email workflow")
    return p


class Run:
    """One conductor invocation: runs the command and builds its document (every key, for every command)."""

    def __init__(self, args, env: dict, services: Services, stdout, stderr):
        self.args = args
        self.env = env
        self.services = services
        self.stdout = stdout
        self.command = args.command
        self.json = bool(args.json)
        self.dry_run = bool(args.dry_run)
        self.runtime = args.runtime
        self.run_id = secrets.token_hex(6)
        self.console = stderr if self.json else stdout
        self.email_to: list | None = None
        self.cfg: dict | None = None
        self.guard: Guard | None = None
        self.gh = None
        self.lease = None
        self._log_file = None
        self._sim_now: datetime | None = None
        self._tokens: dict = {}
        self._exit: int | None = None
        self.doc = dict.fromkeys(KEYS)
        self.doc.update(schema=1, command=self.command, status="ok", dryRun=self.dry_run, runtime=self.runtime,
                        run=self.run_id, actions={}, errors=[])

    # --- log ----------------------------------------------------------------------------------
    def log(self, msg):
        stamp = datetime.now(UTC).strftime("%H:%M:%S")
        self._emit("".join(f"{stamp} {line}\n" for line in str(msg).splitlines() or [""]))

    def plain(self, text: str):
        """Output for people (calendar), without timestamps."""
        self._emit(text + "\n")

    def _emit(self, text: str, console: bool = True):
        if console:
            _write(self.console, text)
        if self._log_file is not None:
            try:
                self._log_file.write(text)
                self._log_file.flush()
            except (OSError, ValueError):
                pass

    def _open_log(self):
        root = LOG_ROOT or os.path.expanduser(os.path.join("~", "release-train", "logs"))
        name = f"{datetime.now(UTC):%Y%m%dT%H%M%SZ}-{self.command}-{self.run_id[:8]}.log"
        path = os.path.abspath(os.path.join(root, name))
        try:
            os.makedirs(root, exist_ok=True)
            _prune_logs(root)
            self._log_file = open(path, "a", encoding="utf-8")
        except OSError as exc:
            self.log(f"WARN: can't write a log file in {root} ({type(exc).__name__}); logging to the console only")
            return
        self.doc["log"] = path

    # --- the run ------------------------------------------------------------------------------
    def run(self) -> int:
        self._open_log()
        self.log(f"conductor {self.command}: run {self.run_id}, runtime {self.runtime}"
                 + (", dry run" if self.dry_run else ""))
        try:
            try:
                self._usage()
                getattr(self, "cmd_" + self.command.replace("-", "_"))()
            finally:
                if self.lease is not None:
                    self.lease.release()
        except UsageError as exc:
            self._fail("usage", "UsageError", f"usage: {exc}", EXIT_USAGE)
        except ConfigError as exc:
            self._fail("config", "ConfigError", str(exc), EXIT_USAGE)
        except Failed as exc:
            self._fail(exc.where, exc.cls, f"{self.command} failed ({exc.where}: {exc.cls})", EXIT_FAILED)
        except Exception as exc:  # noqa: BLE001 - every run ends with its document and an exit code
            self._emit(traceback.format_exc(), console=False)
            self._fail("conductor", type(exc).__name__, f"{type(exc).__name__}: {exc}", EXIT_FAILED)
        self._check_halt()
        return self._finish()

    def _usage(self):
        """Checks that need no configuration: --now, the runtime, --email-to."""
        a = self.args
        if a.now is not None:
            if not self.dry_run:
                raise UsageError("--now simulates the time and needs --dry-run")
            try:
                self._sim_now = parse_iso(a.now)
            except ValueError:
                self._sim_now = None
            if self._sim_now is None:
                raise UsageError(f"--now must be an ISO 8601 time such as 2027-01-05T14:00:00Z, not {a.now!r}")
        if self.runtime == "local":
            if self.command == "test-email":
                raise UsageError("test-email runs in the agent runtime only")
            if self.command in LOCAL_DRY_RUN_ONLY and not self.dry_run:
                raise UsageError(f"{self.command} needs --dry-run in the local runtime")
        if self.command in EMAIL_COMMANDS and a.email_to is not None:
            to = [addr.strip() for addr in a.email_to.split(",") if addr.strip()]
            if not to or not all(_ADDRESS.match(addr) for addr in to):
                raise UsageError("--email-to needs one or more email addresses, separated by commas")
            self.email_to = to

    def _fail(self, where: str, cls: str, message: str, code: int):
        self.log(f"ERROR: {message}")
        self._error(where, cls)
        self.doc["status"] = "failed"
        self._exit = code

    def _error(self, where: str, cls: str):
        entry = {"where": where, "class": cls}
        if entry not in self.doc["errors"]:
            self.doc["errors"].append(entry)

    def _check_halt(self):
        """A run that lost the lease or wrote as another GitHub account fails, and its heartbeat isn't reported."""
        halts = []
        if self.lease is not None and getattr(self.lease, "lost", False):
            halts.append(("lease", "LeaseLost"))
        if self.gh is not None and getattr(self.gh, "actor_mismatch", False):
            halts.append(("github", "ActorMismatch"))
        for where, cls in halts:
            self.log(f"ERROR: {cls}: this run wrote nothing more after it")
            self._error(where, cls)
        if halts:
            self.doc["status"] = "failed"
            self.doc["heartbeat"] = None

    def _finish(self) -> int:
        if self.guard is not None:
            self.doc["actions"] = dict(sorted(collections.Counter(_action_word(a) for a in self.guard.actions).items()))
        if self.lease is not None:
            self.doc["lease"] = {"held": bool(self.lease.held), "epoch": self.lease.epoch,
                                 "released": bool(self.lease.released)}
        status = self.doc["status"]
        code = self._exit if self._exit is not None else (EXIT_FAILED if status == "failed" else EXIT_OK)
        self.log(f"{self.command} {status}: {sum(self.doc['actions'].values())} action(s), "
                 f"{len(self.doc['errors'])} error(s), exit {code}")
        if self.json:
            _write(self.stdout, json.dumps(self.doc) + "\n")
        if self._log_file is not None:
            try:
                self._log_file.close()
            except OSError:
                pass
            self._log_file = None
        return code

    # --- shared steps -------------------------------------------------------------------------
    def now(self) -> datetime:
        when = self._sim_now or self.services.now()
        if self.doc["now"] is None:
            self.doc["now"] = iso(when)
        return when

    def clock(self) -> datetime:
        """The current time (--now's, in a simulation) for the checks made right before a write; now() is the time
        the command's checks start from."""
        return self._sim_now or self.services.now()

    def _load_config(self) -> dict:
        path = os.path.expanduser(self.args.config) if self.args.config else None
        try:
            cfg = config_mod.load(path)
        except (OSError, ValueError) as exc:
            raise ConfigError(f"can't read the configuration: {exc}") from exc
        try:
            errors = config_mod.validate(cfg)
        except Exception as exc:  # noqa: BLE001 - a structure validate() doesn't expect
            errors = [f"unexpected structure ({type(exc).__name__}: {exc})"]
        if errors:
            raise ConfigError("invalid configuration: " + "; ".join(errors))
        if self.email_to is not None:
            cfg["email"]["to"] = self.email_to
            cfg["email"]["overridden"] = True
            self.log(f"emails go to {', '.join(self.email_to)} (--email-to)")
        self.cfg = cfg
        return cfg

    def _github_token(self, required: bool) -> str | None:
        """None in the agent runtime (the platform adds the credentials); GITHUB_TOKEN in the local runtime."""
        if self.runtime == "agent":
            return None
        token = (self.env.get("GITHUB_TOKEN") or "").strip()
        if required and not token:
            raise UsageError(f"set GITHUB_TOKEN: {self.command} reads GitHub, and the local runtime needs a token")
        return token or None

    def _need_email_url(self):
        if not self.cfg["email"].get("logicAppUrl"):
            raise UsageError(f"email.logicAppUrl is null in the configuration: a live {self.command} can't send "
                             "email (failures, approval waits)")

    def _login(self):
        """az login with the agent's managed identity (agent runtime; the local runtime uses your own login)."""
        if self.runtime != "agent":
            return
        try:
            self.services.login(self.cfg["agent"]["uamiClientId"])
        except Exception as exc:  # noqa: BLE001 - az missing, timed out or refused
            self.log(f"ERROR: az login with the managed identity failed: {type(exc).__name__}: {exc}")
            raise Failed("login", "AzLoginFailed") from exc

    def _token(self, resource: str) -> str:
        if resource not in self._tokens:
            self._tokens[resource] = self.services.token(resource)
        return self._tokens[resource]

    def _email_token(self) -> str:
        return self.services.token(self.cfg["email"]["tokenResource"])

    def _github(self, token: str | None):
        limits = self.cfg.get("limits") or {}
        self.guard = Guard(self.dry_run, self.log, recheck_seconds=float(limits.get("stopRecheckSeconds", 20)))
        self.gh = self.services.github(self.cfg, token, self.guard, self.log, self.cfg["agent"]["githubActor"])

    def _preflight(self, write: bool):
        """GitHub must answer this run as an authenticated caller (the platform adds credentials only to this
        repository's API) and, for a live run, with write access to issues. Uncounted probes, outside the guard."""
        try:
            status, _, headers = self.gh.rest_raw("GET", "")
        except HttpError as exc:
            self.log(f"ERROR: GitHub preflight: {exc}")
            raise Failed("preflight", "HttpError") from exc
        limit = _int_or_none(headers.get("x-ratelimit-limit"))
        if status >= 500:
            self.log(f"ERROR: GitHub preflight: reading the repository returned HTTP {status}")
            raise Failed("preflight", "HttpError")
        if limit is None or limit <= ANONYMOUS_RATE_LIMIT:
            self.log(f"ERROR: GitHub preflight: the repository read was anonymous (HTTP {status}, rate limit {limit}); "
                     "GitHub credentials aren't reaching the API")
            raise Failed("preflight", "GitHubUnauthenticated")
        if status != 200:
            self.log(f"ERROR: GitHub preflight: reading the repository returned HTTP {status}")
            raise Failed("preflight", "HttpError")
        if not write:
            return
        try:
            status, _, _ = self.gh.rest_raw("POST", "/issues", {})
        except HttpError as exc:
            self.log(f"ERROR: GitHub preflight: {exc}")
            raise Failed("preflight", "HttpError") from exc
        if status == 422:  # the empty issue is refused as invalid: the caller may create issues
            return
        if status >= 500:
            self.log(f"ERROR: GitHub preflight: the write probe returned HTTP {status}")
            raise Failed("preflight", "HttpError")
        self.log(f"ERROR: GitHub preflight: the write probe returned HTTP {status}, not 422: no write access")
        raise Failed("preflight", "GitHubNoWriteAccess")

    def _acquire(self) -> bool:
        """Take the lease (a dry run only reads it). False, with status locked, when another run holds it."""
        cfg = self.cfg
        self.lease = lease_mod.Lease.from_config(self.gh.rest_raw, cfg["lease"], holder=self.command, run=self.run_id,
                                                 dry_run=self.dry_run, log=self.log, **self.services.lease_options)
        self.guard.lease_check = self.lease.ensure
        wait = float(cfg["lease"].get("waitLockSeconds") or 0) if self.args.wait_lock else 0
        try:
            got = self.lease.acquire(wait)
        except HttpError as exc:
            self.log(f"ERROR: can't read the lease: {exc}")
            raise Failed("lease", "HttpError") from exc
        if not got:
            self.log("another run holds the lease" + (f" (waited up to {wait:.0f} s)" if wait else ""))
            self.doc["status"] = "locked"
        return got

    def _train(self, now: datetime, injected: dict | None = None, force_step: str | None = None) -> Train:
        cfg = self.cfg
        ado = self.services.ado(cfg, lambda: self._token(azcli.ADO_RESOURCE), self.guard, self.log)
        safefly = None
        if config_mod.safefly_ready(cfg):
            safefly_resource = cfg["safefly"]["tokenResource"]
            safefly = self.services.safefly(cfg, lambda: self._token(safefly_resource), self.guard, self.log)
        feed = (cfg.get("memdsd") or {}).get("feedTokenResource") or azcli.ADO_RESOURCE
        train = Train(cfg, self.gh, ado, self.guard, now, self.log, safefly=safefly, post=self.services.post,
                      feed_headers=lambda: {"Authorization": f"Bearer {self._token(feed)}"}, force_step=force_step,
                      token_fn=self._email_token, injected=injected, lease=self.lease, clock=self.clock)
        if self.services.fetch is not None:
            train.fetch = self.services.fetch
        return train

    def _run_train(self, train: Train) -> bool:
        """One tick; fills errors, skillRequests, stopped and nextMilestone. False when the tick itself crashed."""
        crashed = False
        try:
            train.tick()
        except Exception as exc:  # noqa: BLE001 - reported as the conductor's error, with the cycles' errors
            crashed = True
            if not train.halted:
                self._emit(traceback.format_exc(), console=False)
                self.log(f"ERROR: the tick failed: {type(exc).__name__}: {exc}")
                train.errors.append({"where": "conductor", "class": type(exc).__name__})
        for entry in train.errors:
            self._error(entry["where"], entry["class"])
        self.doc["skillRequests"] = train.skill_requests()
        self.doc["stopped"] = bool(train.gstate.get("stopped"))
        self.doc["nextMilestone"] = train.next_milestone()
        return not crashed

    def _heartbeat(self, train: Train, crashed: bool):
        """The heartbeat of a live tick or skill-result that holds the lease (lastTick, lastError, stopped)."""
        if self.dry_run:
            self.doc["heartbeat"] = lease_mod.write_heartbeat(self.gh.rest_raw, {}, dry_run=True)
            return
        lease = self.lease
        if crashed or train.halted or lease is None or not lease.held:
            return
        if getattr(train, "control_unsaved", False):
            # The watchdog emails once the heartbeat is 2 hours old: the error record that would email never got saved.
            self.log("WARN: the control state wasn't saved, so no heartbeat is written")
            self.doc["heartbeat"] = "skipped"
            return
        try:
            lease.ensure()
        except Stopped:
            return  # the lease is lost: _check_halt reports it
        payload = {"schema": 1,
                   "lastTick": {"at": iso(lease.now()), "run": self.run_id, "command": self.command,
                                "status": self.doc["status"],
                                "errors": sorted({e["class"] for e in self.doc["errors"]})},
                   "lastError": train.last_error(), "stopped": bool(train.gstate.get("stopped"))}
        try:
            self.doc["heartbeat"] = lease_mod.write_heartbeat(self.gh.rest_raw, payload, dry_run=False)
        except Exception as exc:  # noqa: BLE001 - the watchdog notices a heartbeat that stops moving
            self.log(f"WARN: can't write the heartbeat: {type(exc).__name__}: {exc}")
            self.doc["heartbeat"] = "failed"

    def _prune_requests(self):
        root = agentwork.requests_root(self.cfg)
        try:
            count = agentwork.prune(root, float(self.cfg["agentwork"].get("retainDays", 7)))
        except OSError as exc:
            self.log(f"WARN: can't prune old request directories in {root}: {exc}")
            return
        if count:
            self.log(f"pruned {count} old request director{'y' if count == 1 else 'ies'} in {root}")

    # --- commands -----------------------------------------------------------------------------
    def cmd_tick(self):
        step = (self.args.force_step or "").strip().upper() or None
        if step and step not in FORCE_STEPS:
            raise UsageError(f"--force-step must be one of {', '.join(FORCE_STEPS)}")
        token = self._github_token(required=True)
        self._load_config()
        if not self.dry_run:
            self._need_email_url()
        now = self.now()
        self.log(f"tick at {fmt_pt(now)}{' (dry run)' if self.dry_run else ''}"
                 + (f", force step {step}" if step else ""))
        self._login()
        self._github(token)
        self._preflight(write=not self.dry_run)
        if not self._acquire():
            return
        train = self._train(now, force_step=step)
        ok = self._run_train(train)
        self.doc["status"] = ("failed" if self.doc["errors"] or train.halted
                              else "stopped" if self.doc["stopped"] else "ok")
        self._heartbeat(train, crashed=not ok)

    def cmd_skill_result(self):
        rid = (self.args.id or "").strip()
        if not agentwork.ID_RE.match(rid):
            raise UsageError("--id must be a skill request id: rq- and 8 hex characters")
        directory = os.path.abspath(os.path.expanduser(self.args.dir))
        if self.dry_run:
            self._load_config()
            self.now()
            return self._check_result(rid, directory)
        token = self._github_token(required=True)
        self._load_config()
        self._need_email_url()
        self.doc["request"] = {"id": rid, "consumed": False, "outcome": None}
        try:
            agentwork.read_request(directory, rid)
        except agentwork.ResultDirError as exc:
            self.log(f"ERROR: {directory} isn't the directory of {rid}: {exc}")
            raise Failed("skill-result", "ResultDirError") from exc
        now = self.now()
        self.log(f"skill-result {rid} from {directory} at {fmt_pt(now)}")
        self._login()
        self._github(token)
        self._preflight(write=True)
        if not self._acquire():
            return
        train = self._train(now, injected={rid: directory})
        ok = self._run_train(train)
        consumed = train.agentwork.consumed
        self.doc["request"] = {"id": rid, "consumed": rid in consumed, "outcome": consumed.get(rid)}
        if rid in consumed:
            self.log(f"skill request {rid}: outputs used ({consumed[rid]})")
        else:
            self.log(f"skill request {rid}: no step used these outputs (unknown, done, expired, or the cycle moved on)")
        self.doc["status"] = ("failed" if self.doc["errors"] or train.halted
                              else "ok" if rid in consumed
                              else "stopped" if self.doc["stopped"] else "stale")
        self._heartbeat(train, crashed=not ok)

    def _check_result(self, rid: str, directory: str):
        """skill-result --dry-run: validate the outputs only (no lease, no state, no tick)."""
        self.doc["request"] = {"id": rid, "outcome": None, "problems": None}
        try:
            res = agentwork.check_result(self.cfg, rid, directory, self.services.apply_check)
        except agentwork.ResultDirError as exc:
            self.log(f"ERROR: {directory} isn't the directory of {rid}: {exc}")
            raise Failed("skill-result", "ResultDirError") from exc
        for problem in res["problems"]:
            self.log(f"problem: {problem}")
        self.log(f"skill request {rid} ({res['kind']}): outcome {res['outcome']}, {len(res['problems'])} problem(s)")
        self.doc["request"] = {"id": rid, "outcome": res["outcome"], "problems": len(res["problems"])}
        self.doc["status"] = "failed" if res["problems"] else "ok"

    def cmd_claim_skill(self):
        a = self.args
        synthetic = (a.skill, a.inputs, a.base)
        if any(v is not None for v in synthetic):
            if not all(v is not None for v in synthetic):
                raise UsageError("--skill, --inputs and --base go together")
            if not self.dry_run:
                raise UsageError("--skill, --inputs and --base need --dry-run")
            self._load_config()
            self._prune_requests()
            return self._claim_synthetic()
        token = self._github_token(required=True)
        self._load_config()
        self._prune_requests()
        now = self.now()
        if not self.dry_run:
            self._login()
        self._github(token)
        self._preflight(write=not self.dry_run)
        train = Train(self.cfg, self.gh, None, self.guard, now, self.log)
        cycles = train.peek()
        states = {cid: st for cid, (_, st) in cycles.items()}
        self._skill_summary(states)
        self.doc["stopped"] = bool(train.gstate.get("stopped"))
        picked = agentwork.pick(states, now)
        if picked is None:
            self.log("no skill request to claim")
            self.doc["status"] = "none"
            return
        if not self.doc["stopped"]:
            try:
                reason = train.stop_reason()
            except StopUnknown as exc:
                self.log(f"ERROR: {exc}")
                raise Failed("claim-skill", "StopUnknown") from exc
            if reason:
                self.log(f"the train is stopping: {reason}")
                self.doc["stopped"] = True
        if self.doc["stopped"]:
            self.log("the train is stopped: no skill request is claimed")
            self.doc["status"] = "stopped"
            return
        cid, rid, rec = picked
        attempt = int(rec.get("attempts") or 0) + 1
        req = {"id": rid, "kind": rec["kind"], "skill": rec["skill"], "attempt": attempt, "deadline": rec["deadline"]}
        issue = cycles[cid][0]
        if self.dry_run:
            self.guard.permit(f"claim skill request {rid} ({rec['kind']}, attempt {attempt}) on #{issue['number']}",
                              bypass=True)
            self.doc["status"] = "claimed"
            self.doc["request"] = req
            return
        try:
            prepared = agentwork.prepare_dir(self.cfg, agentwork.requests_root(self.cfg), rid, rec, attempt, cid,
                                             clone=self.services.clone)
        except FileExistsError:
            self.log(f"another worker is preparing {rid} attempt {attempt}: nothing claimed")
            self.doc["status"] = "locked"
            return
        except agentwork.CloneError as exc:
            self.log(f"ERROR: can't prepare the directory of {rid}: {exc}")
            raise Failed("claim-skill", "CloneError") from exc
        claimed = False
        try:
            claimed = self._claim(states, cid, int(issue["number"]), rid, attempt, req, prepared)
        finally:
            if not claimed:
                agentwork.remove_dir(prepared["dir"])

    def _claim(self, states: dict, cid: str, number: int, rid: str, attempt: int, req: dict, prepared: dict) -> bool:
        """Under the lease: re-read the cycle's state, check the request is still claimable, and claim it."""
        if not self._acquire():
            return False
        try:
            now = self.services.now()
            fresh = self.gh.get_issue(number)
            body = (fresh or {}).get("body") or ""
            st = state_mod.extract(body)
            rec = (st.get("requests") or {}).get(rid) if isinstance(st, dict) else None
            if (not isinstance(rec, dict) or st.get("cycle") != cid or not agentwork.claimable(rec, now)
                    or not agentwork.wanted(st, rid) or int(rec.get("attempts") or 0) != attempt - 1):
                self.log(f"skill request {rid} changed before it could be claimed: nothing claimed")
                self.doc["status"] = "none"
                return False
            until = now + timedelta(minutes=float(self.cfg["agentwork"]["claimMinutes"]))
            rec.update(attempts=attempt, status="claimed",
                       claim={"run": self.run_id, "attempt": attempt, "at": iso(now), "until": iso(until)})
            limit = int((self.cfg.get("limits") or {}).get("issueBodyMaxChars", 65000))
            self.gh.mutate("PATCH", self.gh.rp(f"/issues/{number}"),
                           {"body": state_mod.render(state_mod.visible(body), st, limit)},
                           f"claim skill request {rid} (attempt {attempt}) on #{number}")
        except StopUnknown as exc:
            self.log(f"ERROR: {exc}")
            raise Failed("claim-skill", "StopUnknown") from exc
        except Stopped as exc:
            if (self.lease is not None and self.lease.lost) or self.gh.actor_mismatch:
                return False  # _check_halt reports it
            self.log(f"the train stopped before the claim: {exc}")
            self.doc["status"] = "stopped"
            self.doc["stopped"] = True
            return False
        except HttpError as exc:
            self.log(f"ERROR: can't claim {rid}: {exc}")
            raise Failed("claim-skill", "HttpError") from exc
        self.log(f"claimed skill request {rid} ({req['kind']}, attempt {attempt}) until {iso(until)}: "
                 f"{prepared['dir']}")
        states[cid] = st
        self._skill_summary(states)
        self.doc["status"] = "claimed"
        self.doc["request"] = dict(req, **prepared)
        return True

    def _skill_summary(self, states: dict):
        self.doc["skillRequests"] = agentwork.summary(
            st for st in states.values() if (st.get("phase") or "PREP") not in state_mod.TERMINAL)

    def _claim_synthetic(self):
        """claim-skill --dry-run --skill KIND --inputs FILE --base SHA: a request directory with no request behind
        it, for shadow runs and skill tests."""
        a, cfg = self.args, self.cfg
        kind = a.skill.strip()
        if kind not in cfg["skills"]:
            raise UsageError(f"--skill must be one of {', '.join(sorted(cfg['skills']))}")
        base = a.base.strip().lower()
        if not _BASE.match(base):
            raise UsageError("--base must be a commit SHA (7 to 40 hex characters)")
        try:
            with open(os.path.expanduser(a.inputs), encoding="utf-8-sig") as fh:
                inputs = json.load(fh)
        except (OSError, ValueError) as exc:
            raise UsageError(f"--inputs: can't read {a.inputs}: {exc}") from exc
        if not isinstance(inputs, dict):
            raise UsageError("--inputs must hold a JSON object")
        now = self.now()
        rid = "rq-dry" + secrets.token_hex(3)
        hours = float(cfg["agentwork"]["deadlineHours"][kind])
        rec = {"kind": kind, "skill": cfg["skills"][kind], "inputs": inputs, "baseSha": base,
               "deadline": iso(now + timedelta(hours=hours))}
        try:
            prepared = agentwork.prepare_dir(cfg, agentwork.requests_root(cfg), rid, rec, 1, None,
                                             clone=self.services.clone)
        except agentwork.CloneError as exc:
            self.log(f"ERROR: can't prepare the directory of {rid}: {exc}")
            raise Failed("claim-skill", "CloneError") from exc
        self.log(f"synthetic skill request {rid} ({kind}): {prepared['dir']}")
        self.doc["status"] = "claimed"
        self.doc["request"] = {"id": rid, "kind": kind, "skill": rec["skill"], "attempt": 1,
                               "deadline": rec["deadline"], **prepared}

    def cmd_lease_status(self):
        token = self._github_token(required=False)
        self._load_config()
        self.now()
        self._github(token)
        lease = lease_mod.Lease.from_config(self.gh.rest_raw, self.cfg["lease"], holder=self.command, run=self.run_id,
                                            dry_run=True, log=self.log, **self.services.lease_options)
        try:
            status = lease.status()
            heartbeat = lease_mod.read_heartbeat(self.gh.rest_raw)
        except HttpError as exc:
            self.log(f"ERROR: can't read the lease or the heartbeat: {exc}")
            raise Failed("lease-status", "HttpError") from exc
        self.doc["leaseStatus"] = {"lease": status, "heartbeat": heartbeat}
        if status.get("top"):
            self.log(f"lease epoch {status['top']}: {status.get('holder')} run {status.get('run')}, acquired "
                     f"{status.get('acquiredAt')}, expires {status.get('expiresAt')}"
                     + (" (expired)" if status.get("expired") else " (held)"))
        else:
            self.log("no lease has been taken")
        tick = (heartbeat or {}).get("lastTick") or {}
        if heartbeat is None:
            self.log("no heartbeat")
        else:
            self.log(f"heartbeat: {tick.get('command')} {tick.get('status')} at {tick.get('at')} "
                     f"(run {tick.get('run')}), stopped {heartbeat.get('stopped')}")

    def cmd_calendar(self):
        a = self.args
        if a.count < 1:
            raise UsageError("--count must be at least 1")
        start = None
        if a.start is not None:
            try:
                start = date.fromisoformat(a.start.strip())
            except ValueError as exc:
                raise UsageError(f"--from must be a date, YYYY-MM-DD: {a.start!r}") from exc
        self._load_config()
        now = self.now()
        cal = Calendar(self.cfg["calendar"])
        cycles, warnings = [], []
        for cyc in cal.upcoming(start or pacific_date(now), a.count):
            cycles.append({"cycle": cyc.id, "shiftDays": cyc.shift_days, "prep": iso(cyc.prep),
                           "finalReminder": iso(cyc.final_reminder), "cutoff": iso(cyc.cutoff),
                           "releaseEarliest": iso(cyc.release_target), "canary": cyc.canary_date.isoformat()})
            shifted = f" (holiday shift: {cyc.shift_days} day(s) earlier)" if cyc.shift_days else ""
            self.plain(f"cycle {cyc.id}{shifted}")
            for name, when in (("prep", cyc.prep), ("final reminder + freeze", cyc.final_reminder),
                               ("cutoff + version bump PR", cyc.cutoff),
                               ("release 978 queued (earliest)", cyc.release_target)):
                self.plain(f"  {name:31} {fmt_pt(when)}")
            self.plain(f"  {'target canary':31} {fmt_date(cyc.canary_date)}")
        gap = cal.holiday_coverage_gap(now)
        if gap:
            warnings.append(f"calendar.holidays doesn't cover through {gap.isoformat()}; extend the list and "
                            "holidaysCoverThrough")
        for w in warnings:
            self.plain(f"warning: {w}")
        self.doc["calendar"] = {"cycles": cycles, "warnings": warnings}

    def cmd_validate(self):
        errors: list = []
        warnings: list = []
        self.doc["validation"] = {"errors": errors, "warnings": warnings}
        path = os.path.expanduser(self.args.config) if self.args.config else None
        cfg = None
        try:
            cfg = config_mod.load(path)
        except (OSError, ValueError) as exc:
            errors.append(f"the configuration can't be read: {exc}")
        if cfg is not None:
            try:
                errors.extend(config_mod.validate(cfg))
            except Exception as exc:  # noqa: BLE001 - a structure validate() doesn't expect
                errors.append(f"the configuration has an unexpected structure ({type(exc).__name__}: {exc})")
        if cfg is not None and not errors:
            names = skill_names(SKILLS_DIR)
            if names is None:
                warnings.append(f"{SKILLS_DIR} isn't there: the skill names aren't checked")
            else:
                for kind, name in sorted(cfg["skills"].items()):
                    if name not in names:
                        errors.append(f"skills.{kind} is {name!r}, but no .github/skills/*/SKILL.md has that name in "
                                      "its front matter")
            if not config_mod.safefly_ready(cfg):
                warnings.append("SafeFly drafting is off: set safefly.enabled and the safefly.franchiseId, serviceId "
                                "and changeTypeId GUIDs to turn it on")
            if not cfg["safefly"].get("submit", False):
                warnings.append("SafeFly requests are drafted, not submitted (safefly.submit is false)")
            if not cfg["email"].get("logicAppUrl"):
                warnings.append("email.logicAppUrl is null: live tick, skill-result and test-email runs are usage "
                                "errors until it is set")
            gap = Calendar(cfg["calendar"]).holiday_coverage_gap(self.now())
            if gap:
                warnings.append(f"calendar.holidays doesn't cover through {gap.isoformat()}; extend the list and "
                                "holidaysCoverThrough")
        for e in errors:
            self.log(f"error: {e}")
        for w in warnings:
            self.log(f"warning: {w}")
        if errors:
            self.doc["status"] = "failed"
            self._exit = EXIT_USAGE
        else:
            self.log("configuration OK")

    def cmd_test_email(self):
        self._load_config()
        cfg = self.cfg
        if not self.dry_run:
            self._need_email_url()
        now = self.now()
        if not self.dry_run:
            self._login()
        self.guard = Guard(self.dry_run, self.log)
        notifier = Notifier(cfg, self.guard, {}, now, self.log, post=self.services.post, token_fn=self._email_token)
        subj = subject(None, "TEST", "email delivery")
        body = (f"<p>This is a delivery test from the prometheus-collector release train (run {self.run_id}, "
                f"{html.escape(fmt_pt(now))}). No action is needed.</p>")
        self.doc["email"] = {"to": list(notifier.to), "subject": subj, "sent": False}
        if not self.guard.permit(f"email '{subj}' to {', '.join(notifier.to)}", bypass=True):
            self.log(f"DRY-RUN: the email body would be: {body}")
            return
        try:
            notifier.post({"to": ";".join(notifier.to), "subject": subj, "htmlBody": body, "importance": "Normal"})
        except Exception as exc:  # noqa: BLE001 - reported by class; the message stays in the log
            self.log(f"ERROR: the test email wasn't sent: {type(exc).__name__}: {exc}")
            raise Failed("test-email", type(exc).__name__) from exc
        self.doc["email"]["sent"] = True
        self.log(f"test email sent to {', '.join(notifier.to)}")


def main(argv: list | None = None, env: dict | None = None, services: Services | None = None, stdout=None,
         stderr=None) -> int:
    env = dict(os.environ if env is None else env)
    try:
        args = parser().parse_args(argv)
    except SystemExit as exc:
        return EXIT_USAGE if exc.code else EXIT_OK
    return Run(args, env, services or Services(), stdout or sys.stdout, stderr or sys.stderr).run()


if __name__ == "__main__":
    sys.exit(main())
