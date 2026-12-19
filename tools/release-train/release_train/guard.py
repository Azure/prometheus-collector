"""Mutation guard: every write re-checks the stop state and the lease, and honors --dry-run."""
from __future__ import annotations

import time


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
        if self._last_check is not None and now - self._last_check < self.recheck_seconds:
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

    def confirm(self, bypass: bool = False):
        """permit()'s checks again, for a write it allowed, when something slow such as getting a token came in
        between: raises as permit() does, and logs and records nothing, since it's the same write."""
        if not bypass:
            self._check_stop()
        if not self.dry_run and self.lease_check is not None:
            self.lease_check()

    def permit(self, desc: str, needs_result: bool = False, bypass: bool = False) -> bool:
        """True when the caller may perform the mutation now.

        Raises Stopped when the train is stopped (unless bypass) or, in a live run, when the lease check fails
        (even with bypass), and DryRunStop for dry-run creations whose result is needed. Other dry-run mutations
        return False.
        """
        self.confirm(bypass)
        if self.dry_run:
            self.log(f"DRY-RUN: would {desc}")
            self.actions.append(desc)
            if needs_result:
                raise DryRunStop(desc)
            return False
        self.log(f"ACTION: {desc}")
        self.actions.append(desc)
        return True
