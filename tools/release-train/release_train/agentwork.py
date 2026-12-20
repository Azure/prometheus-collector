"""Skill requests: how a tick asks the agent for a skill run, and how the skill's outputs come back.

A tick never runs a skill. A cycle step calls `AgentWork.request()`, which records a pending request in the cycle's
state (`st["requests"][id]`). The agent's worker runs `conductor.py claim-skill`, which claims the oldest request the
cycles still wait for and prepares its directory (`prepare_dir`); the worker runs the skill there and hands the files
it left in `out/` back with `conductor.py skill-result`, a full tick in which the step's `result()` call consumes
them. A claim that runs out returns the request to pending; a request out of attempts or past its deadline expires
with a NOT_READY verdict, so the step's usual skill-failure email goes out.
"""
from __future__ import annotations

import copy
import json
import os
import re
import secrets
import shlex
import shutil
import stat
import subprocess
import sys
import time
from datetime import datetime, timedelta

from . import skills as skills_mod
from . import verdict as verdict_mod
from .tz import iso, parse_iso

REQUESTS_ROOT = None  # tests point this at a scratch directory; otherwise config.json "agentwork.requestsRoot"
OUTPUT_FILES = ("verdict.json", "changes.patch", "pr-title.txt", "pr-body.md")
MAX_FILE_BYTES = 1024 * 1024
MAX_TITLE_CHARS = 256
MAX_BODY_CHARS = 60000
CLONE_TIMEOUT = 600
OPEN = ("pending", "claimed")
ID_RE = re.compile(r"^rq-(?:[0-9a-f]{8}|dry[0-9a-f]{6})$")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
# Where each kind's call site reads its request: the cycle phases and the cycle-state slot holding its id.
CALL_SITES = {
    "memdsd": (("PREP", "PREGATE"), "memdsd"),
    "bump": (("BUMP_SKILL",), "bump"),
    "devValidation": (("VALIDATE_DEV",), "devValidation"),
    "prodValidation": (("VALIDATE_PROD",), "prodValidation"),
}


class ResultDirError(ValueError):
    """The directory given to skill-result isn't a request directory for that request."""


class CloneError(RuntimeError):
    """The repository couldn't be cloned into a request directory."""


def requests_root(cfg: dict) -> str:
    return REQUESTS_ROOT or os.path.expanduser((cfg.get("agentwork") or {}).get("requestsRoot")
                                               or "~/release-train/requests")


def _ts(value) -> datetime | None:
    try:
        return parse_iso(value)
    except (TypeError, ValueError):
        return None


