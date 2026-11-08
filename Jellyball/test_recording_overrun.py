"""Continuing Jellyfin recordings of motorsport sessions that run past their
assumed length (recording_overrun), and the live session state behind it
(motorsport_schedule.fetch_live_states / extend_live_sessions).

The timeline is the 2026 São Paulo qualifying: scheduled 18:00 UTC with an
assumed hour, red-flagged twice, chequered flag at 20:27."""

import asyncio
import json
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import httpx

import alerts
import jellyfin_client
import motorsport_schedule
import recording_overrun
import state
from leagues import F1
from motorsport_schedule import Session
from recording_overrun import plan_follow_ons

UTC = timezone.utc
Q_START = datetime(2026, 11, 7, 18, 0, tzinfo=UTC)
EVENT = "600057123"
IN = {(EVENT, "Qual"): "in"}
POST = {(EVENT, "Qual"): "post"}


def _session(code="Qual", label="Qualifying", start=Q_START, hours=1.0):
    return Session(
        series="f1", event_id=EVENT, event_name="MSC Cruises São Paulo Grand Prix", round_name="São Paulo GP",
        code=code, label=label, start=start, stop=start + timedelta(hours=hours),
    )


QUAL = _session()
RACE = _session("Race", "Race", Q_START + timedelta(hours=23), 2)


def _jf(moment: datetime) -> str:
    # Jellyfin's own format: seven fractional digits.
    return moment.strftime("%Y-%m-%dT%H:%M:%S.0000000Z")


def _timer(name="F1 Qualifying", start=Q_START, end=Q_START + timedelta(hours=1), post=900, status="InProgress",
           channel="jf-f1", timer_id="t1"):
    return {
        "Id": timer_id, "Name": name, "ChannelId": channel, "ServiceName": "Emby", "Status": status,
        "StartDate": _jf(start), "EndDate": _jf(end), "PostPaddingSeconds": post,
    }


def _at(hour, minute):
    return datetime(2026, 11, 7, hour, minute, tzinfo=UTC)


class PlanTests(unittest.TestCase):
    def test_a_recording_about_to_stop_mid_session_is_continued(self):
        planned = plan_follow_ons([_timer()], [QUAL, RACE], IN, _at(19, 12))
        self.assertEqual(len(planned), 1)
        body = planned[0]
        self.assertEqual(body["Name"], "F1 Qualifying (continued)")
        self.assertEqual(body["ChannelId"], "jf-f1")
        self.assertEqual(body["ServiceName"], "Emby")
        # Stops at 19:15 (19:00 + 15 min padding): the follow-on overlaps it by a minute.
        self.assertEqual((body["StartDate"], body["EndDate"]), ("2026-11-07T19:14:00.0000000Z", "2026-11-07T19:44:00.0000000Z"))
        self.assertEqual((body["PrePaddingSeconds"], body["PostPaddingSeconds"]), (0, 0))

    def test_nothing_when_the_session_is_over_or_its_state_unknown(self):
        for states in (POST, None, {}, {(EVENT, "Race"): "in"}):
            with self.subTest(states=states):
                self.assertEqual(plan_follow_ons([_timer()], [QUAL], states, _at(19, 12)), [])

    def test_only_shortly_before_the_recording_stops(self):
        self.assertEqual(plan_follow_ons([_timer()], [QUAL], IN, _at(19, 5)), [])  # 10 min to go
        self.assertEqual(plan_follow_ons([_timer()], [QUAL], IN, _at(19, 16)), [])  # already stopped
        self.assertEqual(len(plan_follow_ons([_timer()], [QUAL], IN, _at(19, 11))), 1)

    def test_only_recordings_of_a_known_session_that_are_running(self):
        cases = {
            "not started": _timer(status="New"),
            "another programme": _timer(name="NFL Football"),
            "a session days away": _timer(start=Q_START + timedelta(days=7), end=Q_START + timedelta(days=7, hours=1)),
        }
        for name, timer in cases.items():
            with self.subTest(name):
                self.assertEqual(plan_follow_ons([timer], [QUAL, RACE], IN, _at(19, 12)), [])

    def test_a_booked_follow_on_is_not_booked_again(self):
        booked = _timer(name="F1 Qualifying (continued)", start=_at(19, 14), end=_at(19, 44), post=0, status="New", timer_id="t2")
        self.assertEqual(plan_follow_ons([_timer(), booked], [QUAL], IN, _at(19, 12)), [])
        # One on another channel does not count.
        elsewhere = dict(booked, ChannelId="jf-other")
        self.assertEqual(len(plan_follow_ons([_timer(), elsewhere], [QUAL], IN, _at(19, 12))), 1)

    def test_follow_ons_chain_until_the_session_ends(self):
        follow_on = _timer(name="F1 Qualifying (continued)", start=_at(19, 14), end=_at(19, 44), post=0, timer_id="t2")
        planned = plan_follow_ons([follow_on], [QUAL], IN, _at(19, 41))
        self.assertEqual([(b["Name"], b["StartDate"][11:16]) for b in planned], [("F1 Qualifying (continued)", "19:43")])
        # At 20:27 the chequered flag falls and ESPN reports the session over.
        last = _timer(name="F1 Qualifying (continued)", start=_at(20, 12), end=_at(20, 42), post=0, timer_id="t4")
        self.assertEqual(plan_follow_ons([last], [QUAL], POST, _at(20, 39)), [])

    def test_never_past_the_session_cap(self):
        late = Q_START + motorsport_schedule.LIVE_SESSION_CAP
        follow_on = _timer(name="F1 Qualifying (continued)", start=late - timedelta(minutes=30), end=late, post=0)
        self.assertEqual(plan_follow_ons([follow_on], [QUAL], IN, late - timedelta(minutes=2)), [])
        # Close to the cap, the last follow-on stops at it.
        near = _timer(name="F1 Qualifying (continued)", start=late - timedelta(minutes=50), end=late - timedelta(minutes=20), post=0)
        planned = plan_follow_ons([near], [QUAL], IN, late - timedelta(minutes=22))
        self.assertEqual([(b["StartDate"][11:16], b["EndDate"][11:16]) for b in planned], [("22:39", "23:00")])

    def test_titles_and_times(self):
        self.assertEqual(recording_overrun.base_title("F1 Race (continued)"), "F1 Race")
        self.assertEqual(recording_overrun.base_title("F1 Race"), "F1 Race")
        self.assertEqual(recording_overrun.recording_stop(_timer()), _at(19, 15))
        self.assertEqual(recording_overrun.recording_stop({"EndDate": "2026-11-07T19:00:00Z", "PostPaddingSeconds": None}), _at(19, 0))
        self.assertIsNone(recording_overrun.recording_stop({"EndDate": "soon"}))


