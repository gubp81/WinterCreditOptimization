"""Pure scheduling logic: no network and no cloud SDKs, so it is fully unit-testable.

Rules come from Hydro-Quebec's 2026 rates, Rate D Winter Credit Option
(chapter 2, section 8). Every value is a parameter (see Rules), so a tariff
change next April is a configuration change, not a code change:

* events last 4 h inside the peak hours (06:00-10:00, 16:00-20:00);
* the temperature adjustment is measured in an anchor window that starts 5 h
  before a morning event and lasts 3 h, or 4 h before an evening event and
  lasts 2 h. Energy used there above your usual level raises your reference.

Phases, in priority order:

    EVENT    during the event                         -> minimum temperature
    PREHEAT  from the anchor start (or N min before)  -> maximum temperature
    NOTICE   from the announcement until PREHEAT      -> minimum temperature
    NORMAL   everything else                          -> your own settings
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from enum import Enum
from typing import Any, Iterable, Mapping
from zoneinfo import ZoneInfo


class Phase(str, Enum):
    NORMAL = "NORMAL"
    NOTICE = "NOTICE"
    PREHEAT = "PREHEAT"
    EVENT = "EVENT"


def to_utc(value: str) -> datetime:
    """Parse an ISO-8601 timestamp; naive values are treated as UTC."""
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


@dataclass(frozen=True, order=True)
class PeakEvent:
    start: datetime  # timezone-aware, UTC
    end: datetime
    offer: str = ""

    @property
    def id(self) -> str:
        return f"{self.offer}@{self.start.astimezone(timezone.utc):%Y-%m-%dT%H:%MZ}"

    def to_dict(self) -> dict[str, str]:
        return {"start": self.start.isoformat(), "end": self.end.isoformat(), "offer": self.offer}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "PeakEvent":
        return cls(to_utc(str(data["start"])), to_utc(str(data["end"])), str(data.get("offer", "")))


@dataclass(frozen=True)
class Rules:
    tz: ZoneInfo
    peak_hours: tuple[tuple[float, float], ...] = ((6.0, 10.0), (16.0, 20.0))
    anchor_morning: tuple[float, float] = (5.0, 3.0)  # (hours before the event, length in hours)
    anchor_evening: tuple[float, float] = (4.0, 2.0)
    preheat_minutes: int | None = None  # None = pre-heat from the start of the anchor window
    notice_setback: bool = False
    notice_max_hours: float = 0.0  # 0 = from the moment the event is known
    notice_skip_peak: bool = True

    @classmethod
    def from_settings(cls, s: Any) -> "Rules":
        return cls(
            tz=ZoneInfo(s.timezone),
            peak_hours=tuple(s.peak_hours),
            anchor_morning=(s.anchor_morning_lead_h, s.anchor_morning_hours),
            anchor_evening=(s.anchor_evening_lead_h, s.anchor_evening_hours),
            preheat_minutes=s.preheat_minutes,
            notice_setback=s.notice_setback,
            notice_max_hours=s.notice_max_hours,
            notice_skip_peak=s.notice_skip_peak,
        )


@dataclass(frozen=True)
class Plan:
    phase: Phase
    event: PeakEvent | None = None
    reason: str | None = None


def parse_hq_records(records: Iterable[Mapping[str, Any]]) -> list[PeakEvent]:
    """Convert records from the `evenements-pointe` dataset into sorted, unique events.

    The duration field (`duree`, e.g. "PT04H00MS") is not valid ISO-8601, so the
    duration is always taken from `datefin - datedebut`.
    """
    events: set[PeakEvent] = set()
    for record in records:
        try:
            start = to_utc(str(record["datedebut"]))
            end = to_utc(str(record["datefin"]))
        except (KeyError, TypeError, ValueError):
            continue
        if end > start:
            events.add(PeakEvent(start, end, str(record.get("offre") or "")))
    return sorted(events)


def is_morning(event: PeakEvent, tz: ZoneInfo) -> bool:
    return event.start.astimezone(tz).hour < 12


def anchor_window(event: PeakEvent, rules: Rules) -> tuple[datetime, datetime]:
    """Window Hydro-Quebec uses for the temperature adjustment of this event."""
    lead, length = rules.anchor_morning if is_morning(event, rules.tz) else rules.anchor_evening
    begin = event.start - timedelta(hours=lead)
    return begin, begin + timedelta(hours=length)


def preheat_start(event: PeakEvent, rules: Rules) -> datetime:
    if rules.preheat_minutes is None:
        return anchor_window(event, rules)[0]
    return event.start - timedelta(minutes=rules.preheat_minutes)


def notice_start(event: PeakEvent, rules: Rules, known_since: datetime) -> datetime:
    """When the notice setback may begin (it also needs the event to be known)."""
    start = known_since
    if rules.notice_max_hours > 0:
        start = max(start, preheat_start(event, rules) - timedelta(hours=rules.notice_max_hours))
    return start


def in_peak_hours(when: datetime, rules: Rules) -> bool:
    local = when.astimezone(rules.tz)
    hour = local.hour + local.minute / 60
    return any(start <= hour < end for start, end in rules.peak_hours)


def event_dates(events: Iterable[PeakEvent], tz: ZoneInfo) -> set[date]:
    return {event.start.astimezone(tz).date() for event in events}


def plan_at(
    now: datetime,
    events: Iterable[PeakEvent],
    rules: Rules,
    event_days: set[date] | None = None,
) -> Plan:
    """What should be happening at `now` (an aware datetime).

    `event_days` lists local dates that have (or had) an event; other days are
    reference days, whose peak hours the notice setback leaves alone when
    NOTICE_SKIP_PEAK_HOURS is on.
    """
    ordered = sorted(events)
    for event in ordered:
        if event.start <= now < event.end:
            return Plan(Phase.EVENT, event)
    for event in ordered:
        if preheat_start(event, rules) <= now < event.start:
            return Plan(Phase.PREHEAT, event)
    if rules.notice_setback:
        upcoming = [e for e in ordered if now < preheat_start(e, rules)]
        if upcoming:
            event = upcoming[0]
            if rules.notice_max_hours <= 0 or now >= preheat_start(event, rules) - timedelta(hours=rules.notice_max_hours):
                days = event_days if event_days is not None else event_dates(ordered, rules.tz)
                if rules.notice_skip_peak and in_peak_hours(now, rules) and now.astimezone(rules.tz).date() not in days:
                    return Plan(Phase.NORMAL, event, "notice setback paused: peak hours of a reference day")
                return Plan(Phase.NOTICE, event)
    return Plan(Phase.NORMAL)


def anchor_event_at(now: datetime, events: Iterable[PeakEvent], rules: Rules) -> PeakEvent | None:
    for event in sorted(events):
        begin, end = anchor_window(event, rules)
        if begin <= now < end:
            return event
    return None


def describe(event: PeakEvent, tz: ZoneInfo) -> str:
    start, end = event.start.astimezone(tz), event.end.astimezone(tz)
    return f"{start:%a %Y-%m-%d %H:%M}-{end:%H:%M} {start.tzname()}"
