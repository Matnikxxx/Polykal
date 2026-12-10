from datetime import date, datetime, timezone

from polykal.config.settings import SportsCfg
from polykal.core.models import MatchStatus, Venue
from polykal.matching.matcher import MarketMatcher
from polykal.matching.sports import game_info, team_by_label, teams_in

from tests.conftest import FixedClock, make_settings, market

# 7:30pm ET on Dec 12 is 00:30 UTC on Dec 13: the local date must win.
TIPOFF = datetime(2026, 12, 13, 0, 30, tzinfo=timezone.utc)


def _kalshi(team="LAL", league="NBA", day="26DEC12", title=None, yes_label=None):
    m = market(
        Venue.KALSHI, f"KX{league}GAME-{day}LALBOS-{team}",
        title or "Los Angeles L at Boston Winner?", close=TIPOFF, category="Sports",
    )
    return m.model_copy(update={
        "event_id": f"KX{league}GAME-{day}LALBOS", "yes_label": yes_label,
    })


def _poly(labels=("Lakers", "Celtics"), slug="nba-lal-bos-2026-12-12", pid="0xg", close=TIPOFF):
    m = market(Venue.POLYMARKET, pid, "Lakers vs. Celtics", close=close, category="Sports")
    return m.model_copy(update={"yes_label": labels[0], "no_label": labels[1], "slug": slug})


def _matcher(tmp_path, **sports):
    settings = make_settings(tmp_path)
    return MarketMatcher(settings.matching, FixedClock(), SportsCfg(**sports))


def test_team_resolution():
    assert [t.nickname for t in teams_in("Los Angeles L at Boston Winner?", "NBA")] == [
        "Lakers", "Celtics"
    ]
    # A shared city alone is not a team.
    assert [t.nickname for t in teams_in("Los Angeles at Boston", "NBA")] == ["Celtics"]
    assert team_by_label("Los Angeles L", "NBA").nickname == "Lakers"
    assert team_by_label("LAC", "NBA").nickname == "Clippers"
    assert team_by_label("Sixers", "NBA").nickname == "76ers"
    assert team_by_label("Giants", "NFL").city == "New York"
    assert team_by_label("New York", "NFL") is None  # Giants or Jets


def test_kalshi_and_polymarket_parse_to_same_game():
    k = game_info(_kalshi())
    p = game_info(_poly())
    assert k and p and k.game_key == p.game_key
    assert k.game_date == date(2026, 12, 12)
    assert k.yes_team == p.yes_team == "NBA:LAL"
    # Kalshi yes_sub_title wins over the ticker suffix.
    k2 = game_info(_kalshi(team="LAL", title="Lakers at Celtics", yes_label="Boston"))
    assert k2.yes_team == "NBA:BOS"
    # Without a slug the local (Eastern) close date is used.
    assert game_info(_poly(slug=None)).game_date == date(2026, 12, 12)


def test_unresolvable_markets_return_none():
    assert game_info(_kalshi(title="Something else entirely")) is None
    # Giants/Cardinals exist in several leagues: no slug means no guess.
    assert game_info(_poly(labels=("Giants", "Cardinals"), slug=None)) is None
    assert game_info(market(Venue.KALSHI, "KXBTC-26DEC12", "BTC above 100k?")) is None


def test_same_and_inverted_polarity_auto_approved(tmp_path):
    matcher = _matcher(tmp_path)
    k = _kalshi(title="Lakers at Celtics Winner?")
    same = matcher.compare(k, _poly())
    assert same.status is MatchStatus.APPROVED and same.polarity == "same"
    assert same.method == "sports"
    inverted = matcher.compare(k, _poly(labels=("Celtics", "Lakers")))
    assert inverted.status is MatchStatus.APPROVED and inverted.polarity == "inverted"


def test_nfl_goes_to_review_and_wrong_date_rejected(tmp_path):
    matcher = _matcher(tmp_path)
    nfl_k = market(Venue.KALSHI, "KXNFLGAME-26DEC13KCBUF-KC", "Kansas City at Buffalo Winner?",
                   close=TIPOFF).model_copy(update={"event_id": "KXNFLGAME-26DEC13KCBUF"})
    nfl_p = _poly(labels=("Chiefs", "Bills"), slug="nfl-kc-buf-2026-12-13")
    decision = matcher.compare(nfl_k, nfl_p)
    assert decision.status is MatchStatus.REVIEW
    assert any("tied" in r for r in decision.reasons)

    other_day = _poly(slug="nba-lal-bos-2026-12-14")
    decision = matcher.compare(_kalshi(title="Lakers at Celtics"), other_day)
    assert decision.status is MatchStatus.REJECTED
    assert "date" in decision.reasons[0]


def test_named_outcome_market_never_matches_plain_market(tmp_path):
    matcher = _matcher(tmp_path)
    plain = market(Venue.KALSHI, "KXBTC-1", "Lakers vs. Celtics", close=TIPOFF)
    decision = matcher.compare(plain, _poly())
    assert decision.status is MatchStatus.REJECTED


def test_match_all_pairs_games_and_drops_redundant_side(tmp_path):
    matcher = _matcher(tmp_path)
    k_lal = _kalshi(team="LAL", title="Lakers at Celtics Winner?")
    k_bos = _kalshi(team="BOS", title="Lakers at Celtics Winner?")
    # Far-away close time: sports pairing ignores the time window prefilter.
    poly = _poly(close=datetime(2026, 12, 20, tzinfo=timezone.utc))
    decisions = matcher.match_all([k_lal, k_bos], [poly])
    statuses = sorted(d.status.value for d in decisions)
    assert statuses == sorted([MatchStatus.APPROVED.value, MatchStatus.REJECTED.value])
    approved = next(d for d in decisions if d.status is MatchStatus.APPROVED)
    rejected = next(d for d in decisions if d.status is MatchStatus.REJECTED)
    assert "Redundant" in rejected.reasons[-1]
    assert {approved.kalshi_market_id, rejected.kalshi_market_id} == {
        k_lal.market_id, k_bos.market_id
    }


def test_doubleheader_goes_to_review(tmp_path):
    matcher = _matcher(tmp_path)
    k = market(Venue.KALSHI, "KXMLBGAME-26JUL04NYYBOS-NYY", "New York Y at Boston Winner?",
               close=TIPOFF).model_copy(update={"event_id": "KXMLBGAME-26JUL04NYYBOS"})
    p1 = _poly(labels=("Yankees", "Red Sox"), slug="mlb-nyy-bos-2026-07-04", pid="0x1")
    p2 = _poly(labels=("Yankees", "Red Sox"), slug="mlb-nyy-bos-2026-07-04-g2", pid="0x2")
    decisions = matcher.match_all([k], [p1, p2])
    assert decisions and all(d.status is MatchStatus.REVIEW for d in decisions)
