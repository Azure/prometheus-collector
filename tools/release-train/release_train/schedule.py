"""Release-train calendar: 14-day grid of canary Tuesdays, holidays and time windows."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

from .tz import UTC, as_utc, from_pacific, pacific_date, to_pacific


def _hhmm(value: str) -> time:
    hours, minutes = value.split(":")
    return time(int(hours), int(minutes))


@dataclass(frozen=True)
class Cycle:
    target: date
    prep: datetime
    final_reminder: datetime
    cutoff: datetime
    release_target: datetime
    canary_date: date
    deploy_at_risk: datetime
    canary_at_risk: datetime
    shift_days: int

    @property
    def id(self) -> str:
        return self.target.isoformat()


class Calendar:
    def __init__(self, cfg: dict):
        self.anchor = date.fromisoformat(cfg["anchorTarget"])
        cadence = cfg.get("cadenceDays", 14)
        if isinstance(cadence, bool) or not isinstance(cadence, int) or cadence < 1:
            raise ValueError(f"cadenceDays must be a positive whole number of days, not {cadence!r}")
        self.cadence = cadence
        self.prep_offset = int(cfg["prep"]["offsetDays"])
        self.prep_time = _hhmm(cfg["prep"]["timePT"])
        self.final_offset = int(cfg["finalReminder"]["offsetDays"])
        self.final_time = _hhmm(cfg["finalReminder"]["timePT"])
        self.cutoff_offset = int(cfg["cutoff"]["offsetDays"])
        self.cutoff_time = _hhmm(cfg["cutoff"]["timePT"])
        self.release_offset = int(cfg.get("releaseOffsetDays", -1))
        self.slot = _hhmm(cfg.get("queueSlotUTC", "06:00"))
        canary = cfg.get("canary", {})
        if not isinstance(canary, dict):
            raise ValueError(f'canary must be an object like {{"timePT": "06:00"}}, not {canary!r}')
        self.canary_time = _hhmm(canary.get("timePT", "06:00"))
        soak = cfg.get("soakHours", 24)
        if isinstance(soak, bool) or not isinstance(soak, int) or soak < 1:
            raise ValueError(f"soakHours must be a positive whole number of hours, not {soak!r}")
        self.soak_hours = soak
        self.soak = timedelta(hours=soak)
        blackout = cfg.get("nightlyBlackoutUTC") or {}
        self.blackout = (_hhmm(blackout["start"]), _hhmm(blackout["end"])) if blackout else None
        rem = cfg.get("reminders") or {}
        self.reminder_days = set(rem.get("weekdays", [0, 1, 2, 3, 4]))
        self.reminder_start = _hhmm(rem.get("startPT", "07:00"))
        self.reminder_end = _hhmm(rem.get("endPT", "19:00"))
        self.reminder_min_gap = timedelta(minutes=float(rem.get("minGapMinutes", 50)))
        self.holidays = {date.fromisoformat(d) for d in cfg.get("holidays", [])}
        cover = cfg.get("holidaysCoverThrough")
        self.holidays_cover_through = date.fromisoformat(cover) if cover else None
        self.holiday_warning_days = int(cfg.get("holidayWarningDays", 90))
        proj = cfg.get("projectionHours") or {}
        self.proj = {
            "buildToDev": timedelta(hours=float(proj.get("buildToDev", 4.5))),
            "configTests": timedelta(hours=float(proj.get("configTests", 5))),
            "devValidation": timedelta(hours=float(proj.get("devValidation", 1))),
            "deployAfterApproval": timedelta(hours=float(proj.get("deployAfterApproval", 0.5))),
            "prodValidation": timedelta(hours=float(proj.get("prodValidation", 1))),
        }

    # --- business days -------------------------------------------------
    def is_business_day(self, d: date) -> bool:
        return d.weekday() < 5 and d not in self.holidays

    def on_or_before_business_day(self, d: date) -> date:
        while not self.is_business_day(d):
            d -= timedelta(days=1)
        return d

    def on_or_after_business_day(self, d: date) -> date:
        while not self.is_business_day(d):
            d += timedelta(days=1)
        return d

    # --- grid -----------------------------------------------------------
    def target(self, index: int) -> date:
        return self.anchor + timedelta(days=self.cadence * index)

    def index_of(self, target: date) -> int | None:
        delta = (target - self.anchor).days
        if delta < 0 or delta % self.cadence:
            return None
        return delta // self.cadence

    def cycle(self, target: date) -> Cycle:
        if self.index_of(target) is None:
            raise ValueError(f"{target} is not on the release grid anchored at {self.anchor}")
        nominal_cutoff = target + timedelta(days=self.cutoff_offset)
        cutoff_day = self.on_or_before_business_day(nominal_cutoff)
        shift = (nominal_cutoff - cutoff_day).days
        final_day = self.on_or_before_business_day(target + timedelta(days=self.final_offset - shift))
        prep_day = self.on_or_before_business_day(target + timedelta(days=self.prep_offset - shift))
        release_day = self.on_or_after_business_day(target + timedelta(days=self.release_offset))
        release_target = datetime.combine(release_day, self.slot, UTC)
        canary_day = self.on_or_after_business_day(max(target, release_day + timedelta(days=1)))
        return Cycle(
            target=target,
            prep=from_pacific(datetime.combine(prep_day, self.prep_time)),
            final_reminder=from_pacific(datetime.combine(final_day, self.final_time)),
            cutoff=from_pacific(datetime.combine(cutoff_day, self.cutoff_time)),
            release_target=release_target,
            canary_date=canary_day,
            deploy_at_risk=self._end_of_pt_day(release_day),
            canary_at_risk=self._end_of_pt_day(canary_day),
            shift_days=shift,
        )

    def _end_of_pt_day(self, d: date) -> datetime:
        return from_pacific(datetime.combine(d + timedelta(days=1), time(0, 0)))

    def current_cycle(self, now: datetime) -> Cycle | None:
        """Latest cycle whose prep time has passed."""
        now = as_utc(now)
        if now < self.cycle(self.anchor).prep:
            return None
        index = max(0, (now.date() - self.anchor).days // self.cadence + 2)
        while index >= 0:
            cyc = self.cycle(self.target(index))
            if cyc.prep <= now:
                return cyc
            index -= 1
        return None

    def upcoming(self, start: date, count: int) -> list[Cycle]:
        index = max(0, -(-(start - self.anchor).days // self.cadence))
        return [self.cycle(self.target(index + i)) for i in range(count)]

    # --- holds and windows ---------------------------------------------
    def slot_on(self, d: date) -> datetime:
        return datetime.combine(d, self.slot, UTC)

    def hold(self, when: datetime) -> datetime:
        """Queue time for 978/1196: now on PT business days, else next business day 06:00 UTC."""
        when = as_utc(when)
        day = pacific_date(when)
        if self.is_business_day(day):
            return when
        next_day = self.on_or_after_business_day(day + timedelta(days=1))
        return max(when, self.slot_on(next_day))

    def release_queue_at(self, cycle: Cycle, dev_ready: datetime) -> datetime:
        """978 is never queued before the cycle's release slot (Mon T-1 06:00 UTC)."""
        return max(cycle.release_target, self.hold(dev_ready))

    def canary_start(self, cycle: Cycle) -> datetime:
        """The cycle's canary day (a business day) at canary.timePT."""
        return from_pacific(datetime.combine(cycle.canary_date, self.canary_time))

    def canary_queue_at(self, cycle: Cycle, ready: datetime) -> datetime:
        """1196 is never queued before the cycle's canary start; later readiness is held like 978's."""
        return max(self.canary_start(cycle), self.hold(ready))

    def in_nightly_blackout(self, now: datetime) -> bool:
        if not self.blackout:
            return False
        t = as_utc(now).time()
        return self.blackout[0] <= t < self.blackout[1]

    def nightly_blackout_end(self, now: datetime) -> datetime:
        now = as_utc(now)
        return datetime.combine(now.date(), self.blackout[1], UTC)

    def in_reminder_window(self, now: datetime) -> bool:
        local = to_pacific(now)
        if local.weekday() not in self.reminder_days or local.date() in self.holidays:
            return False
        return self.reminder_start <= local.time().replace(tzinfo=None) < self.reminder_end

    def next_reminder_window_start(self, now: datetime) -> datetime:
        if self.in_reminder_window(now):
            return as_utc(now)
        local = to_pacific(now)
        day = local.date()
        if local.time().replace(tzinfo=None) >= self.reminder_start:
            day += timedelta(days=1)
        for _ in range(30):
            if day.weekday() in self.reminder_days and day not in self.holidays:
                return from_pacific(datetime.combine(day, self.reminder_start))
            day += timedelta(days=1)
        raise RuntimeError("no reminder window within 30 days")

    def holiday_coverage_gap(self, now: datetime) -> date | None:
        """Returns the horizon date when the holiday list does not cover it."""
        horizon = pacific_date(now) + timedelta(days=self.holiday_warning_days)
        if self.holidays_cover_through is None or self.holidays_cover_through < horizon:
            return horizon
        return None

    # --- projection -----------------------------------------------------
    def project_canary(self, now: datetime, cycle: Cycle, milestones: dict) -> date:
        """Projected canary (PT) date given the milestones reached so far.

        milestones keys (aware datetimes or None): merged, devReady, releaseQueued,
        prodDeployed, prodReady, aksQueued.
        """
        now = as_utc(now)
        p = self.proj
        nxt = self.next_reminder_window_start
        if milestones.get("aksQueued"):
            return pacific_date(nxt(max(milestones["aksQueued"], now)))
        ready = milestones.get("prodReady")
        if ready is None:
            deployed = milestones.get("prodDeployed")
            if deployed is None:
                queued = milestones.get("releaseQueued")
                if queued is None:
                    dev_ready = milestones.get("devReady")
                    if dev_ready is None:
                        merged = milestones.get("merged") or nxt(max(now, cycle.cutoff))
                        dev_ready = max(merged, now) + p["buildToDev"] + p["configTests"] + p["devValidation"]
                    queued = self.release_queue_at(cycle, max(dev_ready, now))
                deployed = nxt(max(queued, now)) + p["deployAfterApproval"]
            ready = max(deployed + self.soak, now) + p["prodValidation"]
        return pacific_date(nxt(self.canary_queue_at(cycle, max(ready, now))))
