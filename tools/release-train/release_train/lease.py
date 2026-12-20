"""Serializes the release train's runs with a lease on git refs, and writes the watchdog's heartbeat.

The lease is the newest `refs/release-train/lease/<epoch>` ref (8 digits): a commit whose message is the lease record.
Creating a ref is atomic, so of two runs racing for the next epoch one gets 201 and the other 422. Only the holder
moves its own epoch ref (renewal and release are child commits), and a run takes over only once the newest record has
expired, so a run that checks the lease before every write (`Lease.ensure`, the Guard hook) never writes after losing
it. Times come from GitHub's Date header plus the monotonic clock, not from the sandbox's wall clock.

Both refs are public: lease records and heartbeats hold times, run IDs, command names, error classes and the stop
state, never message text.
"""
from __future__ import annotations

import base64
import json
import random
import re
import time
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime

from . import net
from .guard import Stopped
from .tz import UTC, as_utc, iso, parse_iso

LEASE_REFS = "release-train/lease/"
HEARTBEAT_REF = "release-train/heartbeat"
HEARTBEAT_FILE = "heartbeat.json"
STATUSES = ("ok", "locked", "stopped", "failed", "stale", "none", "claimed")

_EPOCH_REF = re.compile(r"refs/release-train/lease/([0-9]{8})")
_SHA = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_IDENT = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}")
_TIME = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?Z")
_CONFIG_KEYS = {"ttlMinutes": "ttl_minutes", "renewBelowMinutes": "renew_below_minutes",
                "minRemainingMinutes": "min_remaining_minutes", "keepEpochs": "keep_epochs",
                "reReadSeconds": "reread_seconds"}


class LeaseLost(Stopped):
    """This run no longer holds the lease, or can't show that it does: it must not write anything more."""


