from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime
from decimal import Decimal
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
    "a",
    "an",
    "and",
    "at",
    "be",
    "before",
    "by",
    "for",
    "from",
    "in",
    "is",
    "it",
    "of",
    "on",
    "or",
    "the",
    "to",
    "will",
    "with",
}


def _normalise_text(value: str | None) -> str:
    text = (value or "").casefold()
    text = re.sub(r"[^a-z0-9.$%]+", " ", text)
    words = [word for word in text.split() if word not in _STOP_WORDS]
    return " ".join(words)


def _similarity(left: str | None, right: str | None) -> Decimal:
    a = _normalise_text(left)
    b = _normalise_text(right)

    if not a or not b:
        return D(0)

    sequence = D(str(SequenceMatcher(None, a, b).ratio()))
    left_tokens = set(a.split())
    right_tokens = set(b.split())
    union = left_tokens | right_tokens
    jaccard = D(len(left_tokens & right_tokens)) / D(len(union)) if union else D(0)

    return (sequence + jaccard) / D(2)


def _source_host(value: str | None) -> str:
    text = (value or "").casefold()
    text = re.sub(r"^https?://", "", text)
    return text.split("/")[0].replace("www.", "")


def _match_id(kalshi_id: str, polymarket_id: str) -> str:
    raw = f"{kalshi_id}|{polymarket_id}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:24]


class MarketMatcher:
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

        for item in data.get("mappings", []):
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
        pairs = data.get("pairs", [])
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

        return MatchDecision(
            match_id=_match_id(kalshi.market_id, polymarket.market_id),
            kalshi_market_id=kalshi.market_id,
            polymarket_market_id=polymarket.market_id,
            status=MatchStatus.APPROVED if approved else MatchStatus.REJECTED,
            confidence=D(mapping.get("confidence", "1.00" if approved else "0")),
            method="manual",
            reasons=[str(mapping.get("note") or "Manual mapping")],
            evidence={"mapping": mapping},
            created_at=self.clock.now(),
        )

    def _expiry_check(
        self,
        kalshi: NormalizedMarket,
        polymarket: NormalizedMarket,
    ) -> tuple[bool, bool, float | None]:
        left = kalshi.effective_close
        right = polymarket.effective_close

        if not left or not right:
            return False, True, None

        delta = abs((left - right).total_seconds())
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
            and polymarket.strike_type not in meaningful
        ):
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

    def compare(
        self,
        kalshi: NormalizedMarket,
        polymarket: NormalizedMarket,
    ) -> MatchDecision:
        if kalshi.venue is not Venue.KALSHI:
            raise ValueError("First market must be Kalshi")

        if polymarket.venue is not Venue.POLYMARKET:
            raise ValueError("Second market must be Polymarket")

        manual = self._manual_decision(kalshi, polymarket)

        if manual:
            return manual

        reasons: list[str] = []
        evidence: dict[str, Any] = {}

        title_score = _similarity(kalshi.title, polymarket.title)
        evidence["title_similarity"] = str(title_score)

        expiry_approved, expiry_review, expiry_delta = self._expiry_check(
            kalshi,
            polymarket,
        )
        evidence["expiry_delta_seconds"] = expiry_delta

        strike_ok, strike_reason = self._strike_check(kalshi, polymarket)
        evidence["strike_check"] = strike_reason

        source_ok, source_penalty, source_reason = self._source_check(
            kalshi,
            polymarket,
        )
        evidence["source_check"] = source_reason

        confidence = title_score

        if expiry_approved:
            confidence += D("0.10")
        elif expiry_review:
            confidence -= D("0.05")
            reasons.append("Expiry times require review")
        else:
            confidence -= D("0.30")
            reasons.append("Expiry times differ too much")

        if strike_ok:
            confidence += D("0.05")
        else:
            confidence -= D("0.35")
            reasons.append(strike_reason)

        if source_ok:
            confidence -= source_penalty
        else:
            confidence -= D("0.30")
            reasons.append(source_reason)

        confidence = max(D(0), min(D(1), confidence))

        hard_reject = (
            not strike_ok
            or not expiry_review
            or (
                self.config.require_same_resolution_source
                and not source_ok
            )
        )

        if hard_reject:
            status = MatchStatus.REJECTED
        elif (
            confidence >= self.config.min_auto_confidence
            and expiry_approved
        ):
            status = MatchStatus.APPROVED
            reasons.append("Passed automatic equivalence checks")
        elif title_score >= self.config.title_similarity_review_threshold:
            status = MatchStatus.REVIEW
            reasons.append("Title similarity is high but manual review is required")
        else:
            status = MatchStatus.REJECTED
            reasons.append("Similarity is below the matching threshold")

        return MatchDecision(
            match_id=_match_id(kalshi.market_id, polymarket.market_id),
            kalshi_market_id=kalshi.market_id,
            polymarket_market_id=polymarket.market_id,
            status=status,
            confidence=confidence,
            method="automatic",
            reasons=reasons,
            evidence=evidence,
            created_at=self.clock.now(),
        )

    def match_all(
        self,
        kalshi_markets: list[NormalizedMarket],
        polymarket_markets: list[NormalizedMarket],
    ) -> list[MatchDecision]:
        decisions: list[MatchDecision] = []

        for kalshi in kalshi_markets:
            candidates: list[MatchDecision] = []

            for polymarket in polymarket_markets:
                quick_score = _similarity(kalshi.title, polymarket.title)

                manual_exists = (
                    kalshi.market_id,
                    polymarket.market_id,
                ) in self.manual_mappings

                if quick_score < D("0.35") and not manual_exists:
                    continue

                candidates.append(self.compare(kalshi, polymarket))

            candidates.sort(
                key=lambda decision: decision.confidence,
                reverse=True,
            )

            decisions.extend(candidates[:5])

        decisions.sort(
            key=lambda decision: (
                decision.status is MatchStatus.APPROVED,
                decision.confidence,
            ),
            reverse=True,
        )

        return decisions