def _int(value, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def wanted(st: dict, rid: str) -> bool:
    """True while the request's call site still waits for it: the cycle is in the step that reads it, the step's slot
    names it, and the step hasn't used a result yet. Nothing else ever reads a request's outputs."""
    rec = (st.get("requests") or {}).get(rid)
    if not isinstance(rec, dict):
        return False
    kind = rec.get("kind")
    phases, slot_name = CALL_SITES.get(kind, ((), None))
    if (st.get("phase") or "PREP") not in phases:
        return False
    slot = st.get(slot_name)
    if not isinstance(slot, dict) or slot.get("requestId") != rid:
        return False
    if kind == "memdsd":
        return slot.get("status") == "pending"
    if kind == "bump":
        return not slot.get("failed")
    return slot.get("doneRequestId") != rid and not slot.get("override")


def claimable(rec: dict, now: datetime) -> bool:
    """Pending, or claimed with an expired claim; attempts left and before the deadline."""
    if not isinstance(rec, dict):
        return False
    status = rec.get("status")
    if status == "claimed":
        until = _ts((rec.get("claim") or {}).get("until"))
        if until is not None and until > now:
            return False
    elif status != "pending":
        return False
    deadline = _ts(rec.get("deadline"))
    return (deadline is not None and now < deadline
            and _int(rec.get("attempts")) < _int(rec.get("maxAttempts"), 1))


def pick(states: dict, now: datetime):
    """(cycle id, request id, record) of the oldest request a worker may claim, or None."""
    best = None
    for cid, st in sorted(states.items()):
        if not isinstance(st, dict):
            continue
        for rid, rec in sorted((st.get("requests") or {}).items()):
            if (not ID_RE.match(str(rid)) or not claimable(rec, now) or not wanted(st, rid)
                    or not SHA_RE.match(str(rec.get("baseSha") or ""))):
                continue
            key = (str(rec.get("requestedAt") or ""), rid)
            if best is None or key < best[0]:
                best = (key, cid, rid, rec)
    return best[1:] if best else None


def summary(states) -> dict:
    """Pending and claimed requests across the given cycle states (the JSON document's skillRequests)."""
    found = []
    for st in states:
        for rid, rec in ((st or {}).get("requests") or {}).items():
            if isinstance(rec, dict) and rec.get("status") in OPEN:
                found.append((str(rec.get("requestedAt") or ""), rid, rec["status"]))
    found.sort()
    return {"pending": sum(1 for f in found if f[2] == "pending"),
            "claimed": sum(1 for f in found if f[2] == "claimed"),
            "ids": [f[1] for f in found]}


class AgentWork:
    """The engine side of skill requests for one conductor run.

    `injected` maps a request id to the directory whose `out/` files this run hands to the request's call site
    (`skill-result`). `consumed` records the requests this run used ({id: verdict status}).
    """

    def __init__(self, cfg: dict, guard, now: datetime, log, injected: dict | None = None):
        self.cfg = cfg
        self.guard = guard
        self.now = now
        self.log = log
        self.injected = dict(injected or {})
        self.consumed: dict = {}
        self.link = (cfg.get("agent") or {}).get("portalUrl") or ""
        self._undo: list = []

    @property
    def _acfg(self) -> dict:
        return self.cfg.get("agentwork") or {}

    # --- requests ---------------------------------------------------------------------------
    def request(self, st: dict, kind: str, inputs: dict, base_sha: str) -> str | None:
        """Record a pending skill request; its id, or None in dry-run. The call site's checkpoint saves it."""
        skill = self.cfg["skills"][kind]
        if not self.guard.permit(f"request {kind} skill {skill} at {str(base_sha)[:8]}"):
            return None
        requests = st.setdefault("requests", {})
        rid = "rq-" + secrets.token_hex(4)
        while rid in requests:
            rid = "rq-" + secrets.token_hex(4)
        hours = float((self._acfg.get("deadlineHours") or {}).get(kind, 8))
        requests[rid] = {
            "kind": kind, "skill": skill, "inputs": json.loads(json.dumps(inputs)), "baseSha": base_sha,
            "requestedAt": iso(self.now), "deadline": iso(self.now + timedelta(hours=hours)),
            "attempts": 0, "maxAttempts": max(1, _int(self._acfg.get("maxAttempts"), 3)),
            "status": "pending", "claim": None, "doneAt": None, "outcome": None,
        }
        self.log(f"skill request {rid}: {kind} ({skill}) at {str(base_sha)[:8]}")
        return rid

    def result(self, st: dict, rid: str | None, kind: str, expected: dict | None = None, required=None):
        """The request's outcome for its call site: a SkillOutput once the skill's outputs were handed in (or the
        request expired), else None while it waits for a worker."""
        if required is None:
            required = verdict_mod.REQUIRED.get(kind, ())
        rec = (st.get("requests") or {}).get(rid) if rid else None
        if not isinstance(rec, dict):
            return self._failed(rid, f"skill request {rid} isn't in the cycle state")
        if rec.get("kind") != kind:
            return self._failed(rid, f"skill request {rid} is for {rec.get('kind')!r}, not {kind!r}")
        status = rec.get("status")
        if status == "expired":
            return self._failed(rid, self._expiry_reason(rec))
        if status == "done":
            return self._failed(rid, f"the outputs of skill request {rid} were already used")
        if status not in OPEN:
            return self._failed(rid, f"skill request {rid} has an unknown status {status!r}")
        deadline = _ts(rec.get("deadline"))
        if deadline is None or self.now >= deadline:
            return self._expire(st, rid, rec)
        # Before the claim and attempt checks: a result from an older attempt still counts within the deadline.
        if rid in self.injected:
            return self._consume(st, rid, rec, expected, required)
        if status == "claimed":
            claim = rec.get("claim") or {}
            until = _ts(claim.get("until"))
            if until is not None and until > self.now:
                return None
            self._remember(st, rid, rec)
            rec.update(status="pending", claim=None)
            self.log(f"skill request {rid}: the claim of attempt {claim.get('attempt')} ran out; back to pending")
        if _int(rec.get("attempts")) >= _int(rec.get("maxAttempts"), 1):
            return self._expire(st, rid, rec)
        return None

    def still_open(self, st: dict, rid) -> bool:
        """True while request ``rid`` is pending or claimed and before its deadline: its call site can still get
        the skill's outputs."""
        rec = (st.get("requests") or {}).get(rid) if rid else None
        if not isinstance(rec, dict) or rec.get("status") not in OPEN:
            return False
        deadline = _ts(rec.get("deadline"))
        return deadline is not None and self.now < deadline

    def _expiry_reason(self, rec: dict) -> str:
        deadline = _ts(rec.get("deadline"))
        if deadline is None or self.now >= deadline:
            return f"deadline passed: the skill request wasn't completed by {iso(deadline) or 'its deadline'}"
        if _int(rec.get("attempts")) >= _int(rec.get("maxAttempts"), 1):
            return f"skill request expired after {_int(rec.get('attempts'))} attempts"
        return "skill request expired: the release step no longer needed it"

    def _expire(self, st: dict, rid: str, rec: dict):
        self._remember(st, rid, rec)
        reason = self._expiry_reason(rec)
        rec.update(status="expired", claim=None, doneAt=iso(self.now), outcome="expired")
        self.log(f"skill request {rid}: {reason}")
        return self._failed(rid, reason)

    def _failed(self, rid, problem: str):
        return skills_mod.SkillOutput(run_id=str(rid), verdict=verdict_mod.Verdict("NOT_READY", problems=[problem]),
                                      files={}, link=self.link)

    def _consume(self, st: dict, rid: str, rec: dict, expected, required):
        directory = self.injected[rid]
        files, problems = read_outputs(directory)
        try:
            meta = read_request(directory, rid)
            if meta.get("kind") != rec.get("kind"):
                problems.append(f"request.json is for {meta.get('kind')!r}, not {rec.get('kind')!r}")
        except ResultDirError as exc:
            problems.append(str(exc))
        v = verdict_mod.parse(files.get("verdict.json"), rec.get("skill"), expected, required)
        if problems:
            v.problems.extend(problems)
            v.status = "NOT_READY"
        self._remember(st, rid, rec)
        rec.update(status="done", doneAt=iso(self.now), outcome=v.status)
        self.consumed[rid] = v.status
        self.log(f"skill request {rid}: used the outputs of attempt {(rec.get('claim') or {}).get('attempt')} "
                 f"({v.summary()})")
        return skills_mod.SkillOutput(run_id=rid, verdict=v, files=files, link=self.link)

    # --- per-cycle rollback -----------------------------------------------------------------
    def _remember(self, st: dict, rid: str, rec: dict):
        self._undo.append((st, rid, copy.deepcopy(rec)))

    def begin(self):
        """Start a cycle's advance: later changes to its requests can be rolled back."""
        self._undo = []

    def rollback(self):
        """Undo the request changes of a cycle advance that failed, so its call site gets the outputs again (the
        worker retries skill-result) instead of losing them."""
        for st, rid, rec in reversed(self._undo):
            st.setdefault("requests", {})[rid] = rec
            self.consumed.pop(rid, None)
        self._undo = []

    def sweep(self, st: dict) -> int:
        """Expire the open requests no call site waits for any more (the cycle moved on, was retried or closed)."""
        count = 0
        for rid, rec in sorted((st.get("requests") or {}).items()):
            if isinstance(rec, dict) and rec.get("status") in OPEN and not wanted(st, rid):
                rec.update(status="expired", claim=None, doneAt=iso(self.now), outcome="expired")
                self.log(f"skill request {rid} ({rec.get('kind')}): expired; the release step no longer needs it")
                count += 1
        return count


# --- request directories ----------------------------------------------------------------------

def _read_limited(path: str) -> bytes | None:
    """A regular file's bytes, at most MAX_FILE_BYTES + 1 of them; None for anything else (symlinks included)."""
    try:
        if not stat.S_ISREG(os.lstat(path).st_mode):
            return None
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0))
    except OSError:
        return None
    with os.fdopen(fd, "rb") as fh:
        if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
            return None
        return fh.read(MAX_FILE_BYTES + 1)


