"""Sports matching. Fixtures mirror live Kalshi / Polymarket payloads
(field shapes observed on 2026-12-12)."""
from datetime import datetime, timedelta, timezone

from polykal.config.settings import SportsCfg
from polykal.core.models import MatchStatus, Venue
from polykal.matching.matcher import MarketMatcher
from polykal.matching.sports import names_match

from tests.conftest import FixedClock, make_settings, market


def _k(event, suffix, label):
    m = market(Venue.KALSHI, f"{event}-{suffix}", f"{label} wins",
               close=datetime(2026, 12, 29, tzinfo=timezone.utc), category="Sports")
    return m.model_copy(update={"event_id": event, "yes_label": label})


def _p(pid, event, teams, start, *, group=None, outcomes=None, slug="x"):
    m = market(Venue.POLYMARKET, pid, f"{teams[0]} vs. {teams[1]}",
               close=start, category="Sports")
    update = {
        "event_id": event, "sports_type": "moneyline", "participants": list(teams),
        "game_start": start, "group_label": group, "slug": slug,
    }
    if outcomes:
        update.update(yes_label=outcomes[0], no_label=outcomes[1])
    return m.model_copy(update=update)


def _matcher(tmp_path, **sports):
    settings = make_settings(tmp_path)
    return MarketMatcher(settings.matching, FixedClock(), SportsCfg(**sports))


EPL = "KXEPLGAME-26DEC26AVLLEE"
KICKOFF = datetime(2026, 12, 26, 15, 0, tzinfo=timezone.utc)
VILLA, LEEDS = "Aston Villa FC", "Leeds United FC"


def _epl_kalshi():
    return [_k(EPL, "AVL", "Aston Villa"), _k(EPL, "LEE", "Leeds United"), _k(EPL, "TIE", "Tie")]


def _epl_poly(event="pe1", start=KICKOFF):
    teams = (VILLA, LEEDS)
    return [
        _p(f"{event}-avl", event, teams, start, group=VILLA, slug="epl-avl-lee-2026-12-26-avl"),
        _p(f"{event}-lee", event, teams, start, group=LEEDS, slug="epl-avl-lee-2026-12-26-lee"),
        _p(f"{event}-draw", event, teams, start,
           group=f"Draw ({VILLA} vs. {LEEDS})", slug="epl-avl-lee-2026-12-26-draw"),
    ]


def _pairs(decisions, status=MatchStatus.APPROVED):
    return {(d.kalshi_market_id, d.polymarket_market_id, d.polarity)
            for d in decisions if d.status is status}


def test_names_match():
    assert names_match("Leeds United", "Leeds United FC")
    assert names_match("Man City", "Manchester City FC")
    assert names_match("Bayern", "FC Bayern München")
    assert names_match("Atlético Madrid", "Club Atletico de Madrid")
    assert names_match("Los Angeles C", "Clippers", "NBA")
    assert names_match("Chicago", "Bulls", "NBA")
    assert not names_match("Los Angeles C", "Lakers", "NBA")
    assert not names_match("Arsenal", "Aston Villa FC")
    assert not names_match("Manchester United", "Manchester City")


def test_soccer_three_way_pairs_each_outcome(tmp_path):
    decisions = _matcher(tmp_path).match_all(_epl_kalshi(), _epl_poly())
    assert _pairs(decisions) == {
        (f"{EPL}-AVL", "pe1-avl", "same"),
        (f"{EPL}-LEE", "pe1-lee", "same"),
        (f"{EPL}-TIE", "pe1-draw", "same"),
    }
    assert all(d.method == "sports" for d in decisions)


def test_two_way_nba_with_city_names_and_inversion(tmp_path):
    ev = "KXNBAGAME-26DEC16LACCHA"
    kalshi = [_k(ev, "LAC", "Los Angeles C"), _k(ev, "CHA", "Charlotte")]
    start = datetime(2026, 12, 17, 0, 0, tzinfo=timezone.utc)  # 7pm ET on Dec 16
    poly = [_p("p-nba", "pe-nba", ("Clippers", "Hornets"), start,
               outcomes=("Clippers", "Hornets"), slug="nba-lac-cha-2026-12-16")]
    decisions = _matcher(tmp_path).match_all(kalshi, poly)
    assert _pairs(decisions) == {(f"{ev}-LAC", "p-nba", "same")}
    redundant = [d for d in decisions if d.kalshi_market_id == f"{ev}-CHA"]
    assert redundant and redundant[0].status is MatchStatus.REJECTED


