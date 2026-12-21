"""Per-airframe "dossiers" — Claude-written facts about a SPECIFIC airplane.

The first time a tail flies past, we ask Claude (with web search to verify)
for a few short, board-sized facts about that exact airframe: age, what it
was built as, who flew it before, what's quirky about the type or operator,
heritage livery if any. The result is cached forever in data/dossiers.db
keyed by registration, so each plane costs a few cents once and nothing
after that.

Three places the dossier shows up (each toggleable from the dashboard):

  1. live card row 5   — "⬜B738 EX-ALASKA 2003⬜": type code + a ≤15-char
                         tag instead of the plain type name (ordinary planes
                         only; rare/livery planes keep their yellow callout)
  2. follow-up frame   — ~15s after the flight card lands, either a full
                         dossier card or (default, "split") the top three
                         flight rows stay and rows 4-6 flip to three lines
                         about that exact airplane
  3. cards-mode linger — after a special/VIP interrupts the deck and leaves
                         view, its dossier card fills the linger window

Generation is always in the background (asyncio task from the poll loop),
never on the push path — web search adds 10-20s and the board must not
wait. A daily budget caps spend; failures back off for a day.

Off unless ANTHROPIC_API_KEY is set and ENABLE_PLANE_DOSSIERS is true.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Lock
from typing import Optional
from zoneinfo import ZoneInfo

from . import custom_data, faa_registry, sightings_db
from .config import settings
from .models import EnrichedAircraft

_LOCAL_TZ = ZoneInfo(settings.local_timezone)
_DATA_DIR = Path(os.environ.get("VESTASPOTTER_DATA_DIR") or Path(__file__).resolve().parent / "data")
_DB_PATH = _DATA_DIR / "dossiers.db"
_lock = Lock()
_inflight: set[str] = set()      # registrations currently being generated

TAG_MAX = 15        # row 5: tile + 4-char type + space + tag + tile = 22
LINE_MAX = 21       # dossier card body rows are indented one column
MAX_TAGS = 3
MAX_LINES = 4
RETRY_BACKOFF_S = 24 * 3600

_SYSTEM_PROMPT = """You write tiny "dossier" cards about ONE specific airplane for a Vestaboard split-flap display in a plane spotter's window next to an airport. The spotter's software gives you everything it knows about the airframe (registration, type, build year, serial number, operator, owner, route, how often it has passed this window). Your job: make this particular airplane interesting.

WHAT MAKES A GREAT DOSSIER
- About THIS airframe first: its age, what it was delivered as, previous operators or registrations, a heritage/special livery, a notable fleet role (first of type for the airline, last one built, a named aircraft), why it flies this route.
- Then the type and operator: production quirks, engines, a record, a nickname, why it's common or rare at this airport.
- Specific beats generic. Numbers, years, names, places.
- TRUE beats interesting. Use web search to verify anything registration-specific (history, previous operators, delivery date). If you cannot verify a registration-specific claim, do NOT state it - fall back to facts about the type/operator/age that follow from the data provided. Never invent.
- Avoid crashes, incidents, fatalities and security topics entirely.

OUTPUT
- tags: 3 short tags, each at most 15 characters, that can sit next to the type code on one board row (e.g. "EX-US AIRWAYS", "BUILT 2003 TLS", "1 OF 1050 MADE", "OLDEST 737 HERE", "EX-PR-EBO"). Punchy, no trailing punctuation. Different angle per tag. Never a sighting-count tag ("SEEN 83X") - the board already shows that on the row above.
- lines: 4 lines, each at most 21 characters, broken at word boundaries. The FIRST THREE must read as a complete thought on their own (the board often shows only those three); the fourth is a bonus line that extends it. Plain, punchy.
- Allowed characters ONLY: letters, digits, space, and ! @ # $ ( ) - + & = ; : ' " % , . / ? °  - no emoji, asterisks, underscores, angle brackets, curly quotes or em dashes.
- Everything is displayed in UPPERCASE; write normally and we uppercase it.
- Do not mention AI, Claude, web search, or sources. Do not address the reader."""

_SCHEMA = {
    "type": "object",
    "properties": {
        "tags": {"type": "array", "items": {"type": "string"}},
        "lines": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["tags", "lines"],
    "additionalProperties": False,
}


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------

def _connect() -> sqlite3.Connection:
    _DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(_DB_PATH, isolation_level=None)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with _lock, _connect() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS dossiers (
                registration  TEXT PRIMARY KEY,
                icao24        TEXT,
                tags_json     TEXT,
                lines_json    TEXT,
                model         TEXT,
                searched      INTEGER DEFAULT 0,
                input_tokens  INTEGER,
                output_tokens INTEGER,
                generated_at  TEXT,
                attempted_at  TEXT,
                error         TEXT
            )
            """
        )


