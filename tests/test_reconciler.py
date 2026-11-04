import unittest
from dataclasses import replace
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from hydroqc.config import Settings
from hydroqc.nest import ThermostatStatus
from hydroqc.planner import PeakEvent
from hydroqc.reconciler import Reconciler
from hydroqc.store import MemoryStore

TZ = ZoneInfo("America/Toronto")
UTC = timezone.utc

# Dummy values only: the fakes below never call Google or Tesla.
BASE_ENV = {
    "DRY_RUN": "false",
    "NEST_PROJECT_ID": "test-project",
    "GOOGLE_CLIENT_ID": "test-client",
    "GOOGLE_CLIENT_SECRET": "test-secret",
    "GOOGLE_REFRESH_TOKEN": "test-refresh",
}
NO_NOTICE = {"NOTICE_SETBACK": "false"}


def local(d, h, mi=0):
    return datetime(2026, 12, d, h, mi, tzinfo=TZ).astimezone(UTC)


MORNING = PeakEvent(local(16, 6), local(16, 10), "CPC-D")  # announced on the 15th


class FakeNest:
    def __init__(self, mode="HEAT", eco="OFF", heat=20.5):
        self.state = ThermostatStatus(mode=mode, eco=eco, heat_c=heat, ambient_c=20.5)
        self.calls = []
        self.fail_next = None

    def status(self):
        return self.state

    def set_heat(self, celsius):
        self._maybe_fail("heat")
        self.calls.append(("heat", celsius))
        self.state = replace(self.state, heat_c=celsius)

    def set_eco(self, on):
        self._maybe_fail("eco")
        self.calls.append(("eco", on))
        self.state = replace(self.state, eco="MANUAL_ECO" if on else "OFF")

    def refresh_token(self):
        self.calls.append(("refresh",))

    def _maybe_fail(self, name):
        if self.fail_next == name:
            self.fail_next = None
            raise RuntimeError(f"simulated {name} failure")


class FakeTesla:
    tokens = None

    def __init__(self, vehicle="online", charging="Charging", level=50, limit=80):
        self.vehicle, self.charging, self.level, self.limit = vehicle, charging, level, limit
        self.calls = []

    def vehicle_state(self):
        return self.vehicle

    def charge_state(self):
        return {"charging_state": self.charging, "battery_level": self.level, "charge_limit_soc": self.limit}

    def wake(self):
        self.calls.append(("wake",))
        self.vehicle = "online"

    def command(self, name):
        self.calls.append((name,))
        self.charging = "Stopped" if name == "charge_stop" else "Charging"


class FakeNotifier:
    def __init__(self):
        self.messages = []

    def send(self, title, message, priority="default"):
        self.messages.append((title, message))


class Harness:
    def __init__(self, env=None, nest=None, tesla=None, events=(MORNING,)):
        self.settings = Settings.from_env({**BASE_ENV, **(env or {})})
        self.store = MemoryStore()
        self.notifier = FakeNotifier()
        self.now = local(15, 0)
        self.reconciler = Reconciler(
            self.settings,
            self.store,
            lambda now: list(events),
            nest=nest,
            tesla=tesla,
            notifier=self.notifier,
            clock=lambda: self.now,
        )

    def tick(self, when):
        self.now = when
        return self.reconciler.run()

    def ticks(self, *whens):
        return [self.tick(when) for when in whens]


def heats(nest):
    return [value for kind, value in nest.calls if kind == "heat"]


