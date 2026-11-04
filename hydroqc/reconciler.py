"""Desired-state reconciler.

Runs every few minutes. From the announced events it works out the phase the
house should be in, compares it with what it applied last, and sends commands
only when something changes:

    NORMAL -> NOTICE (min) -> PREHEAT (max) -> EVENT (min) -> NORMAL (restore)

The setpoint you had before is saved when the first phase starts and restored
at the end. In the phases listed in ENFORCE_PHASES the reconciler also corrects
drift (for example the Nest's own schedule changing the setpoint); in the other
phases a manual change is kept until the next phase. A missed run catches up on
the next one.
"""

from __future__ import annotations

import logging
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import Any, Callable
from zoneinfo import ZoneInfo

from .config import Settings, public_view
from .hq import EventSource
from .nest import NestClient, ThermostatStatus, half_degree
from .notify import Notifier
from .planner import (
    PeakEvent,
    Phase,
    Plan,
    Rules,
    anchor_event_at,
    anchor_window,
    describe,
    event_dates,
    notice_start,
    plan_at,
    preheat_start,
    to_utc,
)
from .store import FirestoreStore, StateStore
from .tesla import TeslaClient, TeslaTokens

NEST_KEY = "nest"
TESLA_KEY = "tesla"
REGISTRY_KEY = "known_events"
REGISTRY_DAYS = 8
CHARGING_STATES = ("Charging", "Starting")
PHASE_LABELS = {Phase.NOTICE: "notice setback", Phase.PREHEAT: "pre-heat", Phase.EVENT: "peak event"}

EventProvider = Callable[[datetime], list[PeakEvent]]


def _close(a: float | None, b: float | None, tolerance: float) -> bool:
    return a is not None and b is not None and abs(a - b) <= tolerance