def enabled() -> bool:
    return bool(settings.anthropic_api_key) and settings.enable_plane_dossiers


def get(registration: Optional[str]) -> Optional[dict]:
    """Cached dossier for a tail, or None (missing / failed)."""
    if not registration:
        return None
    with _lock, _connect() as conn:
        row = conn.execute(
            "SELECT * FROM dossiers WHERE registration = ?", (registration.upper(),)
        ).fetchone()
    if not row or not row["lines_json"]:
        return None
    return {
        "registration": row["registration"],
        "tags": json.loads(row["tags_json"] or "[]"),
        "lines": json.loads(row["lines_json"] or "[]"),
        "model": row["model"],
        "searched": bool(row["searched"]),
        "generated_at": row["generated_at"],
    }


def is_generating(registration: Optional[str]) -> bool:
    return bool(registration) and registration.upper() in _inflight


def tag_for(registration: Optional[str], rotation: int = 0) -> Optional[str]:
    """One ≤15-char tag for the live card's row 5, rotating by `rotation`
    (we pass the sighting count so repeat visitors cycle through tags)."""
    d = get(registration)
    if not d or not d.get("tags"):
        return None
    tags = [t for t in d["tags"] if not _SEEN_TAG.search(t)] or d["tags"]
    return tags[rotation % len(tags)]


def _today_iso() -> str:
    return datetime.now(_LOCAL_TZ).date().isoformat()


def stats() -> dict:
    with _lock, _connect() as conn:
        total = conn.execute("SELECT COUNT(*) AS n FROM dossiers WHERE lines_json IS NOT NULL").fetchone()["n"]
        failed = conn.execute("SELECT COUNT(*) AS n FROM dossiers WHERE lines_json IS NULL AND error IS NOT NULL").fetchone()["n"]
        today_rows = conn.execute(
            "SELECT COUNT(*) AS n, COALESCE(SUM(input_tokens),0) AS i, COALESCE(SUM(output_tokens),0) AS o, "
            "MAX(error) AS last_error FROM dossiers WHERE attempted_at >= ?",
            (datetime.now(_LOCAL_TZ).replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc).isoformat(),),
        ).fetchone()
    return {
        "enabled": enabled(),
        "model": settings.dossier_model if enabled() else None,
        "web_search": settings.dossier_web_search,
        "cached": int(total),
        "failed": int(failed),
        "attempted_today": int(today_rows["n"]),
        "budget_per_day": settings.dossier_daily_budget,
        "tokens_today": {"input": int(today_rows["i"]), "output": int(today_rows["o"])},
        "in_flight": sorted(_inflight),
        "last_error": today_rows["last_error"],
    }


def _attempted_today() -> int:
    midnight = datetime.now(_LOCAL_TZ).replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc).isoformat()
    with _lock, _connect() as conn:
        return int(conn.execute("SELECT COUNT(*) AS n FROM dossiers WHERE attempted_at >= ?", (midnight,)).fetchone()["n"])


# ---------------------------------------------------------------------------
# Context + sanitizing
# ---------------------------------------------------------------------------

