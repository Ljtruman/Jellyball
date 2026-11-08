"""Continue Jellyfin recordings of motorsport sessions that overrun.

ESPN gives a session's start but not its end, so the guide's stop (and with it
a Jellyfin recording's) is the start plus an assumed length. Red flags and rain
delays push the real end hours later: the 2026 São Paulo qualifying ran
2 h 27 min past its scheduled start against an assumed hour.

Jellyfin fixes a recording's stop when the recording starts: updating the
timer or the guide afterwards does not lengthen it. It does record two timers
on one channel at once. So when a recording of a series session is about to
stop while ESPN still reports the session in progress, this books a follow-on
recording on the same channel, "<title> (continued)", that starts
FOLLOW_ON_OVERLAP before the current one stops and lasts FOLLOW_ON_LENGTH. The
follow-on is itself a recording of the session, so it is continued the same
way, until ESPN reports the session over or it started LIVE_SESSION_CAP ago.

Nothing is persisted: a recording is tied to its session by its title and
start, and an already booked follow-on is recognised by title and time, so a
restart picks up where it left off.
"""

import asyncio
from datetime import datetime, timedelta, timezone
from typing import Dict, Iterable, List, Optional, Tuple

from config import _log_failure, LOGGER
from leagues import SERIES
import motorsport_schedule
from motorsport_schedule import Session, session_in_progress
import state

CHECK_INTERVAL_SECONDS = 60.0
# Decide this long before a recording stops: past the check interval and the
# ESPN state cache, so a follow-on is booked before the stop even when the
# state flips to "in" late.
DECIDE_BEFORE = timedelta(minutes=4)
FOLLOW_ON_OVERLAP = timedelta(minutes=1)
FOLLOW_ON_LENGTH = timedelta(minutes=30)
# A follow-on is cut off at the session cap; shorter than this, none is booked.
MIN_FOLLOW_ON = timedelta(minutes=5)
CONTINUED_SUFFIX = " (continued)"
# Jellyfin timer states that will still record.
_ACTIVE = ("New", "InProgress")

States = Optional[Dict[Tuple[str, str], str]]


