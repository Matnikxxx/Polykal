from datetime import timedelta

from polykal.core.models import MatchStatus, Venue
from polykal.matching.matcher import MarketMatcher, interval_minutes, parse_title

from tests.conftest import NOW, make_settings, market

CLOSE = NOW + timedelta(days=5)


def _matcher(tmp_path, clock, mappings: str | None = None):
    settings = make_settings(tmp_path)
    if mappings is not None:
        (tmp_path / "mappings.yaml").write_text(mappings, encoding="utf-8")
    return MarketMatcher(settings.matching, clock)


def _k(title, close=CLOSE, **kw):
    return market(Venue.KALSHI, kw.pop("id", "K1"), title, close=close, **kw)


def _p(title, close=CLOSE, **kw):
    return market(Venue.POLYMARKET, kw.pop("id", "P1"), title, close=close, **kw)


def test_normalisation_of_numbers_dates_and_synonyms():
    a = parse_title("Will BTC be above $100k on Dec 31, 2026?")
    b = parse_title("Bitcoin above $100,000 on December 31 2026")
    assert a.numbers == b.numbers == {"100000"}
    assert a.years == {"2026"}
    assert a.direction == b.direction == "above"
    assert a.words == b.words


def test_equivalent_contract_is_approved_with_explanation(tmp_path, clock):
    m = _matcher(tmp_path, clock)
    d = m.compare(
        _k("Will Bitcoin be above $100,000 on December 31, 2026?"),
        _p("Bitcoin above $100k on Dec 31, 2026?"),
    )
    assert d.status is MatchStatus.APPROVED
    assert d.polarity == "same"
    assert any("Numeric terms match" in r for r in d.reasons)
    assert any("Resolution sources match" in r for r in d.reasons)


def test_different_threshold_is_rejected(tmp_path, clock):
    d = _matcher(tmp_path, clock).compare(
        _k("Will Bitcoin be above $100,000 on December 31, 2026?"),
        _p("Bitcoin above $110,000 on December 31, 2026?"),
    )
    assert d.status is MatchStatus.REJECTED
    assert any("Numeric terms differ" in r for r in d.reasons)


def test_expiry_hours_apart_ok_days_apart_rejected(tmp_path, clock):
    title = "Will Gavin Newsom announce a 2028 presidential run by December 31, 2026?"
    m = _matcher(tmp_path, clock)
    near = m.compare(_k(title), _p(title, close=CLOSE + timedelta(hours=6)))
    assert near.status is MatchStatus.APPROVED
    far = m.compare(_k(title), _p(title, close=CLOSE + timedelta(days=3)))
    assert far.status is MatchStatus.REJECTED
    assert any("Expiry differs" in r for r in far.reasons)


def test_crypto_updown_windows_stay_strict(tmp_path, clock):
    m = _matcher(tmp_path, clock)
    k = _k("Bitcoin up or down 15 minutes")
    shifted = m.compare(k, _p("Bitcoin Up or Down - 15 minute", close=CLOSE + timedelta(minutes=15)))
    assert shifted.status is MatchStatus.REJECTED


def test_price_thresholds_at_different_times_are_rejected(tmp_path, clock):
    # Seen live: same strike, 3am ET (Kalshi) vs noon ET (Polymarket) = different bets.
    m = _matcher(tmp_path, clock)
    k = _k("Will Bitcoin be above $52000 on Dec 16 at 3:00am ET?")
    p = _p("Will the price of Bitcoin be above $52,000 on December 16?",
           close=CLOSE + timedelta(hours=9))
    assert m.compare(k, p).status is MatchStatus.REJECTED
    gold = m.compare(_k("Will gold close above $3000 at 4pm on Dec 16?"),
                     _p("Will gold close above $3000 on Dec 16?", close=CLOSE + timedelta(hours=2)))
    assert gold.status is not MatchStatus.APPROVED


def test_different_resolution_source_lowers_confidence(tmp_path, clock):
    title = "Will Bitcoin be above $100,000 on December 31, 2026?"
    same = _matcher(tmp_path, clock).compare(_k(title), _p(title))
    diff = _matcher(tmp_path, clock).compare(
        _k(title, source="https://a.com/x"), _p(title, source="https://b.com/y")
    )
    assert diff.status is MatchStatus.APPROVED
    assert diff.confidence < same.confidence


def test_different_resolution_source_rejected_when_required(tmp_path, clock):
    settings = make_settings(tmp_path, matching={"require_same_resolution_source": True})
    title = "Will Bitcoin be above $100,000 on December 31, 2026?"
    d = MarketMatcher(settings.matching, clock).compare(
        _k(title, source="https://a.com/x"), _p(title, source="https://b.com/y")
    )
    assert d.status is MatchStatus.REJECTED


def test_different_candidates_are_not_approved(tmp_path, clock):
    d = _matcher(tmp_path, clock).compare(
        _k("Will Gavin Newsom win the 2028 Democratic nomination?"),
        _p("Will Pete Buttigieg win the 2028 Democratic nomination?"),
    )
    assert d.status is not MatchStatus.APPROVED