class LiveScheduleTests(unittest.TestCase):
    def test_a_session_in_progress_past_its_assumed_end_is_extended(self):
        now = _at(19, 30)
        extended = motorsport_schedule.extend_live_sessions((QUAL, RACE), IN, now)
        self.assertEqual(extended[0].stop, now + motorsport_schedule.LIVE_EXTENSION)
        self.assertEqual(extended[1], RACE)

    def test_not_once_over_or_past_the_cap(self):
        self.assertEqual(motorsport_schedule.extend_live_sessions((QUAL,), POST, _at(19, 30)), (QUAL,))
        self.assertEqual(motorsport_schedule.extend_live_sessions((QUAL,), None, _at(19, 30)), (QUAL,))
        late = Q_START + motorsport_schedule.LIVE_SESSION_CAP + timedelta(minutes=1)
        self.assertEqual(motorsport_schedule.extend_live_sessions((QUAL,), IN, late), (QUAL,))
        # Early in the session its assumed stop is far enough away to leave alone.
        self.assertEqual(motorsport_schedule.extend_live_sessions((QUAL,), IN, _at(18, 10)), (QUAL,))

    def test_scoreboard_state_is_parsed(self):
        data = {"events": [{"id": EVENT, "name": "MSC Cruises São Paulo Grand Prix", "competitions": [
            {"date": "2026-11-07T18:00Z", "type": {"abbreviation": "Qual"},
             "status": {"type": {"name": "STATUS_RAIN_DELAY", "state": "in", "detail": "Rain Delay"}}},
            {"date": "2026-11-08T17:00Z", "type": {"abbreviation": "Race"}},
        ]}]}
        sessions = motorsport_schedule.parse_series_sessions(F1, data)
        self.assertEqual([(s.code, s.state) for s in sessions], [("Qual", "in"), ("Race", "")])

    def test_the_channel_window_follows_a_running_session(self):
        now = datetime.now(UTC)
        running = _session(start=now - timedelta(hours=2))
        states = {(EVENT, "Qual"): "in"}
        with patch.object(motorsport_schedule, "fetch_series_sessions", AsyncMock(return_value=((running,), True))), \
                patch.object(motorsport_schedule, "fetch_live_states", AsyncMock(return_value=states)):
            start, stop, ok = asyncio.run(motorsport_schedule.fetch_series_schedule("f1"))
        self.assertTrue(ok)
        self.assertEqual(start, running.start)
        self.assertGreater(stop, now)

    def test_live_state_lookup(self):
        payload = {"events": [{"id": EVENT, "name": "X Grand Prix", "competitions": [
            {"date": "2026-11-07T18:00Z", "type": {"abbreviation": "Qual"}, "status": {"type": {"state": "post"}}},
        ]}]}
        motorsport_schedule._LIVE_CACHE.clear()
        self.addCleanup(motorsport_schedule._LIVE_CACHE.clear)
        get = AsyncMock(return_value=payload)
        with patch.object(motorsport_schedule, "_get_json", get):
            self.assertEqual(asyncio.run(motorsport_schedule.fetch_live_states("f1")), {(EVENT, "Qual"): "post"})
            asyncio.run(motorsport_schedule.fetch_live_states("f1"))  # cached
        self.assertEqual(get.await_count, 1)
        self.assertIn("/racing/f1/scoreboard?dates=", get.await_args.args[0])
        motorsport_schedule._LIVE_CACHE.clear()
        with patch.object(motorsport_schedule, "_get_json", AsyncMock(return_value=None)):
            self.assertIsNone(asyncio.run(motorsport_schedule.fetch_live_states("f1")))
        self.assertIsNone(asyncio.run(motorsport_schedule.fetch_live_states("indycar")))