def test_tennis_polarity_follows_first_outcome(tmp_path):
    ev = "KXATPMATCH-26DEC13LANBLA"
    kalshi = [_k(ev, "LAN", "Martin Landaluce"), _k(ev, "BLA", "Darwin Blanch")]
    start = datetime(2026, 12, 13, 18, 0, tzinfo=timezone.utc)
    poly = [_p("p-atp", "pe-atp", ("Darwin Blanch", "Martin Landaluce"), start,
               outcomes=("Darwin Blanch", "Martin Landaluce"), slug="atp-blanch-landal-2026-12-13")]
    decisions = {d.kalshi_market_id: d for d in _matcher(tmp_path).match_all(kalshi, poly)}
    assert decisions[f"{ev}-BLA"].status is MatchStatus.APPROVED
    assert decisions[f"{ev}-BLA"].polarity == "same"
    # Kalshi "Landaluce wins" = Polymarket NO on Blanch: valid but redundant.
    assert decisions[f"{ev}-LAN"].polarity == "inverted"
    assert decisions[f"{ev}-LAN"].status is MatchStatus.REJECTED


def test_draw_possible_on_one_venue_only_never_pairs(tmp_path):
    poly = [_p("p2", "pe2", (VILLA, LEEDS), KICKOFF, outcomes=(VILLA, LEEDS))]
    decisions = _matcher(tmp_path).match_all(_epl_kalshi(), poly)
    assert not _pairs(decisions)


def test_different_date_or_teams_never_pair(tmp_path):
    later = datetime(2026, 12, 29, 15, 0, tzinfo=timezone.utc)
    assert not _matcher(tmp_path).match_all(_epl_kalshi(), _epl_poly(start=later))
    other = [p.model_copy(update={"participants": ["Arsenal FC", LEEDS]}) for p in _epl_poly()]
    assert not _matcher(tmp_path).match_all(_epl_kalshi(), other)


def test_review_sports_and_ambiguous_games_go_to_review(tmp_path):
    decisions = _matcher(tmp_path, review_sports=["KXEPL"]).match_all(
        _epl_kalshi(), _epl_poly()
    )
    assert decisions and all(d.status is MatchStatus.REVIEW for d in decisions)

    # Two games between the same teams on the same day (doubleheader): review.
    two_games = _epl_poly("pe1") + _epl_poly("pe9", start=KICKOFF + timedelta(hours=4))
    decisions = _matcher(tmp_path).match_all(_epl_kalshi(), two_games)
    assert not _pairs(decisions)
    assert _pairs(decisions, MatchStatus.REVIEW)

    # One game split over several Polymarket events (winner, spreads, corners...,
    # seen live for every soccer game) is still one game.
    from decimal import Decimal
    spread = _p("pe2-sp", "pe2", (VILLA, LEEDS), KICKOFF, outcomes=(VILLA, LEEDS),
                group=f"Spread: {VILLA} (-1.5)", slug="epl-avl-lee-2026-12-26-spread-home-1pt5")
    split = _epl_poly("pe1") + [
        spread.model_copy(update={"sports_type": "spreads", "line": Decimal("-1.5")})
    ]
    decisions = _matcher(tmp_path).match_all(_epl_kalshi(), split)
    assert len(_pairs(decisions)) == 3


def test_game_markets_skip_title_matching(tmp_path):
    lone = market(Venue.KALSHI, "KXOTHER-1", "Aston Villa FC vs. Leeds United FC",
                  close=KICKOFF)
    decisions = _matcher(tmp_path).match_all([lone], _epl_poly())
    assert not _pairs(decisions)


def _nba_game():
    """Kalshi HOU-CHI moneyline + spread ladder + total ladder, live formats."""
    from decimal import Decimal
    code = "26DEC13HOUCHI"
    ms = [_k(f"KXNBAGAME-{code}", "HOU", "Houston"), _k(f"KXNBAGAME-{code}", "CHI", "Chicago")]
    for line in ("7.5", "8.5"):
        m = _k(f"KXNBASPREAD-{code}", f"HOU{line[0]}", f"Houston wins by over {line} points")
        ms.append(m.model_copy(update={"floor_strike": Decimal(line)}))
    m = _k(f"KXNBATOTAL-{code}", "251", "Over 250.5 points")
    ms.append(m.model_copy(update={"floor_strike": Decimal("250.5")}))
    return ms


