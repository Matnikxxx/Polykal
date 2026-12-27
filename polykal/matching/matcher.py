from __future__ import annotations

from collections import Counter

import hashlib
import math
import re
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal, InvalidOperation
from difflib import SequenceMatcher
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

from ..config.settings import MatchingCfg, SportsCfg
from ..core.clock import Clock, SystemClock
from ..core.models import (
    MatchDecision,
    MatchStatus,
    NormalizedMarket,
    StrikeType,
    Venue,
)
from ..core.money import D
from .sports import (
    GameInfo, _is_tie, kalshi_event, kalshi_game, kalshi_prop, kalshi_prop_event,
    name_keys, pair_polarity, polymarket_game, polymarket_prop, same_teams,
)


_STOP_WORDS = {
    "a", "an", "and", "at", "be", "before", "by", "for", "from", "in", "is",
    "it", "of", "on", "or", "the", "to", "will", "with", "this", "that",
    "than", "price", "market", "end", "close", "closing", "what", "which",
    "who", "does", "do", "any", "time", "et", "est", "edt", "utc", "pm", "am",
}

# Words that carry no identity: two titles differing only in these can
# still describe one event.
_GENERIC = {
    "yes", "no", "next", "day", "week", "month", "year", "today", "tomorrow",
    "daily", "hourly", "minutes", "mins", "min", "hour", "hours", "between",
    "reach", "hit", "trade", "get", "least", "more", "less", "higher",
    "lower", "exactly", "official", "date", "per", "u.s", "us",
}

_SYNONYMS = {
    "btc": "bitcoin", "xbt": "bitcoin", "eth": "ethereum", "ether": "ethereum",
    "sol": "solana", "xrp": "ripple", "doge": "dogecoin",
    "jan": "january", "feb": "february", "mar": "march", "apr": "april",
    "jun": "june", "jul": "july", "aug": "august", "sep": "september",
    "sept": "september", "oct": "october", "nov": "november",
    "dec": "december", "fed": "federal", "gop": "republican",
    "dem": "democratic", "democrat": "democratic", "dems": "democratic",
    "govt": "government",
}

_ABOVE = ("above", "over", "greater", "exceed", "exceeds", "higher", "more")
_BELOW = ("below", "under", "less", "lower", "beneath")

# Review reasons that auto_approve_review must not override.
_KEEP_IN_REVIEW = (
    "Distinctive terms differ",       # different names/numbers: different bet
    "More than one game between",     # doubleheader: which game is unknown
    "Sport is listed in sports.review_sports",
)
_TIME_OF_DAY = re.compile(r"\b\d{1,2}(:\d{2})?\s?(am|pm)\b|\bnoon\b|\bmidnight\b", re.I)
_CRYPTO_ASSETS = {"bitcoin", "ethereum", "solana", "ripple", "dogecoin"}

_NUMBER = re.compile(
    r"(?<![a-z])\$?(\d{1,3}(?:,\d{3})+|\d+(?:\.\d+)?)\s*(k|m|b|bn|%)?(?![a-z0-9])"
)


def _expand_number(raw: str, suffix: str | None) -> str:
    try:
        value = Decimal(raw.replace(",", ""))
    except InvalidOperation:
        return raw
    scale = {"k": 1000, "m": 10**6, "b": 10**9, "bn": 10**9}.get(suffix or "")
    if scale:
        value *= scale
    text = format(value.normalize(), "f")
    return text + ("%" if suffix == "%" else "")


def asset_in(words: list[str]) -> bool:
    return any(word in _CRYPTO_ASSETS for word in words)


_RANGE = re.compile(
    r"(\d{1,2})(?::(\d{2}))?\s*([ap]m)?\s*-\s*(\d{1,2})(?::(\d{2}))?\s*([ap]m)"
)
_SPAN = re.compile(r"(\d+)\s*(minutes|minute|mins|min|m|hours|hour|hrs|hr|h)\b")


def interval_minutes(title: str | None) -> int | None:
    """Window length stated in a title: '12:00PM-12:15PM' or 'next 15 mins'."""
    text = (title or "").casefold()
    match = _RANGE.search(text)
    if match:
        h1, m1, ap1, h2, m2, ap2 = match.groups()
        ap1 = ap1 or ap2

        def _mins(h: str, m: str | None, ap: str) -> int:
            hour = int(h) % 12 + (12 if ap == "pm" else 0)
            return hour * 60 + int(m or 0)

        span = (_mins(h2, m2, ap2) - _mins(h1, m1, ap1)) % (24 * 60)
        return span or None
    match = _SPAN.search(text)
    if match:
        value, unit = int(match.group(1)), match.group(2)
        return value * 60 if unit.startswith("h") else value
    return None


@dataclass
class ParsedTitle:
    text: str
    tokens: set[str]
    numbers: set[str]
    years: set[str]
    direction: str | None  # "above" | "below" | "updown" | None
    asset: str | None
    words: set[str] = field(default_factory=set)


