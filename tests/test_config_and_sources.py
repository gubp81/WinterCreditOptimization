import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from hydroqc.config import ConfigError, Settings, apply_runtime_overrides, public_view
from hydroqc.hq import EventSource, fetch_events, offer_matches
from hydroqc.planner import PeakEvent
from hydroqc.store import MemoryStore
from hydroqc.tesla import TeslaTokens

UTC = timezone.utc
NO_NEST = {"NEST_ENABLED": "false"}


class ConfigTests(unittest.TestCase):
    def test_defaults_maximize_credits_but_start_in_dry_run(self):
        s = Settings.from_env(NO_NEST)
        self.assertTrue(s.dry_run)
        self.assertEqual((s.min_temp_c, s.max_temp_c, s.setback_mode), (17.0, 23.0, "setpoint"))
        self.assertIsNone(s.preheat_minutes)  # from the anchor window start
        self.assertTrue(s.notice_setback and s.notice_skip_peak)
        self.assertEqual(s.enforce_phases, frozenset({"preheat", "event"}))
        self.assertEqual(s.peak_hours, ((6.0, 10.0), (16.0, 20.0)))
        self.assertEqual(s.tesla.mode, "disabled")

    def test_missing_nest_parameters_are_listed(self):
        with self.assertRaises(ConfigError) as ctx:
            Settings.from_env({})
        for name in ("NEST_PROJECT_ID", "GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET", "GOOGLE_REFRESH_TOKEN"):
            self.assertIn(name, str(ctx.exception))

    def test_tesla_fleet_parameters_are_required(self):
        with self.assertRaises(ConfigError) as ctx:
            Settings.from_env({**NO_NEST, "TESLA_MODE": "fleet"})
        for name in ("TESLA_VIN", "TESLA_CLIENT_ID", "TESLA_PRIVATE_KEY"):
            self.assertIn(name, str(ctx.exception))

    def test_tesla_proxy_accepts_a_static_token(self):
        s = Settings.from_env({**NO_NEST, "TESLA_MODE": "proxy", "TESLA_VIN": "VIN", "TESLA_PROXY_URL": "https://proxy.example", "TESLA_PROXY_TOKEN": "t"})
        self.assertEqual(s.tesla.mode, "proxy")

    def test_parsing_of_structured_values(self):
        s = Settings.from_env({**NO_NEST, "PEAK_HOURS": "06:30-10:00, 16-20", "ENFORCE_PHASES": "all",
                               "PREHEAT_START": "90", "PAUSE_UNTIL": "2026-12-15T22:00"})
        self.assertEqual(s.peak_hours, ((6.5, 10.0), (16.0, 20.0)))
        self.assertEqual(s.enforce_phases, frozenset({"notice", "preheat", "event"}))
        self.assertEqual(s.preheat_minutes, 90)
        self.assertEqual(s.pause_until.utcoffset(), timedelta(hours=-5))  # local (EST) when no offset is given

    def test_invalid_values_are_rejected(self):
        for env in (
            {"SETBACK_MODE": "off"},
            {"DRY_RUN": "maybe"},
            {"MIN_TEMP_C": "24", "MAX_TEMP_C": "22"},
            {"PREHEAT_START": "soon"},
            {"ENFORCE_PHASES": "always"},
            {"PEAK_HOURS": "10-06"},
            {"TIMEZONE": "Mars/Base"},
            {"TESLA_MODE": "ble"},
        ):
            with self.subTest(env=env), self.assertRaises(ConfigError):
                Settings.from_env({**NO_NEST, **env})


class RuntimeOverrideTests(unittest.TestCase):
    env = {**NO_NEST, "MIN_TEMP_C": "17"}

    def test_overrides_apply_and_typed_values_are_accepted(self):
        base = Settings.from_env(self.env)
        s, warning = apply_runtime_overrides(base, self.env, {"MIN_TEMP_C": 16, "NOTICE_SETBACK": False, "_comment": "x"})
        self.assertEqual((s.min_temp_c, s.notice_setback, warning), (16.0, False, None))

    def test_deploy_time_keys_are_skipped_with_a_warning(self):
        base = Settings.from_env(self.env)
        s, warning = apply_runtime_overrides(base, self.env, {"MAX_TEMP_C": "24", "NEST_PROJECT_ID": "x"})
        self.assertEqual(s.max_temp_c, 24.0)
        self.assertIn("NEST_PROJECT_ID", warning)

    def test_invalid_overrides_keep_the_deployed_settings(self):
        base = Settings.from_env(self.env)
        s, warning = apply_runtime_overrides(base, self.env, {"MIN_TEMP_C": "30"})
        self.assertIs(s, base)
        self.assertIn("ignored", warning)

    def test_public_view_hides_secrets(self):
        s = Settings.from_env({**NO_NEST, "NOTIFY_URL": "https://ntfy.example/secret-topic", "TESLA_REFRESH_TOKEN": "tok"})
        text = str(public_view(s))
        self.assertNotIn("secret-topic", text)
        self.assertNotIn("tok'", text)
        self.assertIn("min_temp_c", text)