class Lease:
    """One run's hold on the release-train lease.

    `rest(method, path, body)` returns (status, data, headers) for every HTTP status, with `path` relative to
    /repos/{owner}/{repo}, data the parsed JSON (or None) and headers a dict (may be empty on errors); it raises only
    on transport errors. Unexpected statuses raise net.HttpError, except in ensure() (LeaseLost) and release()
    (logged).
    """

    def __init__(self, rest, *, holder: str, run: str, ttl_minutes: float = 20, renew_below_minutes: float = 10,
                 min_remaining_minutes: float = 5, keep_epochs: int = 5, reread_seconds: float = 60,
                 dry_run: bool = False, clock=time.monotonic, sleep=time.sleep, jitter=random.uniform,
                 log=lambda msg: None):
        if _ident(holder) is None or _ident(run) is None:
            raise ValueError("the lease holder and run must be short identifiers: lease records are public")
        if not 0 < min_remaining_minutes < renew_below_minutes < ttl_minutes:
            raise ValueError("the lease needs 0 < min_remaining_minutes < renew_below_minutes < ttl_minutes")
        if keep_epochs < 1 or reread_seconds < 0:
            raise ValueError("the lease needs keep_epochs >= 1 and reread_seconds >= 0")
        self.rest = rest
        self.holder = holder
        self.run = run
        self.ttl = timedelta(minutes=ttl_minutes)
        self.renew_below = timedelta(minutes=renew_below_minutes)
        self.min_remaining = timedelta(minutes=min_remaining_minutes)
        self.keep_epochs = int(keep_epochs)
        self.reread_seconds = float(reread_seconds)
        self.dry_run = dry_run
        self.clock = clock
        self.sleep = sleep
        self.jitter = jitter
        self.log = log
        self.held = False  # this run acquired the lease (stays True after release, for the run summary)
        self.epoch: int | None = None
        self.released = False
        self.lost = False  # set by the first LeaseLost while held; inner `except Stopped` handlers may swallow it
        self._ended = False  # release() ran, whatever its outcome
        self._sha: str | None = None
        self._record: dict | None = None
        self._expires: datetime | None = None
        self._read_at: float | None = None
        self._server: tuple | None = None  # (GitHub's time from a Date header, clock() when it arrived)

    @classmethod
    def from_config(cls, rest, lease_cfg: dict, **kw):
        """A Lease with config.json's "lease" settings. `waitLockSeconds` is the caller's acquire() budget."""
        args = {arg: (lease_cfg or {})[key] for key, arg in _CONFIG_KEYS.items()
                if (lease_cfg or {}).get(key) is not None}
        args.update(kw)
        return cls(rest, **args)

    def now(self) -> datetime:
        """GitHub's time: the last Date header plus the monotonic time since; the local clock before any response."""
        if self._server is None:
            return datetime.now(UTC)
        server, at = self._server
        return server + timedelta(seconds=self.clock() - at)

    def acquire(self, wait_seconds: float = 0) -> bool:
        """Takes the next lease epoch; False when another run holds the lease, after retrying every 15-30 s
        (jittered) for up to wait_seconds. Raises net.HttpError when the lease can't be read. Dry-run only reads,
        never waits, and returns True without holding it."""
        if self.dry_run:
            self._preview()
            return True
        if self.held:
            if self.lost or self._ended:
                raise RuntimeError("a Lease is acquired once per run")
            return True
        start = self.clock()
        while not self._try_acquire():
            left = wait_seconds - (self.clock() - start)
            if left <= 0:
                return False
            self.sleep(min(self.jitter(15, 30), left))
        try:
            self.prune()
        except Exception as exc:  # noqa: BLE001 - a later run prunes them
            self.log(f"WARN: lease: can't prune old lease refs ({type(exc).__name__}: {exc})")
        return True

    def ensure(self) -> None:
        """The Guard hook, before every write: raises LeaseLost unless this run still holds the lease with at least
        min_remaining left. Re-reads the lease refs at most every reread_seconds; renews below renew_below."""
        if self.dry_run:
            return
        if self.lost:
            raise LeaseLost(f"lease epoch {self.epoch} was lost earlier in this run")
        if not self.held:
            raise LeaseLost("this run doesn't hold the lease")
        if self._ended:
            raise LeaseLost(f"lease epoch {self.epoch} was released")
        try:
            self._check_left()
            if self._read_at is None or self.clock() - self._read_at >= self.reread_seconds:
                self._verify()
                self._check_left()  # with GitHub's time from the re-read
            if self._left() < self.renew_below:
                self._renew()
        except LeaseLost as exc:
            self._lose(str(exc))
            raise
        except Exception as exc:  # noqa: BLE001 - a lease that can't be checked or renewed counts as lost
            self._lose(f"{type(exc).__name__}: {exc}")
            raise LeaseLost(f"lease epoch {self.epoch} can't be checked or renewed ({type(exc).__name__})") from exc

    def release(self) -> None:
        """Ends this run's lease now (a child commit with expiresAt = now()). Idempotent and never raises: a lease
        that can't be released expires on its own. A no-op unless this run holds the lease and hasn't lost it."""
        if self.dry_run or not self.held or self._ended or self.lost:
            return
        self._ended = True
        try:
            now = self.now()
            if self._expires <= now:
                self.log(f"lease: epoch {self.epoch} already expired at {iso(self._expires)}")
                return
            record = dict(self._record, expiresAt=iso(now))
            status, sha = self._update(record)
            if status != 200:
                self.log(f"WARN: lease: can't release epoch {self.epoch} (HTTP {status}); it expires at "
                         f"{iso(self._expires)}")
                return
            self._set(sha, record)
            self.released = True
            self.log(f"lease: released epoch {self.epoch}")
        except Exception as exc:  # noqa: BLE001 - the lease then expires on its own
            self.log(f"WARN: lease: can't release epoch {self.epoch} ({type(exc).__name__}: {exc}); it expires at "
                     f"{iso(self._expires)}")

    def prune(self) -> int:
        """Deletes the lease refs more than keep_epochs below the newest and returns how many it deleted. Only while
        this run holds the lease (acquire() calls it); a no-op in dry-run."""
        if self.dry_run or not self.held or self._ended or self.lost:
            return 0
        refs = self._refs()
        below = max(refs, default=0) - self.keep_epochs
        deleted = 0
        for epoch in sorted(e for e in refs if e < below):
            path = f"/git/refs/{LEASE_REFS}{epoch:08d}"
            status, _ = self._call("DELETE", path)
            if status == 204:
                deleted += 1
            elif status not in (404, 422):
                self.log(f"WARN: lease: can't delete {path} (HTTP {status})")
        if deleted:
            self.log(f"lease: pruned {deleted} old lease ref(s)")
        return deleted

    def status(self) -> dict:
        """The newest lease record on GitHub, read-only (for lease-status). A holder or run that isn't a short
        identifier reads as None; no lease, or an unparsable record, counts as expired. A failed read raises
        net.HttpError."""
        refs = self._refs()
        top = max(refs, default=0)
        rec = self._record_at(refs[top]) if top > 0 else None
        out = {"top": top or None, "holder": None, "run": None, "acquiredAt": None, "expiresAt": None, "expired": True}
        if rec is not None:
            out.update(holder=rec["holder"], run=rec["run"], acquiredAt=iso(rec["acquiredAt"]),
                       expiresAt=iso(rec["expiresAt"]), expired=rec["expiresAt"] <= self.now())
        return out

    # --- internals ------------------------------------------------------------------------------------------------
    def _call(self, method: str, path: str, body=None):
        status, data, headers = self.rest(method, path, body)
        date = _header(headers, "date")
        if date:
            try:
                self._server = (as_utc(parsedate_to_datetime(date)), self.clock())
            except (TypeError, ValueError, IndexError, OverflowError):
                pass
        return status, data

    def _refs(self) -> dict:
        """epoch -> commit sha of every lease ref; other refs under the prefix are ignored."""
        path = f"/git/matching-refs/{LEASE_REFS}"
        status, data = self._call("GET", path)
        if status == 404:
            return {}
        if status != 200 or not isinstance(data, list):
            raise _error("GET", path, status, data)
        refs = {}
        for item in data:
            m = _EPOCH_REF.fullmatch(str(item.get("ref"))) if isinstance(item, dict) else None
            sha = _sha(item.get("object")) if m else None
            if sha:
                refs[int(m.group(1))] = sha
        return refs

    def _record_at(self, sha: str) -> dict | None:
        """The lease record in commit `sha`, or None when a 200's message isn't a valid record (that counts as
        expired). Any non-200 raises: a ref only names an existing commit, so a 404 here is a transient read, not a
        dead lease."""
        path = f"/git/commits/{sha}"
        status, data = self._call("GET", path)
        if status != 200:
            raise _error("GET", path, status, data)
        return _parse_record(data.get("message") if isinstance(data, dict) else None)

    def _try_acquire(self) -> bool:
        refs = self._refs()
        top = max(refs, default=0)
        if top > 0:
            rec = self._record_at(refs[top])
            if rec is None:
                self.log(f"WARN: lease: the record of epoch {top} is unparsable; it counts as expired")
            elif rec["expiresAt"] > self.now():
                self.log(f"lease: held by {rec['holder'] or '?'} run {rec['run'] or '?'} until "
                         f"{iso(rec['expiresAt'])} (epoch {top})")
                return False
        now = self.now()
        record = {"acquiredAt": iso(now), "expiresAt": iso(now + self.ttl), "holder": self.holder, "run": self.run}
        text = _encode(record)
        sha = _commit(self._call, "lease.json", text + "\n", text, [])
        epoch = top + 1
        status, data = self._call("POST", "/git/refs", {"ref": f"refs/{LEASE_REFS}{epoch:08d}", "sha": sha})
        if status == 422:
            self.log(f"lease: another run took epoch {epoch} first")
            return False
        if status != 201:
            raise _error("POST", "/git/refs", status, data)
        self.held, self.epoch = True, epoch
        self._set(sha, record)
        self._read_at = self.clock()
        self.log(f"lease: acquired epoch {epoch} until {record['expiresAt']}")
        return True

    def _preview(self):
        try:
            refs = self._refs()
            top = max(refs, default=0)
            rec = self._record_at(refs[top]) if top > 0 else None
        except Exception as exc:  # noqa: BLE001 - a dry run doesn't need the lease
            self.log(f"WARN: DRY-RUN: can't read the lease ({type(exc).__name__}: {exc})")
            return
        if rec is not None and rec["expiresAt"] > self.now():
            self.log(f"DRY-RUN: the lease is held by {rec['holder'] or '?'} run {rec['run'] or '?'} until "
                     f"{iso(rec['expiresAt'])} (epoch {top}); a live run would wait or report locked")
        else:
            self.log(f"DRY-RUN: would take lease epoch {top + 1}")

    def _left(self) -> timedelta:
        return self._expires - self.now()

    def _check_left(self):
        left = self._left()
        if left < self.min_remaining:
            raise LeaseLost(f"lease epoch {self.epoch} has {int(left.total_seconds())} s left, under the "
                            f"{int(self.min_remaining.total_seconds())} s minimum: the run stalled")

    def _verify(self):
        refs = self._refs()
        self._read_at = self.clock()
        top = max(refs, default=0)
        if top > self.epoch:
            raise LeaseLost(f"lease epoch {top} replaced epoch {self.epoch}")
        if refs.get(self.epoch) != self._sha:
            raise LeaseLost(f"lease ref {self.epoch:08d} was moved or deleted")

    def _renew(self):
        record = dict(self._record, expiresAt=iso(self.now() + self.ttl))
        status, sha = self._update(record)
        if status != 200:
            raise LeaseLost(f"renewing lease epoch {self.epoch} failed (HTTP {status})")
        self._set(sha, record)
        self.log(f"lease: renewed epoch {self.epoch} until {record['expiresAt']}")

    def _update(self, record: dict) -> tuple:
        """Moves our epoch ref to a child commit holding `record`; returns (PATCH status, new commit sha)."""
        text = _encode(record)
        sha = _commit(self._call, "lease.json", text + "\n", text, [self._sha])
        status, _ = self._call("PATCH", f"/git/refs/{LEASE_REFS}{self.epoch:08d}", {"sha": sha, "force": False})
        return status, sha

    def _set(self, sha: str, record: dict):
        self._sha, self._record, self._expires = sha, record, parse_iso(record["expiresAt"])

    def _lose(self, reason: str):
        self.lost = True
        self.log(f"ERROR: lease epoch {self.epoch} lost: {reason}; this run changes nothing more")


