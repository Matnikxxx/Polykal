from __future__ import annotations

import argparse
import asyncio

from polykal.config.settings import load_settings
from polykal.core.logging_setup import setup_logging
from polykal.scanner import Scanner, install_signal_handlers


async def main() -> None:
    parser = argparse.ArgumentParser(description="PolyKal paper arbitrage scanner")
    parser.add_argument("--config", default=None, help="YAML configuration path")
    parser.add_argument("--once", action="store_true", help="Run one scan and exit")
    args = parser.parse_args()

    settings = load_settings(args.config)
    setup_logging(settings.runtime.log_level, settings.runtime.log_dir)
    scanner = Scanner(settings)
    install_signal_handlers(scanner)
    await scanner.run(once=args.once)


if __name__ == "__main__":
    asyncio.run(main())