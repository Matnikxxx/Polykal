from __future__ import annotations

import asyncio
import logging
import signal
from contextlib import suppress
from pathlib import Path

from .arbitrage.engine import ArbitrageEngine
from .config.settings import Settings
from .connectors.kalshi import KalshiConnector
from .connectors.polymarket import PolymarketConnector
from .core.guard import PAPER_BANNER, assert_paper_only
from .core.models import MatchStatus, Side, Venue
from .database.db import Database
from .database.repository import Repository
from .discovery.service import DiscoveryService
from .execution.paper import PaperExecutor
from .matching.matcher import MarketMatcher
from .monitoring.health import HealthMonitor
from .orderbooks.book import normalise_book
from .portfolio.accounting import PortfolioAccounting
from .risk.engine import RiskEngine

log = logging.getLogger(__name__)


class Scanner:
    def __init__(self, settings: Settings) -> None:
        assert_paper_only(settings.mode)

        self.settings = settings
        self.stop_requested = asyncio.Event()

        self.kalshi = KalshiConnector(
            settings.connectors.kalshi
        )
        self.polymarket = PolymarketConnector(
            settings.connectors.polymarket
        )
        self.connectors = [
            self.kalshi,
            self.polymarket,
        ]

        self.database = Database(settings.database.path)
        self.repository = Repository(
            self.database,
            settings.capital.starting_capital,
        )

        self.discovery = DiscoveryService(
            settings,
            self.connectors,
        )
        self.matcher = MarketMatcher(settings.matching)
        self.arbitrage = ArbitrageEngine(settings)
        self.risk = RiskEngine(
            settings,
            self.repository,
        )
        self.executor = PaperExecutor(settings)
        self.portfolio = PortfolioAccounting(
            self.repository
        )
        self.health = HealthMonitor()
        self.book_semaphore = asyncio.Semaphore(
            settings.runtime.max_concurrent_book_fetches
        )

    def request_stop(self) -> None:
        self.stop_requested.set()

    async def _book(
        self,
        connector,
        market,
        side: Side,
    ):
        async with self.book_semaphore:
            book = await connector.get_order_book(
                market,
                side,
            )
            return normalise_book(
                book,
                self.settings.arbitrage.depth_levels,
            )

    async def _fetch_books(
        self,
        kalshi_market,
        polymarket_market,
    ):
        requests = [
            self._book(
                self.kalshi,
                kalshi_market,
                Side.YES,
            ),
            self._book(
                self.kalshi,
                kalshi_market,
                Side.NO,
            ),
            self._book(
                self.polymarket,
                polymarket_market,
                Side.YES,
            ),
            self._book(
                self.polymarket,
                polymarket_market,
                Side.NO,
            ),
        ]

        results = await asyncio.gather(
            *requests,
            return_exceptions=True,
        )

        keys = [
            (Venue.KALSHI, Side.YES),
            (Venue.KALSHI, Side.NO),
            (Venue.POLYMARKET, Side.YES),
            (Venue.POLYMARKET, Side.NO),
        ]

        books = {}

        for key, result in zip(keys, results):
            if isinstance(result, Exception):
                log.warning(
                    "Book fetch failed for %s %s: %s",
                    key[0].value,
                    key[1].value,
                    result,
                )
                continue

            books[key] = result

        return books

    async def scan_once(self) -> None:
        scan_id = self.repository.start_scan()
        opportunity_count = 0
        approved_match_count = 0
        kalshi_count = 0
        polymarket_count = 0
        scan_errors: list[str] = []

        try:
            discovery = await self.discovery.discover()

            kalshi_markets = discovery.by_venue.get(
                Venue.KALSHI,
                [],
            )
            polymarket_markets = discovery.by_venue.get(
                Venue.POLYMARKET,
                [],
            )

            kalshi_count = len(kalshi_markets)
            polymarket_count = len(polymarket_markets)

            for market in discovery.markets:
                self.repository.upsert_market(market)

            for venue, error in discovery.errors.items():
                scan_errors.append(
                    f"{venue.value}: {error}"
                )
                self.health.failure(
                    f"{venue.value}_discovery",
                    error,
                )
                self.repository.system_event(
                    "ERROR",
                    f"{venue.value}_discovery",
                    error,
                )

            for venue in Venue:
                if venue not in discovery.errors:
                    self.health.success(
                        f"{venue.value}_discovery",
                        "Discovery completed",
                        market_count=len(
                            discovery.by_venue.get(venue, [])
                        ),
                    )

            decisions = self.matcher.match_all(
                kalshi_markets,
                polymarket_markets,
            )

            kalshi_index = {
                market.market_id: market
                for market in kalshi_markets
            }
            polymarket_index = {
                market.market_id: market
                for market in polymarket_markets
            }

            for decision in decisions:
                self.repository.save_match(decision)

                if decision.status is not MatchStatus.APPROVED:
                    continue

                kalshi_market = kalshi_index.get(
                    decision.kalshi_market_id
                )
                polymarket_market = polymarket_index.get(
                    decision.polymarket_market_id
                )

                if not kalshi_market or not polymarket_market:
                    continue

                approved_match_count += 1

                books = await self._fetch_books(
                    kalshi_market,
                    polymarket_market,
                )

                opportunities = self.arbitrage.evaluate(
                    decision,
                    kalshi_market,
                    polymarket_market,
                    books,
                )

                for opportunity in opportunities:
                    opportunity.scan_id = scan_id
                    opportunity_count += 1
                    self.repository.save_opportunity(
                        opportunity,
                        scan_id,
                    )

                    if not opportunity.qualified:
                        continue

                    risk_decision = self.risk.evaluate(
                        opportunity
                    )

                    if not risk_decision.approved:
                        log.info(
                            "Risk rejected %s: %s",
                            opportunity.opportunity_id,
                            risk_decision.reason,
                        )
                        continue

                    trade = await self.executor.execute(
                        opportunity,
                        risk_decision.approved_qty,
                    )
                    self.portfolio.record(
                        opportunity,
                        trade,
                    )

                    log.info(
                        "Paper trade %s: status=%s hedged=%d unhedged=%d",
                        trade.trade_id,
                        trade.status,
                        trade.hedged_qty,
                        trade.unhedged_qty,
                    )

            status = (
                "partial"
                if discovery.errors
                else "complete"
            )

            self.repository.finish_scan(
                scan_id,
                status=status,
                kalshi_count=kalshi_count,
                polymarket_count=polymarket_count,
                approved_matches=approved_match_count,
                opportunities=opportunity_count,
                error=(
                    "; ".join(scan_errors)
                    if scan_errors
                    else None
                ),
            )

            log.info(
                "Scan %d finished: status=%s markets=%d/%d "
                "approved_matches=%d opportunities=%d",
                scan_id,
                status,
                kalshi_count,
                polymarket_count,
                approved_match_count,
                opportunity_count,
            )

        except Exception as exc:
            log.exception("Scan %d failed", scan_id)

            self.repository.finish_scan(
                scan_id,
                status="failed",
                kalshi_count=kalshi_count,
                polymarket_count=polymarket_count,
                approved_matches=approved_match_count,
                opportunities=opportunity_count,
                error=str(exc),
            )

            self.repository.system_event(
                "ERROR",
                "scanner",
                str(exc),
            )

    async def run(self, once: bool = False) -> None:
        stop_file = Path(
            self.settings.runtime.stop_file
        )
        stop_file.parent.mkdir(
            parents=True,
            exist_ok=True,
        )

        if stop_file.exists():
            stop_file.unlink()

        print("=" * len(PAPER_BANNER))
        print(PAPER_BANNER)
        print("=" * len(PAPER_BANNER))

        self.repository.system_event(
            "INFO",
            "scanner",
            "Scanner started",
            {"paper_only": True},
        )

        try:
            while not self.stop_requested.is_set():
                if stop_file.exists():
                    log.info(
                        "Safe-stop file detected: %s",
                        stop_file,
                    )
                    break

                await self.scan_once()

                if once:
                    break

                try:
                    await asyncio.wait_for(
                        self.stop_requested.wait(),
                        timeout=(
                            self.settings.runtime
                            .scan_interval_seconds
                        ),
                    )
                except asyncio.TimeoutError:
                    pass

        finally:
            await asyncio.gather(
                *(
                    connector.close()
                    for connector in self.connectors
                ),
                return_exceptions=True,
            )

            self.repository.system_event(
                "INFO",
                "scanner",
                "Scanner stopped safely",
            )
            log.info("Scanner stopped safely")


def install_signal_handlers(scanner: Scanner) -> None:
    loop = asyncio.get_running_loop()

    for signal_name in (
        signal.SIGINT,
        signal.SIGTERM,
    ):
        with suppress(
            NotImplementedError,
            RuntimeError,
        ):
            loop.add_signal_handler(
                signal_name,
                scanner.request_stop,
            )