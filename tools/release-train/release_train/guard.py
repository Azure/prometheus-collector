"""Mutation guard: every write re-checks the stop state and the lease, and honors --dry-run."""
from __future__ import annotations

import time

CONFIRM_ROUNDS = 3  # rounds of stop and lease checks before a write whose stop read keeps going stale is refused


class Stopped(Exception):
    """The train was stopped; no further automated mutations this tick."""


class StopUnknown(Stopped):
    """The stop state couldn't be read: mutations are blocked (fail closed) and retried on a later tick."""


class DryRunStop(Exception):
    """Dry-run reached a creating operation whose result later steps depend on."""


class Guard:
    def __init__(self, dry_run: bool, log, stop_check=None, recheck_seconds: float = 20, clock=time.monotonic,
                 lease_check=None):
        self.dry_run = dry_run
        self.log = log
        self.stop_check = stop_check
        self.lease_check = lease_check  # raises (a Stopped subclass) unless this run may still write
        self.recheck_seconds = recheck_seconds
        self.clock = clock
        self._last_check = None
        self._stopped_reason = None
        self._stop_unknown = False
        self.actions: list = []

    def mark_stopped(self, reason: str):
        self._stopped_reason = reason
        self._stop_unknown = False

    def clear_stopped(self):
        self._stopped_reason = None
        self._stop_unknown = False
        self._last_check = None

    def recheck(self):
        """Read the stop state again before the next mutation, even inside the throttle window."""
        self._last_check = None

    def _check_stop(self):
        if self._stopped_reason:
            raise (StopUnknown if self._stop_unknown else Stopped)(self._stopped_reason)
        if self.stop_check is None:
            return
        now = self.clock()
        if not self._stale(now):
            return
        self._last_check = now
        try:
            reason = self.stop_check()
        except StopUnknown as exc:
            # Sticky until the stop state is re-evaluated: a throttled recheck must not let a later mutation through.
            self._stopped_reason, self._stop_unknown = str(exc), True
            raise
        if reason:
            self._stopped_reason = reason
            raise Stopped(reason)

    def _stale(self, now: float) -> bool:
        """True when the stop state must be read again: it never was, or recheck_seconds have passed since."""
        return self._last_check is None or now - self._last_check >= self.recheck_seconds

    def confirm(self, bypass: bool = False):
        """permit()'s checks again, for a write it allowed, when something slow such as getting a token came in
        between: raises as permit() does, and logs and records nothing, since it's the same write.

        The lease check can be slow too (a re-read of the lease refs or a renewal). When it takes the last stop read
        past recheck_seconds, the stop state is read again (unless bypass), then the lease is checked again, so a
        stop that arrived meanwhile blocks the write and the lease is still checked last. After CONFIRM_ROUNDS such
        rounds the write is refused with StopUnknown, which stays until the stop state is evaluated again."""
        for _ in range(CONFIRM_ROUNDS):
            if not bypass:
                self._check_stop()
            if self.dry_run or self.lease_check is None:
                return
            self.lease_check()
            if bypass or self.stop_check is None or not self._stale(self.clock()):
                return
        self._stopped_reason, self._stop_unknown = (
            f"after each of {CONFIRM_ROUNDS} lease checks in a row, the last stop read was {self.recheck_seconds:g} s "
            "or more old (slow GitHub reads); no automated change is made until both can be confirmed"), True
        raise StopUnknown(self._stopped_reason)

    def permit(self, desc: str, needs_result: bool = False, bypass: bool = False, recheck=None) -> bool:
        """True when the caller may perform the mutation now.

        Raises Stopped when the train is stopped (unless bypass) or, in a live run, when the lease check fails
        (even with bypass), and DryRunStop for dry-run creations whose result is needed. Other dry-run mutations
        return False.

        `recheck`, in a live run, is the caller's own last check, made after the guard's: it raises to refuse the
        write. It may read something slow, so the guard's checks then run once more, and only then is the write
        logged and recorded. A dry run makes no recheck, since it sends nothing.
        """
        self.confirm(bypass)
        if self.dry_run:
            self.log(f"DRY-RUN: would {desc}")
            self.actions.append(desc)
            if needs_result:
                raise DryRunStop(desc)
            return False
        if recheck is not None:
            recheck()
            self.confirm(bypass)
        self.log(f"ACTION: {desc}")
        self.actions.append(desc)
        return True
