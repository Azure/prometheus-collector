import json
import os
import unittest
from datetime import date, datetime, timedelta

from release_train import tz
from release_train.schedule import Calendar

CONFIG = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "config.json")


def load_calendar():
    with open(CONFIG, encoding="utf-8") as fh:
        return Calendar(json.load(fh)["calendar"])


def utc(*args):
    return datetime(*args, tzinfo=tz.UTC)


class TzTests(unittest.TestCase):
    def test_parse_iso_handles_ado_fractions_and_offsets(self):
        self.assertEqual(tz.parse_iso("2026-12-11T17:55:12.1234567Z"), utc(2026, 12, 11, 17, 55, 12, 123456))
        self.assertEqual(tz.parse_iso("2026-12-11T09:55:12-08:00"), utc(2026, 12, 11, 17, 55, 12))
        self.assertEqual(tz.parse_iso("2026-12-11T17:55:12"), utc(2026, 12, 11, 17, 55, 12))
        self.assertIsNone(tz.parse_iso(None))
        self.assertEqual(tz.iso(utc(2027, 1, 8, 21, 0, 0, 5)), "2027-01-08T21:00:00Z")

    def test_pacific_conversions_across_dst(self):
        self.assertEqual(tz.from_pacific(datetime(2027, 1, 8, 13, 0)), utc(2027, 1, 8, 21, 0))
        self.assertEqual(tz.from_pacific(datetime(2027, 3, 19, 13, 0)), utc(2027, 3, 19, 20, 0))
        self.assertEqual(tz.to_pacific(utc(2027, 3, 14, 9, 59)).hour, 1)
        self.assertEqual(tz.to_pacific(utc(2027, 3, 14, 10, 0)).hour, 3)
        self.assertEqual(tz.to_pacific(utc(2027, 11, 7, 8, 59)).tzname(), "PDT")
        self.assertEqual(tz.to_pacific(utc(2027, 11, 7, 9, 0)).tzname(), "PST")
        # Ambiguous 01:30 on fall-back day: fold=0 is the first (PDT) occurrence.
        self.assertEqual(tz.from_pacific(datetime(2027, 11, 7, 1, 30), fold=0), utc(2027, 11, 7, 8, 30))
        self.assertEqual(tz.from_pacific(datetime(2027, 11, 7, 1, 30), fold=1), utc(2027, 11, 7, 9, 30))

    def test_fallback_rules_match_zoneinfo_when_available(self):
        if tz._LA is None:
            self.skipTest("tzdata not installed")
        saved = tz._LA
        try:
            for hours in range(0, 24 * 400, 7):
                instant = utc(2027, 1, 1) + timedelta(hours=hours)
                expected = tz.to_pacific(instant).utcoffset()
                tz._LA = None
                self.assertEqual(tz.to_pacific(instant).utcoffset(), expected, instant)
                tz._LA = saved
        finally:
            tz._LA = saved