def _poly_line(pid, kind, outcomes, line):
    from decimal import Decimal
    start = datetime(2026, 12, 14, 1, 0, tzinfo=timezone.utc)  # 8pm ET Dec 13
    m = _p(pid, "pe-hou", ("Rockets", "Bulls"), start, outcomes=outcomes, slug=f"nba-hou-chi-2026-12-13-{pid}")
    return m.model_copy(update={"sports_type": kind, "line": Decimal(line)})


def test_spreads_and_totals_pair_on_same_line_and_side(tmp_path):
    poly = [
        _poly_line("sp85", "spreads", ("Rockets", "Bulls"), "-8.5"),   # = Houston by > 8.5
        _poly_line("sp75b", "spreads", ("Bulls", "Rockets"), "-7.5"),  # Chicago side: no pair
        _poly_line("ou", "totals", ("Over", "Under"), "250.5"),
        _poly_line("ou2", "totals", ("Under", "Over"), "250.5"),       # first outcome Under
        _poly_line("ml", "moneyline", ("Rockets", "Bulls"), "0").model_copy(update={"line": None}),
    ]
    decisions = _matcher(tmp_path).match_all(_nba_game(), poly)
    approved = _pairs(decisions)
    assert ("KXNBASPREAD-26DEC13HOUCHI-HOU8", "sp85", "same") in approved
    assert not any(p == "sp75b" for _, p, _ in approved)
    assert ("KXNBATOTAL-26DEC13HOUCHI-251", "ou", "same") in approved
    assert ("KXNBAGAME-26DEC13HOUCHI-HOU", "ml", "same") in approved
    inverted = [d for d in decisions if d.polymarket_market_id == "ou2"]
    assert inverted and inverted[0].polarity == "inverted"
    # The 7.5 Kalshi rung has no Polymarket line on that side.
    assert not any(k.endswith("HOU7") for k, _, _ in approved)


def test_period_markets_are_not_full_game_results():
    from polykal.matching.sports import kalshi_event
    assert kalshi_event("KXEPLGAME-26DEC26AVLLEE")
    for ev in ("KXEPL1HGAME-26DEC26AVLLEE", "KXNFL2HSPREAD-26DEC20DALLAR",
               "KXNFL4QTOTAL-26DEC20DALLAR", "KXNHL1PGAME-26DEC14VANSEA"):
        assert kalshi_event(ev) is None, ev


def test_period_markets_pair_only_with_the_same_period():
    from polykal.matching.sports import kalshi_event
    assert kalshi_event("KXNFL1HSPREAD-26DEC20DALLAR")[:2] == ("KXNFL", "1H:spread")
    assert kalshi_event("KXNFL3QTOTAL-26DEC20DALLAR")[:2] == ("KXNFL", "3Q:total")
    assert kalshi_event("KXNFL1HTEAMTOTAL-26DEC20DALLAR")[:2] == ("KXNFL", "1H:team_total")
    assert kalshi_event("KXNFLTEAMTOTAL-26DEC20DALLAR")[:2] == ("KXNFL", "team_total")


def test_team_totals_and_first_half_spreads(tmp_path):
    from decimal import Decimal
    code = "26DEC13HOUCHI"
    kalshi = _nba_game()
    tt = _k(f"KXNBATEAMTOTAL-{code}", "HOU111", "Houston over 110.5 points")
    sp = _k(f"KXNBA1HSPREAD-{code}", "HOU4", "Houston wins by over 3.5 points")
    kalshi += [tt.model_copy(update={"floor_strike": Decimal("110.5")}),
               sp.model_copy(update={"floor_strike": Decimal("3.5")})]
    poly = [
        _poly_line("tt-hou", "team_totals", ("Over", "Under"), "110.5")
        .model_copy(update={"title": "Rockets Team Total: O/U 110.5"}),
        _poly_line("tt-chi", "team_totals", ("Over", "Under"), "110.5")  # the other team
        .model_copy(update={"title": "Bulls Team Total: O/U 110.5"}),
        _poly_line("h1", "first_half_spreads", ("Rockets", "Bulls"), "-3.5")
        .model_copy(update={"title": "1H Spread: Rockets (-3.5)"}),
        _poly_line("full", "spreads", ("Rockets", "Bulls"), "-3.5"),  # full game: no pair
        _poly_line("ml", "moneyline", ("Rockets", "Bulls"), "0").model_copy(update={"line": None}),
    ]
    approved = _pairs(_matcher(tmp_path).match_all(kalshi, poly))
    assert (f"KXNBATEAMTOTAL-{code}-HOU111", "tt-hou", "same") in approved
    assert (f"KXNBA1HSPREAD-{code}-HOU4", "h1", "same") in approved
    assert not any(p in ("tt-chi", "full") for _, p, _ in approved)