class Reconciler:
    def __init__(
        self,
        settings: Settings,
        store: StateStore,
        events: EventProvider,
        nest: NestClient | None = None,
        tesla: TeslaClient | None = None,
        notifier: Notifier | None = None,
        clock: Callable[[], datetime] | None = None,
        log: logging.Logger | None = None,
    ):
        self.s = settings
        self.store = store
        self.events = events
        self.nest = nest
        self.tesla = tesla
        self.log = log or logging.getLogger("hydroqc")
        self.notifier = notifier or Notifier(None, log=self.log)
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.tz = ZoneInfo(settings.timezone)
        self.rules = Rules.from_settings(settings)

    # --- entry points --------------------------------------------------------
    def run(self) -> dict[str, Any]:
        now = self.clock()
        report: dict[str, Any] = {
            "task": "reconcile",
            "now": now.isoformat(),
            "dry_run": self.s.dry_run,
            "phase": None,
            "actions": [],
            "notes": [],
            "errors": [],
        }
        if not self.s.enabled:
            report["phase"] = "DISABLED"
            return report
        upcoming = self.events(now)
        known = self._register(upcoming, now, report)
        plan = plan_at(now, upcoming, self.rules, event_dates(known, self.tz))
        report["phase"] = plan.phase.value
        if plan.event is not None:
            report["event"] = describe(plan.event, self.tz)
        if plan.reason:
            report["notes"].append(plan.reason)
        if self.s.pause_until is not None and now < self.s.pause_until:
            report["phase"] = "PAUSED"
            report["notes"].append(f"paused until {self.s.pause_until.astimezone(self.tz):%Y-%m-%d %H:%M}")
            return report
        if self.nest is not None:
            self._guarded(NEST_KEY, report, self._reconcile_nest, plan, now)
        if self.tesla is not None:
            self._guarded(TESLA_KEY, report, self._reconcile_tesla, plan, upcoming, now)
        return report

    def status(self) -> dict[str, Any]:
        """Effective settings, upcoming events with their plan, and the stored state."""
        now = self.clock()
        upcoming = self.events(now)
        known = self._registry_events() + upcoming
        plan = plan_at(now, upcoming, self.rules, event_dates(known, self.tz))
        return {
            "task": "status",
            "now": now.isoformat(),
            "phase": plan.phase.value,
            "event": describe(plan.event, self.tz) if plan.event else None,
            "upcoming": [{"event": describe(e, self.tz), "plan": self.timeline(e, now)} for e in upcoming],
            "settings": public_view(self.s),
            "state": {"nest": self.store.get(NEST_KEY), "tesla": self.store.get(TESLA_KEY)},
        }

    def keepalive(self) -> dict[str, Any]:
        """Use the refresh tokens once a month so they never expire between winters."""
        report: dict[str, Any] = {"task": "keepalive", "now": self.clock().isoformat(), "refreshed": [], "errors": []}
        if self.nest is not None:
            try:
                self.nest.refresh_token()
                report["refreshed"].append("google")
            except Exception as exc:
                report["errors"].append(f"google: {type(exc).__name__}: {exc}")
        if self.tesla is not None and self.tesla.tokens is not None:
            try:
                self.tesla.tokens.refresh()
                report["refreshed"].append("tesla")
            except Exception as exc:
                report["errors"].append(f"tesla: {type(exc).__name__}: {exc}")
        if report["errors"]:
            self.notifier.send("HydroQC token keep-alive failed", "\n".join(report["errors"]), priority="high")
        return report

    def timeline(self, event: PeakEvent, now: datetime) -> list[str]:
        """Human-readable plan for one event, used in notifications and the status view."""
        s, rules = self.s, self.rules

        def at(when: datetime) -> str:
            return when.astimezone(self.tz).strftime("%a %H:%M")

        low = "Eco" if s.setback_mode == "eco" else f"{s.min_temp_c:.1f} °C"
        high = f"{s.max_temp_c:.1f} °C"
        if s.preheat_delta_c > 0:
            high = f"setpoint + {s.preheat_delta_c:.1f} °C (max {s.max_temp_c:.1f} °C)"
        begin_preheat = preheat_start(event, rules)
        anchor_begin, anchor_end = anchor_window(event, rules)
        lines = [f"Peak event {describe(event, self.tz)}"]
        if self.nest is not None:
            if rules.notice_setback:
                begin = notice_start(event, rules, now)
                if begin < begin_preheat:
                    pause = " (normal during peak hours of days without an event)" if rules.notice_skip_peak else ""
                    lines.append(f"Thermostat {low} from {at(begin)} to {at(begin_preheat)}{pause}")
            lines.append(
                f"Thermostat {high} from {at(begin_preheat)} to {at(event.start)} "
                f"(anchor window {at(anchor_begin)} to {at(anchor_end)})"
            )
            restore = f"{s.restore_c:.1f} °C" if s.restore_c is not None else "the setpoint saved before"
            lines.append(f"Thermostat {low} during the event, then back to {restore}")
        if self.tesla is not None:
            if s.tesla.anchor_charge:
                lines.append(f"Tesla starts charging at {at(anchor_begin)} if plugged in")
            if s.tesla.hold_during_event:
                lines.append("Tesla charging on hold during the event, resumed afterwards")
        return lines

    # --- helpers ----------------------------------------------------------------
    def _registry_events(self) -> list[PeakEvent]:
        return [PeakEvent.from_dict(item) for item in self.store.get(REGISTRY_KEY).get("events", [])]

    def _register(self, upcoming: list[PeakEvent], now: datetime, report: dict[str, Any]) -> list[PeakEvent]:
        """Remember every event seen (for event days and new-event alerts)."""
        items = list(self.store.get(REGISTRY_KEY).get("events", []))
        seen = {PeakEvent.from_dict(item).id for item in items}
        changed = False
        for event in upcoming:
            if event.id in seen:
                continue
            items.append({**event.to_dict(), "first_seen": now.isoformat()})
            seen.add(event.id)
            changed = True
            report["notes"].append(f"new event announced: {describe(event, self.tz)}")
            if self.s.notify_on_new_event:
                self.notifier.send("HydroQC: peak event announced", "\n".join(self.timeline(event, now)))
        cutoff = now - timedelta(days=REGISTRY_DAYS)
        kept = [item for item in items if to_utc(item["end"]) >= cutoff]
        if changed or len(kept) != len(items):
            self.store.set(REGISTRY_KEY, {"events": kept})
        return [PeakEvent.from_dict(item) for item in kept]

    def _guarded(self, device: str, report: dict[str, Any], fn: Callable[..., None], *args: Any) -> None:
        first_new = len(report["actions"])
        try:
            fn(report, *args)
        except Exception as exc:
            message = f"{device}: {type(exc).__name__}: {exc}"
            report["errors"].append(message)
            self.log.error(message)
            state = self.store.get(device)
            if state.get("last_error") != message:  # notify once per distinct error
                state["last_error"] = message
                self.store.set(device, state)
                self.notifier.send(f"HydroQC {device} error", message, priority="high")
        actions = report["actions"][first_new:]
        if actions:
            lines = ([report["event"]] if report.get("event") else []) + actions
            prefix = "[DRY RUN] " if self.s.dry_run else ""
            self.notifier.send(f"HydroQC {device}: {report['phase']}", prefix + "\n".join(lines))

    def _act(self, report: dict[str, Any], device: str, label: str, fn: Callable[..., Any], *args: Any) -> None:
        text = f"{device}: {label}"
        if self.s.dry_run:
            report["actions"].append(f"DRY-RUN {text}")
            self.log.info("DRY-RUN %s", text)
            return
        fn(*args)
        report["actions"].append(text)
        self.log.info(text)

    def _note(self, report: dict[str, Any], device: str, note: str | None) -> None:
        if note:
            report["notes"].append(f"{device}: {note}")
            self.log.info("%s: %s", device, note)

    def _save(self, key: str, state: dict[str, Any], now: datetime) -> None:
        state["updated_at"] = now.isoformat()
        state["last_error"] = None
        self.store.set(key, state)

    # --- Nest ---------------------------------------------------------------------
    def _nest_status(self, st: dict[str, Any]) -> ThermostatStatus:
        status = self.nest.status()
        target = st.get("target") if st.get("session") else None
        if self.s.dry_run and target:  # pretend our simulated commands happened
            if target["eco"]:
                status = replace(status, eco="MANUAL_ECO")
            else:
                status = replace(status, eco="OFF", heat_c=target["heat_c"])
        return status

    def _nest_target(self, phase: Phase, st: dict[str, Any]) -> dict[str, Any]:
        if phase is Phase.PREHEAT:
            goal = self.s.max_temp_c
            saved = st.get("saved_heat_c")
            if self.s.preheat_delta_c > 0 and saved is not None:
                goal = min(saved + self.s.preheat_delta_c, self.s.max_temp_c)
            return {"eco": False, "heat_c": half_degree(goal)}
        if self.s.setback_mode == "eco":
            return {"eco": True, "heat_c": None}
        return {"eco": False, "heat_c": half_degree(self.s.min_temp_c)}

    def _matches(self, status: ThermostatStatus, target: dict[str, Any]) -> bool:
        if target["eco"]:
            return status.eco == "MANUAL_ECO"
        return status.eco != "MANUAL_ECO" and _close(status.heat_c, target["heat_c"], self.s.tolerance_c)

    def _reconcile_nest(self, report: dict[str, Any], plan: Plan, now: datetime) -> None:
        st = self.store.get(NEST_KEY)
        if plan.phase is Phase.NORMAL:
            if st.get("session"):
                st = self._nest_restore(report, st, now)
                self._note(report, NEST_KEY, st.get("note"))
                self._save(NEST_KEY, st, now)
            return
        event = plan.event
        if not st.get("session") and st.get("skip_event_id") == event.id:
            return
        status = self._nest_status(st)
        if not st.get("session"):
            reason = None
            if status.mode != "HEAT":
                reason = f"thermostat mode is {status.mode}"
            elif status.eco == "MANUAL_ECO":
                reason = "Eco was already on"
            if reason:
                st = {"session": False, "skip_event_id": event.id, "note": f"event left alone: {reason}"}
                self._note(report, NEST_KEY, st["note"])
                self._save(NEST_KEY, st, now)
                return
            st = {
                "session": True,
                "saved_heat_c": status.heat_c,
                "eco_by_us": False,
                "phase": None,
                "event_id": None,
                "target": None,
                "overridden": False,
                "note": None,
            }
        target = self._nest_target(plan.phase, st)
        label = PHASE_LABELS[plan.phase]
        if plan.phase.value != st.get("phase") or event.id != st.get("event_id"):
            self._nest_apply(report, status, target, st, label)
            st.update(phase=plan.phase.value, event_id=event.id, target=target, overridden=False, note=None)
        elif self.s.dry_run or self._matches(status, target):
            return
        elif plan.phase.value.lower() in self.s.enforce_phases:
            self._nest_apply(report, status, target, st, f"{label} (re-applied after a change)")
            st["target"] = target
        elif not st.get("overridden"):
            st.update(overridden=True, note=f"manual change kept until the next phase ({label})")
            self._note(report, NEST_KEY, st["note"])
        else:
            return
        self._save(NEST_KEY, st, now)

    def _nest_apply(
        self, report: dict[str, Any], status: ThermostatStatus, target: dict[str, Any], st: dict[str, Any], label: str
    ) -> None:
        if target["eco"]:
            if status.eco != "MANUAL_ECO":
                self._act(report, NEST_KEY, f"{label}: Eco on", self.nest.set_eco, True)
                st["eco_by_us"] = True
            return
        if status.eco == "MANUAL_ECO":
            self._act(report, NEST_KEY, f"{label}: Eco off", self.nest.set_eco, False)
            st["eco_by_us"] = False
        elif _close(status.heat_c, target["heat_c"], self.s.tolerance_c):
            return
        self._act(report, NEST_KEY, f"{label}: {target['heat_c']:.1f} C", self.nest.set_heat, target["heat_c"])

    def _nest_restore(self, report: dict[str, Any], st: dict[str, Any], now: datetime) -> dict[str, Any]:
        status = self._nest_status(st)
        restore_to = self.s.restore_c if self.s.restore_c is not None else st.get("saved_heat_c")
        idle: dict[str, Any] = {"session": False, "event_id": st.get("event_id"), "skip_event_id": None, "note": None}
        if st.get("eco_by_us") and status.eco == "MANUAL_ECO":
            self._act(report, NEST_KEY, "back to normal: Eco off", self.nest.set_eco, False)
            st["eco_by_us"] = False
            self._save(NEST_KEY, st, now)  # keep progress if the next command fails
            status = replace(status, eco="OFF")
        if status.eco == "MANUAL_ECO":
            idle["note"] = "Eco was turned on by someone else; left as is"
        elif restore_to is not None and status.mode == "HEAT" and not _close(status.heat_c, restore_to, self.s.tolerance_c):
            target = half_degree(restore_to)
            self._act(report, NEST_KEY, f"back to normal: {target:.1f} C", self.nest.set_heat, target)
        return idle

    # --- Tesla ---------------------------------------------------------------------
    def _reconcile_tesla(self, report: dict[str, Any], plan: Plan, upcoming: list[PeakEvent], now: datetime) -> None:
        cfg = self.s.tesla
        st = self.store.get(TESLA_KEY)
        mode = st.get("mode", "NORMAL")
        desired, event = "NORMAL", None
        if plan.phase is Phase.EVENT and cfg.hold_during_event:
            desired, event = "HOLD", plan.event
        elif cfg.anchor_charge:
            anchor_event = anchor_event_at(now, upcoming, self.rules)
            if anchor_event is not None:
                desired, event = "CHARGE", anchor_event
        if mode == "HOLD" and (desired != "HOLD" or st.get("event_id") != event.id):
            st = self._tesla_resume(report, st, now)
            self._note(report, TESLA_KEY, st.get("note"))
            self._save(TESLA_KEY, st, now)
            mode = "NORMAL"
        if desired == "NORMAL":
            if mode != "NORMAL":  # anchor window over: a car we started keeps charging
                self._save(TESLA_KEY, {"mode": "NORMAL", "event_id": st.get("event_id")}, now)
            return
        if mode != desired or st.get("event_id") != event.id:
            st = {
                "mode": desired,
                "event_id": event.id,
                "event_end": event.end.isoformat(),
                "stopped_by_us": False,
                "started_by_us": False,
                "woke": False,
            }
        if desired == "HOLD":
            self._tesla_hold(report, st)
        else:
            self._tesla_charge(report, st, now)
        self._save(TESLA_KEY, st, now)

    def _tesla_charge(self, report: dict[str, Any], st: dict[str, Any], now: datetime) -> None:
        vehicle = self.tesla.vehicle_state()
        st["vehicle_state"] = vehicle
        if vehicle != "online":
            if st.get("woke"):
                return
            st["woke"] = True
            self._save(TESLA_KEY, st, now)  # one wake per anchor window, even if it fails
            self._act(report, TESLA_KEY, "wake vehicle (anchor window)", self.tesla.wake)
            if self.s.dry_run:
                return
        charge = self.tesla.charge_state()
        state = charge.get("charging_state")
        st["charging_state"] = state
        level, limit = charge.get("battery_level"), charge.get("charge_limit_soc")
        if state == "Stopped" and not st.get("started_by_us") and (level is None or limit is None or level < limit):
            self._act(report, TESLA_KEY, "start charging (anchor window)", self.tesla.command, "charge_start")
            st["started_by_us"] = True

    def _tesla_hold(self, report: dict[str, Any], st: dict[str, Any]) -> None:
        vehicle = self.tesla.vehicle_state()
        st["vehicle_state"] = vehicle
        if vehicle != "online":
            return  # a sleeping car is not charging
        charge = self.tesla.charge_state()
        st["charging_state"] = charge.get("charging_state")
        if charge.get("charging_state") in CHARGING_STATES:
            if self.s.dry_run and st.get("stopped_by_us"):
                return  # already simulated once for this event
            self._act(report, TESLA_KEY, "stop charging (peak event)", self.tesla.command, "charge_stop")
            st["stopped_by_us"] = True

    def _tesla_resume(self, report: dict[str, Any], st: dict[str, Any], now: datetime) -> dict[str, Any]:
        idle: dict[str, Any] = {"mode": "NORMAL", "event_id": st.get("event_id"), "note": None}
        if not st.get("stopped_by_us"):
            return idle
        end = st.get("event_end")
        if end and now - to_utc(end) > timedelta(minutes=self.s.tesla.resume_grace_minutes):
            idle["note"] = "charging not resumed: TESLA_RESUME_GRACE_MINUTES elapsed"
            return idle
        if self.s.dry_run:
            self._act(report, TESLA_KEY, "resume charging (event over)", lambda: None)
            return idle
        if self.tesla.vehicle_state() != "online":
            self._act(report, TESLA_KEY, "wake vehicle", self.tesla.wake)
        charge = self.tesla.charge_state()
        state = charge.get("charging_state")
        level, limit = charge.get("battery_level"), charge.get("charge_limit_soc")
        if state == "Stopped" and (level is None or limit is None or level < limit):
            self._act(report, TESLA_KEY, "resume charging (event over)", self.tesla.command, "charge_start")
        else:
            idle["note"] = f"charging not resumed: state {state}, battery {level}%, limit {limit}%"
        return idle


def build(settings: Settings, store: StateStore | None = None, log: logging.Logger | None = None) -> Reconciler:
    """Wire the production dependencies from settings."""
    log = log or logging.getLogger("hydroqc")
    store = store if store is not None else FirestoreStore(settings.state_collection)
    nest = NestClient(settings.nest) if settings.nest.enabled else None
    tesla = None
    cfg = settings.tesla
    if cfg.mode != "disabled":
        tokens = None if (cfg.mode == "proxy" and cfg.proxy_token) else TeslaTokens(cfg, store)
        tesla = TeslaClient(cfg, tokens)
    return Reconciler(
        settings,
        store,
        EventSource(settings, store, log),
        nest=nest,
        tesla=tesla,
        notifier=Notifier(settings.notify_url, settings.notify_token, log),
        log=log,
    )
