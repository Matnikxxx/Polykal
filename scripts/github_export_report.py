from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from polykal.reporting import build_report, step_summary_markdown  # noqa: E402

DB_PATH = Path(os.getenv("POLYKAL_DB_PATH", "data/polykal.db"))
REPORT_DIR = Path("reports")


def _risk_limits() -> dict:
    try:
        from polykal.config.settings import load_settings

        settings = load_settings()
    except Exception as exc:  # report must still build with a bad config
        return {"config_error": str(exc)}
    risk = settings.risk.model_dump()
    risk["min_net_edge_pct"] = settings.arbitrage.min_net_edge_pct
    risk["recovery_policy"] = settings.recovery.policy
    risk["starting_capital"] = settings.capital.starting_capital
    return risk


def main() -> None:
    summary = build_report(
        DB_PATH,
        REPORT_DIR,
        run_id=os.getenv("POLYKAL_RUN_ID", "local"),
        run_number=os.getenv("POLYKAL_RUN_NUMBER", "0"),
        repo=os.getenv("POLYKAL_REPO", ""),
        risk_limits=_risk_limits(),
    )
    step_summary = os.getenv("GITHUB_STEP_SUMMARY")
    if step_summary and "metrics" in summary:
        with open(step_summary, "a", encoding="utf-8") as fh:
            fh.write(step_summary_markdown(summary))
    print(f"Dashboard written to {REPORT_DIR / 'index.html'}")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"Dashboard export failed: {exc}", file=sys.stderr)
        sys.exit(1)