def _parse_time(value: object) -> Optional[datetime]:
    if not isinstance(value, str) or not value:
        return None
    text = value.replace("Z", "+00:00")
    # Jellyfin writes 7 fractional digits; fromisoformat takes at most 6.
    if "." in text:
        head, _, tail = text.partition(".")
        digits = "".join(ch for ch in tail if ch.isdigit())
        text = f"{head}.{digits[:6]}{tail[len(digits):]}"
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return None
    return (moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.0000000Z")


def base_title(name: str) -> str:
    """"F1 Qualifying (continued)" -> "F1 Qualifying"."""
    name = str(name or "").strip()
    return name[: -len(CONTINUED_SUFFIX)] if name.endswith(CONTINUED_SUFFIX) else name


def recording_stop(timer: dict) -> Optional[datetime]:
    """When Jellyfin stops recording `timer`: its end plus its post-padding."""
    end = _parse_time(timer.get("EndDate"))
    if end is None:
        return None
    try:
        padding = max(0, int(timer.get("PostPaddingSeconds") or 0))
    except (TypeError, ValueError):
        padding = 0
    return end + timedelta(seconds=padding)


def session_for_timer(timer: dict, sessions: Iterable[Session]) -> Optional[Session]:
    """The series session `timer` records: same guide title, and the timer
    starts between an hour before the session and LIVE_SESSION_CAP after it
    (a follow-on starts late in the session)."""
    title = base_title(str(timer.get("Name") or ""))
    start = _parse_time(timer.get("StartDate"))
    if not title or start is None:
        return None
    matches = [
        s for s in sessions
        if s.programme_title == title
        and s.start - timedelta(hours=1) <= start < s.start + motorsport_schedule.LIVE_SESSION_CAP
    ]
    # The latest session starting before the timer (two sessions with one
    # title are days apart; this guards a rescheduled one).
    return max(matches, key=lambda s: s.start) if matches else None


def _already_continued(timer: dict, stop: datetime, timers: Iterable[dict]) -> bool:
    """Another timer on the same channel and title records from about `stop` on."""
    title = base_title(str(timer.get("Name") or ""))
    for other in timers:
        if other is timer or other.get("Id") == timer.get("Id"):
            continue
        if other.get("ChannelId") != timer.get("ChannelId") or other.get("Status") not in _ACTIVE:
            continue
        if base_title(str(other.get("Name") or "")) != title:
            continue
        other_start, other_stop = _parse_time(other.get("StartDate")), recording_stop(other)
        if other_start is None or other_stop is None:
            continue
        if other_start <= stop + timedelta(minutes=5) and other_stop > stop:
            return True
    return False


def plan_follow_ons(
    timers: List[dict], sessions: Iterable[Session], states: States, now: datetime
) -> List[dict]:
    """Jellyfin timers to create: one follow-on per recording of a series
    session that stops within DECIDE_BEFORE while ESPN still reports the
    session in progress, unless one is already booked."""
    sessions = tuple(sessions)
    planned: List[dict] = []
    for timer in timers:
        if timer.get("Status") != "InProgress":
            continue
        stop = recording_stop(timer)
        if stop is None or not now <= stop <= now + DECIDE_BEFORE:
            continue
        session = session_for_timer(timer, sessions)
        if session is None or not session_in_progress(session, states, now):
            continue
        if _already_continued(timer, stop, timers):
            continue
        start = stop - FOLLOW_ON_OVERLAP
        end = min(start + FOLLOW_ON_LENGTH, session.start + motorsport_schedule.LIVE_SESSION_CAP)
        if end - start < MIN_FOLLOW_ON:
            continue
        planned.append({
            "ServiceName": timer.get("ServiceName") or "Emby",
            "ChannelId": timer.get("ChannelId"),
            "Name": base_title(str(timer.get("Name") or "")) + CONTINUED_SUFFIX,
            "Overview": f"{session.title}, continued: the session ran past its scheduled length.",
            "StartDate": _iso(start),
            "EndDate": _iso(end),
            "PrePaddingSeconds": 0,
            "PostPaddingSeconds": 0,
            "IsPrePaddingRequired": False,
            "IsPostPaddingRequired": False,
        })
    return planned


def _series_channels_enabled() -> List[str]:
    """Keys of the motorsport series with an enabled channel."""
    keys = {series.key for series in SERIES}
    return sorted({str(data.get("category") or "") for data in state.stream_state.values()} & keys)


async def check_once(now: Optional[datetime] = None) -> int:
    """One pass: book the follow-on recordings needed now. Returns how many."""
    series_keys = _series_channels_enabled()
    if not series_keys:
        return 0
    from alerts import get_jellyfin_config  # alerts imports half the app
    import jellyfin_client

    cfg = await get_jellyfin_config()
    reply = await jellyfin_client.api_request(cfg, "GET", "/LiveTv/Timers")
    timers = [t for t in (reply or {}).get("Items") or [] if isinstance(t, dict)] if isinstance(reply, dict) else []
    now = now or datetime.now(timezone.utc)
    if not any(
        t.get("Status") == "InProgress" and (stop := recording_stop(t)) is not None and now <= stop <= now + DECIDE_BEFORE
        for t in timers
    ):
        return 0
    booked = 0
    for key in series_keys:
        sessions = motorsport_schedule.cached_series_sessions(key)
        if not sessions:
            continue
        states = await motorsport_schedule.fetch_live_states(key)
        for body in plan_follow_ons(timers, sessions, states, now):
            if await jellyfin_client.api_request(cfg, "POST", "/LiveTv/Timers", body) is None:
                continue
            booked += 1
            LOGGER.info(
                "Session still in progress past its recording: booked %r %s-%s",
                body["Name"], body["StartDate"][11:16], body["EndDate"][11:16],
            )
    return booked


async def overrun_watch_loop() -> None:
    while True:
        try:
            await check_once()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _log_failure("continue overrunning recordings", exc)
        await asyncio.sleep(CHECK_INTERVAL_SECONDS)


