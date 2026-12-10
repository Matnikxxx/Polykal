from __future__ import annotations

import bisect
import hashlib
import re
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal, InvalidOperation
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

import yaml

from ..config.settings import MatchingCfg
from ..core.clock import Clock, SystemClock
from ..core.models import (
    MatchDecision,
    MatchStatus,
    NormalizedMarket,
    StrikeType,
    Venue,
)
from ..core.money import D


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


class MarketMatcher:
    # Minimum token overlap before a pair is scored at all.
    prefilter_jaccard = 0.2
    # Pairs further apart than this in close time are never compared.
    candidate_window_seconds = 86400
    max_candidates_per_market = 5

    def __init__(
        self,
        config: MatchingCfg,
        clock: Clock | None = None,
    ) -> None:
        self.config = config
        self.clock = clock or SystemClock()
        self.manual_mappings = self._load_manual_mappings(
            config.manual_mappings_file
        )
        self.source_pairs = self._load_source_pairs(
            config.source_equivalence_file
        )
        self.last_stats: dict[str, int] = {}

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
    ) -> tuple[bool, bool, float | None]:
        right = polymarket.effective_close
        lefts = [t for t in (kalshi.effective_close, kalshi.close_time) if t]

        if not lefts or not right:
            # Unknown expiry can never be auto-approved.
            return False, True, None

        delta = min(abs((left - right).total_seconds()) for left in lefts)
        approved = delta <= self.config.max_expiry_delta_seconds
        review = delta <= self.config.review_expiry_delta_seconds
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
    ) -> MatchDecision:
        if kalshi.venue is not Venue.KALSHI:
            raise ValueError("First market must be Kalshi")

        if polymarket.venue is not Venue.POLYMARKET:
            raise ValueError("Second market must be Polymarket")

        manual = self._manual_decision(kalshi, polymarket)

        if manual:
            return manual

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

        expiry_approved, expiry_review, expiry_delta = self._expiry_check(
            kalshi, polymarket
        )
        evidence["expiry_delta_seconds"] = expiry_delta

        if expiry_delta is None:
            review.append("Expiry time missing on one venue")
        elif expiry_approved:
            reasons.append(
                f"Expiry within {int(expiry_delta)}s "
                f"(limit {self.config.max_expiry_delta_seconds}s)"
            )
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

    def match_all(
        self,
        kalshi_markets: list[NormalizedMarket],
        polymarket_markets: list[NormalizedMarket],
    ) -> list[MatchDecision]:
        """Compare only plausible pairs: close times near each other and
        shared title tokens. Manually mapped pairs are always compared."""
        parsed_poly = {m.market_id: parse_title(m.title) for m in polymarket_markets}
        poly_by_id = {m.market_id: m for m in polymarket_markets}

        timed = sorted(
            (m.effective_close.timestamp(), m.market_id)
            for m in polymarket_markets
            if m.effective_close
        )
        times = [t for t, _ in timed]
        untimed = [m.market_id for m in polymarket_markets if not m.effective_close]
        window = max(
            self.candidate_window_seconds, self.config.review_expiry_delta_seconds
        )

        manual_by_kalshi: dict[str, list[str]] = {}
        for k_id, p_id in self.manual_mappings:
            manual_by_kalshi.setdefault(k_id, []).append(p_id)

        decisions: list[MatchDecision] = []
        compared = 0

        for kalshi in kalshi_markets:
            left = parse_title(kalshi.title)
            candidate_ids: list[str] = list(untimed)
            close = kalshi.effective_close or kalshi.close_time
            if close:
                ts = close.timestamp()
                lo = bisect.bisect_left(times, ts - window)
                hi = bisect.bisect_right(times, ts + window)
                candidate_ids.extend(pid for _, pid in timed[lo:hi])
            else:
                candidate_ids.extend(pid for _, pid in timed)

            manual_ids = set(manual_by_kalshi.get(kalshi.market_id, []))
            candidates: list[MatchDecision] = []

            for p_id in dict.fromkeys(candidate_ids):
                right = parsed_poly[p_id]
                if p_id not in manual_ids and (
                    _jaccard(left.tokens, right.tokens) < self.prefilter_jaccard
                    and not (left.asset and left.asset == right.asset)
                ):
                    continue
                compared += 1
                candidates.append(
                    self.compare(kalshi, poly_by_id[p_id], (left, right))
                )

            for p_id in manual_ids - set(candidate_ids):
                if p_id in poly_by_id:
                    compared += 1
                    candidates.append(self.compare(kalshi, poly_by_id[p_id]))

            candidates.sort(
                key=lambda d: (d.status is MatchStatus.APPROVED, d.confidence),
                reverse=True,
            )
            decisions.extend(candidates[: self.max_candidates_per_market])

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
            "approved": sum(d.status is MatchStatus.APPROVED for d in decisions),
            "review": sum(d.status is MatchStatus.REVIEW for d in decisions),
            "rejected": sum(d.status is MatchStatus.REJECTED for d in decisions),
        }
        return decisions