def read_outputs(directory: str) -> tuple:
    """The skill's result files in `<directory>/out/` and the problems with them (each makes the verdict
    NOT_READY): ({name: bytes}, [problem])."""
    out_dir = os.path.join(directory, "out")
    files: dict = {}
    problems: list = []
    try:
        if not stat.S_ISDIR(os.lstat(out_dir).st_mode):
            return files, ["out/ is not a directory"]
    except OSError:
        return files, ["the request directory has no out/ directory"]
    for name in OUTPUT_FILES:
        data = _read_limited(os.path.join(out_dir, name))
        if data is None:
            continue
        if len(data) > MAX_FILE_BYTES:
            problems.append(f"out/{name} is larger than {MAX_FILE_BYTES // (1024 * 1024)} MB")
            continue
        text = data.decode("utf-8", "replace")
        if name == "pr-title.txt" and len((text.splitlines() or [""])[0]) > MAX_TITLE_CHARS:
            problems.append(f"the first line of out/{name} is longer than {MAX_TITLE_CHARS} characters")
            continue
        if name == "pr-body.md" and len(text) > MAX_BODY_CHARS:
            problems.append(f"out/{name} is longer than {MAX_BODY_CHARS} characters")
            continue
        files[name] = data
    return files, problems


def read_request(directory: str, rid: str) -> dict:
    """`<directory>/request.json`, checked to be for request `rid`."""
    data = _read_limited(os.path.join(directory, "request.json"))
    try:
        meta = json.loads(data.decode("utf-8")) if data is not None and len(data) <= MAX_FILE_BYTES else None
    except (UnicodeDecodeError, ValueError):
        meta = None
    if not isinstance(meta, dict):
        raise ResultDirError("request.json is missing or unreadable")
    if meta.get("id") != rid:
        raise ResultDirError("request.json is for a different request")
    return meta