def _build_context(reg: str, ac: Optional[EnrichedAircraft]) -> dict:
    ident = faa_registry.lookup(ac.icao24) if ac else None
    raw = faa_registry.raw_metadata(ac.icao24) if ac else None
    if not ident and not ac:
        ident = faa_registry.lookup_by_registration(reg)
        raw = faa_registry.raw_metadata(ident["icao24"]) if ident else None
    count, first, last = sightings_db.get_stats(reg)
    typecode = (ac and ac.aircraft_type) or (ident and ident.get("typecode"))
    ctx = {
        "registration": reg,
        "icao24": (ac and ac.icao24) or (ident and ident.get("icao24")),
        "type_code": typecode,
        "type_name": (ac and ac.aircraft_name) or custom_data.get_aircraft_name(typecode),
        "model": ident and ident.get("model"),
        "manufacturer": ident and ident.get("manufacturer"),
        "year_built": (ac and ac.year_built) or (ident and ident.get("year_built")),
        "operator": ident and ident.get("operator"),
        "owner": ident and ident.get("owner"),
        "serial_number": raw and raw.get("serialNumber"),
        "engines": raw and raw.get("engines"),
        "registered_until": raw and raw.get("regUntil"),
        "airline_iata": ac and ac.airline_iata,
        "flight_number": ac and ac.flight_number,
        "route": ac and f"{ac.origin_iata or '?'}-{ac.destination_iata or '?'}",
        "is_rare": bool(ac and ac.is_rare),
        "rare_reason": ac and ac.rare_reason,
        "livery_name": (ac and ac.livery_name) or custom_data.all_liveries().get(reg),
        "spotter": {
            "airport": settings.airport_code.upper(),
            "times_seen_from_this_window": count,
            "first_seen": first and first.astimezone(_LOCAL_TZ).strftime("%b %d %Y"),
            "last_seen": last and last.astimezone(_LOCAL_TZ).strftime("%b %d %Y"),
        },
    }
    return {k: v for k, v in ctx.items() if v not in (None, "", {})}


_SEEN_TAG = re.compile(r"\bSEEN\b|\d+X\b")   # row 4 already shows the sighting count


def _sanitize(raw: dict) -> Optional[dict]:
    from .fun_facts import sanitize_line  # same charset rules as the daily cards
    tags = [sanitize_line(str(t)) for t in (raw.get("tags") or [])]
    tags = [t for t in tags if 0 < len(t) <= TAG_MAX and not _SEEN_TAG.search(t)][:MAX_TAGS]
    lines = [sanitize_line(str(ln)) for ln in (raw.get("lines") or [])]
    lines = [ln for ln in lines if 0 < len(ln) <= LINE_MAX][:MAX_LINES]
    if len(lines) < 2:
        return None
    return {"tags": tags, "lines": lines}


# ---------------------------------------------------------------------------
# Generation
# ---------------------------------------------------------------------------

async def _call_claude(context: dict) -> tuple[dict, dict, bool]:
    """One Messages API call → (raw dossier, usage, searched). Raises on failure."""
    import anthropic

    client = anthropic.AsyncAnthropic(api_key=settings.anthropic_api_key)
    tools = []
    if settings.dossier_web_search:
        tools.append({"type": "web_search_20260318", "name": "web_search", "max_uses": 2})
    kwargs = dict(
        model=settings.dossier_model,
        max_tokens=6000,
        system=_SYSTEM_PROMPT,
        messages=[{"role": "user", "content": "Here is the airplane. Write its dossier.\n\n" + json.dumps(context, default=str, indent=1)}],
        output_config={"format": {"type": "json_schema", "schema": _SCHEMA}, "effort": "medium"},
    )
    if tools:
        kwargs["tools"] = tools
    try:
        response = await client.beta.messages.create(
            betas=["server-side-fallback-2026-07-01"], fallbacks="default", **kwargs
        )
    except anthropic.BadRequestError:
        response = await client.messages.create(**kwargs)
    if response.stop_reason == "refusal":
        raise RuntimeError("model declined the request")
    if response.stop_reason != "end_turn":
        raise RuntimeError(f"unexpected stop_reason {response.stop_reason}")
    searched = any(getattr(b, "type", "") == "server_tool_use" for b in response.content)
    texts = [b.text for b in response.content if getattr(b, "type", "") == "text" and b.text.strip()]
    data = None
    for t in reversed(texts):      # the structured JSON is the final text block
        try:
            data = json.loads(t)
            break
        except Exception:
            continue
    if data is None:
        raise RuntimeError("no JSON in response")
    usage = {
        "input_tokens": getattr(response.usage, "input_tokens", None),
        "output_tokens": getattr(response.usage, "output_tokens", None),
        "model": getattr(response, "model", None),
    }
    return data, usage, searched


def _mark_attempt(reg: str, icao24: Optional[str]) -> None:
    with _lock, _connect() as conn:
        conn.execute(
            "INSERT INTO dossiers (registration, icao24, attempted_at) VALUES (?, ?, ?) "
            "ON CONFLICT(registration) DO UPDATE SET attempted_at = excluded.attempted_at, "
            "icao24 = COALESCE(excluded.icao24, dossiers.icao24)",
            (reg, icao24, datetime.now(timezone.utc).isoformat()),
        )


