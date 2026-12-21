"""Claude-generated "did you know" cards for the idle deck.

Once a day (cards mode only) we hand Claude a compact JSON snapshot of what
the spotter has actually seen — yesterday's totals, the king tail, rare
types and liveries from the last week, airline share, where the flights go,
first-time tails, oldest/newest airframes, record days, today's specials,
runway flow, sun times — and ask for a spread of board-sized cards across
fixed categories (milestone, airport lore, aircraft, airline/livery, route,
look-up-at). Each card is a title (≤21 chars) + 2-4 lines (≤21 chars) in
the Vestaboard charset, plus a tile colour for the title row.

Titles from the last week are fed back so consecutive days don't repeat.

Cost: one call, ~4k input / ~2k output tokens on claude-opus-5-5 ≈ 2-5¢/day.
Facts are cached in data/fun_facts.json so restarts never re-bill; a failed
attempt backs off for an hour.

Off unless ANTHROPIC_API_KEY is set.
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Lock
from typing import Optional
from zoneinfo import ZoneInfo

from . import custom_data, daily_history, daily_specials, faa_registry, sightings_db, sun_times
from .config import settings
from .enrichment import RARE_TYPES
from .formatter import CHAR_MAP

_LOCAL_TZ = ZoneInfo(settings.local_timezone)
_DATA_DIR = Path(os.environ.get("VESTASPOTTER_DATA_DIR") or Path(__file__).resolve().parent / "data")
_STATE_PATH = _DATA_DIR / "fun_facts.json"
_lock = Lock()

MAX_FACTS = 8
RECENT_TITLE_DAYS = 7   # feed back this many days of titles to avoid repeats
TITLE_MAX = 21   # row 1 = 1 tile + 21 chars
LINE_MAX = 21   # body rows are indented one column under the title
RETRY_BACKOFF_S = 3600

_SYSTEM_PROMPT = """You write tiny cards for a Vestaboard split-flap display in a plane spotter's apartment window next to an airport. The spotter's own software feeds you a JSON snapshot of what it has actually seen. Turn that into delightful, specific, TRUE cards that make someone look up from the couch.

QUALITY BAR
- Specific beats generic. A number, a tail, a date, a time, a place. "The CRJ-700 is a regional jet" is a bad card. "N535EA has passed this window 195 times - more than any other airframe" is a good card.
- Surprising beats obvious. Prefer the fact a frequent flyer wouldn't know.
- Grounded. Every card is either (a) built from the data provided, or (b) well-established, verifiable aviation / airport knowledge. When web search is available, use it to verify any lore, aircraft, airline or route claim that isn't in the snapshot before you write it; if a claim can't be verified, pick a different fact. Never invent statistics, dates, records or schedules.
- Local. This airport, these airlines, these aircraft, these routes, this city. Use the airport's real identity (its history, runways, approaches, perimeter rules, famous views, nicknames) when the snapshot gives you the code.
- Avoid crashes, fatalities and security incidents entirely. Keep it joyful.