class EventSourceTests(unittest.TestCase):
    def setUp(self):
        self.store = MemoryStore()
        self.calls = 0
        self.fail = False
        self.event = PeakEvent(datetime(2026, 12, 15, 11, tzinfo=UTC), datetime(2026, 12, 15, 15, tzinfo=UTC), "CPC-D")

    def fetch(self, url, offer):
        self.calls += 1
        if self.fail:
            raise OSError("network down")
        return [self.event]

    def test_caches_between_refreshes_and_survives_outages(self):
        source = EventSource(Settings.from_env(NO_NEST), self.store, fetch=self.fetch)
        t0 = datetime(2026, 12, 14, 12, tzinfo=UTC)
        self.assertEqual(source(t0), [self.event])
        self.assertEqual(source(t0 + timedelta(minutes=10)), [self.event])
        self.assertEqual(self.calls, 1)
        self.fail = True
        self.assertEqual(source(t0 + timedelta(minutes=45)), [self.event])
        self.assertEqual(self.calls, 2)

    def test_changing_offer_ignores_the_old_cache(self):
        EventSource(Settings.from_env(NO_NEST), self.store, fetch=self.fetch)(datetime(2026, 12, 14, 12, tzinfo=UTC))
        self.fail = True
        other = Settings.from_env({**NO_NEST, "HQ_OFFER": "TPC-DPC"})
        self.assertEqual(EventSource(other, self.store, fetch=self.fetch)(datetime(2026, 12, 14, 12, 5, tzinfo=UTC)), [])


class FeedTests(unittest.TestCase):
    """The 2026-2027 offer list renames CPC-D to "Crédit hivernal Résidentiel (CPC-D)"."""

    RECORDS = [
        {"offre": "CPC-D", "datedebut": "2026-12-15T11:00:00+00:00", "datefin": "2026-12-15T15:00:00+00:00"},
        {"offre": "Crédit hivernal Résidentiel (CPC-D)", "datedebut": "2026-12-16T21:00:00+00:00", "datefin": "2026-12-17T01:00:00+00:00"},
        {"offre": "Crédit hivernal Affaires (CPC-G)", "datedebut": "2026-12-17T11:00:00+00:00", "datefin": "2026-12-17T15:00:00+00:00"},
        {"offre": "Flex Résidentiel (TPC-DPC)", "datedebut": "2026-12-18T11:00:00+00:00", "datefin": "2026-12-18T15:00:00+00:00"},
        {"offre": "Essai CPC-D", "datedebut": "2026-12-19T11:00:00+00:00", "datefin": "2026-12-19T15:00:00+00:00"},
    ]

    def test_both_names_of_the_offer_match_and_nothing_else(self):
        with mock.patch("hydroqc.hq.request_json", return_value={"results": self.RECORDS}) as request:
            events = fetch_events("https://feed.example/records", "CPC-D")
        self.assertEqual([e.offer for e in events], ["CPC-D", "Crédit hivernal Résidentiel (CPC-D)"])
        self.assertEqual(request.call_args.kwargs["params"]["where"], 'offre like "CPC-D" and datefin > now()')

    def test_an_event_listed_under_both_names_counts_once(self):
        twice = [dict(self.RECORDS[0]), dict(self.RECORDS[0], offre="Crédit hivernal Résidentiel (CPC-D)")]
        with mock.patch("hydroqc.hq.request_json", return_value={"results": twice}):
            self.assertEqual(len(fetch_events("https://feed.example/records", "CPC-D")), 1)

    def test_offer_names(self):
        self.assertTrue(offer_matches(" CPC-D ", "CPC-D"))
        self.assertTrue(offer_matches("Flex Résidentiel (TPC-DPC)", "TPC-DPC"))
        self.assertTrue(offer_matches("Crédit hivernal Résidentiel (CPC-D)", "Crédit hivernal Résidentiel (CPC-D)"))
        self.assertFalse(offer_matches("CPC-DX", "CPC-D"))
        self.assertFalse(offer_matches("Crédit hivernal Affaires (CPC-G)", "CPC-D"))


class TeslaTokenTests(unittest.TestCase):
    @staticmethod
    def cfg(seed):
        return Settings.from_env({**NO_NEST, "TESLA_REFRESH_TOKEN": seed, "TESLA_CLIENT_ID": "client"}).tesla

    def test_single_use_tokens_rotate_and_a_new_seed_restarts_the_chain(self):
        store = MemoryStore()
        sent = []
        counter = iter(range(1, 100))

        def fake_request(method, url, form=None, **kwargs):
            sent.append(form["refresh_token"])
            n = next(counter)
            return {"access_token": f"access-{n}", "refresh_token": f"rotated-{n}", "expires_in": 28800}

        with mock.patch("hydroqc.tesla.request_json", side_effect=fake_request):
            tokens = TeslaTokens(self.cfg("seed-1"), store, clock=lambda: 1000.0)
            self.assertEqual(tokens.access_token(), "access-1")
            self.assertEqual(tokens.access_token(), "access-1")  # still valid: no new request
            tokens.refresh()
            TeslaTokens(self.cfg("seed-2"), store, clock=lambda: 1000.0).access_token()
        self.assertEqual(sent, ["seed-1", "rotated-1", "seed-2"])


if __name__ == "__main__":
    unittest.main()