def _recently_failed(reg: str) -> bool:
    with _lock, _connect() as conn:
        row = conn.execute("SELECT attempted_at, lines_json FROM dossiers WHERE registration = ?", (reg,)).fetchone()
    if not row or row["lines_json"] or not row["attempted_at"]:
        return False
    try:
        return datetime.now(timezone.utc) - datetime.fromisoformat(row["attempted_at"]) < timedelta(seconds=RETRY_BACKOFF_S)
    except Exception:
        return False


async def ensure(registration: Optional[str], ac: Optional[EnrichedAircraft] = None, force: bool = False) -> Optional[dict]:
    """Generate the dossier for a tail if we don't have one. Returns the
    dossier (cached or new) or None. Respects the daily budget and the
    per-tail failure backoff unless `force`."""
    if not enabled() or not registration:
        return None
    reg = registration.upper()
    existing = get(reg)
    if existing and not force:
        return existing
    if reg in _inflight:
        return existing
    if not force:
        if _recently_failed(reg):
            return None
        if _attempted_today() >= settings.dossier_daily_budget:
            print(f"dossier: daily budget ({settings.dossier_daily_budget}) reached — skipping {reg}")
            return None
    _inflight.add(reg)
    try:
        _mark_attempt(reg, ac.icao24 if ac else None)
        try:
            context = _build_context(reg, ac)
            raw, usage, searched = await _call_claude(context)
        except Exception as e:
            print(f"dossier: {reg} generation failed: {e}")
            with _lock, _connect() as conn:
                conn.execute("UPDATE dossiers SET error = ? WHERE registration = ?", (str(e)[:300], reg))
            return None
        clean = _sanitize(raw)
        if not clean:
            print(f"dossier: {reg} — model output failed charset/length validation")
            with _lock, _connect() as conn:
                conn.execute("UPDATE dossiers SET error = ? WHERE registration = ?", ("output failed validation", reg))
            return None
        with _lock, _connect() as conn:
            conn.execute(
                "UPDATE dossiers SET tags_json = ?, lines_json = ?, model = ?, searched = ?, input_tokens = ?, "
                "output_tokens = ?, generated_at = ?, error = NULL WHERE registration = ?",
                (json.dumps(clean["tags"]), json.dumps(clean["lines"]), usage.get("model"), int(searched),
                 usage.get("input_tokens"), usage.get("output_tokens"), datetime.now(timezone.utc).isoformat(), reg),
            )
        print(f"dossier: {reg} ready ({len(clean['tags'])} tags, {len(clean['lines'])} lines, searched={searched}, usage={usage})")
        return get(reg)
    finally:
        _inflight.discard(reg)


def ensure_background(ac: EnrichedAircraft) -> None:
    """Fire-and-forget from the poll loop. Cheap when the dossier exists."""
    if not enabled() or not ac.registration:
        return
    reg = ac.registration.upper()
    if reg in _inflight or get(reg) or _recently_failed(reg):
        return
    asyncio.create_task(ensure(reg, ac))


async def prewarm(limit: int = 25) -> dict:
    """Generate dossiers for the most-seen tails that don't have one yet,
    sequentially, within the daily budget. Returns a summary."""
    if not enabled():
        return {"generated": 0, "skipped": 0, "reason": "disabled"}
    done = skipped = 0
    for row in sightings_db.top_seen(limit=limit * 4):
        if done >= limit:
            break
        reg = (row.get("registration") or "").upper()
        if not reg or get(reg) or _recently_failed(reg):
            continue
        if _attempted_today() >= settings.dossier_daily_budget:
            skipped += 1
            break
        ident = faa_registry.lookup_by_registration(reg)
        ac = None
        if ident:
            ac = EnrichedAircraft(
                icao24=ident["icao24"], latitude=0.0, longitude=0.0, registration=reg,
                aircraft_type=row.get("aircraft_type") or ident.get("typecode"),
                aircraft_name=custom_data.get_aircraft_name(row.get("aircraft_type") or ident.get("typecode")),
                year_built=ident.get("year_built"), seen_count=row.get("n") or 0,
            )
        if await ensure(reg, ac):
            done += 1
        else:
            skipped += 1
    return {"generated": done, "skipped": skipped, **stats()}