def test_opposite_wording_is_inverted_and_needs_review(tmp_path, clock):
    d = _matcher(tmp_path, clock).compare(
        _k("Will Bitcoin be above $100,000 on December 31, 2026?"),
        _p("Will Bitcoin be below $100,000 on December 31, 2026?"),
    )
    assert d.status is MatchStatus.REVIEW
    assert d.polarity == "inverted"


def test_manual_mapping_overrides_and_supports_inversion(tmp_path, clock):
    m = _matcher(
        tmp_path, clock,
        "mappings:\n  - kalshi_market_id: K1\n    polymarket_market_id: P1\n"
        "    approved: true\n    inverted: true\n    note: reviewed\n",
    )
    d = m.compare(_k("anything"), _p("something else"))
    assert d.status is MatchStatus.APPROVED
    assert d.method == "manual"
    assert d.polarity == "inverted"

    m = _matcher(
        tmp_path, clock,
        "mappings:\n  - kalshi: K1\n    polymarket: P1\n    approved: false\n",
    )
    assert m.compare(_k("x"), _p("x")).status is MatchStatus.REJECTED


def test_crypto_up_down_windows_match_structurally(tmp_path, clock):
    assert interval_minutes("Bitcoin Up or Down - December 10, 12:00PM-12:15PM ET") == 15
    assert interval_minutes("BTC price up in next 15 mins?") == 15
    close = NOW + timedelta(minutes=15)
    m = _matcher(tmp_path, clock)
    d = m.compare(
        _k("BTC price up in next 15 mins?", close=close),
        _p("Bitcoin Up or Down - December 10, 12:00PM-12:15PM ET", close=close),
    )
    assert d.method == "structural"
    assert d.status is MatchStatus.APPROVED
    assert d.evidence.get("crypto_updown") is True  # gets updown_min_net_edge_pct
    hourly = m.compare(
        _k("BTC price up in next 15 mins?", close=close),
        _p("Bitcoin Up or Down - December 10, 11AM-12PM ET", close=close),
    )
    assert hourly.status is MatchStatus.REJECTED


def test_match_all_blocks_far_apart_markets_and_resolves_ambiguity(tmp_path, clock):
    m = _matcher(tmp_path, clock)
    title = "Will Bitcoin be above $100,000 on December 31, 2026?"
    kalshi = [_k(title)]
    poly = [
        _p(title, id="P1"),
        _p(title, id="P2"),  # identical duplicate -> ambiguous
        _p(title, id="P3", close=CLOSE + timedelta(days=30)),  # never compared
    ]
    decisions = m.match_all(kalshi, poly)
    assert m.last_stats["pairs_compared"] == 2
    statuses = sorted(d.status.value for d in decisions)
    assert statuses == ["approved", "review"]
    review = next(d for d in decisions if d.status is MatchStatus.REVIEW)
    assert any("ambiguous" in r for r in review.reasons)


def test_review_pairs_auto_approved_unless_titles_differ(tmp_path, clock):
    m = _matcher(tmp_path, clock)
    title = "Will Gavin Newsom announce a 2028 presidential run by December 31, 2026?"
    # 30 h apart: review band (12-48 h) -> auto-approved by default.
    k, p = _k(title), _p(title, close=CLOSE + timedelta(hours=30))
    [d] = m.match_all([k], [p])
    assert d.status is MatchStatus.APPROVED
    assert any("Auto-approved" in r for r in d.reasons)
    off = make_settings(tmp_path, matching={"auto_approve_review": False})
    [d] = MarketMatcher(off.matching, clock).match_all([k], [p])
    assert d.status is MatchStatus.REVIEW
    names = m.match_all(
        [_k("Will Gavin Newsom win the 2028 Democratic nomination?")],
        [_p("Will Pete Buttigieg win the 2028 Democratic nomination?")],
    )
    assert all(x.status is not MatchStatus.APPROVED for x in names)


def test_incremental_matching_reuses_results_and_finds_new_markets(tmp_path, clock):
    m = _matcher(tmp_path, clock)
    title = "Will Gavin Newsom announce a 2028 presidential run by December 31, 2026?"
    other = "Will the Federal Reserve cut rates at the January 2027 meeting?"
    k1, k2 = _k(title, id="K1"), _k(other, id="K2")
    p1 = _p(title, id="P1")
    first = {(d.kalshi_market_id, d.polymarket_market_id, d.status) for d in m.match_all([k1, k2], [p1])}
    assert ("K1", "P1", MatchStatus.APPROVED) in first

    again = m.match_all([k1, k2], [p1])
    assert m.last_stats["pairs_compared"] == 0  # nothing new: all reused
    assert {(d.kalshi_market_id, d.polymarket_market_id, d.status) for d in again} == first

    p2 = _p(other, id="P2")  # new Polymarket market: compared against cached Kalshi
    third = m.match_all([k1, k2], [p1, p2])
    assert m.last_stats["pairs_compared"] == 1
    assert ("K2", "P2", MatchStatus.APPROVED) in {
        (d.kalshi_market_id, d.polymarket_market_id, d.status) for d in third
    }
    # A changed Kalshi market is matched from scratch.
    k1b = k1.model_copy(update={"title": other})
    fourth = m.match_all([k1b, k2], [p1, p2])
    assert ("K1", "P1", MatchStatus.APPROVED) not in {
        (d.kalshi_market_id, d.polymarket_market_id, d.status) for d in fourth
    }