# --- heartbeat --------------------------------------------------------------------------------------------------------
def clean_heartbeat(payload) -> dict:
    """The heartbeat keys only (schema, lastTick, lastError, stopped), each checked for type and pattern; a value that
    fails its check becomes None. The heartbeat ref is public, so nothing else, and no message text, gets in."""
    beat = payload if isinstance(payload, dict) else {}
    schema, tick, err, stopped = (beat.get(k) for k in ("schema", "lastTick", "lastError", "stopped"))
    if isinstance(tick, dict):
        errors = tick.get("errors")
        tick = {"at": _clean_time(tick.get("at")), "run": _ident(tick.get("run")),
                "command": _ident(tick.get("command")),
                "status": tick.get("status") if tick.get("status") in STATUSES else None,
                "errors": [e for e in errors if _ident(e)][:20] if isinstance(errors, list) else None}
    else:
        tick = None
    if isinstance(err, dict):
        err = {"class": _ident(err.get("class")), "at": _clean_time(err.get("at"))}
    else:
        err = None
    return {"schema": schema if isinstance(schema, int) and not isinstance(schema, bool) else None,
            "lastTick": tick, "lastError": err, "stopped": stopped if isinstance(stopped, bool) else None}


def write_heartbeat(rest, payload: dict, *, dry_run: bool = False) -> str:
    """Points refs/release-train/heartbeat at a new root commit whose heartbeat.json holds clean_heartbeat(payload).

    Returns "written", or "skipped" in dry-run; raises net.HttpError on an unexpected status. It doesn't check the
    lease: the caller calls Lease.ensure() first.
    """
    if dry_run:
        return "skipped"
    call = _caller(rest)
    beat = clean_heartbeat(payload)
    at = (beat["lastTick"] or {}).get("at")
    sha = _commit(call, HEARTBEAT_FILE, json.dumps(beat, indent=2, sort_keys=True) + "\n",
                  f"release-train heartbeat {at}" if at else "release-train heartbeat", [])
    path = f"/git/refs/{HEARTBEAT_REF}"
    status, data = call("PATCH", path, {"sha": sha, "force": True})
    if status in (404, 422):  # the ref doesn't exist yet
        path = "/git/refs"
        status, data = call("POST", path, {"ref": f"refs/{HEARTBEAT_REF}", "sha": sha})
        if status != 201:
            raise _error("POST", path, status, data)
    elif status != 200:
        raise _error("PATCH", path, status, data)
    return "written"


