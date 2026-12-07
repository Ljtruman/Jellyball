"""While ESPN's schedule lookup fails, a channel outside its last known game that
nobody watches searches at most every LOOKUP_FAILED_RESCRAPE_SECONDS (it used to
search every provider around the clock)."""

import time
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import failover
import state
from catalog import xmltv_ts


def _channel(status="lookup_failed", start=None, stop=None, **extra):
    return state.new_channel_state(
        name="Golden State Warriors", query="golden state warriors", category="nba",
        schedule_status=status,
        start_time=xmltv_ts(start) if start else "", stop_time=xmltv_ts(stop) if stop else "",
        **extra,
    )


class BlindSearchThrottleTests(unittest.TestCase):
    def setUp(self):
        peek = patch.object(failover.SESSIONS, "peek", return_value=None)
        peek.start()
        self.addCleanup(peek.stop)

    def test_other_statuses_are_never_throttled(self):
        for status in ("scheduled", "no_event", "off_season", "always_live"):
            data = _channel(status, last_blind_search=time.time())
            self.assertFalse(failover._blind_search_throttled("nba_gs", data), status)

    def test_first_search_runs_then_waits(self):
        data = _channel()
        self.assertFalse(failover._blind_search_throttled("nba_gs", data))
        failover._note_blind_search(data)
        self.assertTrue(failover._blind_search_throttled("nba_gs", data))
        later = time.time() + failover.LOOKUP_FAILED_RESCRAPE_SECONDS + 1
        self.assertFalse(failover._blind_search_throttled("nba_gs", data, now=later))

    def test_stale_past_game_is_throttled(self):
        now = datetime.now(timezone.utc)
        data = _channel(start=now - timedelta(days=4), stop=now - timedelta(days=4, hours=-3),
                        last_blind_search=time.time())
        self.assertTrue(failover._blind_search_throttled("nba_gs", data))

    def test_known_game_on_now_is_not_throttled(self):
        now = datetime.now(timezone.utc)
        data = _channel(start=now - timedelta(minutes=30), stop=now + timedelta(hours=2),
                        last_blind_search=time.time())
        self.assertFalse(failover._blind_search_throttled("nba_gs", data))

    def test_watched_channel_is_not_throttled(self):
        data = _channel(last_blind_search=time.time())
        watched = SimpleNamespace(is_watched=lambda: True)
        with patch.object(failover.SESSIONS, "peek", return_value=watched):
            self.assertFalse(failover._blind_search_throttled("nba_gs", data))

    def test_note_only_marks_lookup_failed_channels(self):
        data = _channel("scheduled")
        failover._note_blind_search(data)
        self.assertNotIn("last_blind_search", data)


class EmergencyRescrapeThrottleTests(unittest.TestCase):
    def setUp(self):
        for target, name, value in (
            (failover.SESSIONS, "peek", None),
            (failover, "send_alert", AsyncMock()),
        ):
            p = patch.object(target, name, return_value=value) if name == "peek" else patch.object(target, name, new=value)
            p.start()
            self.addCleanup(p.stop)
        self.spawned = []
        spawn = patch.object(failover, "_spawn_background_task",
                             side_effect=lambda coro, label: (self.spawned.append(label), coro.close()))
        spawn.start()
        self.addCleanup(spawn.stop)

    def test_throttled_channel_skips_emergency_rescrape(self):
        data = _channel(last_blind_search=time.time())
        failover._handle_candidates_exhausted("nba_gs", data, "Golden State Warriors")
        self.assertFalse(any("emergency rescrape" in label for label in self.spawned))

    def test_unthrottled_channel_rescrapes_and_starts_the_clock(self):
        data = _channel()
        failover._handle_candidates_exhausted("nba_gs", data, "Golden State Warriors")
        self.assertTrue(any("emergency rescrape" in label for label in self.spawned))
        self.assertGreater(data.get("last_blind_search", 0.0), 0.0)


if __name__ == "__main__":
    unittest.main()
