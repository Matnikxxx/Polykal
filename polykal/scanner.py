from __future__ import annotations

import asyncio
import logging
import signal
import time
import zlib
from decimal import Decimal
from contextlib import suppress
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .arbitrage.engine import ArbitrageEngine
from .config.settings import Settings
from .connectors.base import MarketDataConnector
from .connectors.kalshi import KalshiConnector
from .connectors.polymarket import PolymarketConnector
from .core.clock import Clock, SystemClock, parse_ts
from .core.errors import ConnectorError
from .core.guard import PAPER_BANNER, assert_paper_only
from .core.logging_setup import log_event
from .core.models import MatchStatus, NormalizedMarket, OrderBook, Side, Venue
from .database.db import Database
from .database.repository import Repository
from .discovery.service import DiscoveryService
from .execution.maker import MakerDesk, poly_leg
from .execution.paper import DuplicateExecution, PaperExecutor
from .execution.recovery import RecoveryManager
from .matching.matcher import MarketMatcher
from .monitoring.health import HealthMonitor
from .orderbooks.book import normalise_book, validate_book
from .portfolio.accounting import PortfolioAccounting
from .risk.engine import RiskEngine

log = logging.getLogger(__name__)

BookKey = tuple[Venue, str, Side]


class StopRequested(Exception):
    pass


