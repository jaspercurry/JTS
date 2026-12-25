# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Calendar voice tools: read-only views of a household member's Google Calendar.

Errors return ``{ok: false, error}`` dicts so the model speaks the reason.
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta
from typing import TYPE_CHECKING, Any

from .registry import tool
from .untrusted import fence_untrusted
from .google_errors import api_error, no_account_error, no_credentials_error

if TYPE_CHECKING:
    from jasper.tools.google_creds import GoogleClients


_EVENTS_URL = "https://www.googleapis.com/calendar/v3/calendars/primary/events"

# More events just cost latency and tokens; 20 covers a packed work day.
_MAX_EVENTS = 20


def _format_clock_time(dt: datetime) -> str:
    """12-hour wall-clock form ('9:30 AM') in the Pi's local timezone, which the
    model speaks verbatim."""
    local = dt.astimezone()
    # %-I is GNU strftime for "no leading zero on hour".
    return local.strftime("%-I:%M %p").lstrip("0")


def _parse_event_dt(start_or_end: dict) -> tuple[datetime | None, bool]:
    """(datetime, all_day) from a Google Calendar start/end block. An all-day
    event arrives as ``{"date": "2026-05-09"}`` and becomes local midnight."""
    raw = start_or_end or {}
    iso_dt = raw.get("dateTime")
    if iso_dt:
        try:
            return datetime.fromisoformat(iso_dt), False
        except ValueError:
            return None, False
    iso_date = raw.get("date")
    if iso_date:
        try:
            d = date.fromisoformat(iso_date)
            return datetime.combine(d, time.min, tzinfo=datetime.now().astimezone().tzinfo), True
        except ValueError:
            return None, True
    return None, False


def _serialise_event(item: dict) -> dict:
    """Raw ISO plus pre-formatted clock times, so the model doesn't parse
    timezones."""
    start_dt, start_all_day = _parse_event_dt(item.get("start") or {})
    end_dt, _end_all_day = _parse_event_dt(item.get("end") or {})
    # The organiser of an invite controls summary + location, so fence them.
    out: dict[str, Any] = {
        "summary": fence_untrusted((item.get("summary") or "").strip(), source="calendar")
        or "(no title)",
        "all_day": start_all_day,
    }
    if start_dt is not None:
        out["start_iso"] = start_dt.isoformat()
        out["start"] = _format_clock_time(start_dt) if not start_all_day else "all day"
    if end_dt is not None:
        out["end_iso"] = end_dt.isoformat()
        if not start_all_day:
            out["end"] = _format_clock_time(end_dt)
    location = (item.get("location") or "").strip()
    if location:
        out["location"] = fence_untrusted(location, source="calendar")
    # Google sends conferenceData when the event is a Meet call.
    if item.get("conferenceData"):
        out["video_call"] = True
    return out


async def _calendar_events(
    clients: "GoogleClients", setup_url: str, account: str,
    start: datetime, end: datetime, scope: str, monitor,
) -> dict:
    try:
        async with clients.session(account) as get:
            if get is None:
                return no_credentials_error(account, setup_url)
            reply = await get(
                _EVENTS_URL,
                timeMin=start.isoformat(),
                timeMax=end.isoformat(),
                singleEvents=True,
                orderBy="startTime",
                maxResults=_MAX_EVENTS,
            )
        items = reply.get("items") or []
    except Exception as e:  # noqa: BLE001
        return api_error("calendar", account, e)
    events = [_serialise_event(it) for it in items]
    if events and monitor is not None:
        # Arm home_assistant's consequential-action confirmation window.
        monitor.mark()
    return {"ok": True, "account": account, "scope": scope, "count": len(events), "events": events}


def _make_calendar_today_summary(clients: "GoogleClients", setup_url: str, monitor):
    @tool(
        log_payload=False,
        labels=("productivity", "google", "calendar"),
        untrusted_output=True,
    )
    async def calendar_today_summary(account: str = "") -> dict:
        """Return today's calendar events for a household member's
        Google account.

        Use this for "what's on my calendar today", "what's Brittany
        doing today", "do I have anything this afternoon".

        `account` is the member's name as configured on the Google
        setup page (e.g. 'jasper', 'brittany'); empty string
        uses the default account. When the user names a household
        member ("Brittany's calendar"), pass that name; otherwise
        omit and the default is used.

        Responses include start/end clock times in the speaker's
        local timezone, location, and an all_day flag.

        Voice answer style: 'You have N things today: <summary> at
        <time>, <summary> at <time>…' — keep it scannable, no
        preamble. For all-day events, "all day <summary>" reads
        better than "<summary> at all day".

        On error returns {ok: false, error: ...}; speak the error
        verbatim — it tells the user how to fix the access issue.
        """
        canonical = clients.resolve_account(account)
        if canonical is None:
            return no_account_error(clients, account, setup_url)
        now = datetime.now().astimezone()
        # Google's timeMin filter is on event END, not START, so events that
        # started yesterday but extend into today still surface.
        end_of_day = datetime.combine(
            now.date(), time(23, 59, 59), tzinfo=now.tzinfo,
        )
        return await _calendar_events(
            clients, setup_url, canonical, now, end_of_day, "today", monitor,
        )

    return calendar_today_summary


def _make_calendar_upcoming(clients: "GoogleClients", setup_url: str, monitor):
    @tool(
        log_payload=False,
        labels=("productivity", "google", "calendar"),
        untrusted_output=True,
    )
    async def calendar_upcoming(hours: int = 24, account: str = "") -> dict:
        """Return calendar events starting within the next `hours`
        hours.

        Use for "what's next", "what's coming up", "do I have
        anything in the next two hours", "what's on this week".

        `hours` defaults to 24 (next day). Pass 4 for "this
        afternoon", 6 for "this evening", 48 for "tomorrow and the
        next day", 168 for "this week". `account` is the household
        member's name; empty string uses the default account.

        Voice answer style: 'You have N things coming up: <summary>
        <time>, <summary> <time>…' — keep it scannable, no
        preamble. Use natural relative time ("tomorrow at 9", "Friday
        afternoon") rather than ISO timestamps.

        On error returns {ok: false, error: ...}; speak the error
        verbatim — it tells the user how to fix the access issue.
        """
        canonical = clients.resolve_account(account)
        if canonical is None:
            return no_account_error(clients, account, setup_url)
        try:
            window_hours = int(hours)
        except (TypeError, ValueError):
            return {"ok": False, "error": "hours must be a whole number."}
        if window_hours <= 0:
            return {"ok": False, "error": "hours must be positive."}
        # A runaway hours=10000 must not make a multi-megabyte response.
        window_hours = min(window_hours, 24 * 30)
        now = datetime.now().astimezone()
        cutoff = now + timedelta(hours=window_hours)
        return await _calendar_events(
            clients, setup_url, canonical, now, cutoff, f"next_{window_hours}h", monitor,
        )

    return calendar_upcoming


def make_calendar_tools(
    clients: "GoogleClients | None", setup_url: str = "", *, monitor=None,
):
    if clients is None:
        return []
    return [
        _make_calendar_today_summary(clients, setup_url, monitor),
        _make_calendar_upcoming(clients, setup_url, monitor),
    ]


__all__ = ["make_calendar_tools"]
