import asyncio
import logging

from polykal.config.settings import load_settings
from polykal.connectors.kalshi import KalshiConnector
from polykal.connectors.polymarket import PolymarketConnector

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")


async def main() -> None:
    s = load_settings()
    for conn in (PolymarketConnector(s.connectors.polymarket), KalshiConnector(s.connectors.kalshi)):
        markets = []
        try:
            async for m in conn.list_markets():
                markets.append(m)
        except Exception as exc:
            print(f"{conn.venue.value}: FAILED -> {exc}")
        finally:
            await conn.close()
        print(f"\n{conn.venue.value}: {len(markets)} usable markets")
        for m in markets[:5]:
            print(f"  {m.effective_close}  {m.title[:80]}")


asyncio.run(main())