def _signature(m: NormalizedMarket) -> tuple:
    """Fields a title-match decision depends on; a change forces re-comparison."""
    return (
        m.title, m.effective_close, m.close_time, m.floor_strike, m.cap_strike,
        m.resolution_source, m.yes_label, m.sports_type, m.status,
    )


@lru_cache(maxsize=300_000)
def parse_title(value: str | None) -> ParsedTitle:
    """Normalise a market title into comparable structured parts."""
    text = (value or "").casefold().replace("’", "'")

    numbers: set[str] = set()
    years: set[str] = set()

    def _num(match: re.Match) -> str:
        expanded = _expand_number(match.group(1), match.group(2))
        if re.fullmatch(r"20\d\d", expanded):
            years.add(expanded)
        elif not re.fullmatch(r"\d{1,2}", expanded):
            # Day-of-month and clock numbers are compared via expiry instead.
            numbers.add(expanded)
        return f" {expanded} "

    text = _NUMBER.sub(_num, text)
    text = re.sub(r"[^a-z0-9.%]+", " ", text)
    words = [
        _SYNONYMS.get(word, word)
        for word in text.split()
        if word not in _STOP_WORDS
    ]

    if ("up" in words and "down" in words) or "updown" in words:
        direction = "updown"
    elif "up" in words and asset_in(words):
        direction = "updown"  # "BTC price up in next 15 mins?" == Up/Down market
    elif any(word in _ABOVE for word in words):
        direction = "above"
    elif any(word in _BELOW for word in words):
        direction = "below"
    else:
        direction = None

    asset = next((word for word in words if word in _CRYPTO_ASSETS), None)
    tokens = {
        word
        for word in words
        if word not in _ABOVE
        and word not in _BELOW
        and word not in {"up", "down"}
    }

    return ParsedTitle(
        text=" ".join(words),
        tokens=tokens,
        numbers=numbers,
        years=years,
        direction=direction,
        asset=asset,
        words={w for w in tokens if w not in _GENERIC and not w[0].isdigit()},
    )


def _normalise_text(value: str | None) -> str:
    return parse_title(value).text


def _similarity_parsed(left: ParsedTitle, right: ParsedTitle) -> Decimal:
    if not left.text or not right.text:
        return D(0)

    sequence = D(str(round(SequenceMatcher(None, left.text, right.text).ratio(), 6)))
    union = left.tokens | right.tokens
    jaccard = D(len(left.tokens & right.tokens)) / D(len(union)) if union else D(0)
    return (sequence + jaccard) / D(2)


def _similarity(left: str | None, right: str | None) -> Decimal:
    return _similarity_parsed(parse_title(left), parse_title(right))


def _jaccard(left: set[str], right: set[str]) -> float:
    union = left | right
    return len(left & right) / len(union) if union else 0.0


def _source_host(value: str | None) -> str:
    text = (value or "").casefold()
    text = re.sub(r"^https?://", "", text)
    return text.split("/")[0].replace("www.", "")


def _match_id(kalshi_id: str, polymarket_id: str) -> str:
    raw = f"{kalshi_id}|{polymarket_id}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:24]


def _window_seconds(market: NormalizedMarket) -> float | None:
    if market.open_time and market.effective_close:
        return (market.effective_close - market.open_time).total_seconds()
    return None


def _fresh(d: MatchDecision) -> MatchDecision:
    # Only status and reasons change after matching; share the rest.
    return d.model_copy(update={"reasons": list(d.reasons)})


