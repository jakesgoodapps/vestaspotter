"""Idle deck — what the board rests on when board_mode = 'cards'.

Instead of flapping for every flight, the board shows a rotating deck of
6x22 "cards" (one every IDLE_CADENCE_MINUTES) and only rare types, known
liveries and watch-list tails interrupt it. After a special flies by, the
deck resumes — landing on the specials checklist with that plane ticked.

Cards (each is skipped when there's nothing to say):

  specials     TODAY AT DCA — livery tails + curated special flights scheduled
               today, ⬜ pending → 🟩 seen (daily_specials.py)
  custom       user message from the dashboard (custom_card.py); may be pinned
  yesterday    yesterday's totals from daily_history
  fact:N       Claude-written trivia (fun_facts.py)
  sun          sunrise / sunset / golden hour (sun_times.py)
  hall_of_fame king tail, top type, all-time total + next milestone
  flow         runway flow inferred from the last few sightings
  week         last 7 days
  airlines     who's flying over: top airlines by share, brand-colour tiles
  cities       where they fly: top origins/destinations + distinct count
  new_faces    tails making their first-ever appearance this week
  airframes    oldest + newest airframe seen this week (registry build year)
  on_this_day  same date last year (once the history is a year old)
  goodnight    evening wrap-up: today's totals, tomorrow's sunrise, when the
               board is back — joins the deck in the last hours before quiet
               hours and is always the final card before the board sleeps

Not in the deck but rendered here: the per-airframe dossier card
(render_dossier_card, data from plane_dossier.py) that follows a special's
flyover in cards mode and the flight card in live mode.

Renderers are pure functions of plain data so `python -m backend.render_test`
can draw them with sample inputs. build_deck() does the DB reads.

Rotation state (index, last push time, interrupt window) persists in
data/idle_state.json so a container restart doesn't re-flap the board.
"""
from __future__ import annotations

import json
import os
import re
import time
from dataclasses import asdict, dataclass
from datetime import date, datetime, time as dtime, timedelta
from pathlib import Path
from threading import Lock
from typing import Optional
from zoneinfo import ZoneInfo

from . import custom_card, custom_data, daily_history, daily_specials, faa_registry, fun_facts, sightings_db, sun_times
from .airline_colors import BLUE, GREEN, ORANGE, RED, VIOLET, WHITE, YELLOW, color_for
from .config import settings
from .formatter import COLS, ROWS, AirportView, blank_row, format_row_6_airport, write_text

_LOCAL_TZ = ZoneInfo(settings.local_timezone)
_DATA_DIR = Path(os.environ.get("VESTASPOTTER_DATA_DIR") or Path(__file__).resolve().parent / "data")
_STATE_PATH = _DATA_DIR / "idle_state.json"
_lock = Lock()

MAX_SPECIAL_ROWS = 4
GOODNIGHT_WINDOW_MIN = 180   # goodnight card enters the deck this long before quiet hours


def _parse_hhmm(s: str) -> dtime:
    h, m = s.split(":")
    return dtime(int(h), int(m))


