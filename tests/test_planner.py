import unittest
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from hydroqc.planner import (
    PeakEvent,
    Phase,
    Rules,
    anchor_event_at,
    anchor_window,
    describe,
    in_peak_hours,
    parse_hq_records,
    plan_at,
    preheat_start,
)

TZ = ZoneInfo("America/Toronto")
UTC = timezone.utc


def local(d, h, mi=0, month=12, year=2026):
    return datetime(year, month, d, h, mi, tzinfo=TZ).astimezone(UTC)


MORNING = PeakEvent(local(16, 6), local(16, 10), "CPC-D")  # Wednesday Dec 16
EVENING = PeakEvent(local(16, 16), local(16, 20), "CPC-D")
NOTICE = Rules(tz=TZ, notice_setback=True)


class ParseTests(unittest.TestCase):
    def test_parses_sorts_dedupes_and_skips_bad_records(self):
        records = [
            {"offre": "CPC-D", "datedebut": "2026-12-16T21:00:00+00:00", "datefin": "2026-12-17T01:00:00+00:00", "duree": "PT04H00MS"},
            {"offre": "CPC-D", "datedebut": "2026-12-15T11:00:00+00:00", "datefin": "2026-12-15T15:00:00+00:00"},
            {"offre": "CPC-D", "datedebut": "2026-12-15T11:00:00+00:00", "datefin": "2026-12-15T15:00:00+00:00"},
            {"offre": "CPC-D", "datedebut": "not a date", "datefin": "2026-12-15T15:00:00+00:00"},
            {"offre": "CPC-D"},
        ]
        events = parse_hq_records(records)
        self.assertEqual(len(events), 2)
        self.assertEqual(events[0].start, datetime(2026, 12, 15, 11, tzinfo=UTC))
        self.assertEqual(events[1].end - events[1].start, timedelta(hours=4))

    def test_round_trip_and_id(self):
        self.assertEqual(PeakEvent.from_dict(MORNING.to_dict()), MORNING)
        self.assertEqual(MORNING.id, "CPC-D@2026-12-16T11:00Z")


class WindowTests(unittest.TestCase):
    def test_anchor_windows_match_the_rate_text(self):
        rules = Rules(tz=TZ)
        for event, expected in ((MORNING, (1, 4)), (EVENING, (12, 14))):
            begin, end = anchor_window(event, rules)
            self.assertEqual((begin.astimezone(TZ).hour, end.astimezone(TZ).hour), expected)

    def test_anchor_windows_are_parameters(self):
        rules = Rules(tz=TZ, anchor_morning=(6.0, 4.0))
        begin, end = anchor_window(MORNING, rules)
        self.assertEqual((begin.astimezone(TZ).hour, end.astimezone(TZ).hour), (0, 4))

    def test_preheat_starts_at_the_anchor_or_n_minutes_before(self):
        self.assertEqual(preheat_start(MORNING, Rules(tz=TZ)).astimezone(TZ).hour, 1)
        self.assertEqual(preheat_start(EVENING, Rules(tz=TZ)).astimezone(TZ).hour, 12)
        self.assertEqual(preheat_start(MORNING, Rules(tz=TZ, preheat_minutes=120)).astimezone(TZ).hour, 4)

    def test_peak_hours_accept_fractions(self):
        rules = Rules(tz=TZ, peak_hours=((6.5, 10.0),))
        self.assertFalse(in_peak_hours(local(16, 6, 29), rules))
        self.assertTrue(in_peak_hours(local(16, 6, 30), rules))
        self.assertFalse(in_peak_hours(local(16, 10), rules))

    def test_anchor_event_lookup(self):
        rules = Rules(tz=TZ)
        self.assertIsNone(anchor_event_at(local(16, 0, 59), [MORNING], rules))
        self.assertEqual(anchor_event_at(local(16, 1), [MORNING], rules), MORNING)
        self.assertIsNone(anchor_event_at(local(16, 4), [MORNING], rules))


class PlanTests(unittest.TestCase):
    def phase(self, when, rules=NOTICE, events=(MORNING,), days=None):
        return plan_at(when, list(events), rules, days).phase

    def test_full_maximize_sequence(self):
        self.assertIs(self.phase(local(15, 13)), Phase.NOTICE)  # announced the day before
        self.assertIs(self.phase(local(15, 16, 30)), Phase.NORMAL)  # peak hours of a reference day
        self.assertIs(self.phase(local(15, 20)), Phase.NOTICE)
        self.assertIs(self.phase(local(16, 0, 59)), Phase.NOTICE)
        self.assertIs(self.phase(local(16, 1)), Phase.PREHEAT)  # anchor window starts
        self.assertIs(self.phase(local(16, 5, 59)), Phase.PREHEAT)
        self.assertIs(self.phase(local(16, 6)), Phase.EVENT)
        self.assertIs(self.phase(local(16, 9, 59)), Phase.EVENT)
        self.assertIs(self.phase(local(16, 10)), Phase.NORMAL)

    def test_pause_reason_is_reported(self):
        plan = plan_at(local(15, 17), [MORNING], NOTICE)
        self.assertIs(plan.phase, Phase.NORMAL)
        self.assertIn("reference day", plan.reason)

    def test_peak_hours_of_an_event_day_keep_the_setback(self):
        days = {local(15, 12).astimezone(TZ).date(), MORNING.start.astimezone(TZ).date()}
        self.assertIs(self.phase(local(15, 17), days=days), Phase.NOTICE)

    def test_skip_peak_can_be_disabled(self):
        rules = Rules(tz=TZ, notice_setback=True, notice_skip_peak=False)
        self.assertIs(self.phase(local(15, 17), rules), Phase.NOTICE)

    def test_notice_window_can_be_limited(self):
        rules = Rules(tz=TZ, notice_setback=True, notice_max_hours=4)  # pre-heat at 01:00 -> from 21:00
        self.assertIs(self.phase(local(15, 20, 30), rules), Phase.NORMAL)
        self.assertIs(self.phase(local(15, 21), rules), Phase.NOTICE)

    def test_notice_setback_can_be_disabled(self):
        rules = Rules(tz=TZ, notice_setback=False)
        self.assertIs(self.phase(local(15, 22), rules), Phase.NORMAL)
        self.assertIs(self.phase(local(16, 1), rules), Phase.PREHEAT)

    def test_event_wins_over_the_next_events_notice(self):
        self.assertIs(self.phase(local(16, 7), events=(MORNING, EVENING)), Phase.EVENT)
        self.assertIs(self.phase(local(16, 10, 30), events=(MORNING, EVENING)), Phase.NOTICE)
        self.assertIs(self.phase(local(16, 12), events=(MORNING, EVENING)), Phase.PREHEAT)

    def test_daylight_saving_time(self):
        # Real event from the feed: 2026-03-18 10:00Z is 06:00 EDT (clocks moved on March 8).
        event = PeakEvent(datetime(2026, 3, 18, 10, tzinfo=UTC), datetime(2026, 3, 18, 14, tzinfo=UTC), "CPC-D")
        self.assertEqual(event.start.astimezone(TZ).hour, 6)
        self.assertEqual(anchor_window(event, Rules(tz=TZ))[0].astimezone(TZ).hour, 1)
        self.assertIn("EDT", describe(event, TZ))


if __name__ == "__main__":
    unittest.main()