def read_inputs(directory: str) -> dict:
    data = _read_limited(os.path.join(directory, "inputs.json"))
    try:
        inputs = json.loads(data.decode("utf-8")) if data is not None and len(data) <= MAX_FILE_BYTES else None
    except (UnicodeDecodeError, ValueError):
        inputs = None
    if not isinstance(inputs, dict):
        raise ResultDirError("inputs.json is missing or not a JSON object")
    return inputs


def git_clone(url: str, repo_dir: str, sha: str, timeout: float = CLONE_TIMEOUT):
    """A blobless clone of `url` in `repo_dir`, checked out (detached) at `sha`."""
    git = shutil.which("git") or "git"
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    parent, name = os.path.split(repo_dir)
    end = time.monotonic() + timeout
    for cmd in ([git, "clone", "--quiet", "--filter=blob:none", "--no-checkout", url, name],
                [git, "-C", name, "checkout", "--quiet", "--detach", sha]):
        try:
            proc = subprocess.run(cmd, cwd=parent, capture_output=True, text=True, env=env,
                                  timeout=max(1.0, end - time.monotonic()))
        except (OSError, subprocess.SubprocessError) as exc:
            raise CloneError(f"{' '.join(cmd[1:3])} failed: {type(exc).__name__}") from exc
        if proc.returncode != 0:
            raise CloneError(f"{' '.join(cmd[1:3])} failed: {(proc.stderr or proc.stdout or '').strip()[:300]}")


def remove_dir(path: str):
    def retry(func, p, _exc):
        try:
            os.chmod(p, stat.S_IWRITE)
            func(p)
        except OSError:
            pass
    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=retry)
    else:
        shutil.rmtree(path, onerror=retry)


def make_dir(root: str, name: str, stale_seconds: float) -> str:
    """Create `<root>/<name>` atomically. A leftover directory older than `stale_seconds` (a crashed claim) is
    replaced; a newer one belongs to a concurrent claim of the same attempt: FileExistsError."""
    os.makedirs(root, exist_ok=True)
    path = os.path.join(root, name)
    try:
        os.mkdir(path)
        return path
    except FileExistsError:
        try:
            age = time.time() - os.lstat(path).st_mtime
        except OSError:
            age = 0
        if age < stale_seconds:
            raise
    remove_dir(path)
    os.mkdir(path)
    return path


def prepare_dir(cfg: dict, root: str, rid: str, rec: dict, attempt: int, cycle: str | None, clone=None) -> dict:
    """Lay out `<root>/<rid>-a<attempt>/` for a worker: request.json, inputs.json, env.sh, out/, work/ and repo/
    (the repository at the request's base commit). Returns {"dir", "env"}; removes the directory on failure."""
    stale = max(float(CLONE_TIMEOUT) * 2, float(_int((cfg.get("agentwork") or {}).get("claimMinutes"), 90)) * 60)
    path = make_dir(root, f"{rid}-a{attempt}", stale)
    try:
        meta = {"id": rid, "kind": rec["kind"], "skill": rec["skill"], "attempt": attempt, "baseSha": rec["baseSha"],
                "deadline": rec["deadline"], "cycle": cycle}
        _write(os.path.join(path, "request.json"), json.dumps(meta, indent=2, sort_keys=True) + "\n")
        _write(os.path.join(path, "inputs.json"), json.dumps(rec.get("inputs") or {}, indent=2, sort_keys=True) + "\n")
        for sub in ("out", "work"):
            os.mkdir(os.path.join(path, sub))
        env = [("RELEASE_TRAIN_NONINTERACTIVE", "1"), ("RELEASE_TRAIN_REQUEST_ID", rid),
               ("RELEASE_TRAIN_INPUTS", os.path.join(path, "inputs.json")),
               ("RELEASE_TRAIN_OUTPUT_DIR", os.path.join(path, "out")),
               ("RELEASE_TRAIN_REPO", os.path.join(path, "repo")),
               ("RELEASE_TRAIN_WORK_DIR", os.path.join(path, "work")),
               ("RELEASE_TRAIN_UAMI_CLIENT_ID", (cfg.get("agent") or {}).get("uamiClientId") or "")]
        env_path = os.path.join(path, "env.sh")
        _write(env_path, "".join(f"export {k}={shlex.quote(str(v))}\n" for k, v in env))
        repo = cfg["repo"]
        (clone or git_clone)(f"https://github.com/{repo['owner']}/{repo['name']}.git", os.path.join(path, "repo"),
                             rec["baseSha"])
    except BaseException:
        remove_dir(path)
        raise
    return {"dir": path, "env": env_path}