class Scanner:
    def __init__(
        self,
        settings: Settings,
        connectors: list[MarketDataConnector] | None = None,
        session_id: str | None = None,
        clock: Clock | None = None,
        sleep=None,
    ) -> None:
        assert_paper_only(settings.mode)

        self.settings = settings
        self.session_id = session_id
        self.clock = clock or SystemClock()
        self.stop_requested = asyncio.Event()

        if connectors is None:
            window = settings.universe.max_time_to_expiry_hours
            sports = settings.universe.include_sports
            connectors = [
                KalshiConnector(
                    settings.connectors.kalshi, window_hours=window, include_sports=sports
                ),
                PolymarketConnector(
                    settings.connectors.polymarket, window_hours=window, include_sports=sports
                ),
            ]
        self.connectors = connectors
        self.by_venue = {c.venue: c for c in connectors}
        self.kalshi = self.by_venue.get(Venue.KALSHI)
        self.polymarket = self.by_venue.get(Venue.POLYMARKET)

        self.database = Database(settings.database.path)
        self.repository = Repository(self.database, settings.capital.starting_capital)

        self.discovery = DiscoveryService(settings, self.connectors, self.clock)
        self.matcher = MarketMatcher(settings.matching, self.clock, settings.sports)
        self.arbitrage = ArbitrageEngine(settings, self.clock)
        self.risk = RiskEngine(settings, self.repository, self.clock)
        self.executor = PaperExecutor(settings, self.clock, sleep=sleep)
        self.recovery = RecoveryManager(settings, self.executor)
        self.maker = MakerDesk(settings, self.arbitrage, self.clock) if settings.maker.enabled else None
        self.portfolio = PortfolioAccounting(self.repository, settings, self.clock)
        self.health = HealthMonitor(self.clock)
        self.book_semaphore = asyncio.Semaphore(settings.runtime.max_concurrent_book_fetches)
        self.markets: dict[tuple[Venue, str], NormalizedMarket] = {}
        self.last_scan: dict[str, Any] = {}
        self._universe: dict[str, Any] | None = None
        self._discovered_at = None
        self._match_state: dict[str, tuple] = {}  # last saved status per match_id
        self._pair_edge: dict[str, Decimal] = {}  # best net edge last time each pair was priced
        self._no_edge_books: dict[str, tuple] = {}  # match_id -> book signatures with no edge
        self._scan_no = 0
        self._refresh_task: asyncio.Task | None = None
        self._scan_id: int | None = None  # current scan; the fast up/down loop files under it
        self._fast_updown = False  # True while _updown_loop prices the up/down pairs

    # ----- control ------------------------------------------------------

    def request_stop(self) -> None:
        self.stop_requested.set()

    def _check_stop(self) -> None:
        if self.stop_requested.is_set():
            raise StopRequested()

    # ----- order books --------------------------------------------------

    def _market_for(self, venue: Venue, market_id: str, token: str | None, side: Side) -> NormalizedMarket:
        known = self.markets.get((venue, market_id))
        if known is not None:
            return known
        return NormalizedMarket(
            venue=venue,
            market_id=market_id,
            title=market_id,
            yes_token=token if side is Side.YES else None,
            no_token=token if side is Side.NO else None,
            fetched_at=self.clock.now(),
        )

    async def fetch_book(
        self,
        venue: Venue,
        market_id: str,
        side: Side,
        token: str | None = None,
    ) -> OrderBook | None:
        connector = self.by_venue.get(venue)
        if connector is None:
            return None
        market = self._market_for(venue, market_id, token, side)
        component = f"{venue.value}_books"
        started = time.monotonic()
        try:
            async with self.book_semaphore:
                book = await connector.get_order_book(market, side)
        except Exception as exc:
            if isinstance(exc, ConnectorError) and exc.status == 404:
                # The market's book is gone (closed, awaiting settlement): not a
                # venue outage, so it must not trip the venue-failure gate.
                log.debug("No order book for %s %s %s", venue.value, market_id, side.value)
                return None
            self.health.failure(component, str(exc))
            log_event(
                log, logging.WARNING,
                f"Book fetch failed {venue.value} {market_id} {side.value}: {exc}",
                component="orderbooks", venue=venue.value, market_id=market_id,
            )
            return None
        book = normalise_book(book, self.settings.arbitrage.depth_levels)
        self.health.success(
            component, "Order book fetched",
            latency_ms=int((time.monotonic() - started) * 1000),
        )
        self.portfolio.mark(venue, market_id, side, book.best_bid.price if book.best_bid else None)
        return book

    async def _fetch_pair_books(
        self,
        kalshi_market: NormalizedMarket,
        polymarket_market: NormalizedMarket,
    ) -> dict[tuple[Venue, Side], OrderBook]:
        keys = [
            (kalshi_market, Side.YES),
            (kalshi_market, Side.NO),
            (polymarket_market, Side.YES),
            (polymarket_market, Side.NO),
        ]
        async def pair_of(market: NormalizedMarket) -> list[OrderBook | None]:
            connector = self.by_venue.get(market.venue)
            both = getattr(connector, "get_order_books", None)
            if both is None:
                return list(await asyncio.gather(
                    *(self.fetch_book(market.venue, market.market_id, side)
                      for side in (Side.YES, Side.NO))
                ))
            # One request yields both sides (NO asks = 1 - YES bids).
            component = f"{market.venue.value}_books"
            try:
                async with self.book_semaphore:
                    pair = await both(market)
            except Exception as exc:
                self.health.failure(component, str(exc))
                log_event(
                    log, logging.WARNING,
                    f"Book fetch failed {market.venue.value} {market.market_id}: {exc}",
                    component="orderbooks", venue=market.venue.value,
                    market_id=market.market_id,
                )
                return [None, None]
            self.health.success(component, "Order book fetched")
            out: list[OrderBook | None] = []
            for side in (Side.YES, Side.NO):
                book = normalise_book(pair[side], self.settings.arbitrage.depth_levels)
                self.portfolio.mark(
                    market.venue, market.market_id, side,
                    book.best_bid.price if book.best_bid else None,
                )
                out.append(book)
            return out

        kalshi_books, poly_books = await asyncio.gather(
            pair_of(kalshi_market), pair_of(polymarket_market)
        )
        results = [*kalshi_books, *poly_books]
        now = self.clock.now()
        books: dict[tuple[Venue, Side], OrderBook] = {}
        for (market, side), book in zip(keys, results):
            if book is None:
                continue
            problem = validate_book(book, now, self.settings.risk.max_book_age_seconds)
            if problem and not book.asks:
                continue
            books[(market.venue, side)] = book
        return books

    # ----- open positions: marks, recovery, settlement -------------------

    async def manage_positions(self) -> dict[str, int]:
        summary = {"checked": 0, "recovered": 0, "settled": 0, "awaiting_settlement": 0}
        now = self.clock.now()

        for position in self.repository.active_positions():
            self._check_stop()
            position_id = position["position_id"]
            state = self.portfolio.load_state(position_id)
            if state is None:
                continue  # legacy position without leg records
            summary["checked"] += 1
            tokens = {leg.leg: leg.token for leg in (state.a, state.b)}

            closes = [leg.close_time for leg in (state.a, state.b) if leg.close_time]
            if closes and all(c <= now for c in closes):
                results: dict[str, str] = {}
                for leg in (state.a, state.b):
                    connector = self.by_venue.get(leg.venue)
                    try:
                        result = await connector.get_market_result(leg.market_id) if connector else None
                    except Exception as exc:
                        self.health.failure(f"{leg.venue.value}_settlement", str(exc))
                        result = None
                    if result:
                        results[leg.leg] = result
                if len(results) == 2:
                    self.portfolio.settle(position_id, results)
                    summary["settled"] += 1
                else:
                    summary["awaiting_settlement"] += 1
                continue

            for leg in (state.a, state.b):
                if leg.qty > 0:
                    await self.fetch_book(leg.venue, leg.market_id, leg.side, tokens[leg.leg])

            if state.unhedged_qty == 0:
                continue

            deadline = parse_ts(position.get("recovery_deadline"))
            force = deadline is None or now >= deadline

            async def _books(venue, market_id, side, _tokens=tokens, _state=state):
                leg = _state.a if _state.a.market_id == market_id else _state.b
                return await self.fetch_book(venue, market_id, side, _tokens[leg.leg])

            steps = await self.recovery.recover(state, _books, force=force, immediate=False)
            self.portfolio.apply_recovery(state, steps)
            summary["recovered"] += int(state.unhedged_qty == 0)

        return summary

    # ----- scanning -----------------------------------------------------

    def _discovery_due(self) -> bool:
        if self._universe is None or self._discovered_at is None:
            return True
        age = (self.clock.now() - self._discovered_at).total_seconds()
        return age >= self.settings.runtime.discovery_interval_seconds

    async def _refresh_universe(self, discovery_stats, scan_errors) -> None:
        """Slow path: page every market, match, and cache the approved pairs."""
        discovery = await self.discovery.discover()
        self._check_stop()
        kalshi_markets = discovery.by_venue.get(Venue.KALSHI, [])
        polymarket_markets = discovery.by_venue.get(Venue.POLYMARKET, [])

        errors: list[str] = []
        for venue in Venue:
            component = f"{venue.value}_discovery"
            if venue in discovery.errors:
                error = discovery.errors[venue]
                errors.append(f"{venue.value}: {error}")
                self.health.failure(component, error)
                self.repository.system_event("ERROR", component, error)
            else:
                self.health.success(
                    component, "Discovery complete",
                    market_count=len(discovery.by_venue.get(venue, [])),
                )

        if errors and self._universe is not None:
            # A failed venue read would empty the pair list: keep the last good one.
            log.warning("Discovery failed (%s); keeping the previous match list", "; ".join(errors))
            self._universe["errors"] = errors
            self._discovered_at = self.clock.now()
            return
        self.markets = {(m.venue, m.market_id): m for m in discovery.markets}

        decisions = await asyncio.to_thread(
            self.matcher.match_all, kalshi_markets, polymarket_markets
        )
        self._check_stop()
        # Persist only markets that take part in a match: the full universe
        # (~150k markets) would bloat the saved state.
        # Refreshes run every few seconds: write and log only what changed.
        state = {
            d.match_id: (d.status, d.polarity, str(d.confidence), tuple(d.reasons))
            for d in decisions
        }
        changed = [d for d in decisions if self._match_state.get(d.match_id) != state[d.match_id]]
        self._match_state = state
        matched = {
            key
            for d in changed if d.status is not MatchStatus.REJECTED
            for key in ((Venue.KALSHI, d.kalshi_market_id),
                        (Venue.POLYMARKET, d.polymarket_market_id))
        }
        self.repository.upsert_markets([self.markets[k] for k in matched if k in self.markets])
        self.repository.save_matches(changed)
        for decision in changed:
            if decision.status is not MatchStatus.REJECTED:
                log_event(
                    log, logging.INFO,
                    f"Match {decision.status.value}: {decision.kalshi_market_id} ~ "
                    f"{decision.polymarket_market_id} ({decision.confidence:.2f})",
                    component="matching",
                    match_id=decision.match_id,
                    reasons=decision.reasons,
                )
        pairs = []
        for d in decisions:
            if d.status is not MatchStatus.APPROVED:
                continue
            k = self.markets.get((Venue.KALSHI, d.kalshi_market_id))
            p = self.markets.get((Venue.POLYMARKET, d.polymarket_market_id))
            if k and p:
                pairs.append((d, k, p))
        self._universe = {
            "kalshi": len(kalshi_markets),
            "polymarket": len(polymarket_markets),
            "review": sum(d.status is MatchStatus.REVIEW for d in decisions),
            "pairs": pairs,
            "complete": discovery.complete,
            "errors": errors,
            "stats": {**discovery.stats, "matching": self.matcher.last_stats},
        }
        self._discovered_at = self.clock.now()

    async def _background_refresh(self) -> None:
        try:
            await self._refresh_universe({}, [])
        except (StopRequested, asyncio.CancelledError):
            pass
        except Exception as exc:
            log.exception("Background discovery failed")
            self.repository.system_event("ERROR", "discovery", str(exc))
            self._discovered_at = self.clock.now()  # retry after the normal interval

    async def scan_once(self) -> dict[str, Any]:
        scan_id = self.repository.start_scan(self.session_id)
        self._scan_id = scan_id
        started = time.monotonic()
        self.portfolio.reset_mark_cache()  # pick up positions changed outside this process
        counts = {
            "kalshi": 0, "polymarket": 0, "approved": 0, "review": 0,
            "opportunities": 0, "executable": 0, "executed": 0, "rejected": 0,
        }
        scan_errors: list[str] = []
        discovery_stats: dict[str, Any] = {}
        complete = False
        status = "failed"

        try:
            discovery_stats["positions"] = await self.manage_positions()
            self._check_stop()

            if self._universe is None:
                await self._refresh_universe(discovery_stats, scan_errors)
            elif self._discovery_due() and (
                self._refresh_task is None or self._refresh_task.done()
            ):
                # Discovery + matching take minutes on the full universe; run
                # them in the background and keep pricing the cached pairs.
                self._refresh_task = asyncio.create_task(self._background_refresh())
                discovery_stats["discovery"] = "refreshing in background"
            else:
                discovery_stats["discovery"] = "cached"
            u = self._universe
            counts["kalshi"], counts["polymarket"] = u["kalshi"], u["polymarket"]
            counts["review"] = u["review"]
            discovery_stats.update(u["stats"])
            complete = u["complete"]
            scan_errors.extend(u["errors"])

            pairs = self._open_pairs(u["pairs"])
            if not self.settings.arbitrage.updown_trading:  # not traded: do not price them
                pairs = [x for x in pairs if not x[0].evidence.get("crypto_updown")]
            if self._fast_updown:  # priced every second by _updown_loop instead
                pairs = [x for x in pairs if not x[0].evidence.get("crypto_updown")]
            limit = self.settings.runtime.max_matches_per_scan
            if len(pairs) > limit:
                scan_errors.append(f"Only {limit} of {len(pairs)} approved matches evaluated")
                complete = False
            pairs = pairs[:limit]
            counts["approved"] = len(pairs)
            if self.maker is not None:
                self.maker.cancel_except({d.match_id for d, _, _ in pairs})
            pairs = self._due_pairs(pairs)
            counts["priced"] = len(pairs)
            self._check_stop()
            await self._prefetch(pairs)
            # Pairs are priced concurrently, in chunks: thousands of ready tasks
            # would hold the event loop for seconds and starve the up/down loop
            # (seen live: 4 s from price check to trade). The book semaphore and
            # the per-venue rate limiter cap the request rate.
            chunk = 100
            for i in range(0, len(pairs), chunk):
                await asyncio.gather(
                    *(
                        self._evaluate_match(scan_id, d, k, p, counts)
                        for d, k, p in pairs[i:i + chunk]
                    )
                )

            status = "complete" if complete and not scan_errors else "partial"
            self.repository.set_kv("last_successful_scan", self.clock.now().isoformat())

        except StopRequested:
            status = "stopped"
            scan_errors.append("Stop requested during scan")
        except asyncio.CancelledError:
            status = "cancelled"
            scan_errors.append("Scan cancelled")
            raise
        except Exception as exc:
            log.exception("Scan %d failed", scan_id)
            scan_errors.append(str(exc))
            self.repository.system_event("ERROR", "scanner", str(exc))
        finally:
            discovery_stats["health"] = self.health.snapshot()
            if self.maker is not None:  # running totals for this session
                discovery_stats["maker"] = {**self.maker.counts, "resting": len(self.maker.orders)}
            discovery_stats["seconds"] = round(time.monotonic() - started, 2)
            self.repository.finish_scan(
                scan_id,
                status=status,
                kalshi_count=counts["kalshi"],
                polymarket_count=counts["polymarket"],
                approved_matches=counts["approved"],
                opportunities=counts["opportunities"],
                error="; ".join(scan_errors) or None,
                discovery=discovery_stats,
                review_matches=counts["review"],
                executed=counts["executed"],
                rejected=counts["rejected"],
                complete=complete and status == "complete",
            )
            with suppress(Exception):
                self.portfolio.snapshot(self.session_id)
            self.repository.set_kv("bot_status", f"scan_{status}")

        log_event(
            log, logging.INFO,
            f"Scan {scan_id} {status}: markets={counts['kalshi']}/{counts['polymarket']} "
            f"approved={counts['approved']} review={counts['review']} "
            f"opportunities={counts['opportunities']} executed={counts['executed']}",
            component="scanner", scan_id=scan_id, status=status, **counts,
        )
        self.last_scan = {"scan_id": scan_id, "status": status, **counts}
        return self.last_scan

    def _open_pairs(self, pairs):
        now = self.clock.now()
        return [
            (d, k, p) for d, k, p in pairs
            if not any(t and t <= now for t in (k.effective_close, p.effective_close))
        ]

    async def _prefetch(self, pairs, replace: bool = True) -> None:
        # One request per 100 (Kalshi) / 500 (Polymarket) markets.
        batch = [
            (getattr(self.by_venue.get(venue), "prefetch_order_books", None), ms)
            for venue, ms in (
                (Venue.KALSHI, [k for _, k, _ in pairs]),
                (Venue.POLYMARKET, [p for _, _, p in pairs]),
            )
        ]
        fetched = await asyncio.gather(
            *(fn(ms, replace=replace) for fn, ms in batch if fn is not None and ms),
            return_exceptions=True,
        )
        for result in fetched:
            if isinstance(result, Exception):
                log.warning("Batch book prefetch failed: %s", result)

    async def updown_pass(self) -> dict[str, int]:
        """Price only the crypto up/down pairs (a few dozen): 15-minute windows
        move in seconds, so they get their own loop instead of waiting for the
        full scan of thousands of pairs."""
        counts: dict[str, int] = {"opportunities": 0, "executable": 0, "executed": 0, "rejected": 0}
        if self._universe is None or self._scan_id is None:
            return counts
        pairs = [
            x for x in self._open_pairs(self._universe["pairs"])
            if x[0].evidence.get("crypto_updown")
        ]
        if pairs:
            await self._prefetch(pairs, replace=False)
            await asyncio.gather(
                *(self._evaluate_match(self._scan_id, d, k, p, counts) for d, k, p in pairs)
            )
        counts["pairs"] = len(pairs)
        if counts["executed"]:
            log.info("Up/down pass: %d pairs, %d executed", len(pairs), counts["executed"])
        return counts

    async def _updown_loop(self, interval: float, done: asyncio.Event) -> None:
        window, passes, pairs = time.monotonic(), 0, 0
        while not (self.stop_requested.is_set() or done.is_set()):
            started = time.monotonic()
            if started - window >= 60:
                log.info("Up/down loop: %d passes in %.0f s over %d pairs",
                         passes, started - window, pairs)
                window, passes = started, 0
            try:
                pairs = (await self.updown_pass()).get("pairs", 0)
                passes += 1
            except (StopRequested, asyncio.CancelledError):
                return
            except Exception as exc:
                log.exception("Up/down pass failed")
                self.repository.system_event("ERROR", "updown", str(exc))
            remaining = interval - (time.monotonic() - started)
            try:
                await asyncio.wait_for(done.wait(), timeout=max(0.05, remaining))
            except asyncio.TimeoutError:
                pass

    def _due_pairs(self, pairs):
        """Pairs to price this scan. Pairs within cold_pair_margin of an arb (or
        never priced, or held) every scan; the rest in rotation, each one every
        cold_pair_every_scans scans. Keeps scans fast with thousands of pairs."""
        cfg = self.settings.runtime
        self._scan_no += 1
        if cfg.cold_pair_every_scans <= 1:
            return pairs
        out = []
        for d, k, p in pairs:
            edge = self._pair_edge.get(d.match_id)
            if (
                edge is None or edge >= -cfg.cold_pair_margin
                or self.portfolio.holds(k.venue, k.market_id)
                or self.portfolio.holds(p.venue, p.market_id)
                or (self.maker is not None and d.match_id in self.maker.orders)
                or (zlib.crc32(d.match_id.encode()) + self._scan_no) % cfg.cold_pair_every_scans == 0
            ):
                out.append((d, k, p))
        return out

    async def _evaluate_match(self, scan_id, decision, kalshi_market, poly_market, counts) -> None:
        # Both books byte-identical to the last time this pair showed no edge:
        # the result cannot change, so skip parsing and pricing it again.
        sigs = tuple(
            getattr(self.by_venue.get(m.venue), "book_signature", lambda _m: None)(m)
            for m in (kalshi_market, poly_market)
        )
        known = None not in sigs
        resting = self.maker is not None and decision.match_id in self.maker.orders
        if known and not resting and self._no_edge_books.get(decision.match_id) == sigs:
            counts["unchanged"] = counts.get("unchanged", 0) + 1
            return
        books = await self._fetch_pair_books(kalshi_market, poly_market)
        opportunities = self.arbitrage.evaluate(decision, kalshi_market, poly_market, books)
        # Best edge seen: far-from-arb pairs are re-priced less often (_due_pairs).
        best = max((o.net_edge_pct for o in opportunities), default=Decimal("-1"))
        self._pair_edge[decision.match_id] = best
        held = any(self.portfolio.holds(m.venue, m.market_id) for m in (kalshi_market, poly_market))
        if known and not held and best < self.arbitrage.min_edge(decision):
            self._no_edge_books[decision.match_id] = sigs
        else:
            self._no_edge_books.pop(decision.match_id, None)

        if self.maker is not None:
            # Before the taker check: an ask at our bid means our bid traded.
            taker_live = any(o.qualified for o in opportunities)
            await self._maker_step(
                scan_id, decision, kalshi_market, poly_market, books, counts, taker_live
            )

        for opportunity in opportunities:
            opportunity.scan_id = scan_id
            counts["opportunities"] += 1
            if opportunity.qualified and (why := self._entry_blocked(opportunity)):
                # Held pairs stay "executable" scan after scan: skip the live
                # re-check and do not store them again (it grew the database
                # to 1 GB in a 5-hour session).
                counts["blocked"] = counts.get("blocked", 0) + 1
                log.debug("Skipped %s: %s", opportunity.label, why)
                continue
            if opportunity.qualified or opportunity.net_profit > 0:
                # Thousands of pairs are priced every few seconds; only
                # near-misses (positive edge) and executables are stored.
                self.repository.save_opportunity(opportunity, scan_id)

            if not opportunity.qualified:
                counts["rejected"] += 1
                log_event(
                    log, logging.INFO if opportunity.net_profit > 0 else logging.DEBUG,
                    f"Opportunity rejected {opportunity.label}: "
                    + "; ".join(opportunity.reasons),
                    component="arbitrage",
                    opportunity_id=opportunity.opportunity_id,
                    net_edge_pct=str(opportunity.net_edge_pct),
                )
                continue

            counts["executable"] += 1
            log_event(
                log, logging.INFO,
                f"Arbitrage detected {opportunity.label}: qty={opportunity.qty} "
                f"net={opportunity.net_profit:.4f} edge={opportunity.net_edge_pct:.4f}",
                component="arbitrage",
                opportunity_id=opportunity.opportunity_id,
                match_id=opportunity.match_id,
            )
            # The batch snapshot can be seconds old (seen live: 15-minute crypto
            # moved 15c). Re-read both books live and re-price before trading.
            for venue, market in ((Venue.KALSHI, kalshi_market), (Venue.POLYMARKET, poly_market)):
                discard = getattr(self.by_venue.get(venue), "discard_prefetched", None)
                if discard:
                    discard(market)
            books = await self._fetch_pair_books(kalshi_market, poly_market)
            live = next((
                o for o in self.arbitrage.evaluate(decision, kalshi_market, poly_market, books)
                if o.direction == opportunity.direction and o.qualified
            ), None)
            if live is None:
                counts["rejected"] += 1
                counts["gone_on_recheck"] = counts.get("gone_on_recheck", 0) + 1
                log_event(
                    log, logging.INFO,
                    f"Opportunity gone on live re-check {opportunity.label}",
                    component="arbitrage", opportunity_id=opportunity.opportunity_id,
                )
                continue
            live.scan_id = scan_id
            if live.opportunity_id != opportunity.opportunity_id:
                self.repository.save_opportunity(live, scan_id)
            opportunity = live

            decision_risk = self.risk.evaluate(
                opportunity, reserved=self.maker.reserved() if self.maker else Decimal(0)
            )
            if not decision_risk.approved:
                counts["rejected"] += 1
                continue

            self._check_stop()
            tokens = {
                (opportunity.leg_a.venue, opportunity.leg_a.market_id): opportunity.leg_a.token,
                (opportunity.leg_b.venue, opportunity.leg_b.market_id): opportunity.leg_b.token,
            }

            async def provider(venue, market_id, side):
                return await self.fetch_book(venue, market_id, side, tokens.get((venue, market_id)))

            task = asyncio.ensure_future(
                self.executor.execute(
                    opportunity, decision_risk.approved_qty, books,
                    book_provider=provider, recovery=self.recovery,
                )
            )
            try:
                # Shielded so cancellation cannot cut a trade in half: on
                # cancel the trade finishes, is recorded, then we re-raise.
                trade = await asyncio.shield(task)
            except DuplicateExecution as exc:
                log.warning("%s", exc)
                continue
            except asyncio.CancelledError:
                trade = await task
                self.portfolio.record(opportunity, trade, self.session_id)
                raise
            self.portfolio.record(opportunity, trade, self.session_id)
            counts["executed"] += 1

    async def _run_trade(self, opportunity, qty, books, maker_leg=None):
        """Execute and record one paper trade; cancellation cannot cut it in half."""
        tokens = {
            (opportunity.leg_a.venue, opportunity.leg_a.market_id): opportunity.leg_a.token,
            (opportunity.leg_b.venue, opportunity.leg_b.market_id): opportunity.leg_b.token,
        }

        async def provider(venue, market_id, side):
            return await self.fetch_book(venue, market_id, side, tokens.get((venue, market_id)))

        task = asyncio.ensure_future(self.executor.execute(
            opportunity, qty, books, book_provider=provider, recovery=self.recovery,
            maker_leg=maker_leg,
        ))
        try:
            trade = await asyncio.shield(task)
        except asyncio.CancelledError:
            trade = await task
            self.portfolio.record(opportunity, trade, self.session_id)
            raise
        self.portfolio.record(opportunity, trade, self.session_id)
        return trade

    async def _maker_step(
        self, scan_id, decision, kalshi_market, poly_market, books, counts, taker_live=False
    ) -> None:
        """Fill, re-price or cancel this pair's resting Polymarket bid."""
        desk, mid = self.maker, decision.match_id
        async with desk.lock:  # pairs run concurrently: one cash decision at a time
            order = desk.orders.get(mid)
            if order is not None:
                qty = desk.fill(mid, books.get((Venue.POLYMARKET, order.poly_side)))
                if qty:
                    await self._maker_fill(scan_id, decision, books, counts, order, qty)
                    return
            cand = None if taker_live else desk.candidate(decision, kalshi_market, poly_market, books)
            if cand is None or self._entry_blocked(cand):  # a live taker arb is bought instead
                desk.cancel(mid)
                return
            cash = self.portfolio.valuation()["cash"]
            name = poly_leg(cand.direction, decision.polarity)[0]
            if order is not None and order.direction == cand.direction and order.price == (
                getattr(cand, f"leg_{name}").vwap
            ):
                # Same bid still good: keep its place in the queue if cash still covers it.
                desk.rest(mid, order.opportunity, order.qty, cash - desk.reserved())
                return
            cand.scan_id = scan_id
            risk = self.risk.evaluate(cand, reserved=desk.reserved() - (order.capital if order else 0))
            if not risk.approved:
                desk.cancel(mid)
                return
            if desk.rest(mid, cand, risk.approved_qty, cash - desk.reserved()):
                counts["maker_resting"] = counts.get("maker_resting", 0) + 1

    async def _maker_fill(self, scan_id, decision, books, counts, order, qty) -> None:
        """Book a traded-through bid, capped by what cash and limits allow now."""
        desk = self.maker
        desk.take(decision.match_id)
        opp = desk.fill_opportunity(order, qty)
        allowed = self.risk.evaluate(opp, reserved=desk.reserved())
        qty = min(qty, allowed.approved_qty) if allowed.approved else 0
        if qty <= 0:  # a live bot would have pulled the bid: count it cancelled
            desk.counts["filled"] -= 1
            desk.counts["cancelled"] += 1
            return
        opp = desk.fill_opportunity(order, qty)
        opp.scan_id = scan_id
        self.repository.save_opportunity(opp, scan_id)
        leg, _ = poly_leg(order.direction, decision.polarity)
        log_event(
            log, logging.INFO,
            f"Maker bid filled {opp.label}: qty={qty} price={order.price}",
            component="maker", opportunity_id=opp.opportunity_id, match_id=decision.match_id,
        )
        try:
            await self._run_trade(opp, qty, books, maker_leg=leg)
        except DuplicateExecution as exc:
            log.warning("%s", exc)
            return
        counts["executed"] += 1
        counts["maker_filled"] = counts.get("maker_filled", 0) + 1

    def _entry_blocked(self, opportunity) -> str | None:
        """Cheap reasons not to trade, checked before the live re-check."""
        risk = self.settings.risk
        if self.repository.has_active_position(opportunity.match_id):
            return "position already open on this pair"
        since = self.clock.now() - timedelta(seconds=risk.duplicate_cooldown_seconds)
        if self.repository.duplicate_recent(
            opportunity.match_id, opportunity.direction, since.isoformat()
        ):
            return "pair traded inside the cooldown"
        now = self.clock.now()
        for leg in (opportunity.leg_a, opportunity.leg_b):
            health = self.health.components.get(f"{leg.venue.value}_books")
            if (
                health is not None and not health.healthy and health.last_failure
                and (now - health.last_failure).total_seconds() < risk.venue_failure_cooldown_seconds
            ):
                return f"{leg.venue.value} order books failing: {health.message}"
        return None

    async def run(self, once: bool = False) -> str:
        """Scan until stopped. Returns the reason the loop ended."""
        stop_file = Path(self.settings.runtime.stop_file)
        stop_file.parent.mkdir(parents=True, exist_ok=True)
        if stop_file.exists():
            stop_file.unlink()

        print("=" * len(PAPER_BANNER))
        print(PAPER_BANNER)
        print("=" * len(PAPER_BANNER))

        self.repository.system_event("INFO", "scanner", "Scanner started", {"paper_only": True})
        self.repository.set_kv("bot_status", "running")
        reason = "completed"
        updown_interval = self.settings.runtime.updown_scan_interval_seconds
        updown_task, updown_done = None, asyncio.Event()
        if not once and updown_interval > 0 and self.settings.arbitrage.updown_trading:
            self._fast_updown = True
            updown_task = asyncio.create_task(self._updown_loop(updown_interval, updown_done))

        try:
            while not self.stop_requested.is_set():
                if stop_file.exists():
                    log.info("Safe-stop file detected: %s", stop_file)
                    reason = "stop_file"
                    break

                scan_started = time.monotonic()
                scan = asyncio.create_task(self.scan_once())
                stopper = asyncio.create_task(self.stop_requested.wait())
                done, _ = await asyncio.wait({scan, stopper}, return_when=asyncio.FIRST_COMPLETED)
                if scan not in done:
                    # Give the scan a short grace period to reach a safe point.
                    try:
                        await asyncio.wait_for(
                            asyncio.shield(scan), self.settings.runtime.stop_grace_seconds
                        )
                    except asyncio.TimeoutError:
                        scan.cancel()
                        with suppress(asyncio.CancelledError):
                            await scan
                stopper.cancel()

                if once:
                    break

                # Interval runs start to start: a scan that took longer than the
                # interval is followed immediately by the next one.
                remaining = self.settings.runtime.scan_interval_seconds - (
                    time.monotonic() - scan_started
                )
                try:
                    await asyncio.wait_for(self.stop_requested.wait(), timeout=max(0.0, remaining))
                except asyncio.TimeoutError:
                    pass
        finally:
            self._fast_updown = False
            if updown_task is not None:
                # Let a pass in progress finish its trades before closing connectors.
                updown_done.set()
                try:
                    await asyncio.wait_for(
                        asyncio.shield(updown_task), self.settings.runtime.stop_grace_seconds
                    )
                except asyncio.TimeoutError:
                    updown_task.cancel()
                    with suppress(asyncio.CancelledError):
                        await updown_task
            if self._refresh_task and not self._refresh_task.done():
                self._refresh_task.cancel()
                with suppress(asyncio.CancelledError):
                    await self._refresh_task
            if self.stop_requested.is_set() and reason == "completed":
                reason = "stop_requested"
            await asyncio.gather(
                *(connector.close() for connector in self.connectors),
                return_exceptions=True,
            )
            self.repository.set_kv("bot_status", "stopped")
            self.repository.set_kv("bot_stopped_at", datetime.now(timezone.utc).isoformat())
            self.repository.system_event("INFO", "scanner", "Scanner stopped safely", {"reason": reason})
            log.info("Scanner stopped safely (%s)", reason)
        return reason


def install_signal_handlers(scanner: Scanner) -> None:
    loop = asyncio.get_running_loop()

    for signal_name in (signal.SIGINT, signal.SIGTERM):
        with suppress(NotImplementedError, RuntimeError):
            loop.add_signal_handler(signal_name, scanner.request_stop)