class CheckOnceTests(unittest.TestCase):
    def setUp(self):
        saved = dict(state.stream_state)
        self.addCleanup(lambda: (state.stream_state.clear(), state.stream_state.update(saved)))
        state.stream_state.clear()

    def _run(self, timers, now=None, states=IN):
        replies = {"GET": {"Items": timers}, "POST": {}}
        api = AsyncMock(side_effect=lambda cfg, method, path, body=None: replies[method])
        with patch.object(alerts, "get_jellyfin_config", AsyncMock(return_value={"jellyfin_url": "http://jf.example.test"})), \
                patch.object(jellyfin_client, "api_request", api), \
                patch.object(motorsport_schedule, "cached_series_sessions", return_value=(QUAL,)), \
                patch.object(motorsport_schedule, "fetch_live_states", AsyncMock(return_value=states)) as live:
            booked = asyncio.run(recording_overrun.check_once(now or _at(19, 12)))
        return booked, api, live

    def test_books_the_follow_on(self):
        state.stream_state["series_f1"] = {"category": "f1"}
        booked, api, _ = self._run([_timer()])
        self.assertEqual(booked, 1)
        method, path, body = api.await_args_list[-1].args[1:4]
        self.assertEqual((method, path, body["Name"]), ("POST", "/LiveTv/Timers", "F1 Qualifying (continued)"))

    def test_quiet_without_a_series_channel_or_a_recording_about_to_stop(self):
        booked, api, _ = self._run([_timer()])
        self.assertEqual((booked, api.await_count), (0, 0))  # no F1 channel: Jellyfin is not even asked
        state.stream_state["series_f1"] = {"category": "f1"}
        booked, api, live = self._run([_timer()], now=_at(18, 30))
        self.assertEqual(booked, 0)
        live.assert_not_awaited()  # nothing stops soon: no ESPN request either


class ApiRequestTests(unittest.TestCase):
    CFG = {"jellyfin_url": "http://jf.example.test", "jellyfin_api_key": "k" * 32}

    def _call(self, handler, method="POST", body=None, cfg=None):
        transport = httpx.MockTransport(handler)
        with patch.object(jellyfin_client, "_make_client", lambda: httpx.AsyncClient(transport=transport)):
            return asyncio.run(jellyfin_client.api_request(cfg or self.CFG, method, "/LiveTv/Timers", body))

    def test_sends_json_and_reads_the_reply(self):
        seen = []

        def handler(request):
            seen.append(request)
            return httpx.Response(204)

        self.assertEqual(self._call(handler, body={"Name": "F1 Race (continued)"}), {})
        self.assertEqual(json.loads(seen[0].content), {"Name": "F1 Race (continued)"})
        self.assertIn("Token=", seen[0].headers["Authorization"])
        self.assertEqual(self._call(lambda r: httpx.Response(200, json={"Items": []}), method="GET"), {"Items": []})

    def test_none_on_failure_or_without_configuration(self):
        self.assertIsNone(self._call(lambda r: httpx.Response(500)))
        self.assertIsNone(self._call(lambda r: httpx.Response(200, text="<html>")))
        self.assertIsNone(self._call(lambda r: httpx.Response(204), cfg={"jellyfin_url": "", "jellyfin_api_key": ""}))


if __name__ == "__main__":
    unittest.main()