def read_heartbeat(rest) -> dict | None:
    """The heartbeat as clean_heartbeat() keeps it; None when the ref or its heartbeat.json is missing or unreadable.
    Raises net.HttpError on other unexpected statuses."""
    call = _caller(rest)
    ref = _get(call, f"/git/ref/{HEARTBEAT_REF}")
    sha = _sha((ref or {}).get("object"))
    commit = _get(call, f"/git/commits/{sha}") if sha else None
    sha = _sha((commit or {}).get("tree"))
    tree = _get(call, f"/git/trees/{sha}") if sha else None
    entries = (tree or {}).get("tree")
    entry = next((e for e in entries if isinstance(e, dict) and e.get("path") == HEARTBEAT_FILE),
                 None) if isinstance(entries, list) else None
    sha = _sha(entry) if entry and entry.get("type") == "blob" else None
    blob = _get(call, f"/git/blobs/{sha}") if sha else None
    if not blob:
        return None
    try:
        content = blob["content"]
        raw = base64.b64decode(content) if blob.get("encoding") == "base64" else content.encode("utf-8")
        beat = json.loads(raw.decode("utf-8"))
    except (AttributeError, KeyError, TypeError, ValueError, RecursionError):
        return None
    return clean_heartbeat(beat) if isinstance(beat, dict) else None


