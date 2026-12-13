"""Sports matching. Fixtures mirror live Kalshi / Polymarket payloads
(field shapes observed on 2026-12-12)."""
from datetime import datetime, timezone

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
    decisions = _matcher(tmp_path, review_sports=["KXEPLGAME"]).match_all(
        _epl_kalshi(), _epl_poly()
    )
    assert decisions and all(d.status is MatchStatus.REVIEW for d in decisions)

    two_events = _epl_poly("pe1") + _epl_poly("pe9")
    decisions = _matcher(tmp_path).match_all(_epl_kalshi(), two_events)
    assert not _pairs(decisions)
    assert _pairs(decisions, MatchStatus.REVIEW)


def test_game_markets_skip_title_matching(tmp_path):
    lone = market(Venue.KALSHI, "KXOTHER-1", "Aston Villa FC vs. Leeds United FC",
                  close=KICKOFF)
    decisions = _matcher(tmp_path).match_all([lone], _epl_poly())
    assert not _pairs(decisions)