SPREAD - return 6 to 8 cards covering these kinds (at least one each of the first five, no more than two of any kind):
- milestone: the spotter's own numbers - records, streaks, king tails, "N more to 50,000", busiest day/hour, new faces, oldest airframe.
- lore: a true, specific fact about the airport itself or its airspace (history, design, operations, geography).
- aircraft: something about a specific type that appears in the data (dimensions, quirks, engines, production, why it's at this airport).
- airline: an airline, livery or callsign from the data (history, fleet, heritage schemes, hub facts).
- route: where the flights go - a destination from the data, distance, why it's notable, the longest/shortest hop.
- lookup: ONLY if specials_scheduled_today has entries - a card telling the spotter what to watch for and when, using the scheduled local time.
- season: optional - the date, daylight, weather-season or holiday angle (e.g. solstice, holiday rush) tied to the traffic.

FORMAT (brutal, non-negotiable)
- title: at most 21 characters. Punchy, no trailing punctuation.
- lines: 2 to 4 lines, each at most 21 characters, broken at word boundaries. Short words, plain phrasing.
- color: one of red, orange, yellow, green, blue, violet, white - the tile that leads the title row. Use the airline's brand colour for airline cards (American red, Delta red, United blue, Southwest yellow/blue, JetBlue blue, Alaska blue, Frontier green, Spirit yellow), yellow for milestones, blue for lore, green for aircraft, orange for route, violet for season, white for lookup.
- kind: one of milestone, lore, aircraft, airline, route, lookup, season.
- Allowed characters ONLY: letters, digits, space, and ! @ # $ ( ) - + & = ; : ' " % , . / ? °  - no emoji, asterisks, underscores, angle brackets, curly quotes or em dashes.
- Everything is displayed in UPPERCASE; write normally and we uppercase it.
- Do not reuse any title listed in recently_used_titles, and don't re-tell the same fact with new words.
- Do not mention AI, Claude, or that these are generated. Do not address the reader by name."""

_SCHEMA = {
    "type": "object",
    "properties": {
        "facts": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "lines": {"type": "array", "items": {"type": "string"}},
                    "color": {"type": "string", "enum": ["red", "orange", "yellow", "green", "blue", "violet", "white"]},
                    "kind": {"type": "string", "enum": ["milestone", "lore", "aircraft", "airline", "route", "lookup", "season"]},
                },
                "required": ["title", "lines", "color", "kind"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["facts"],
    "additionalProperties": False,
}


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------

def _read() -> dict:
    if not _STATE_PATH.exists():
        return {}
    try:
        with _STATE_PATH.open() as f:
            return json.load(f)
    except Exception:
        return {}


def _write(state: dict) -> None:
    _DATA_DIR.mkdir(parents=True, exist_ok=True)
    with _STATE_PATH.open("w") as f:
        json.dump(state, f)


def _today_iso() -> str:
    return datetime.now(_LOCAL_TZ).date().isoformat()


def enabled() -> bool:
    return bool(settings.anthropic_api_key)


def get_facts() -> list[dict]:
    """Today's facts (empty if none generated yet / feature off)."""
    if not enabled():
        return []
    with _lock:
        state = _read()
    if state.get("date") != _today_iso():
        return []
    return list(state.get("facts") or [])


def status() -> dict:
    with _lock:
        state = _read()
    return {
        "enabled": enabled(),
        "model": settings.fun_facts_model if enabled() else None,
        "date": state.get("date"),
        "generated_at": state.get("generated_at"),
        "last_attempt_at": state.get("last_attempt_at"),
        "last_error": state.get("last_error"),
        "count": len(state.get("facts") or []) if state.get("date") == _today_iso() else 0,
        "usage": state.get("usage"),
    }


# ---------------------------------------------------------------------------
# Sanitizing — the board charset is unforgiving
# ---------------------------------------------------------------------------

_SUBSTITUTIONS = {
    "‘": "'", "’": "'", "“": '"', "”": '"',
    "–": "-", "—": "-", "…": "...", "×": "X",
    "*": "", "_": " ", "<": "", ">": "", "[": "(", "]": ")", "{": "(", "}": ")",
    "|": "/", "\\": "/", "~": "-", "`": "'", "^": "",
}


def sanitize_line(text: str) -> str:
    out = []
    for ch in (text or ""):
        ch = _SUBSTITUTIONS.get(ch, ch)
        for c in ch:
            c = c.upper()
            if c in CHAR_MAP:
                out.append(c)
    return " ".join("".join(out).split())  # collapse runs of whitespace


def sanitize_fact(raw: dict) -> Optional[dict]:
    """Return a board-safe {title, lines} or None if it can't fit."""
    title = sanitize_line(str(raw.get("title") or ""))[:TITLE_MAX].strip()
    lines = [sanitize_line(str(ln)) for ln in (raw.get("lines") or [])]
    lines = [ln for ln in lines if ln]
    if not title or not (1 <= len(lines) <= 4):
        return None
    if any(len(ln) > LINE_MAX for ln in lines):
        return None
    out = {"title": title, "lines": lines}
    color = str(raw.get("color") or "").lower()
    if color in _ALLOWED_COLORS:
        out["color"] = color
    kind = str(raw.get("kind") or "").lower()
    if kind in _ALLOWED_KINDS:
        out["kind"] = kind
    return out


_ALLOWED_COLORS = {"red", "orange", "yellow", "green", "blue", "violet", "white"}
_ALLOWED_KINDS = {"milestone", "lore", "aircraft", "airline", "route", "lookup", "season"}


# ---------------------------------------------------------------------------
# Context — everything Claude gets to work with (all local DB reads)
# ---------------------------------------------------------------------------

def build_context() -> dict:
    now = datetime.now(_LOCAL_TZ)
    today = now.date()
    yesterday_iso = (today - timedelta(days=1)).isoformat()

    history = daily_history.list_recent(limit=8)
    yesterday = next((h for h in history if h.get("date") == yesterday_iso), None)
    if yesterday is None:
        try:
            yesterday = daily_history.compute_snapshot(yesterday_iso, settings.airport_code)
        except Exception:
            yesterday = None
    week = [
        {k: h.get(k) for k in ("date", "total_flights", "arrivals", "departures", "unique_tails", "top_tail", "top_tail_count", "top_type")}
        for h in history if h.get("date") != today.isoformat()
    ][:7]

    rare_types = set(RARE_TYPES) | set(custom_data.all_airport_rare())
    liveries = custom_data.all_liveries()
    rare_seen = sightings_db.recent_matching(days=7, types=rare_types, limit=15)
    livery_seen = sightings_db.recent_matching(days=7, registrations=set(liveries), limit=15)
    for s in livery_seen:
        s["livery"] = liveries.get((s.get("registration") or "").upper())
    for s in rare_seen:
        s["why_rare"] = RARE_TYPES.get(s.get("aircraft_type")) or custom_data.get_airport_rare(s.get("aircraft_type"))

    sun = None
    try:
        st = sun_times.sun_times(today, settings.latitude, settings.longitude, settings.local_timezone)
        if st:
            sun = {
                "sunrise": sun_times.fmt_clock(st["sunrise"]),
                "sunset": sun_times.fmt_clock(st["sunset"]),
                "daylight_minutes": st["daylight_minutes"],
            }
    except Exception:
        pass

    top_tails = sightings_db.top_seen(limit=5)
    top_types = sightings_db.top_aircraft_types(limit=8)
    for t in top_types:
        t["name"] = custom_data.get_aircraft_name(t.get("aircraft_type"))

    total = sightings_db.total_sightings()
    step = 1000 if total < 20000 else 5000
    next_milestone = ((total // step) + 1) * step

    def _safe(fn, default):
        try:
            return fn()
        except Exception as e:
            print(f"fun-facts: context piece failed: {e}")
            return default

    airframes = _safe(lambda: faa_registry.age_extremes(sightings_db.registrations_seen(days=7), limit=2), {})
    for key in ("oldest", "newest"):
        for r in airframes.get(key) or []:
            r["friendly_type"] = custom_data.get_aircraft_name(r.get("typecode"))
    all_history = _safe(lambda: daily_history.list_recent(limit=400), [])
    record_day = max(all_history, key=lambda h: h.get("total_flights") or 0, default=None)

    with _lock:
        recent_titles = [t["title"] for t in (_read().get("recent_titles") or [])]

    return {
        "all_time_total_sightings": total,
        "next_round_milestone": {"target": next_milestone, "to_go": next_milestone - total},
        "record_day": record_day and {k: record_day.get(k) for k in ("date", "total_flights", "unique_tails", "top_tail", "top_type")},
        "busiest_hours_all_time_local": _safe(lambda: sightings_db.busiest_hours_alltime(limit=3), []),
        "airline_share_last_7_days": _safe(lambda: sightings_db.airline_share(days=7, limit=8), {}),
        "cities_last_7_days": _safe(lambda: sightings_db.top_cities(days=7, airport_code=settings.airport_code, limit=10), {}),
        "first_time_tails_last_7_days": _safe(lambda: sightings_db.debut_tails(days=7, limit=5), {}),
        "airframe_age_extremes_last_7_days": airframes,
        "helicopters": _safe(lambda: {k: v for k, v in sightings_db.helicopter_stats().items() if k != "hourly_today"}, {}),
        "history_days_recorded": len(all_history),
        "recently_used_titles": recent_titles,
        "today": today.isoformat(),
        "weekday": now.strftime("%A"),
        "airport": settings.airport_code.upper(),
        "observer": "apartment window near the airport",
        "top_tails_all_time": top_tails,
        "top_types_all_time": top_types,
        "yesterday": yesterday and {k: yesterday.get(k) for k in ("date", "total_flights", "arrivals", "departures", "unique_tails", "top_tail", "top_tail_count", "top_type", "top_type_count", "hourly")},
        "last_7_days": week,
        "rare_types_seen_last_7_days": rare_seen,
        "special_liveries_seen_last_7_days": livery_seen,
        "specials_scheduled_today": [
            {k: i.get(k) for k in ("label", "kind", "registration", "ident", "aircraft_type", "direction", "other_airport", "sched_local")}
            for i in daily_specials.items_for_today()
        ],
        "runway_flow_now": sightings_db.recent_flow_signal(settings.airport_code, n=3),
        "sun": sun,
        "known_liveries_catalog": liveries,
    }


# ---------------------------------------------------------------------------
# Generation
# ---------------------------------------------------------------------------

async def _call_claude(context: dict) -> tuple[list[dict], dict]:
    """One Messages API call → (raw facts, usage). Raises on API failure."""
    import anthropic  # lazy: keep the app importable without the SDK installed

    client = anthropic.AsyncAnthropic(api_key=settings.anthropic_api_key)
    user_msg = (
        "Here is today's spotter snapshot as JSON. Write the cards.\n\n"
        + json.dumps(context, default=str, indent=1)
    )
    kwargs = dict(
        model=settings.fun_facts_model,
        max_tokens=8000,
        system=_SYSTEM_PROMPT,
        messages=[{"role": "user", "content": user_msg}],
        # Opus 5.5: thinking is always on; effort is the quality knob. High
        # effort buys more careful fact-checking against the snapshot, which
        # is exactly where cheap cards go wrong.
        output_config={"format": {"type": "json_schema", "schema": _SCHEMA}, "effort": "high"},
    )
    if settings.fun_facts_web_search:
        # Server-side web search so lore/aircraft/airline claims get checked
        # against a source. Structured output still applies to the final text.
        kwargs["tools"] = [{"type": "web_search_20260318", "name": "web_search", "max_uses": 4}]
    try:
        # Server-side refusal fallback: if the primary model declines, the API
        # re-runs the request on a fallback model inside the same call.
        response = await client.beta.messages.create(
            betas=["server-side-fallback-2026-07-01"], fallbacks="default", **kwargs
        )
    except anthropic.BadRequestError:
        # Older API surface / beta not available for this org — plain call.
        response = await client.messages.create(**kwargs)

    if response.stop_reason == "refusal":
        raise RuntimeError("model declined the request")
    # With web search in play the structured JSON is the LAST text block.
    data = None
    for b in reversed(response.content):
        if getattr(b, "type", "") == "text" and b.text.strip():
            try:
                data = json.loads(b.text)
                break
            except Exception:
                continue
    if data is None:
        raise RuntimeError("no JSON in response")
    usage = {
        "input_tokens": getattr(response.usage, "input_tokens", None),
        "output_tokens": getattr(response.usage, "output_tokens", None),
        "model": getattr(response, "model", None),
        "web_searches": sum(1 for b in response.content if getattr(b, "type", "") == "server_tool_use"),
    }
    return list(data.get("facts") or []), usage


async def ensure_fresh(force: bool = False) -> bool:
    """Generate today's facts if we don't have them. Returns True if a call was made."""
    if not enabled():
        return False
    today = _today_iso()
    with _lock:
        state = _read()
    if not force and state.get("date") == today and state.get("facts"):
        return False
    last_attempt = state.get("last_attempt_at")
    if not force and last_attempt:
        try:
            if datetime.now(timezone.utc) - datetime.fromisoformat(last_attempt) < timedelta(seconds=RETRY_BACKOFF_S):
                return False
        except Exception:
            pass

    with _lock:
        state = _read()
        state["last_attempt_at"] = datetime.now(timezone.utc).isoformat()
        _write(state)

    try:
        context = build_context()
        raw_facts, usage = await _call_claude(context)
    except Exception as e:
        print(f"fun-facts: generation failed: {e}")
        with _lock:
            state = _read()
            state["last_error"] = str(e)[:300]
            _write(state)
        return True

    facts = [f for f in (sanitize_fact(r) for r in raw_facts) if f][:MAX_FACTS]
    dropped = len(raw_facts) - len(facts)
    cutoff = (datetime.now(_LOCAL_TZ).date() - timedelta(days=RECENT_TITLE_DAYS)).isoformat()
    with _lock:
        prev = _read()
        recent = [t for t in (prev.get("recent_titles") or []) if t.get("date", "") >= cutoff and t.get("date") != today]
        recent += [{"date": today, "title": f["title"]} for f in facts]
        state = {
            "date": today,
            "facts": facts,
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "last_attempt_at": prev.get("last_attempt_at"),
            "last_error": None if facts else "all facts failed board-charset validation",
            "usage": usage,
            "recent_titles": recent[-60:],
        }
        _write(state)
    print(f"fun-facts: {len(facts)} card(s) for {today} ({dropped} dropped by sanitizer, usage={usage})")
    return True