class MaximizeTests(unittest.TestCase):
    """Defaults: setback to MIN_TEMP_C when announced, MAX_TEMP_C over the whole anchor, MIN during the event."""

    def test_full_cycle_from_announcement_to_restore(self):
        nest = FakeNest(heat=20.5)
        h = Harness(nest=nest)
        h.tick(local(15, 13))  # announced: setback right away
        h.tick(local(15, 13, 5))  # steady
        h.tick(local(15, 16))  # peak hours of a reference day: back to normal
        h.tick(local(15, 20))  # setback again
        h.tick(local(16, 1))  # anchor window: heat to the maximum
        h.tick(local(16, 6))  # event: minimum
        h.tick(local(16, 10))  # restore
        h.tick(local(16, 10, 5))
        self.assertEqual(heats(nest), [17.0, 20.5, 17.0, 23.0, 17.0, 20.5])

    def test_enforced_phase_corrects_the_nest_schedule(self):
        nest = FakeNest()
        h = Harness(nest=nest, env=NO_NOTICE)
        h.tick(local(16, 1))
        nest.state = replace(nest.state, heat_c=21.0)  # the Nest schedule changes the setpoint
        report = h.tick(local(16, 5, 30))
        self.assertEqual(heats(nest), [23.0, 23.0])
        self.assertTrue(any("re-applied" in action for action in report["actions"]))

    def test_manual_change_is_kept_in_a_phase_that_is_not_enforced(self):
        nest = FakeNest()
        h = Harness(nest=nest)
        h.tick(local(15, 21))
        nest.state = replace(nest.state, heat_c=21.0)  # someone warms the house in the evening
        report = h.tick(local(15, 21, 5))
        h.tick(local(15, 21, 10))
        self.assertEqual(heats(nest), [17.0])
        self.assertTrue(any("kept until the next phase" in note for note in report["notes"]))
        h.tick(local(16, 1))  # next phase: pre-heat applies again
        self.assertEqual(heats(nest), [17.0, 23.0])

    def test_eco_setback_mode(self):
        nest = FakeNest()
        h = Harness(nest=nest, env={**NO_NOTICE, "SETBACK_MODE": "eco"})
        h.ticks(local(16, 1), local(16, 6), local(16, 10))
        self.assertEqual(nest.calls, [("heat", 23.0), ("eco", True), ("eco", False), ("heat", 20.5)])

    def test_classic_two_hour_boost(self):
        nest = FakeNest(heat=20.5)
        env = {**NO_NOTICE, "PREHEAT_START": "120", "PREHEAT_DELTA_C": "1.5"}
        h = Harness(nest=nest, env=env)
        h.ticks(local(16, 3, 59), local(16, 4), local(16, 6), local(16, 10))
        self.assertEqual(heats(nest), [22.0, 17.0, 20.5])

    def test_restore_to_a_fixed_temperature(self):
        nest = FakeNest(heat=20.5)
        h = Harness(nest=nest, env={**NO_NOTICE, "RESTORE_C": "20"})
        h.ticks(local(16, 1), local(16, 6), local(16, 10))
        self.assertEqual(heats(nest)[-1], 20.0)

    def test_event_left_alone_when_eco_was_already_on(self):
        nest = FakeNest(eco="MANUAL_ECO")
        h = Harness(nest=nest)
        report = h.tick(local(15, 13))
        h.ticks(local(16, 1), local(16, 6), local(16, 10))
        self.assertEqual(nest.calls, [])
        self.assertTrue(any("left alone" in note for note in report["notes"]))

    def test_event_left_alone_when_heating_is_off(self):
        nest = FakeNest(mode="OFF")
        h = Harness(nest=nest)
        h.ticks(local(15, 13), local(16, 1), local(16, 6), local(16, 10))
        self.assertEqual(nest.calls, [])

    def test_failed_command_is_retried_on_the_next_run(self):
        nest = FakeNest()
        h = Harness(nest=nest, env=NO_NOTICE)
        nest.fail_next = "heat"
        self.assertTrue(h.tick(local(16, 1))["errors"])
        h.tick(local(16, 1, 5))
        self.assertEqual(heats(nest), [23.0])

    def test_restore_finishes_after_a_partial_failure(self):
        nest = FakeNest()
        h = Harness(nest=nest, env={**NO_NOTICE, "SETBACK_MODE": "eco"})
        h.ticks(local(16, 1), local(16, 6))
        nest.fail_next = "heat"  # Eco off succeeds, restoring the setpoint fails
        self.assertTrue(h.tick(local(16, 10))["errors"])
        h.tick(local(16, 10, 5))
        self.assertEqual(nest.calls[-2:], [("eco", False), ("heat", 20.5)])

    def test_pause_until(self):
        nest = FakeNest()
        h = Harness(nest=nest, env={**NO_NOTICE, "PAUSE_UNTIL": "2026-12-16T02:00"})
        self.assertEqual(h.tick(local(16, 1))["phase"], "PAUSED")
        self.assertEqual(nest.calls, [])
        h.tick(local(16, 2))
        self.assertEqual(heats(nest), [23.0])

    def test_kill_switch(self):
        nest = FakeNest()
        h = Harness(nest=nest, env={"AUTOMATION_ENABLED": "false"})
        self.assertEqual(h.tick(local(16, 6))["phase"], "DISABLED")
        self.assertEqual(nest.calls, [])

    def test_dry_run_sends_nothing_but_reports_every_step(self):
        nest = FakeNest(heat=20.5)
        tesla = FakeTesla()
        h = Harness(env={"DRY_RUN": "true"}, nest=nest, tesla=tesla)
        actions = [a for r in h.ticks(local(15, 13), local(16, 1), local(16, 6), local(16, 6, 5), local(16, 10)) for a in r["actions"]]
        self.assertEqual((nest.calls, tesla.calls), ([], []))
        self.assertTrue(all(action.startswith("DRY-RUN") for action in actions))
        for expected in ("notice setback: 17.0 C", "pre-heat: 23.0 C", "peak event: 17.0 C", "back to normal: 20.5 C"):
            self.assertTrue(any(expected in a for a in actions), expected)
        self.assertEqual(len([a for a in actions if "stop charging" in a]), 1)

    def test_new_event_is_announced_once_with_its_plan(self):
        h = Harness(nest=FakeNest())
        h.ticks(local(15, 13), local(15, 13, 5))
        announced = [m for t, m in h.notifier.messages if t == "HydroQC: peak event announced"]
        self.assertEqual(len(announced), 1)
        self.assertIn("23.0 °C", announced[0])
        self.assertIn("anchor window Wed 01:00 to Wed 04:00", announced[0])

    def test_status_view(self):
        h = Harness(nest=FakeNest())
        h.now = local(15, 13)
        status = h.reconciler.status()
        self.assertEqual(status["phase"], "NOTICE")
        self.assertEqual(len(status["upcoming"]), 1)
        self.assertNotIn("client_secret", str(status["settings"]))

    def test_keepalive_refreshes_tokens(self):
        h = Harness(nest=FakeNest())
        self.assertEqual(h.reconciler.keepalive()["refreshed"], ["google"])