def minutes_until_quiet_start(now: datetime) -> Optional[int]:
    """Minutes until the next quiet-hours start (None if quiet hours are
    effectively disabled i.e. start == end)."""
    start = _parse_hhmm(settings.quiet_hours_start)
    end = _parse_hhmm(settings.quiet_hours_end)
    if start == end:
        return None
    candidate = now.replace(hour=start.hour, minute=start.minute, second=0, microsecond=0)
    if candidate <= now:
        candidate += timedelta(days=1)
    return int((candidate - now).total_seconds() // 60)


@dataclass
class Card:
    id: str
    title: str
    matrix: list[list[int]]


# ---------------------------------------------------------------------------
# Rotation state
# ---------------------------------------------------------------------------

@dataclass
class IdleState:
    index: int = -1
    last_card_push_ts: float = 0.0
    interrupt_until: float = 0.0
    last_card_id: Optional[str] = None
    last_card_date: Optional[str] = None   # local date the last card was pushed (new day → lead with specials)
    deck_size: int = 0
    interrupt_icao24: Optional[str] = None        # the special/VIP that opened the linger window
    interrupt_registration: Optional[str] = None
    dossier_shown_for: Optional[str] = None       # registration whose dossier card filled the window

    def interrupt_remaining_s(self) -> int:
        return max(0, int(self.interrupt_until - time.time()))

    def next_rotation_in_s(self) -> Optional[int]:
        if not self.last_card_push_ts:
            return None
        due = self.last_card_push_ts + settings.idle_cadence_minutes * 60
        return max(0, int(due - time.time()))


def load_state() -> IdleState:
    if not _STATE_PATH.exists():
        return IdleState()
    try:
        with _STATE_PATH.open() as f:
            data = json.load(f)
        return IdleState(**{k: v for k, v in data.items() if k in IdleState.__dataclass_fields__})
    except Exception:
        return IdleState()


def save_state(state: IdleState) -> None:
    _DATA_DIR.mkdir(parents=True, exist_ok=True)
    with _lock, _STATE_PATH.open("w") as f:
        json.dump(asdict(state), f)


# ---------------------------------------------------------------------------
# Row helpers
# ---------------------------------------------------------------------------

def _title_row(color: int, title: str, right: str = "") -> list[int]:
    """[tile] TITLE ........ RIGHT — tile in col 0, title from col 1,
    optional right-aligned text (e.g. the date)."""
    row = blank_row()
    row[0] = color
    right = (right or "")[: COLS - 3]
    avail = COLS - 1 - (len(right) + 1 if right else 0)
    write_text(row, 1, title[:avail])
    if right:
        write_text(row, COLS - len(right), right)
    return row


def _body(text: str) -> list[int]:
    """Body line, indented one column to sit under the title text."""
    row = blank_row()
    write_text(row, 1, text[: COLS - 1])
    return row


def _centered(text: str) -> list[int]:
    row = blank_row()
    text = text[:COLS]
    write_text(row, (COLS - len(text)) // 2, text)
    return row


def _date_label(d: date) -> str:
    return f"{d.strftime('%a').upper()} {d.month}/{d.day}"


def _clock(dt: datetime) -> str:
    """'315P' / '1005A' — 4-5 chars, the compact specials-row style."""
    h = dt.hour % 12 or 12
    return f"{h}{dt.minute:02d}{'A' if dt.hour < 12 else 'P'}"


def _hour_label(h: int) -> str:
    return f"{h % 12 or 12}{'AM' if h < 12 else 'PM'}"


def _pad(matrix: list[list[int]], footer: list[int]) -> list[list[int]]:
    """Ensure 6 rows; last row is the shared airport footer."""
    body = matrix[: ROWS - 1]
    while len(body) < ROWS - 1:
        body.append(blank_row())
    return body + [footer]


# ---------------------------------------------------------------------------
# Renderers (pure)
# ---------------------------------------------------------------------------

def render_specials_card(items: list[dict], today: date, footer: list[int]) -> list[list[int]]:
    """
    🟨TODAY AT DCA  MON 8/24
    ⬜ASTROJET    ARR  315P
    🟩TWA RETRO   DEP  940A
    ⬜757 FROM DEN ARR 622P
      1 SEEN / 2 TO GO
    🟩DCA 47 ARR / 35 DEP
    """
    rows = [_title_row(YELLOW, f"TODAY AT {settings.airport_code.upper()}", _date_label(today))]
    seen = sum(1 for i in items if i.get("seen_at"))
    show = items if len(items) <= MAX_SPECIAL_ROWS else items[: MAX_SPECIAL_ROWS - 1]
    for it in show:
        row = blank_row()
        row[0] = GREEN if it.get("seen_at") else WHITE
        try:
            when = _clock(datetime.fromisoformat(it["sched_local"]))
        except Exception:
            when = "?"
        tail = f" {it.get('direction', '')[:3]} {when}"      # " ARR 315P" / " DEP 1005A"
        width = COLS - 1 - len(tail)                          # label gets whatever is left (11-12 chars)
        label = (it.get("label") or "?").upper()[:width].ljust(width)
        write_text(row, 1, label + tail)
        rows.append(row)
    if len(items) > MAX_SPECIAL_ROWS:
        rows.append(_body(f"+{len(items) - len(show)} MORE / {seen} OF {len(items)} SEEN"))
    elif len(items) < MAX_SPECIAL_ROWS:
        todo = len(items) - seen
        rows.append(_body("ALL SEEN - NICE!" if todo == 0 else f"{seen} SEEN / {todo} TO GO"))
    return _pad(rows, footer)


def render_yesterday_card(snap: dict, footer: list[int]) -> list[list[int]]:
    d = date.fromisoformat(snap["date"])
    rows = [_title_row(BLUE, "YESTERDAY", _date_label(d))]
    rows.append(_body(f"{snap.get('total_flights', 0)} SEEN / {snap.get('unique_tails', 0)} TAILS"))
    if snap.get("top_tail"):
        rows.append(_body(f"TOP TAIL {snap['top_tail']} {snap.get('top_tail_count', 0)}X"))
    if snap.get("top_type"):
        rows.append(_body(f"TOP TYPE {snap['top_type']} {snap.get('top_type_count', 0)}X"))
    hourly = snap.get("hourly") or []
    if hourly and max(hourly) > 0:
        peak = max(range(len(hourly)), key=lambda h: hourly[h])
        rows.append(_body(f"PEAK HOUR {_hour_label(peak)} ({hourly[peak]}X)"))
    return _pad(rows, footer)


def render_hall_of_fame_card(stats: dict, footer: list[int]) -> list[list[int]]:
    rows = [_title_row(YELLOW, "HALL OF FAME")]
    if stats.get("king"):
        rows.append(_body(f"KING {stats['king']} {stats.get('king_count', 0)}X"))
    if stats.get("top_type"):
        rows.append(_body(f"TOP TYPE {stats['top_type']} {stats.get('top_type_count', 0)}X"))
    total = int(stats.get("total") or 0)
    rows.append(_body(f"TOTAL {total} SIGHTINGS"))
    step = 1000 if total < 20000 else 5000
    nxt = ((total // step) + 1) * step
    rows.append(_body(f"{nxt - total} MORE TO {nxt}"))
    return _pad(rows, footer)


def render_week_card(days: list[dict], footer: list[int]) -> list[list[int]]:
    days = [d for d in days if d.get("total_flights") is not None]
    rows = [_title_row(VIOLET, f"LAST {len(days)} DAYS")]
    total = sum(int(d["total_flights"]) for d in days)
    rows.append(_body(f"{total} FLIGHTS TOTAL"))
    rows.append(_body(f"AVG {round(total / len(days))} PER DAY"))
    best = max(days, key=lambda d: d["total_flights"])
    quiet = min(days, key=lambda d: d["total_flights"])
    rows.append(_body(f"BEST {_date_label(date.fromisoformat(best['date']))} {best['total_flights']}X"))
    rows.append(_body(f"QUIET {_date_label(date.fromisoformat(quiet['date']))} {quiet['total_flights']}X"))
    return _pad(rows, footer)


def render_on_this_day_card(snap: dict, footer: list[int]) -> list[list[int]]:
    d = date.fromisoformat(snap["date"])
    rows = [_title_row(ORANGE, "ONE YEAR AGO", _date_label(d))]
    rows.append(_body(f"{snap.get('total_flights', 0)} SEEN / {snap.get('unique_tails', 0)} TAILS"))
    if snap.get("top_tail"):
        rows.append(_body(f"TOP TAIL {snap['top_tail']} {snap.get('top_tail_count', 0)}X"))
    if snap.get("top_type"):
        rows.append(_body(f"TOP TYPE {snap['top_type']}"))
    return _pad(rows, footer)


_FLOW_TEXT = {
    "north": ("NORTH FLOW", "TAKEOFFS ROLL NORTH", "WATCH FOR CLIMB-OUTS"),
    "south": ("SOUTH FLOW", "LANDINGS FROM NORTH", "WATCH FOR APPROACHES"),
    "mixed": ("FLOW SHIFTING", "MIX OF ARR AND DEP", "RUNWAY CHANGE LIKELY"),
}


def render_flow_card(flow: dict, footer: list[int]) -> list[list[int]]:
    head, l2, l3 = _FLOW_TEXT.get(flow.get("flow"), ("FLOW UNKNOWN", "", ""))
    rows = [_title_row(BLUE, "RUNWAY FLOW NOW"), _body(head), _body(l2), _body(l3)]
    n = flow.get("sample_size", 0)
    rows.append(_body(f"LAST {n}: {flow.get('dep', 0)} DEP / {flow.get('arr', 0)} ARR"))
    return _pad(rows, footer)


def render_sun_card(sun: dict, today: date, footer: list[int]) -> list[list[int]]:
    rows = [_title_row(ORANGE, "SUN TODAY", _date_label(today))]
    rows.append(_body(f"SUNRISE {sun_times.fmt_clock(sun['sunrise'])}"))
    rows.append(_body(f"SUNSET {sun_times.fmt_clock(sun['sunset'])}"))
    rows.append(_body(f"GOLDEN HR {sun_times.fmt_clock(sun['golden_pm_start'])}-{sun_times.fmt_clock(sun['sunset'])}"))
    mins = sun["daylight_minutes"]
    rows.append(_body(f"DAYLIGHT {mins // 60}H {mins % 60}M"))
    return _pad(rows, footer)


def render_goodnight_card(data: dict, today: date, footer: list[int]) -> list[list[int]]:
    """
    🟪GOODNIGHT      MON 8/24
     312 SEEN / 188 TAILS
     TOP TAIL N33PP 6X
     FIRST LIGHT 6:31A
     BACK AT 8:00A
    🟩DCA 47 ARR / 35 DEP
    """
    rows = [_title_row(VIOLET, "GOODNIGHT", _date_label(today))]
    rows.append(_body(f"{data.get('total', 0)} SEEN / {data.get('unique_tails', 0)} TAILS"))
    if data.get("top_tail"):
        rows.append(_body(f"TOP TAIL {data['top_tail']} {data.get('top_tail_count', 0)}X"))
    elif data.get("specials_seen") is not None:
        rows.append(_body(f"{data['specials_seen']} SPECIALS SPOTTED"))
    if data.get("sunrise"):
        rows.append(_body(f"FIRST LIGHT {data['sunrise']}"))
    n_tmrw = data.get("specials_tomorrow") or 0
    if n_tmrw:
        rows.append(_body(f"{n_tmrw} SPECIAL{'S' if n_tmrw != 1 else ''} DUE TMRW"))
    elif data.get("back_at"):
        rows.append(_body(f"BACK AT {data['back_at']}"))
    return _pad(rows, footer)


_FACT_COLORS = {
    "red": RED, "orange": ORANGE, "yellow": YELLOW, "green": GREEN,
    "blue": BLUE, "violet": VIOLET, "purple": VIOLET, "white": WHITE,
}

# IATA → short city for the "where they fly" card. Anything not listed
# just shows its code, which is still legible to a spotter.
_CITY_NAMES = {
    "ATL": "ATLANTA", "ORD": "CHICAGO", "BOS": "BOSTON", "MCO": "ORLANDO", "MIA": "MIAMI",
    "LGA": "NEW YORK", "JFK": "NEW YORK", "EWR": "NEWARK", "DFW": "DALLAS", "DAL": "DALLAS",
    "CLT": "CHARLOTTE", "DTW": "DETROIT", "MSP": "MINNEAPOLIS", "DEN": "DENVER", "LAX": "LOS ANGELES",
    "SFO": "SAN FRAN", "SEA": "SEATTLE", "PHX": "PHOENIX", "LAS": "LAS VEGAS", "SLC": "SALT LAKE",
    "AUS": "AUSTIN", "IAH": "HOUSTON", "HOU": "HOUSTON", "BNA": "NASHVILLE", "RDU": "RALEIGH",
    "CVG": "CINCINNATI", "CMH": "COLUMBUS", "CLE": "CLEVELAND", "PIT": "PITTSBURGH", "IND": "INDIANAPOLIS",
    "STL": "ST LOUIS", "MCI": "KANSAS CITY", "MKE": "MILWAUKEE", "MSY": "NEW ORLEANS", "TPA": "TAMPA",
    "FLL": "FT LAUDERDALE", "RSW": "FT MYERS", "PBI": "WEST PALM", "JAX": "JACKSONVILLE", "SAV": "SAVANNAH",
    "CHS": "CHARLESTON", "GSP": "GREENVILLE", "BHM": "BIRMINGHAM", "MEM": "MEMPHIS", "SDF": "LOUISVILLE",
    "BDL": "HARTFORD", "PVD": "PROVIDENCE", "PWM": "PORTLAND ME", "BGR": "BANGOR", "BTV": "BURLINGTON",
    "ALB": "ALBANY", "SYR": "SYRACUSE", "ROC": "ROCHESTER", "BUF": "BUFFALO", "ORF": "NORFOLK",
    "RIC": "RICHMOND", "DJT": "DJT", "SAN": "SAN DIEGO", "PDX": "PORTLAND OR", "OKC": "OKLAHOMA CITY",
    "TUL": "TULSA", "OMA": "OMAHA", "DSM": "DES MOINES", "MDW": "CHICAGO", "YYZ": "TORONTO", "YUL": "MONTREAL",
    "IAD": "DULLES", "BWI": "BALTIMORE", "PHL": "PHILADELPHIA", "SRQ": "SARASOTA", "MYR": "MYRTLE BEACH",
    "ILM": "WILMINGTON", "GSO": "GREENSBORO", "TYS": "KNOXVILLE", "CHA": "CHATTANOOGA", "HSV": "HUNTSVILLE",
    "XNA": "NW ARKANSAS", "LIT": "LITTLE ROCK", "GRR": "GRAND RAPIDS", "DAY": "DAYTON", "LEX": "LEXINGTON",
    "ROA": "ROANOKE", "CHO": "C'VILLE", "CRW": "CHARLESTON WV", "AVL": "ASHEVILLE", "TLH": "TALLAHASSEE",
    "PNS": "PENSACOLA", "ECP": "PANAMA CITY", "VPS": "DESTIN", "GPT": "GULFPORT", "MOB": "MOBILE",
}

_AIRLINE_NAMES = {
    "AA": "AMERICAN", "DL": "DELTA", "WN": "SOUTHWEST", "UA": "UNITED", "B6": "JETBLUE", "AS": "ALASKA",
    "F9": "FRONTIER", "NK": "SPIRIT", "AC": "AIR CANADA", "G4": "ALLEGIANT", "SY": "SUN COUNTRY",
    "MX": "BREEZE", "HA": "HAWAIIAN", "OH": "PSA", "MQ": "ENVOY", "YX": "REPUBLIC", "9E": "ENDEAVOR",
    "OO": "SKYWEST", "PT": "PIEDMONT", "WS": "WESTJET", "PD": "PORTER",
}


def render_airlines_card(share: dict, footer: list[int]) -> list[list[int]]:
    """
    🟨AIRLINES        7 DAYS
    🟥AA AMERICAN   396 59%
    🟥DL DELTA       75 11%
    🟨WN SOUTHWEST   72 11%
    🟦UA UNITED      50  7%
    """
    rows = [_title_row(YELLOW, "AIRLINES", f"{share.get('days', 7)} DAYS")]
    for a in (share.get("airlines") or [])[:4]:
        code = (a.get("airline") or "??").upper()[:2]
        name = _AIRLINE_NAMES.get(code, "")
        row = blank_row()
        row[0] = color_for(code)
        write_text(row, 1, f"{code:<2} {name[:10]:<10}{a.get('n', 0):>4}{a.get('pct', 0):>3}%")
        rows.append(row)
    return _pad(rows, footer)


def render_cities_card(data: dict, footer: list[int]) -> list[list[int]]:
    """
    🟧WHERE THEY FLY  7 DAYS
     ATL ATLANTA       31X
     ORD CHICAGO       28X
     BOS BOSTON        27X
     81 CITIES THIS WEEK
    """
    rows = [_title_row(ORANGE, "WHERE THEY FLY", f"{data.get('days', 7)} DAYS")]
    for c in (data.get("cities") or [])[:3]:
        code = (c.get("iata") or "???").upper()[:3]
        name = _CITY_NAMES.get(code, "")
        rows.append(_body(f"{code:<3} {name[:12]:<12}{str(c.get('n', 0)) + 'X':>5}"))
    distinct = data.get("distinct") or 0
    if distinct:
        span = "THIS WEEK" if data.get("days", 7) == 7 else f"IN {data.get('days')} DAYS"
        rows.append(_body(f"{distinct} CITIES {span}"))
    return _pad(rows, footer)


def render_new_faces_card(data: dict, footer: list[int]) -> list[list[int]]:
    """
    🟩NEW FACES       7 DAYS
     23 TAILS NEVER SEEN
     BEFORE THIS WEEK
     NEWEST N554NN CRJ9
     ALSO N928WN, N843UA
    """
    n = int(data.get("count") or 0)
    rows = [_title_row(GREEN, "NEW FACES", f"{data.get('days', 7)} DAYS")]
    rows.append(_body(f"{n} TAIL{'S' if n != 1 else ''} NEVER SEEN"))
    rows.append(_body("BEFORE THIS WEEK"))
    ex = data.get("examples") or []
    if ex:
        first = ex[0]
        rows.append(_body(f"NEWEST {first.get('registration', '?')} {first.get('aircraft_type') or ''}".rstrip()))
    others = [e.get("registration") for e in ex[1:3] if e.get("registration")]
    if others:
        rows.append(_body(f"ALSO {', '.join(others)}"))
    return _pad(rows, footer)


def render_airframes_card(data: dict, today: date, footer: list[int]) -> list[list[int]]:
    """
    🟧OLDEST BIRD     7 DAYS
     N514AE  BUILT 2003
     BOMBARDIER CRJ-700
     23 YEARS YOUNG
     NEWEST N3251J 2024
    """
    oldest = (data.get("oldest") or [None])[0]
    newest = (data.get("newest") or [None])[0]
    rows = [_title_row(ORANGE, "OLDEST BIRD", f"{data.get('days', 7)} DAYS")]
    if oldest:
        rows.append(_body(f"{oldest.get('registration', '?')}  BUILT {oldest.get('year_built')}"))
        name = custom_data.get_aircraft_name(oldest.get("typecode")) or oldest.get("model") or oldest.get("typecode") or ""
        if name:
            rows.append(_body(str(name)[: COLS - 1]))
        age = today.year - int(oldest.get("year_built") or today.year)
        rows.append(_body(f"{age} YEARS YOUNG" if age > 0 else "FRESH OFF THE LINE"))
    if newest and oldest and newest.get("registration") != oldest.get("registration"):
        rows.append(_body(f"NEWEST {newest.get('registration', '?')} {newest.get('year_built')}"))
    return _pad(rows, footer)


def render_dossier_card(dossier: dict, meta: dict, today: date) -> list[list[int]]:
    """
    🟦N8544Z B738      2014    <- airline-colour tile, tail + type, build year
     DELIVERED NEW TO
     SOUTHWEST IN 2014,
     ONE OF 500+ -800S
     IN THE WN FLEET
    🟨SEEN 12X SINCE JUN 5     <- our own numbers (yellow = king tail)

    `meta`: registration, type_code, year_built, airline_iata, seen_count,
    first_seen (date|None), is_king.
    """
    reg = (meta.get("registration") or dossier.get("registration") or "?").upper()
    code = (meta.get("type_code") or "").upper()[:4]
    year = meta.get("year_built")
    title = f"{reg} {code}".strip()
    rows = [_title_row(color_for(meta.get("airline_iata")), title, str(year) if year else "")]
    for ln in (dossier.get("lines") or [])[:4]:
        rows.append(_body(ln))
    n = int(meta.get("seen_count") or 0)
    first = meta.get("first_seen")
    if n <= 1 or not first:
        foot = "FIRST SIGHTING TODAY" if n <= 1 else f"SEEN {n}X FROM HERE"
    elif isinstance(first, date) and first.year != today.year:
        foot = f"SEEN {n}X SINCE {first.strftime('%b %Y').upper()}"
    else:
        foot = f"SEEN {n}X SINCE {first.strftime('%b').upper()} {first.day}"
    footer = _title_row(YELLOW if meta.get("is_king") else WHITE, foot)
    while len(rows) < ROWS - 1:
        rows.append(blank_row())
    return rows[: ROWS - 1] + [footer]


def render_split_dossier_frame(top_rows: list[list[int]], dossier: dict, color: int) -> list[list[int]]:
    """
    "Extreme mode": keep the flight card's rows 1-3 exactly as pushed and
    replace rows 4-6 with the plane's story, each row led by the airline tile.

    🟦UA 1234    IAD -- DCA   <- unchanged
    DEP  842P // 848P 🟨+6M   <- unchanged
    ARR  945P // 950P 🟨+5M   <- unchanged
    🟦DELIVERED APR 2004 TO   <- dossier lines 1-3
    🟦AMERICAN EAGLE, THEN
    🟦ENVOY, NOW FLIES PSA
    """
    rows = [list(r) for r in (top_rows or [])[:3]]
    while len(rows) < 3:
        rows.append(blank_row())
    for ln in (dossier.get("lines") or [])[:3]:
        row = blank_row()
        row[0] = color
        write_text(row, 1, ln[: COLS - 1])
        rows.append(row)
    while len(rows) < ROWS:
        rows.append(blank_row())
    return rows


def render_fact_card(fact: dict, footer: list[int]) -> list[list[int]]:
    color = _FACT_COLORS.get(str(fact.get("color") or "").lower(), YELLOW)
    rows = [_title_row(color, fact["title"])]
    lines = list(fact["lines"])[:4]
    # Centre short decks vertically-ish: 1-2 lines start on row 3.
    if len(lines) <= 2:
        rows.append(blank_row())
    rows += [_body(ln) for ln in lines]
    return _pad(rows, footer)


_TILE_TOKENS = {
    "red": RED, "orange": ORANGE, "yellow": YELLOW, "green": GREEN,
    "blue": BLUE, "violet": VIOLET, "purple": VIOLET, "white": WHITE,
    "black": 70, "filled": 71,
}
_TOKEN_RE = re.compile(r"\{(" + "|".join(_TILE_TOKENS) + r")\}", re.IGNORECASE)


def render_custom_line(text: str) -> list[int]:
    """One user line → 22 codes. '{red}' style tokens become tiles; plain
    text is written as-is (no centring — the user controls spacing)."""
    row = blank_row()
    pos = 0
    for part in _TOKEN_RE.split(text or ""):
        if not part:
            continue
        if part.lower() in _TILE_TOKENS:
            if pos < COLS:
                row[pos] = _TILE_TOKENS[part.lower()]
            pos += 1
        else:
            write_text(row, pos, part[: max(0, COLS - pos)])
            pos += len(part)
        if pos >= COLS:
            break
    return row


def render_custom_card(lines: list[str]) -> list[list[int]]:
    rows = [render_custom_line(ln) for ln in (lines or [])[:ROWS]]
    while len(rows) < ROWS:
        rows.append(blank_row())
    return rows


# ---------------------------------------------------------------------------
# Deck builder (DB reads happen here)
# ---------------------------------------------------------------------------

def _safe(fn, label: str):
    try:
        return fn()
    except Exception as e:
        print(f"idle-cards: {label} card skipped: {e}")
        return None


def build_deck(airport: AirportView, now: Optional[datetime] = None) -> list[Card]:
    """Assemble today's deck. Each provider is isolated so one bad query
    can't take the whole deck down. Order interleaves stats and facts."""
    now = now or datetime.now(_LOCAL_TZ)
    today = now.date()
    footer = format_row_6_airport(airport)

    custom = _safe(custom_card.get, "custom")
    if custom and custom.get("pinned"):
        return [Card("custom", "Your message (pinned)", render_custom_card(custom["lines"]))]

    cards: list[Card] = []

    def specials():
        items = daily_specials.items_for_today()
        if not items:
            return None
        return Card("specials", f"Today at {settings.airport_code.upper()}", render_specials_card(items, today, footer))

    def yesterday():
        y_iso = (today - timedelta(days=1)).isoformat()
        snap = next((h for h in daily_history.list_recent(limit=3) if h.get("date") == y_iso), None)
        if snap and snap.get("details_json") and not snap.get("hourly"):
            try:
                snap = dict(snap, hourly=json.loads(snap["details_json"]).get("hourly"))
            except Exception:
                pass
        if snap is None:
            snap = daily_history.compute_snapshot(y_iso, settings.airport_code)
        if not snap or not snap.get("total_flights"):
            return None
        return Card("yesterday", "Yesterday in review", render_yesterday_card(snap, footer))

    def hall_of_fame():
        total = sightings_db.total_sightings()
        if total < 10:
            return None
        king = (sightings_db.top_seen(limit=1) or [None])[0]
        top_type = (sightings_db.top_aircraft_types(limit=1) or [None])[0]
        stats = {
            "total": total,
            "king": king and king.get("registration"),
            "king_count": king and king.get("n"),
            "top_type": top_type and top_type.get("aircraft_type"),
            "top_type_count": top_type and top_type.get("n"),
        }
        return Card("hall_of_fame", "Hall of fame", render_hall_of_fame_card(stats, footer))

    def week():
        cutoff = (today - timedelta(days=7)).isoformat()
        days = [h for h in daily_history.list_recent(limit=8) if cutoff <= h.get("date", "") < today.isoformat()]
        if len(days) < 3:
            return None
        return Card("week", "Last 7 days", render_week_card(days, footer))

    def on_this_day():
        target = (today - timedelta(days=365)).isoformat()
        snap = next((h for h in daily_history.list_recent(limit=400) if h.get("date") == target), None)
        if not snap or not snap.get("total_flights"):
            return None
        return Card("on_this_day", "One year ago", render_on_this_day_card(snap, footer))

    def airlines():
        share = sightings_db.airline_share(days=7, limit=4)
        if share.get("total", 0) < 30 or not share.get("airlines"):
            return None
        return Card("airlines", "Airlines this week", render_airlines_card(share, footer))

    def cities():
        data = sightings_db.top_cities(days=7, airport_code=settings.airport_code, limit=3)
        if len(data.get("cities") or []) < 3:
            return None
        return Card("cities", "Where they fly", render_cities_card(data, footer))

    def new_faces():
        data = sightings_db.debut_tails(days=7, limit=3)
        # Only meaningful once the DB has some history; otherwise everything is "new".
        if sightings_db.total_sightings() < 2000 or not data.get("count"):
            return None
        return Card("new_faces", "New faces", render_new_faces_card(data, footer))

    def airframes():
        regs = sightings_db.registrations_seen(days=7)
        data = faa_registry.age_extremes(regs, limit=1)
        if data.get("with_year", 0) < 5 or not data.get("oldest"):
            return None
        data["days"] = 7
        return Card("airframes", "Oldest bird", render_airframes_card(data, today, footer))

    def flow():
        f = sightings_db.recent_flow_signal(settings.airport_code, n=3)
        if f.get("flow") in (None, "unknown"):
            return None
        return Card("flow", "Runway flow", render_flow_card(f, footer))

    def sun():
        st = sun_times.sun_times(today, settings.latitude, settings.longitude, settings.local_timezone)
        if not st:
            return None
        return Card("sun", "Sun & golden hour", render_sun_card(st, today, footer))

    def custom_c():
        if not custom:
            return None
        return Card("custom", "Your message", render_custom_card(custom["lines"]))

    def goodnight():
        mins = minutes_until_quiet_start(now)
        evening = (mins is not None and mins <= GOODNIGHT_WINDOW_MIN) or (mins is None and now.hour >= 21)
        if not evening:
            return None
        snap = daily_history.compute_snapshot(today.isoformat(), settings.airport_code)
        tomorrow = today + timedelta(days=1)
        st = sun_times.sun_times(tomorrow, settings.latitude, settings.longitude, settings.local_timezone)
        back = None
        if mins is not None:
            end = _parse_hhmm(settings.quiet_hours_end)
            back = sun_times.fmt_clock(datetime.combine(tomorrow, end))
        data = {
            "total": snap.get("total_flights", 0),
            "unique_tails": snap.get("unique_tails", 0),
            "top_tail": snap.get("top_tail"),
            "top_tail_count": snap.get("top_tail_count", 0),
            "specials_seen": sum(1 for i in daily_specials.items_for_today() if i.get("seen_at")),
            "specials_tomorrow": len(daily_specials.items_for(tomorrow)),
            "sunrise": st and sun_times.fmt_clock(st["sunrise"]),
            "back_at": back,
        }
        return Card("goodnight", "Goodnight", render_goodnight_card(data, today, footer))

    facts = [
        Card(f"fact:{i}", f"Did you know · {f['title'].title()}", render_fact_card(f, footer))
        for i, f in enumerate(_safe(fun_facts.get_facts, "facts") or [])
    ]

    stats_cards = [
        _safe(specials, "specials"),
        _safe(custom_c, "custom"),
        _safe(yesterday, "yesterday"),
        _safe(sun, "sun"),
        _safe(hall_of_fame, "hall_of_fame"),
        _safe(flow, "flow"),
        _safe(airlines, "airlines"),
        _safe(week, "week"),
        _safe(cities, "cities"),
        _safe(new_faces, "new_faces"),
        _safe(airframes, "airframes"),
        _safe(on_this_day, "on_this_day"),
        _safe(goodnight, "goodnight"),
    ]
    stats_cards = [c for c in stats_cards if c]

    # Interleave: stat, fact, stat, fact … then whatever's left over.
    fi = iter(facts)
    for c in stats_cards:
        cards.append(c)
        nxt = next(fi, None)
        if nxt:
            cards.append(nxt)
    cards.extend(fi)
    return cards


def pick_next_index(state: IdleState, deck: list[Card], after_interrupt: bool) -> int:
    """After a special flyover, land back on the checklist (so the tick is
    visible); in the last hour before quiet hours, show goodnight; otherwise
    just advance. Robust to the deck changing size."""
    if not deck:
        return -1
    # Last rotation before quiet hours → goodnight, so that's what the board
    # sleeps on (unless it's already up).
    # If it's already up, we return it again — an identical re-push is a
    # Vestaboard 409 no-op, and at most the footer counts tick over.
    mins = minutes_until_quiet_start(datetime.now(_LOCAL_TZ))
    if mins is not None and mins <= settings.idle_cadence_minutes + 5:
        for i, c in enumerate(deck):
            if c.id == "goodnight":
                return i
    if after_interrupt:
        for i, c in enumerate(deck):
            if c.id == "specials":
                return i
    # Continue from wherever the last card sits in the NEW deck (ids are stable).
    if state.last_card_id:
        for i, c in enumerate(deck):
            if c.id == state.last_card_id:
                return (i + 1) % len(deck)
    return (state.index + 1) % len(deck)
