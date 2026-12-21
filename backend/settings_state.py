"""Persistent user settings for VestaSpotter board updates.

Three independent controls:
  - board_mode: what the board does when nothing special is happening
      'live'  → classic spotter: every overhead flight flaps the board
                (subject to refresh_rate + filter_mode below). Demo mode.
      'cards' → idle deck: the board rests on a rotating deck of cards
                (today's specials checklist, yesterday's stats, fun facts…)
                and only rare types / liveries / watch-list tails interrupt.
                See idle_cards.py.
  - refresh_rate: throttle pushes ('every_flight' | '5min' | '10min' | '30min')
                  (live mode only)
  - filter_mode: which flights flap the board ('all' | 'special')
                 (live mode only — cards mode is implicitly special-only)
  - live_fact_row: live card row 5 shows "TYPE + dossier tag" instead of
                   the plain type name when a dossier exists
  - dossier_followup: what follows a flight card once its dossier exists
        'off'   → nothing
        'card'  → a full dossier card (tail/type/year, 4 lines, seen stats)
        'split' → "extreme mode": rows 1-3 (flight, DEP, ARR) stay put and
                  rows 4-6 flip to three lines about that exact airplane —
                  1.5 boards per plane for half the flaps of a full card
  - cards_dossier_card: cards mode shows the interrupting special's dossier
                        card during the linger window

Stored as JSON in data/settings_state.json. Survives container restarts.
"""
import json
import os
from pathlib import Path
from threading import Lock

_DATA_DIR = Path(os.environ.get("VESTASPOTTER_DATA_DIR") or Path(__file__).resolve().parent / "data")
_STATE_PATH = _DATA_DIR / "settings_state.json"
_lock = Lock()

VALID_REFRESH_RATES = {"every_flight", "5min", "10min", "30min"}
VALID_FILTER_MODES = {"all", "special"}
VALID_BOARD_MODES = {"live", "cards"}

THROTTLE_SECONDS = {
    "every_flight": 0,
    "5min": 300,
    "10min": 600,
    "30min": 1800,
}

BOOL_KEYS = ("live_fact_row", "cards_dossier_card")
VALID_DOSSIER_FOLLOWUPS = {"off", "card", "split"}

DEFAULTS = {
    "board_mode": "live",
    "refresh_rate": "every_flight",
    "filter_mode": "all",
    "live_fact_row": True,
    "dossier_followup": "split",
    "cards_dossier_card": True,
}


def _read() -> dict:
    if not _STATE_PATH.exists():
        return dict(DEFAULTS)
    try:
        with _STATE_PATH.open() as f:
            data = json.load(f)
    except Exception:
        return dict(DEFAULTS)
    out = {
        "board_mode": data.get("board_mode") if data.get("board_mode") in VALID_BOARD_MODES else DEFAULTS["board_mode"],
        "refresh_rate": data.get("refresh_rate") if data.get("refresh_rate") in VALID_REFRESH_RATES else DEFAULTS["refresh_rate"],
        "filter_mode": data.get("filter_mode") if data.get("filter_mode") in VALID_FILTER_MODES else DEFAULTS["filter_mode"],
    }
    for k in BOOL_KEYS:
        out[k] = bool(data.get(k)) if k in data else DEFAULTS[k]
    out["dossier_followup"] = data.get("dossier_followup") if data.get("dossier_followup") in VALID_DOSSIER_FOLLOWUPS else DEFAULTS["dossier_followup"]
    return out


def _write(state: dict) -> None:
    _DATA_DIR.mkdir(parents=True, exist_ok=True)
    with _STATE_PATH.open("w") as f:
        json.dump(state, f)


def get_settings() -> dict:
    with _lock:
        return _read()


def update_settings(
    refresh_rate: str | None = None,
    filter_mode: str | None = None,
    board_mode: str | None = None,
    dossier_followup: str | None = None,
    **bools: bool | None,
) -> dict:
    with _lock:
        cur = _read()
        if dossier_followup is not None:
            if dossier_followup not in VALID_DOSSIER_FOLLOWUPS:
                raise ValueError(f"invalid dossier_followup, must be one of {VALID_DOSSIER_FOLLOWUPS}")
            cur["dossier_followup"] = dossier_followup
        for k, v in bools.items():
            if v is None:
                continue
            if k not in BOOL_KEYS:
                raise ValueError(f"unknown setting {k}")
            cur[k] = bool(v)
        if board_mode is not None:
            if board_mode not in VALID_BOARD_MODES:
                raise ValueError(f"invalid board_mode, must be one of {VALID_BOARD_MODES}")
            cur["board_mode"] = board_mode
        if refresh_rate is not None:
            if refresh_rate not in VALID_REFRESH_RATES:
                raise ValueError(f"invalid refresh_rate, must be one of {VALID_REFRESH_RATES}")
            cur["refresh_rate"] = refresh_rate
        if filter_mode is not None:
            if filter_mode not in VALID_FILTER_MODES:
                raise ValueError(f"invalid filter_mode, must be one of {VALID_FILTER_MODES}")
            cur["filter_mode"] = filter_mode
        _write(cur)
        return cur


def throttle_seconds_for(refresh_rate: str) -> int:
    return THROTTLE_SECONDS.get(refresh_rate, 0)


def dossier_followup() -> str:
    return get_settings()["dossier_followup"]


def flag(name: str) -> bool:
    """One of the boolean toggles (live_fact_row / cards_dossier_card)."""
    return bool(get_settings().get(name, DEFAULTS.get(name, False)))


def board_mode() -> str:
    """Current board mode ('live' | 'cards'). Not affected by scheduled
    profiles — those only cover refresh_rate / filter_mode."""
    return get_settings()["board_mode"]
