"""Channels Between Games for the over-the-air networks (ABC, CBS, NBC, FOX,
The CW), which play only the game they carry and show No Signal otherwise: on
game day they are listed on days they carry a game, around the game only while
one is on. Unknown scoreboard, affiliate fallback, watched channels and the
cable networks keep the old behaviour (always listed)."""

import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import catalog
import network_games
from catalog import LISTING_ALL, LISTING_AROUND, LISTING_GAME_DAY, _channel_listed
from network_games import Game
from state import new_channel_state

NOW = datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc)  # 13:00 in Prague


def _network(key="abc", name="ABC"):
    return new_channel_state(name=name, query=name, category="special", catalog_key=f"special:{key}",
                             always_live=True, content_type="channel")


def _game(start, state="pre", networks=("ABC",)):
    return Game(event_id=str(start.timestamp()), league="nfl", name="Bills at Chiefs", short_name="BUF @ KC",
                home="Kansas City Chiefs", away="Buffalo Bills", start=start, state=state, networks=networks)


class NetworkListingTests(unittest.TestCase):
    def _listed(self, data, mode, games, loaded=True, team_id="special_abc", watched=False):
        with patch.object(catalog, "LISTING_MODE", mode), \
                patch.object(network_games, "_GAMES", list(games)), \
                patch.object(network_games, "_LOADED_AT", 1.0 if loaded else 0.0), \
                patch.object(catalog, "IS_WATCHED", lambda _: watched), \
                patch.object(catalog, "_local_date", lambda m: m.astimezone(timezone(timedelta(hours=1))).date()):
            return _channel_listed(data, NOW, team_id=team_id)

    def test_game_day_lists_a_network_only_on_a_day_it_carries_a_game(self):
        later_today = _game(NOW + timedelta(hours=6))  # 19:00 Prague
        tonight_after_midnight = _game(NOW + timedelta(hours=12, minutes=30))  # 01:30 Prague tomorrow
        self.assertTrue(self._listed(_network(), LISTING_GAME_DAY, [later_today]))
        self.assertFalse(self._listed(_network(), LISTING_GAME_DAY, [tonight_after_midnight]))
        self.assertFalse(self._listed(_network(), LISTING_GAME_DAY, []))
        self.assertTrue(self._listed(_network(), LISTING_GAME_DAY, [_game(NOW - timedelta(hours=1), state="in")]))
        self.assertFalse(self._listed(_network(), LISTING_GAME_DAY, [_game(NOW - timedelta(hours=4), state="post")]))

    def test_only_the_network_carrying_the_game_is_listed(self):
        on_cbs = [_game(NOW + timedelta(hours=2), networks=("CBS",))]
        self.assertFalse(self._listed(_network(), LISTING_GAME_DAY, on_cbs))
        self.assertTrue(self._listed(_network("cbs", "CBS"), LISTING_GAME_DAY, on_cbs, team_id="special_cbs"))

    def test_around_the_game_lists_it_only_while_a_game_is_on(self):
        soon = _game(NOW + timedelta(minutes=network_games.GAME_LEAD_MINUTES - 5))
        later = _game(NOW + timedelta(hours=3))
        self.assertTrue(self._listed(_network(), LISTING_AROUND, [soon]))
        self.assertFalse(self._listed(_network(), LISTING_AROUND, [later]))
        self.assertTrue(self._listed(_network(), LISTING_AROUND, [_game(NOW - timedelta(hours=1), state="in")]))

    def test_unknown_scoreboard_watched_all_mode_and_fallback_keep_it_listed(self):
        self.assertTrue(self._listed(_network(), LISTING_GAME_DAY, [], loaded=False))
        self.assertTrue(self._listed(_network(), LISTING_GAME_DAY, [], watched=True))
        self.assertTrue(self._listed(_network(), LISTING_ALL, []))
        with patch.object(network_games, "AFFILIATE_FALLBACK", True):
            self.assertTrue(self._listed(_network(), LISTING_GAME_DAY, []))

    def test_cable_networks_are_unchanged(self):
        espn = _network("espn", "ESPN")
        self.assertTrue(self._listed(espn, LISTING_GAME_DAY, [], team_id="special_espn"))
        self.assertTrue(self._listed(espn, LISTING_AROUND, [], team_id="special_espn"))


if __name__ == "__main__":
    unittest.main()
