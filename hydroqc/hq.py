"""Hydro-Quebec open data: peak demand events (public API, no authentication)."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Callable

from .config import Settings
from .httpclient import request_json
from .planner import PeakEvent, parse_hq_records, to_utc
from .store import StateStore

EVENTS_KEY = "events"

Fetcher = Callable[[str, str], list[PeakEvent]]


def offer_matches(name: str, offer: str) -> bool:
    """True for the offer code itself and for its long name, e.g. "Crédit hivernal Résidentiel (CPC-D)".

    Hydro-Quebec's 2026-2027 offer list names the Winter Credit signal that way,
    where earlier seasons used the bare code "CPC-D".
    """
    name = name.strip()
    return name == offer or name.endswith(f"({offer})")


def fetch_events(api_url: str, offer: str, timeout: float = 20) -> list[PeakEvent]:
    """Upcoming and in-progress events for one offer (e.g. CPC-D = Winter Credit, Rate D).

    The server-side `like` also matches the offer's long name. The exact check
    after it keeps any other offer whose name merely contains the same words out.
    """
    safe_offer = offer.replace("\\", "\\\\").replace('"', '\\"')
    params = {
        "where": f'offre like "{safe_offer}" and datefin > now()',
        "order_by": "datedebut",
        "limit": "20",
    }
    data = request_json("GET", api_url, params=params, timeout=timeout)
    records = [r for r in data.get("results") or [] if offer_matches(str(r.get("offre") or ""), offer)]
    unique: dict[tuple[datetime, datetime], PeakEvent] = {}
    for event in parse_hq_records(records):  # one event even if both names list it
        unique.setdefault((event.start, event.end), event)
    return sorted(unique.values())


class EventSource:
    """Fetches events at most every HQ_REFRESH_MINUTES and caches them in the state store.

    If Hydro-Quebec's API is unreachable, the last cached list is used, so an
    announced event still runs during an outage.
    """

    def __init__(
        self,
        settings: Settings,
        store: StateStore,
        log: logging.Logger | None = None,
        fetch: Fetcher = fetch_events,
    ):
        self.settings = settings
        self.store = store
        self.log = log or logging.getLogger("hydroqc")
        self.fetch = fetch

    def __call__(self, now: datetime) -> list[PeakEvent]:
        offer = self.settings.hq_offer
        cache = self.store.get(EVENTS_KEY)
        same_offer = cache.get("offer") == offer
        stale = True
        if same_offer and cache.get("fetched_at"):
            age = now - to_utc(cache["fetched_at"])
            stale = age < timedelta(0) or age >= timedelta(minutes=self.settings.hq_refresh_minutes)
        if stale:
            try:
                events = self.fetch(self.settings.hq_api_url, offer)
            except Exception as exc:
                self.log.warning("Hydro-Quebec fetch failed (%s); using cached events", exc)
            else:
                self.store.set(
                    EVENTS_KEY,
                    {
                        "offer": offer,
                        "fetched_at": now.isoformat(),
                        "events": [event.to_dict() for event in events],
                    },
                )
                return events
        if not same_offer:
            return []
        return [PeakEvent.from_dict(item) for item in cache.get("events", [])]