class MarketMatcher:
    # Minimum token overlap before a pair is scored at all.
    prefilter_jaccard = 0.2
    # Pairs further apart than this in close time are never compared.
    candidate_window_seconds = 86400
    max_candidates_per_market = 5
    max_token_postings = 400  # tokens shared by more markets are too common to index

    def __init__(
        self,
        config: MatchingCfg,
        clock: Clock | None = None,
        sports: SportsCfg | None = None,
    ) -> None:
        self.config = config
        self.sports = sports or SportsCfg()
        self.clock = clock or SystemClock()
        self.manual_mappings = self._load_manual_mappings(
            config.manual_mappings_file
        )
        self.source_pairs = self._load_source_pairs(
            config.source_equivalence_file
        )
        self.last_stats: dict[str, int] = {}
        # Incremental title matching across discoveries (see match_all).
        self._title_cache: dict[str, tuple[tuple, list[MatchDecision]]] = {}
        self._poly_sigs: dict[str, tuple] = {}

    @staticmethod
    def _read_yaml(path: str) -> dict[str, Any]:
        file_path = Path(path)

        if not file_path.exists():
            return {}

        loaded = yaml.safe_load(file_path.read_text(encoding="utf-8")) or {}
        return loaded if isinstance(loaded, dict) else {}

    def _load_manual_mappings(self, path: str) -> dict[tuple[str, str], dict]:
        data = self._read_yaml(path)
        result: dict[tuple[str, str], dict] = {}

        for item in data.get("mappings", []) or []:
            if not isinstance(item, dict):
                continue

            kalshi_id = str(
                item.get("kalshi_market_id") or item.get("kalshi") or ""
            )
            polymarket_id = str(
                item.get("polymarket_market_id")
                or item.get("polymarket")
                or ""
            )

            if kalshi_id and polymarket_id:
                result[(kalshi_id, polymarket_id)] = item

        return result

    def _load_source_pairs(self, path: str) -> list[dict[str, Any]]:
        data = self._read_yaml(path)
        pairs = data.get("pairs", []) or []
        return [item for item in pairs if isinstance(item, dict)]

    def _manual_decision(
        self,
        kalshi: NormalizedMarket,
        polymarket: NormalizedMarket,
    ) -> MatchDecision | None:
        mapping = self.manual_mappings.get(
            (kalshi.market_id, polymarket.market_id)
        )

        if not mapping:
            return None

        approved = bool(mapping.get("approved", True))
        inverted = bool(mapping.get("inverted", False))

        return MatchDecision(
            match_id=_match_id(kalshi.market_id, polymarket.market_id),
            kalshi_market_id=kalshi.market_id,
            polymarket_market_id=polymarket.market_id,
            status=MatchStatus.APPROVED if approved else MatchStatus.REJECTED,
            confidence=D(mapping.get("confidence", "1.00" if approved else "0")),
            method="manual",
            reasons=[
                str(mapping.get("note") or "Manual mapping"),
                "Reviewed mapping: "
                + ("approved" if approved else "rejected")
                + (" (inverted: Kalshi YES = Polymarket NO)" if inverted else ""),
            ],
            evidence={"mapping": mapping},
            created_at=self.clock.now(),
            polarity="inverted" if inverted else "same",
        )

    def _expiry_check(
        self,
        kalshi: NormalizedMarket,
        polymarket: NormalizedMarket,
        structural: bool = False,
    ) -> tuple[bool, bool, float | None]:
        right = polymarket.effective_close
        lefts = [t for t in (kalshi.effective_close, kalshi.close_time) if t]

        if not lefts or not right:
            # Unknown expiry can never be auto-approved.
            return False, True, None

        delta = min(abs((left - right).total_seconds()) for left in lefts)
        if structural:
            # Short crypto windows: a few minutes apart is a different contract.
            limit = review_limit = self.config.structural_expiry_delta_seconds
        else:
            limit = self.config.max_expiry_delta_seconds
            review_limit = self.config.review_expiry_delta_seconds
        approved = delta <= limit
        review = delta <= max(review_limit, limit)
        return approved, review, delta

    def _strike_check(
        self,
        kalshi: NormalizedMarket,
        polymarket: NormalizedMarket,
    ) -> tuple[bool, str]:
        meaningful = {
            StrikeType.GREATER,
            StrikeType.GREATER_EQ,
            StrikeType.LESS,
            StrikeType.LESS_EQ,
            StrikeType.BETWEEN,
        }

        if (
            kalshi.strike_type not in meaningful
            or polymarket.strike_type not in meaningful
        ):
            if kalshi.strike_type in meaningful and polymarket.strike_type in (
                StrikeType.NONE,
                StrikeType.CUSTOM,
            ):
                return True, "Only Kalshi publishes a structured strike"
            return True, "No structured strike comparison available"

        if kalshi.strike_type != polymarket.strike_type:
            if not self.config.allow_boundary_mismatch:
                return False, "Strike boundary types differ"

        pairs = (
            (kalshi.floor_strike, polymarket.floor_strike),
            (kalshi.cap_strike, polymarket.cap_strike),
        )

        for left, right in pairs:
            if left is None and right is None:
                continue

            if left is None or right is None:
                return False, "One market is missing a strike boundary"

            if abs(left - right) > self.config.strike_tolerance_abs:
                return False, "Strike values differ"

        return True, "Strike values are compatible"

    def _source_check(
        self,
        kalshi: NormalizedMarket,
        polymarket: NormalizedMarket,
    ) -> tuple[bool, Decimal, str]:
        left = kalshi.resolution_source or ""
        right = polymarket.resolution_source or ""

        if not left or not right:
            return (
                not self.config.require_same_resolution_source,
                D("0.08"),
                "One or both resolution sources are missing",
            )

        left_host = _source_host(left)
        right_host = _source_host(right)

        if left_host and left_host == right_host:
            return True, D(0), "Resolution sources match"

        left_text = left.casefold()
        right_text = right.casefold()

        for pair in self.source_pairs:
            kalshi_contains = str(pair.get("kalshi_contains", "")).casefold()
            polymarket_contains = str(
                pair.get("polymarket_contains", "")
            ).casefold()

            if (
                kalshi_contains
                and polymarket_contains
                and kalshi_contains in left_text
                and polymarket_contains in right_text
            ):
                penalty = D(pair.get("confidence_penalty", "0.10"))
                return True, penalty, str(
                    pair.get("note") or "Configured source equivalence"
                )

        return (
            not self.config.require_same_resolution_source,
            D("0.20"),
            "Resolution sources differ",
        )

    def _crypto_structural(
        self,
        kalshi: NormalizedMarket,
        polymarket: NormalizedMarket,
        left: ParsedTitle,
        right: ParsedTitle,
    ) -> tuple[bool, str]:
        """Short-duration crypto up/down markets: same asset and window."""
        if not (left.asset and left.asset == right.asset):
            return False, ""
        if not (left.direction == right.direction == "updown"):
            return False, ""
        li, ri = interval_minutes(kalshi.title), interval_minutes(polymarket.title)
        if li is not None and ri is not None:
            if li != ri:
                return False, f"Crypto windows differ: {li}m vs {ri}m"
            return True, f"Same {left.asset} up/down {li}-minute window"
        lw, rw = _window_seconds(kalshi), _window_seconds(polymarket)
        if lw is None or rw is None or abs(lw - rw) > 1:
            return False, "Crypto up/down windows differ or are unknown"
        return True, f"Same {left.asset} up/down window of {int(lw)}s"

    def compare(
        self,
        kalshi: NormalizedMarket,
        polymarket: NormalizedMarket,
        parsed: tuple[ParsedTitle, ParsedTitle] | None = None,
        games: tuple[GameInfo | None, GameInfo | None] | None = None,
        ambiguous: bool = False,
    ) -> MatchDecision:
        if kalshi.venue is not Venue.KALSHI:
            raise ValueError("First market must be Kalshi")

        if polymarket.venue is not Venue.POLYMARKET:
            raise ValueError("Second market must be Polymarket")

        manual = self._manual_decision(kalshi, polymarket)

        if manual:
            return manual

        # Kalshi game info needs the sibling markets of its event, so only
        # match_all can supply it; a lone compare() cannot pair a game.
        kg, pg = games or (None, polymarket_game(polymarket))
        if kg or pg or polymarket.yes_label or polymarket.sports_type:
            return self._sports_decision(kalshi, polymarket, kg, pg, ambiguous)

        left, right = parsed or (parse_title(kalshi.title), parse_title(polymarket.title))

        reasons: list[str] = []
        hard: list[str] = []
        review: list[str] = []
        evidence: dict[str, Any] = {}
        polarity = "same"

        title_score = _similarity_parsed(left, right)
        evidence["title_similarity"] = str(title_score)

        structural, structural_note = self._crypto_structural(
            kalshi, polymarket, left, right
        )
        if structural:
            title_score = max(title_score, D("0.90"))
            reasons.append(structural_note)
            evidence["crypto_updown"] = True  # engine applies updown_min_net_edge_pct
        elif structural_note:
            hard.append(structural_note)

        # Numeric terms (thresholds, counts) must agree exactly.
        if left.numbers != right.numbers:
            if left.numbers and right.numbers:
                hard.append(
                    "Numeric terms differ: "
                    f"{sorted(left.numbers)} vs {sorted(right.numbers)}"
                )
            else:
                review.append("Only one title states numeric terms")
        elif left.numbers:
            reasons.append(f"Numeric terms match: {sorted(left.numbers)}")

        if left.years and right.years and not (left.years & right.years):
            hard.append(f"Years differ: {sorted(left.years)} vs {sorted(right.years)}")

        # Direction words decide YES/NO polarity.
        if {left.direction, right.direction} == {"above", "below"}:
            polarity = "inverted"
            review.append(
                "Opposite wording (above vs below): possible inverted "
                "contract; boundary inclusion must be reviewed"
            )
        elif left.direction != right.direction and not structural:
            if left.direction and right.direction:
                hard.append(
                    f"Contract direction differs: {left.direction} vs {right.direction}"
                )

        unmatched = left.words ^ right.words
        evidence["unmatched_terms"] = sorted(unmatched)[:20]
        if unmatched and not structural:
            review.append(
                "Distinctive terms differ: " + ", ".join(sorted(unmatched)[:8])
            )

        # Price-threshold markets on an asset ("BTC above $52k at 3am") are
        # different bets at different times: they keep the strict tolerance.
        strict = structural or bool(left.asset or right.asset) or any(
            _TIME_OF_DAY.search(m.title) for m in (kalshi, polymarket)
        )
        expiry_approved, expiry_review, expiry_delta = self._expiry_check(
            kalshi, polymarket, strict
        )
        evidence["expiry_delta_seconds"] = expiry_delta

        if expiry_delta is None:
            review.append("Expiry time missing on one venue")
        elif expiry_approved:
            reasons.append(f"Expiry within {int(expiry_delta)}s")
        elif expiry_review:
            review.append(f"Expiry differs by {int(expiry_delta)}s")
        else:
            hard.append(f"Expiry differs by {int(expiry_delta)}s")

        strike_ok, strike_reason = self._strike_check(kalshi, polymarket)
        evidence["strike_check"] = strike_reason
        (reasons if strike_ok else hard).append(strike_reason)

        source_ok, source_penalty, source_reason = self._source_check(
            kalshi, polymarket
        )
        evidence["source_check"] = source_reason
        if source_ok:
            reasons.append(source_reason)
        else:
            hard.append(source_reason)

        confidence = title_score
        confidence += D("0.10") if expiry_approved else D("-0.05")
        confidence += D("0.05") if strike_ok else D("-0.35")
        confidence -= source_penalty if source_ok else D("0.30")
        confidence -= D("0.05") * len(review)
        confidence -= D("0.30") * len(hard)
        confidence = max(D(0), min(D(1), confidence))

        evidence["polarity"] = polarity

        if hard:
            status = MatchStatus.REJECTED
            reasons = hard + review
        elif review:
            if title_score >= self.config.title_similarity_review_threshold or (
                structural or polarity == "inverted"
            ):
                status = MatchStatus.REVIEW
                reasons = review + ["Manual review required before trading"]
            else:
                status = MatchStatus.REJECTED
                reasons = review + ["Similarity is below the review threshold"]
        elif confidence >= self.config.min_auto_confidence and expiry_approved:
            status = MatchStatus.APPROVED
            reasons.insert(0, f"Title similarity {title_score:.2f}")
            reasons.append("Passed automatic equivalence checks")
        elif title_score >= self.config.title_similarity_review_threshold:
            status = MatchStatus.REVIEW
            reasons.append("Confidence below auto-approval; manual review required")
        else:
            status = MatchStatus.REJECTED
            reasons.append("Similarity is below the matching threshold")

        return MatchDecision(
            match_id=_match_id(kalshi.market_id, polymarket.market_id),
            kalshi_market_id=kalshi.market_id,
            polymarket_market_id=polymarket.market_id,
            status=status,
            confidence=confidence,
            method="structural" if structural else "automatic",
            reasons=reasons,
            evidence=evidence,
            created_at=self.clock.now(),
            polarity=polarity,
        )

    def _sports_decision(
        self,
        kalshi: NormalizedMarket,
        polymarket: NormalizedMarket,
        kg: GameInfo | None,
        pg: GameInfo | None,
        ambiguous: bool,
    ) -> MatchDecision:
        """Game markets: same two participants, same game date, same YES outcome."""
        evidence: dict[str, Any] = {
            "kalshi_game": repr(kg), "polymarket_game": repr(pg),
        }
        polarity: str | None = "same"
        hard: list[str] = []
        reasons: list[str] = []

        if kg is None or pg is None:
            hard.append(
                "Game market could not be resolved to the same game on both "
                "venues (participants, date and outcome are required)"
            )
        else:
            polarity, note = pair_polarity(kg, pg)
            if polarity is None:
                hard.append(note)
            else:
                reasons.append(
                    f"Same game on {pg.game_date}: {pg.teams[0]} vs {pg.teams[1]} "
                    f"(Kalshi {kg.sport}, Polymarket {pg.sport})"
                )
                reasons.append(f"{note} ({polarity})")
                if self.sports.trust_official_results:
                    reasons.append("Both settle on the official game result")
                else:
                    ok, _, src = self._source_check(kalshi, polymarket)
                    (reasons if ok else hard).append(src)

        review_sports = {x.upper() for x in self.sports.review_sports}
        excluded = {x.upper() for x in self.sports.exclude_sports}
        if kg.sport.upper() in excluded or pg.sport.upper() in excluded:
            hard.append("Sport is listed in sports.exclude_sports")
        if hard:
            status, confidence = MatchStatus.REJECTED, D(0)
            reasons = hard
        elif ambiguous:
            status, confidence = MatchStatus.REVIEW, D("0.80")
            reasons.append(
                "More than one game between these participants around this "
                "date (e.g. doubleheader); manual review required"
            )
        elif kg.sport.upper() in review_sports or pg.sport.upper() in review_sports:
            status, confidence = MatchStatus.REVIEW, D("0.80")
            reasons.append("Sport is listed in sports.review_sports")
        else:
            status = MatchStatus.APPROVED
            confidence = D("0.96") if polarity == "same" else D("0.95")
            reasons.append("Passed sports equivalence checks")

        return MatchDecision(
            match_id=_match_id(kalshi.market_id, polymarket.market_id),
            kalshi_market_id=kalshi.market_id,
            polymarket_market_id=polymarket.market_id,
            status=status,
            confidence=confidence,
            method="sports",
            reasons=reasons,
            evidence=evidence,
            created_at=self.clock.now(),
            polarity=polarity or "same",
        )

    def _sports_pairs(
        self,
        kalshi_markets: list[NormalizedMarket],
        polymarket_markets: list[NormalizedMarket],
        poly_by_id: dict[str, NormalizedMarket],
    ) -> tuple[list[MatchDecision], set[str]]:
        """Pair game markets by participants and date (any sport or league).
        Returns the decisions and the Kalshi market ids handled here."""
        k_events: dict[str, list[NormalizedMarket]] = {}
        parsed_events: dict[str, tuple] = {}
        for m in kalshi_markets:
            ev = (m.event_id or "").upper()
            if ev not in parsed_events:
                parsed_events[ev] = kalshi_event(ev)
            if parsed_events[ev]:
                k_events.setdefault(ev, []).append(m)
        handled = {m.market_id for ms in k_events.values() for m in ms}

        # Participants come from each game's moneyline event; its spread and
        # total events share the league base and game code.
        rosters: dict[tuple[str, str], tuple[tuple[str, ...], bool]] = {}
        for ev, ms in k_events.items():
            base, kind, _, code = parsed_events[ev]
            if kind == "moneyline":
                labels = tuple(dict.fromkeys(
                    m.yes_label for m in ms if m.yes_label and not _is_tie(m.yes_label)
                ))
                rosters[(base, code)] = (labels, any(_is_tie(m.yes_label) for m in ms))

        p_events: dict[str, list[tuple[str, GameInfo]]] = {}
        # (date, name key) -> Polymarket games: only those can share a team.
        p_index: dict[tuple, set[str]] = {}
        p_us_by_date: dict[Any, set[str]] = {}
        for m in polymarket_markets:
            g = polymarket_game(m)
            if g is None:
                continue
            # One game: Polymarket splits soccer games into several events
            # (winner, spreads, corners...), so key by game, not event.
            key = f"{g.sport}|{'|'.join(sorted(g.teams))}|{m.game_start or g.game_date}"
            if key not in p_events:
                for name in g.teams:
                    for nk in name_keys(name, g.us_league):
                        p_index.setdefault((g.game_date, nk), set()).add(key)
                if g.us_league:
                    p_us_by_date.setdefault(g.game_date, set()).add(key)
            p_events.setdefault(key, []).append((m.market_id, g))

        k_games: dict[str, list[tuple[NormalizedMarket, GameInfo]]] = {}
        matched: dict[str, list[str]] = {}
        game_of: dict[str, tuple[str, str]] = {}
        found_by_game: dict[tuple, list[str]] = {}
        for ev, ms in k_events.items():
            base, _, _, code = parsed_events[ev]
            roster = rosters.get((base, code))
            if roster is None:
                continue
            labels, has_draw = roster
            games = [(m, g) for m in ms if (g := kalshi_game(m, labels, has_draw))]
            if not games:
                continue
            k_games[ev] = games
            k0 = games[0][1]
            found = []
            # One game's moneyline/spread/total events share the search.
            game_key = (base, code, k0.teams, k0.game_date)
            if game_key not in found_by_game:
                for delta in (-1, 0, 1):
                    day = k0.game_date.fromordinal(k0.game_date.toordinal() + delta)
                    candidates = set().union(*(
                        p_index.get((day, nk), ()) for nk in name_keys(k0.teams[0], k0.us_league)
                    ))
                    if not k0.us_league:  # a Polymarket-side US table may still pair them
                        candidates |= p_us_by_date.get(day, set())
                    for key in sorted(candidates):
                        if same_teams(k0, p_events[key][0][1]):
                            found.append(key)
                found_by_game[game_key] = found
            matched[ev] = found_by_game[game_key]
            game_of[ev] = (base, code)
        # Same city names cross sports (NHL Vegas-Toronto vs Call of Duty
        # FaZe-Toronto). Learn each Kalshi league's Polymarket sport from
        # single-candidate games and drop candidates from any other sport.
        sport_of = lambda key: p_events[key][0][1].sport  # noqa: E731
        seen: dict[str, Counter] = {}
        for ev, found in matched.items():
            if len(found) == 1:
                seen.setdefault(game_of[ev][0], Counter())[sport_of(found[0])] += 1
        for ev, found in matched.items():
            counts = seen.get(game_of[ev][0])
            if not counts:
                continue
            top = counts.most_common(1)[0][1]
            # A sport seen once while another is seen 5+ times is a name collision.
            matched[ev] = [k for k in found if counts[sport_of(k)] * 5 > top or counts[sport_of(k)] >= 3]
                # A Polymarket game claimed by two different Kalshi games is ambiguous
        # (doubleheader); one game's moneyline/spread/total events are not.
        claims: dict[str, set[tuple[str, str]]] = {}
        for ev, found in matched.items():
            for key in found:
                claims.setdefault(key, set()).add(game_of[ev])
        usage = {key: len(games) for key, games in claims.items()}

        decisions: list[MatchDecision] = []
        for ev, found in matched.items():
            ambiguous = len(found) > 1 or any(usage[k] > 1 for k in found)
            for kalshi, kg in k_games[ev]:
                for key in found:
                    for p_id, pg in p_events[key]:
                        if pair_polarity(kg, pg)[0] is None:
                            continue  # other outcome of the same game, not a pair
                        decisions.append(self.compare(
                            kalshi, poly_by_id[p_id], games=(kg, pg), ambiguous=ambiguous,
                        ))

        # Player props: the game comes from its cleanly matched winner event;
        # then the same player, stat and line on Polymarket.
        game_poly: dict[tuple[str, str], str] = {}
        for ev, found in matched.items():
            if parsed_events[ev][1] == "moneyline" and len(found) == 1 and usage[found[0]] == 1:
                game_poly[game_of[ev]] = found[0]
        p_props: dict[str, dict[tuple, list]] = {}
        for m in polymarket_markets if self.sports.player_props else ():
            if (g := polymarket_prop(m)) is not None:
                key = f"{g.sport}|{'|'.join(sorted(g.teams))}|{m.game_start or g.game_date}"
                p_props.setdefault(key, {}).setdefault((g.kind, g.line), []).append((m, g))
        for m in kalshi_markets if p_props else ():
            parsed = kalshi_prop_event(m.event_id)
            if parsed is None or (parsed[0], parsed[3]) not in game_poly:
                continue
            roster = rosters.get((parsed[0], parsed[3]))
            kg = kalshi_prop(m, *roster) if roster else None
            if kg is None:
                continue
            candidates = p_props.get(game_poly[(parsed[0], parsed[3])], {}).get((kg.kind, kg.line), [])
            for pm, pg in candidates:
                handled.add(m.market_id)
                decisions.append(self.compare(m, pm, games=(kg, pg), ambiguous=len(candidates) > 1))
        return decisions, handled

    def _title_search(
        self, kalshi, left, postings, common, close_ts, window, named, manual_ids,
        parsed_poly, poly_by_id,
    ) -> tuple[list[MatchDecision], int]:
        """Compare one Kalshi market with Polymarket markets sharing rare title tokens."""
        close = kalshi.effective_close or kalshi.close_time
        # Jaccard >= prefilter needs at least that share of our tokens in
        # common, so count shared tokens first and only score the rest.
        shared: dict[str, int] = {}
        for token in left.tokens:
            ids = postings.get(token)
            if ids and token not in common and len(ids) <= self.max_token_postings:
                for p_id in ids:
                    shared[p_id] = shared.get(p_id, 0) + 1
        need = max(1, math.ceil(self.prefilter_jaccard * len(left.tokens)))
        pool = {p_id for p_id, n in shared.items() if n >= need}
        if left.asset and left.direction == "updown":
            pool.update(postings.get(left.asset, ()))  # crypto up/down: structural
        k_ts = close.timestamp() if close else None
        candidate_ids = [
            p_id for p_id in pool
            if k_ts is None or p_id not in close_ts
            or abs(close_ts[p_id] - k_ts) <= window
        ]
        found: list[MatchDecision] = []
        compared = 0
        for p_id in dict.fromkeys(candidate_ids):
            if p_id in named and p_id not in manual_ids:
                continue  # named outcomes only pair through the sports path
            right = parsed_poly[p_id]
            if p_id not in manual_ids and (
                _jaccard(left.tokens, right.tokens) < self.prefilter_jaccard
                and not (left.asset and left.asset == right.asset)
            ):
                continue
            compared += 1
            found.append(self.compare(kalshi, poly_by_id[p_id], (left, right)))
        for p_id in manual_ids - set(candidate_ids):
            if p_id in poly_by_id:
                compared += 1
                found.append(self.compare(kalshi, poly_by_id[p_id]))
        return found, compared

    def match_all(
        self,
        kalshi_markets: list[NormalizedMarket],
        polymarket_markets: list[NormalizedMarket],
    ) -> list[MatchDecision]:
        """Compare only plausible pairs: close times near each other and
        shared title tokens. Manually mapped pairs are always compared."""
        parsed_poly = {m.market_id: parse_title(m.title) for m in polymarket_markets}
        poly_by_id = {m.market_id: m for m in polymarket_markets}

        window = max(
            self.candidate_window_seconds, self.config.review_expiry_delta_seconds
        )

        manual_by_kalshi: dict[str, list[str]] = {}
        for k_id, p_id in self.manual_mappings:
            manual_by_kalshi.setdefault(k_id, []).append(p_id)

        decisions: list[MatchDecision] = []
        compared = 0

        # Sports games are paired by participants and date, not by title words.
        sports_decisions, sports_kalshi = self._sports_pairs(
            kalshi_markets, polymarket_markets, poly_by_id
        )
        compared += len(sports_decisions)
        decisions.extend(sports_decisions)
        named = {
            m.market_id for m in polymarket_markets if m.yes_label or m.sports_type
        }

        # Candidate index: Polymarket markets sharing a reasonably rare title
        # token. Scanning every market in the time window does not scale to
        # ~100k markets per venue.
        p_sigs = {m.market_id: _signature(m) for m in polymarket_markets}
        changed = {p_id for p_id, sig in p_sigs.items() if self._poly_sigs.get(p_id) != sig}

        def index(ids) -> dict[str, list[str]]:
            out: dict[str, list[str]] = {}
            for p_id in ids:
                if p_id in named:
                    continue
                parsed = parsed_poly[p_id]
                for token in parsed.tokens | ({parsed.asset} if parsed.asset else set()):
                    out.setdefault(token, []).append(p_id)
            return out

        postings = index(parsed_poly)
        # Token frequency must come from the full index, not the delta.
        common = {t for t, ids in postings.items() if len(ids) > self.max_token_postings}
        delta = {t: ids for t, ids in index(changed).items() if t not in common}
        close_ts = {
            m.market_id: m.effective_close.timestamp()
            for m in polymarket_markets if m.effective_close
        }
        reused = 0

        for kalshi in kalshi_markets:
            manual_ids = set(manual_by_kalshi.get(kalshi.market_id, []))
            if kalshi.market_id in sports_kalshi:
                # Manual mappings are always compared, sports or not.
                for p_id in manual_ids:
                    if p_id in poly_by_id:
                        compared += 1
                        decisions.append(self.compare(kalshi, poly_by_id[p_id]))
                continue

            left = parse_title(kalshi.title)
            k_sig = _signature(kalshi)
            cached = self._title_cache.get(kalshi.market_id)
            if cached and cached[0] == k_sig and not manual_ids:
                # Unchanged Kalshi market: keep earlier results for unchanged
                # Polymarket markets, compare only against new/changed ones.
                candidates = [
                    _fresh(d) for d in cached[1]
                    if d.polymarket_market_id in poly_by_id
                    and d.polymarket_market_id not in changed
                ]
                found, n = self._title_search(
                    kalshi, left, delta, set(), close_ts, window, named, manual_ids,
                    parsed_poly, poly_by_id,
                )
                reused += 1
            else:
                candidates = []
                found, n = self._title_search(
                    kalshi, left, postings, common, close_ts, window, named, manual_ids,
                    parsed_poly, poly_by_id,
                )
            compared += n
            candidates += found
            candidates.sort(
                key=lambda d: (d.status is MatchStatus.APPROVED, d.confidence),
                reverse=True,
            )
            kept = candidates[: self.max_candidates_per_market]
            self._title_cache[kalshi.market_id] = (k_sig, [_fresh(d) for d in kept])
            decisions.extend(kept)

        current_k = {m.market_id for m in kalshi_markets}
        for k_id in set(self._title_cache) - current_k:
            del self._title_cache[k_id]
        self._poly_sigs = p_sigs

        if self.config.auto_approve_review:
            for decision in decisions:
                if decision.status is not MatchStatus.REVIEW:
                    continue
                if any(r.startswith(_KEEP_IN_REVIEW) for r in decision.reasons):
                    continue  # different bet, ambiguous, or review chosen in config
                decision.status = MatchStatus.APPROVED
                decision.reasons.append("Auto-approved from review (matching.auto_approve_review)")

        decisions.sort(
            key=lambda decision: (
                decision.status is MatchStatus.APPROVED,
                decision.confidence,
            ),
            reverse=True,
        )

        # Each market may back only one automatic approval per scan; a
        # second candidate makes the equivalence ambiguous.
        used_k: set[str] = set()
        used_p: set[str] = set()
        for decision in decisions:
            if decision.status is not MatchStatus.APPROVED:
                continue
            k_id, p_id = decision.kalshi_market_id, decision.polymarket_market_id
            if decision.method == "sports" and p_id in used_p:
                # The other team's Kalshi market for the same game; redundant.
                decision.status = MatchStatus.REJECTED
                decision.reasons.append(
                    "Redundant: another Kalshi market already covers this game"
                )
                continue
            if decision.method != "manual" and (k_id in used_k or p_id in used_p):
                decision.status = MatchStatus.REVIEW
                decision.reasons.append(
                    "Market already matched to another candidate; ambiguous"
                )
                continue
            used_k.add(k_id)
            used_p.add(p_id)

        self.last_stats = {
            "kalshi": len(kalshi_markets),
            "polymarket": len(polymarket_markets),
            "pairs_compared": compared,
            "title_markets_reused": reused,
            "approved": sum(d.status is MatchStatus.APPROVED for d in decisions),
            "review": sum(d.status is MatchStatus.REVIEW for d in decisions),
            "rejected": sum(d.status is MatchStatus.REJECTED for d in decisions),
        }
        return decisions
