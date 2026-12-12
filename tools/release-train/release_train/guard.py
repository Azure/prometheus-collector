"""Mutation guard: every write re-checks the stop state and honors --dry-run."""
from __future__ import annotations

import time


class Stopped(Exception):
    """The train was stopped; no further automated mutations this tick."""


class DryRunStop(Exception):
    """Dry-run reached a creating operation whose result later steps depend on."""


class Guard:
    def __init__(self, dry_run: bool, log, stop_check=None, recheck_seconds: float = 20, clock=time.monotonic):
        self.dry_run = dry_run
        self.log = log
        self.stop_check = stop_check
        self.recheck_seconds = recheck_seconds
        self.clock = clock
        self._last_check = None
        self._stopped_reason = None
        self.actions: list = []

    def mark_stopped(self, reason: str):
        self._stopped_reason = reason

    def clear_stopped(self):
        self._stopped_reason = None
        self._last_check = None

    def _check_stop(self):
        if self._stopped_reason:
            raise Stopped(self._stopped_reason)
        if self.stop_check is None:
            return
        now = self.clock()
        if self._last_check is not None and now - self._last_check < self.recheck_seconds:
            return
        self._last_check = now
        reason = self.stop_check()
        if reason:
            self._stopped_reason = reason
            raise Stopped(reason)

    def permit(self, desc: str, needs_result: bool = False, bypass: bool = False) -> bool:
        """True when the caller may perform the mutation now.

        Raises Stopped when the train is stopped (unless bypass), and DryRunStop for
        dry-run creations whose result is needed. Other dry-run mutations return False.
        """
        if not bypass:
            self._check_stop()
        if self.dry_run:
            self.log(f"DRY-RUN: would {desc}")
            self.actions.append(desc)
            if needs_result:
                raise DryRunStop(desc)
            return False
        self.log(f"ACTION: {desc}")
        self.actions.append(desc)
        return True