class CalendarTests(unittest.TestCase):
    def setUp(self):
        self.cal = load_calendar()

    def test_first_cycle(self):
        c = self.cal.cycle(date(2027, 1, 12))
        self.assertEqual(c.prep, utc(2027, 1, 5, 14, 0))
        self.assertEqual(c.final_reminder, utc(2027, 1, 7, 21, 0))
        self.assertEqual(c.cutoff, utc(2027, 1, 8, 21, 0))
        self.assertEqual(c.release_target, utc(2027, 1, 11, 6, 0))
        self.assertEqual(c.canary_date, date(2027, 1, 12))
        self.assertEqual(c.shift_days, 0)

    def test_grid_is_fourteen_days(self):
        cycles = self.cal.upcoming(date(2027, 1, 1), 4)
        self.assertEqual([c.target for c in cycles],
                         [date(2027, 1, 12), date(2027, 1, 26), date(2027, 2, 9), date(2027, 2, 23)])
        with self.assertRaises(ValueError):
            self.cal.cycle(date(2027, 1, 19))

    def test_dst_cutoffs(self):
        self.assertEqual(self.cal.cycle(date(2027, 3, 23)).cutoff, utc(2027, 3, 19, 20, 0))
        self.assertEqual(self.cal.cycle(date(2027, 11, 16)).cutoff, utc(2027, 11, 12, 21, 0))

    def test_thanksgiving_and_christmas_shift_cutoff_and_prep(self):
        c = self.cal.cycle(date(2027, 11, 30))
        self.assertEqual(tz.pacific_date(c.cutoff), date(2027, 11, 24))
        self.assertEqual(tz.pacific_date(c.final_reminder), date(2027, 11, 23))
        self.assertEqual(tz.pacific_date(c.prep), date(2027, 11, 19))
        self.assertEqual(c.canary_date, date(2027, 11, 30))
        c = self.cal.cycle(date(2027, 12, 28))
        self.assertEqual(tz.pacific_date(c.cutoff), date(2027, 12, 23))
        self.assertEqual(tz.pacific_date(c.final_reminder), date(2027, 12, 22))
        self.assertEqual(tz.pacific_date(c.prep), date(2027, 12, 20))

    def test_monday_holidays_move_release_and_canary(self):
        c = self.cal.cycle(date(2027, 6, 1))
        self.assertEqual(c.release_target, utc(2027, 6, 1, 6, 0))
        self.assertEqual(c.canary_date, date(2027, 6, 2))
        c = self.cal.cycle(date(2027, 9, 7))
        self.assertEqual(c.canary_date, date(2027, 9, 8))

    def test_hold_rules(self):
        friday_evening = tz.from_pacific(datetime(2027, 1, 15, 18, 0))
        self.assertEqual(self.cal.hold(friday_evening), friday_evening)
        saturday = tz.from_pacific(datetime(2027, 1, 9, 10, 0))
        self.assertEqual(self.cal.hold(saturday), utc(2027, 1, 11, 6, 0))
        sunday_late = tz.from_pacific(datetime(2027, 1, 10, 23, 0))
        self.assertEqual(self.cal.hold(sunday_late), sunday_late)
        memorial_day = tz.from_pacific(datetime(2027, 5, 31, 9, 0))
        self.assertEqual(self.cal.hold(memorial_day), utc(2027, 6, 1, 6, 0))

    def test_1196_is_never_queued_before_the_canary_day(self):
        c = self.cal.cycle(date(2027, 1, 12))
        self.assertEqual(self.cal.canary_start(c), utc(2027, 1, 12, 14, 0))
        self.assertEqual(self.cal.canary_queue_at(c, utc(2027, 1, 12, 7, 30)), utc(2027, 1, 12, 14, 0))
        afternoon = tz.from_pacific(datetime(2027, 1, 12, 12, 30))
        self.assertEqual(self.cal.canary_queue_at(c, afternoon), afternoon)
        saturday = tz.from_pacific(datetime(2027, 1, 16, 14, 0))
        self.assertEqual(self.cal.canary_queue_at(c, saturday), utc(2027, 1, 19, 6, 0))  # skips MLK day
        memorial = self.cal.cycle(date(2027, 6, 1))  # 978 on Tue Jun 1, so the canary day is Wed Jun 2
        late_tuesday = tz.from_pacific(datetime(2027, 6, 1, 23, 30))
        self.assertEqual(self.cal.canary_queue_at(memorial, late_tuesday), utc(2027, 6, 2, 13, 0))
        with open(CONFIG, encoding="utf-8") as fh:
            cfg = json.load(fh)["calendar"]
        noon = Calendar(dict(cfg, canary={"timePT": "12:00"}))
        self.assertEqual(noon.canary_queue_at(c, utc(2027, 1, 12, 14, 0)), utc(2027, 1, 12, 20, 0))

    def test_reminder_window(self):
        self.assertTrue(self.cal.in_reminder_window(tz.from_pacific(datetime(2027, 1, 11, 7, 0))))
        self.assertFalse(self.cal.in_reminder_window(tz.from_pacific(datetime(2027, 1, 11, 6, 59))))
        self.assertFalse(self.cal.in_reminder_window(tz.from_pacific(datetime(2027, 1, 11, 19, 0))))
        self.assertTrue(self.cal.in_reminder_window(tz.from_pacific(datetime(2027, 7, 6, 18, 59))))
        self.assertFalse(self.cal.in_reminder_window(tz.from_pacific(datetime(2027, 1, 9, 12, 0))))
        self.assertFalse(self.cal.in_reminder_window(tz.from_pacific(datetime(2027, 1, 18, 12, 0))))
        start = self.cal.next_reminder_window_start(tz.from_pacific(datetime(2027, 1, 15, 20, 0)))
        self.assertEqual(start, tz.from_pacific(datetime(2027, 1, 19, 7, 0)))  # skips weekend + MLK day

    def test_nightly_blackout(self):
        self.assertTrue(self.cal.in_nightly_blackout(utc(2027, 1, 9, 9, 0)))
        self.assertTrue(self.cal.in_nightly_blackout(utc(2027, 1, 9, 10, 29)))
        self.assertFalse(self.cal.in_nightly_blackout(utc(2027, 1, 9, 10, 30)))

    def test_soak_hours_must_be_a_positive_whole_number(self):
        with open(CONFIG, encoding="utf-8") as fh:
            cfg = json.load(fh)["calendar"]
        self.assertEqual(Calendar(dict(cfg, soakHours=36)).soak, timedelta(hours=36))
        for bad in (1.5, 24.0, "24", True, 0):
            with self.subTest(soakHours=bad), self.assertRaises(ValueError):
                Calendar(dict(cfg, soakHours=bad))

    def test_current_cycle(self):
        self.assertIsNone(self.cal.current_cycle(utc(2027, 1, 5, 13, 59)))
        self.assertEqual(self.cal.current_cycle(utc(2027, 1, 5, 14, 0)).target, date(2027, 1, 12))
        self.assertEqual(self.cal.current_cycle(utc(2027, 1, 19, 13, 59)).target, date(2027, 1, 12))
        self.assertEqual(self.cal.current_cycle(utc(2027, 1, 19, 14, 0)).target, date(2027, 1, 26))
        self.assertEqual(self.cal.current_cycle(utc(2027, 11, 19, 15, 0)).target, date(2027, 11, 30))

    def test_holiday_coverage_warning(self):
        self.assertIsNone(self.cal.holiday_coverage_gap(utc(2027, 9, 1)))
        self.assertEqual(self.cal.holiday_coverage_gap(utc(2027, 10, 15, 20)), date(2028, 1, 13))

    def test_projected_canary(self):
        c = self.cal.cycle(date(2027, 1, 12))
        self.assertEqual(self.cal.project_canary(c.cutoff, c, {}), date(2027, 1, 12))
        early = tz.from_pacific(datetime(2027, 1, 11, 15, 0))
        self.assertEqual(self.cal.project_canary(early, c, {"prodReady": early}), date(2027, 1, 12))
        late_merge = tz.from_pacific(datetime(2027, 1, 11, 9, 0))
        self.assertEqual(self.cal.project_canary(late_merge, c, {"merged": late_merge}), date(2027, 1, 13))
        friday_ready = tz.from_pacific(datetime(2027, 1, 15, 14, 0))
        self.assertEqual(self.cal.project_canary(friday_ready, c, {"prodReady": friday_ready}), date(2027, 1, 15))
        saturday_ready = tz.from_pacific(datetime(2027, 1, 16, 14, 0))
        self.assertEqual(self.cal.project_canary(saturday_ready, c, {"prodReady": saturday_ready}),
                         date(2027, 1, 19))


if __name__ == "__main__":
    unittest.main()