class TeslaTests(unittest.TestCase):
    def test_holds_during_event_and_resumes_after(self):
        tesla = FakeTesla(charging="Charging")
        h = Harness(tesla=tesla)
        h.tick(local(16, 5))
        self.assertEqual(tesla.calls, [])
        h.ticks(local(16, 6), local(16, 6, 5))
        self.assertEqual(tesla.calls, [("charge_stop",)])
        h.tick(local(16, 10))
        self.assertEqual(tesla.calls[-1], ("charge_start",))

    def test_sleeping_car_is_left_alone(self):
        tesla = FakeTesla(vehicle="asleep")
        h = Harness(tesla=tesla)
        h.ticks(local(16, 6), local(16, 8), local(16, 10))
        self.assertEqual(tesla.calls, [])

    def test_car_plugged_in_mid_event_is_stopped(self):
        tesla = FakeTesla(charging="Disconnected")
        h = Harness(tesla=tesla)
        h.tick(local(16, 6))
        tesla.charging = "Charging"
        h.ticks(local(16, 7), local(16, 10))
        self.assertEqual(tesla.calls, [("charge_stop",), ("charge_start",)])

    def test_wakes_car_before_resuming(self):
        tesla = FakeTesla()
        h = Harness(tesla=tesla)
        h.tick(local(16, 6))
        tesla.vehicle = "asleep"
        h.tick(local(16, 10))
        self.assertEqual(tesla.calls, [("charge_stop",), ("wake",), ("charge_start",)])

    def test_unplugged_car_is_not_restarted(self):
        tesla = FakeTesla()
        h = Harness(tesla=tesla)
        h.tick(local(16, 6))
        tesla.charging = "Disconnected"
        report = h.tick(local(16, 10))
        self.assertEqual(tesla.calls, [("charge_stop",)])
        self.assertTrue(any("not resumed" in note for note in report["notes"]))

    def test_gives_up_resuming_after_grace_period(self):
        tesla = FakeTesla()
        h = Harness(tesla=tesla)
        h.ticks(local(16, 6), local(16, 12))
        self.assertEqual(tesla.calls, [("charge_stop",)])

    def test_anchor_charge_then_hold_then_resume(self):
        tesla = FakeTesla(charging="Stopped")
        h = Harness(tesla=tesla, env={"TESLA_ANCHOR_CHARGE": "true"})
        h.ticks(local(16, 0, 55), local(16, 1), local(16, 2), local(16, 4), local(16, 6), local(16, 10))
        self.assertEqual(tesla.calls, [("charge_start",), ("charge_stop",), ("charge_start",)])

    def test_anchor_charge_wakes_a_sleeping_car_once(self):
        tesla = FakeTesla(vehicle="asleep", charging="Stopped")
        h = Harness(tesla=tesla, env={"TESLA_ANCHOR_CHARGE": "true", "TESLA_HOLD_DURING_EVENT": "false"})
        h.ticks(local(16, 1), local(16, 1, 5))
        self.assertEqual(tesla.calls, [("wake",), ("charge_start",)])


if __name__ == "__main__":
    unittest.main()
