"""Render sample-data scenarios to terminal ASCII. Run for visual layout check.

  python -m backend.render_test
"""
from .formatter import format_board, render_ascii
from . import sample_data as sd


SCENARIOS = [
    ("NORMAL FLIGHT (UA 737, on-time airport)", sd.normal_united, sd.airport_ontime),
    ("RARE TYPE — 757 callout (yellow bookends)", sd.rare_757, sd.airport_ontime),
    ("CUSTOM LIVERY — AA Astrojet (yellow bookends)", sd.livery_aa_astrojet, sd.airport_ontime),
    ("DELAYED FLIGHT (Southwest +35m, yellow airport)", sd.delayed_southwest, sd.airport_minor_delays),
    ("RARE WIDEBODY (LH A330 from FRA, red airport)", sd.regional_widebody_rare, sd.airport_major_delays),
]


def _card_scenarios() -> list[tuple[str, list[list[int]]]]:
    """Idle-deck cards rendered from canned data (no DB needed)."""
    from datetime import date
    from . import idle_cards, sun_times
    from .formatter import format_row_6_airport

    today = date(2026, 8, 24)
    footer = format_row_6_airport(sd.airport_ontime())
    specials = [
        {"label": "757 FROM DEN", "direction": "DEP", "sched_local": "2026-08-24T10:05:00-04:00", "seen_at": "x"},
        {"label": "AA ASTROJET RETRO", "direction": "ARR", "sched_local": "2026-08-24T15:15:00-04:00", "seen_at": None},
        {"label": "TWA HERITAGE", "direction": "DEP", "sched_local": "2026-08-24T21:40:00-04:00", "seen_at": None},
    ]
    yesterday = {"date": "2026-08-23", "total_flights": 324, "unique_tails": 201, "top_tail": "N33PP",
                 "top_tail_count": 4, "top_type": "CRJ7", "top_type_count": 61,
                 "hourly": [0] * 17 + [31] + [0] * 6}
    week = [{"date": f"2026-08-{d}", "total_flights": n} for d, n in
            (("17", 298), ("18", 341), ("19", 375), ("20", 330), ("21", 375), ("22", 321), ("23", 324))]
    sun = sun_times.sun_times(today, 38.8521, -77.0402, "America/New_York")
    fact = {"title": "THE 757 CLUB", "lines": ["THE ONLY BOEING", "NARROWBODY WITH ETOPS", "DCA SEES ONE A DAY"], "color": "green", "kind": "aircraft"}
    share = {"days": 7, "total": 674, "airlines": [
        {"airline": "AA", "n": 396, "pct": 59}, {"airline": "DL", "n": 75, "pct": 11},
        {"airline": "WN", "n": 72, "pct": 11}, {"airline": "UA", "n": 50, "pct": 7}]}
    cities = {"days": 7, "distinct": 81, "cities": [{"iata": "ATL", "n": 31}, {"iata": "ORD", "n": 28}, {"iata": "BOS", "n": 27}]}
    faces = {"days": 7, "count": 23, "examples": [
        {"registration": "N554NN", "aircraft_type": "CRJ9"}, {"registration": "N928WN", "aircraft_type": "B737"},
        {"registration": "N843UA", "aircraft_type": "A319"}]}
    frames = {"days": 7, "with_year": 61,
              "oldest": [{"registration": "N514AE", "year_built": 2003, "typecode": "CRJ7", "model": "CL-600-2C10"}],
              "newest": [{"registration": "N3251J", "year_built": 2024, "typecode": "BCS3", "model": "Airbus A220-300"}]}
    custom = ["{red}" * 22, "{white}{white}{white}   WELCOME TO   {white}{white}{white}", "{blue}" * 22,
              "{white}{white} WASHINGTON, D.C. {white}{white}", "{blue}" * 22, "{red}" * 7 + " AILEOS! " + "{red}" * 6]
    dossier = {"registration": "N8544Z", "tags": ["DELIVERED 2014", "1 OF 500+ -800S", "WN'S WORKHORSE"],
               "lines": ["DELIVERED NEW TO", "SOUTHWEST IN 2014,", "ONE OF 500+ 737-800S", "IN THE WN FLEET"]}
    dossier_meta = {"registration": "N8544Z", "type_code": "B738", "year_built": 2014, "airline_iata": "WN",
                    "seen_count": 12, "first_seen": date(2026, 6, 5), "is_king": False}
    fact_row = sd.normal_united()
    fact_row.aircraft_type_code = "B738"
    fact_row.fact_tag = "EX-CONTINENTAL"
    return [
        ("LIVE CARD — row 5 dossier tag (type code + fact)", format_board(fact_row, sd.airport_ontime())),
        ("CARD — plane dossier (follows the flight card)", idle_cards.render_dossier_card(dossier, dossier_meta, today)),
        ("SPLIT FRAME — rows 1-3 kept, rows 4-6 flip to the dossier", idle_cards.render_split_dossier_frame(
            format_board(fact_row, sd.airport_ontime()), dossier, fact_row.airline_color)),
        ("CARD — today's specials checklist", idle_cards.render_specials_card(specials, today, footer)),
        ("CARD — yesterday in review", idle_cards.render_yesterday_card(yesterday, footer)),
        ("CARD — hall of fame", idle_cards.render_hall_of_fame_card(
            {"total": 28121, "king": "N33PP", "king_count": 47, "top_type": "CRJ7", "top_type_count": 4102}, footer)),
        ("CARD — last 7 days", idle_cards.render_week_card(week, footer)),
        ("CARD — runway flow", idle_cards.render_flow_card({"flow": "north", "arr": 0, "dep": 3, "sample_size": 3}, footer)),
        ("CARD — sun & golden hour", idle_cards.render_sun_card(sun, today, footer)),
        ("CARD — goodnight (evening wrap-up)", idle_cards.render_goodnight_card(
            {"total": 312, "unique_tails": 188, "top_tail": "N33PP", "top_tail_count": 6, "sunrise": "6:31A",
             "specials_tomorrow": 1, "back_at": "8:00A"}, today, footer)),
        ("CARD — airlines this week (brand tiles)", idle_cards.render_airlines_card(share, footer)),
        ("CARD — where they fly", idle_cards.render_cities_card(cities, footer)),
        ("CARD — new faces", idle_cards.render_new_faces_card(faces, footer)),
        ("CARD — oldest bird", idle_cards.render_airframes_card(frames, today, footer)),
        ("CARD — Claude fun fact (colour from the fact)", idle_cards.render_fact_card(fact, footer)),
        ("CARD — custom message ({red}/{white}/{blue} tokens)", idle_cards.render_custom_card(custom)),
    ]


def _print_frame(title: str, matrix: list[list[int]]) -> None:
    ruler = "0         1         2"
    sub_ruler = "0123456789012345678901"
    print()
    print("=" * 50)
    print(title)
    print("=" * 50)
    print(f"  {ruler}")
    print(f"  {sub_ruler}")
    print(" +" + "-" * 22 + "+")
    for line in render_ascii(matrix).splitlines():
        print(f" |{line}|")
    print(" +" + "-" * 22 + "+")


def main() -> None:
    for title, ac_fn, ap_fn in SCENARIOS:
        _print_frame(title, format_board(ac_fn(), ap_fn()))
    for title, matrix in _card_scenarios():
        _print_frame(title, matrix)


if __name__ == "__main__":
    main()