def test_college_teams_listed_by_nickname_use_the_title_names(tmp_path):
    ev = "KXNCAAFGAME-26DEC16USAFRES"
    kalshi = [_k(ev, "USA", "South Alabama"), _k(ev, "FRES", "Fresno St.")]
    start = datetime(2026, 12, 17, 0, 30, tzinfo=timezone.utc)
    poly = [_p("cfb-ml", "pe-cfb", ("Jaguars", "Bulldogs"), start,
               outcomes=("South Alabama", "Fresno State"), slug="cfb-sala-frest-2026-12-16")
            .model_copy(update={"title": "South Alabama vs. Fresno State"})]
    approved = _pairs(_matcher(tmp_path).match_all(kalshi, poly))
    assert (f"{ev}-USA", "cfb-ml", "same") in approved  # "Fresno St." = "Fresno State"
    from polykal.matching.sports import names_match
    assert not names_match("Iowa St.", "Iowa") and not names_match("Michigan", "Michigan State")


def _soccer_game(code, home, away, prefix, event):
    """Kalshi 3-way game + Polymarket game under a league slug prefix."""
    ev = f"KXEPLGAME-26DEC26{code}"
    kalshi = [_k(ev, "H", home), _k(ev, "A", away), _k(ev, "TIE", "Tie")]
    slug = f"{prefix}-{code.lower()}-2026-12-26"
    teams = (home, away)
    poly = [
        _p(f"{event}-h", event, teams, KICKOFF, group=home, slug=f"{slug}-h"),
        _p(f"{event}-a", event, teams, KICKOFF, group=away, slug=f"{slug}-a"),
        _p(f"{event}-d", event, teams, KICKOFF, group=f"Draw ({home} vs. {away})",
           slug=f"{slug}-draw"),
    ]
    return kalshi, poly


def test_same_city_names_in_another_sport_are_not_candidates(tmp_path):
    kalshi, poly = [], []
    clubs = [("ARSCHE", "Arsenal", "Chelsea"), ("LIVEVE", "Liverpool", "Everton"),
             ("BRIFUL", "Brighton", "Fulham"), ("WOLBUR", "Wolves", "Burnley"),
             ("NEWSUN", "Newcastle", "Sunderland"), ("TORVEG", "Toronto", "Vegas")]
    for i, (code, home, away) in enumerate(clubs):
        k, p = _soccer_game(code, home, away, "epl", f"e{i}")
        kalshi += k
        poly += p
    # An esports match between teams named after the same cities, same day.
    _, esports = _soccer_game("TORVEG", "Toronto", "Vegas", "codmw", "cod1")
    decisions = _matcher(tmp_path).match_all(kalshi, poly + esports)
    approved = _pairs(decisions)
    assert len(approved) == 18  # 6 games x (home, away, draw)
    assert not any(p.startswith("cod1") for _, p, _ in approved)
    off = _pairs(_matcher(tmp_path, exclude_sports=["KXEPL"]).match_all(kalshi, poly))
    assert not off  # excluded league never pairs