# --- helpers ----------------------------------------------------------------------------------------------------------
def _encode(record: dict) -> str:
    return json.dumps(record, sort_keys=True, separators=(",", ":"))


def _parse_record(message) -> dict | None:
    """A lease record from a commit message; None unless it is a JSON object with a valid expiresAt."""
    try:
        rec = json.loads(message)
    except (TypeError, ValueError, RecursionError):
        return None
    expires = _when(rec.get("expiresAt")) if isinstance(rec, dict) else None
    if expires is None:
        return None
    return {"holder": _ident(rec.get("holder")), "run": _ident(rec.get("run")),
            "acquiredAt": _when(rec.get("acquiredAt")), "expiresAt": expires}


def _when(value) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return parse_iso(value)
    except (ValueError, OverflowError):
        return None


def _clean_time(value) -> str | None:
    return value if isinstance(value, str) and _TIME.fullmatch(value) and _when(value) else None


def _ident(value) -> str | None:
    return value if isinstance(value, str) and _IDENT.fullmatch(value) else None


def _sha(obj) -> str | None:
    sha = obj.get("sha") if isinstance(obj, dict) else None
    return sha if isinstance(sha, str) and _SHA.fullmatch(sha) else None


def _header(headers, name: str):
    for key, value in (headers or {}).items():
        if str(key).lower() == name:
            return value
    return None


def _caller(rest):
    def call(method: str, path: str, body=None):
        status, data, _ = rest(method, path, body)
        return status, data
    return call


def _get(call, path: str) -> dict | None:
    status, data = call("GET", path)
    if status in (404, 422):
        return None
    if status != 200:
        raise _error("GET", path, status, data)
    return data if isinstance(data, dict) else None


def _created(call, path: str, body: dict) -> str:
    status, data = call("POST", path, body)
    sha = _sha(data)
    if status != 201 or sha is None:
        raise _error("POST", path, status, data)
    return sha


def _commit(call, name: str, content: str, message: str, parents: list) -> str:
    """A commit whose tree holds the one file `name`; returns its sha."""
    tree = _created(call, "/git/trees", {"tree": [{"path": name, "mode": "100644", "type": "blob",
                                                   "content": content}]})
    return _created(call, "/git/commits", {"message": message, "tree": tree, "parents": parents})


def _error(method: str, path: str, status: int, data) -> net.HttpError:
    message = data.get("message") if isinstance(data, dict) else None
    return net.HttpError(status, method, path, str(message or "unexpected response"))