def _write(path: str, text: str):
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)


def prune(root: str, retain_days: float, now: float | None = None) -> int:
    """Delete request directories under `root` last modified more than `retain_days` ago."""
    if not os.path.isdir(root):
        return 0
    cutoff = (time.time() if now is None else now) - float(retain_days) * 86400
    count = 0
    for entry in os.scandir(root):
        try:
            if (not entry.name.startswith("rq-") or entry.is_symlink() or not entry.is_dir(follow_symlinks=False)
                    or entry.stat(follow_symlinks=False).st_mtime >= cutoff):
                continue
        except OSError:
            continue
        remove_dir(entry.path)
        count += 1
    return count


# --- skill-result --dry-run ------------------------------------------------------------------

def expected_echo(kind: str, inputs: dict) -> dict:
    """The input echoes each kind's verdict must carry (the same ones the cycle's call sites check)."""
    if kind == "bump":
        return {"candidateTag": inputs.get("version")}
    if kind == "memdsd":
        return {"baseSha": inputs.get("baseSha")}
    return {"candidateTag": inputs.get("candidateTag")}


def required_checks(kind: str, inputs: dict) -> tuple:
    if kind == "memdsd":
        return verdict_mod.memdsd_required(inputs.get("targets"))
    return verdict_mod.REQUIRED.get(kind, ())


def git_apply_check(repo_dir: str, patch: bytes) -> str | None:
    """None when `patch` applies cleanly to the checkout in `repo_dir`, else git's complaint."""
    git = shutil.which("git") or "git"
    cmd = [git, "-c", "core.autocrlf=false", "-c", "core.eol=lf", "-c", "core.safecrlf=false", "-C", repo_dir,
           "apply", "--check", "--whitespace=nowarn", "-"]
    try:
        proc = subprocess.run(cmd, input=patch, capture_output=True, timeout=120)
    except (OSError, subprocess.SubprocessError) as exc:
        return f"git apply --check couldn't run: {type(exc).__name__}"
    if proc.returncode != 0:
        return (proc.stderr or proc.stdout or b"").decode("utf-8", "replace").strip()[:300] or "git apply failed"
    return None


def check_result(cfg: dict, rid: str, directory: str, apply_check=None) -> dict:
    """Validate a request directory's outputs without a tick: the verdict (required checks and input echoes), the
    size limits, the kind's patch guardrail and `git apply --check` in repo/. {"kind", "outcome", "problems"}."""
    meta = read_request(directory, rid)
    kind = meta.get("kind")
    if kind not in (cfg.get("skills") or {}):
        raise ResultDirError("request.json names an unknown skill kind")
    inputs = read_inputs(directory)
    files, problems = read_outputs(directory)
    v = verdict_mod.parse(files.get("verdict.json"), cfg["skills"][kind], expected_echo(kind, inputs),
                          required_checks(kind, inputs))
    problems = list(v.problems) + problems
    patch = files.get("changes.patch")
    allowed = skills_mod.guardrail_paths(cfg, kind)
    if allowed is not None and v.status == "READY":
        if kind == "bump" and not (patch or b"").strip():
            problems.append("a READY version bump has no changes.patch")
        if kind == "memdsd" and not (files.get("pr-body.md") or b"").strip():
            problems.append("a READY upgrade has no pr-body.md")
    if allowed is not None and (patch or b"").strip():
        problems.extend(skills_mod.check_guardrail(patch.decode("utf-8", "replace"), allowed))
        error = (apply_check or git_apply_check)(os.path.join(directory, "repo"), patch)
        if error:
            problems.append(f"changes.patch doesn't apply at the base commit: {error}")
    return {"kind": kind, "outcome": "NOT_READY" if problems else v.status, "problems": problems}