def test_player_props_pair_on_player_stat_and_line(tmp_path):
    from decimal import Decimal
    code = "26DEC13HOUCHI"

    def k_prop(series, suffix, title, strike):
        m = _k(f"{series}-{code}", suffix, title.split(":")[0])
        return m.model_copy(update={"title": title, "floor_strike": Decimal(strike)})

    def p_prop(pid, kind, title, line=None, outcomes=None):
        m = _poly_line(pid, kind, outcomes or ("Yes", "No"), line or "0")
        update = {"title": title, "line": Decimal(line) if line else None}
        if not outcomes:
            update.update(yes_label=None, no_label=None)  # Yes/No outcomes
        return m.model_copy(update=update)

    kalshi = _nba_game() + [
        k_prop("KXNBAPTS", "HOUAJONES1-25", "Alpha Jones: 25+ points", "24.5"),
        k_prop("KXNBAPTS", "HOUAJONES1-30", "Alpha Jones: 30+ points", "29.5"),
        k_prop("KXNBAREB", "HOUAJONES1-10", "Alpha Jones: 10+ rebounds", "9.5"),
        k_prop("KXNBAPTSPROT", "HOUAJONES1-25", "Alpha Jones: 25+ points", "24.5"),
    ]
    poly = [
        _poly_line("ml", "moneyline", ("Rockets", "Bulls"), "0").model_copy(update={"line": None}),
        p_prop("pts", "points", "Alpha Jones: Points O/U 24.5", "24.5"),
        p_prop("pts-u", "points", "Alpha Jones: Points O/U 29.5", "29.5", ("Under", "Over")),
        p_prop("reb-other", "rebounds", "Alpha Jonas: Rebounds O/U 9.5", "9.5"),  # other player
        p_prop("ast", "assists", "Alpha Jones: Assists O/U 24.5", "24.5"),       # other stat
    ]
    off = _matcher(tmp_path).match_all(kalshi, poly)  # props are off by default
    assert not any(d.status is MatchStatus.APPROVED and "PTS" in d.kalshi_market_id for d in off)
    decisions = _matcher(tmp_path, player_props=True).match_all(kalshi, poly)
    props = {(d.kalshi_market_id, d.polymarket_market_id, d.polarity)
             for d in decisions
             if d.status is MatchStatus.APPROVED and ("PTS" in d.kalshi_market_id
                                                       or "REB" in d.kalshi_market_id)}
    assert props == {
        ("KXNBAPTS-26DEC13HOUCHI-HOUAJONES1-25", "pts", "same"),       # 25+ = Over 24.5
        ("KXNBAPTS-26DEC13HOUCHI-HOUAJONES1-30", "pts-u", "inverted"),  # first outcome Under
    }


def test_threshold_props_get_their_line_from_the_market_type():
    from decimal import Decimal
    from polykal.matching.sports import player_key, polymarket_prop
    td = _poly_line("td", "anytime_touchdowns", ("Yes", "No"), "0").model_copy(
        update={"title": "Ja'Marr Chase Jr.: Anytime Touchdown", "line": None,
                "yes_label": None, "no_label": None})
    g = polymarket_prop(td)
    assert g.line == Decimal("0.5") and g.kind == "prop:TD:jamarr chase"
    goals = td.model_copy(update={"sports_type": "soccer_player_goals",
                                  "title": "Davide Frattesi: 2+ goals"})
    assert polymarket_prop(goals).line == Decimal("1.5")
    assert player_key("José Álvarez-Ruiz") == "jose alvarez ruiz"


def test_reserve_sides_and_derbies_pick_the_right_team():
    from polykal.matching.sports import names_match, pick_team
    assert not names_match("Sporting CP", "Sporting CP B")
    assert not names_match("Arsenal", "Arsenal Women") and names_match("Arsenal W", "Arsenal Women")
    derby = ("RCD Espanyol de Barcelona", "FC Barcelona")
    assert pick_team("Barcelona", derby) == "FC Barcelona"
    assert pick_team("Espanyol", derby) == "RCD Espanyol de Barcelona"
    assert pick_team("RCD Espanyol de Barcelona", ("Espanyol", "Barcelona")) == "Espanyol"
    assert pick_team("Tōkyō Verdy", ("Tokyo V", "FC Tokyo")) == "Tokyo V"
    assert names_match("Machida Z", "FC Machida Zelvia") and names_match("FC Machida Zelvia", "Machida Z")


def test_venue_spellings_of_the_same_team_match():
    from polykal.matching.sports import names_match
    for a, b in [("NC St.", "North Carolina State Wolfpack"), ("Bayern Munich", "FC Bayern München"),
                 ("Al Ahly (EGY)", "El Ahly SC"), ("SL Benfica", "Sport Lisboa e Benfica"),
                 ("University at Albany", "Albany Great Danes"), ("Red Bull Munich", "EHC Red Bull München"),
                 ("Boston University", "Boston Terriers"), ("Hawai'i", "Hawaii Rainbow Warriors")]:
        assert names_match(a, b), (a, b)
    assert not names_match("Boston University", "Boston College Eagles")
    assert not names_match("Real Madrid", "Real Betis")
