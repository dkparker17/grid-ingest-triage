import argparse
import logging
import sys
from datetime import UTC, datetime, timedelta

import anthropic
import httpx
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from grid_ingest.chaos import KINDS, SURVIVABLE, ChaosTransport
from grid_ingest.config import settings
from grid_ingest.db import engine
from grid_ingest.eia import EiaError
from grid_ingest.ingest import run_ingest
from grid_ingest.models import Error
from grid_ingest.triage import triage_open_errors

LOOKBACK = timedelta(hours=48)  # reload recent hours to catch EIA's revisions


def _utc_day(value: str) -> datetime:
    return datetime.strptime(value, "%Y-%m-%d").replace(tzinfo=UTC)


def main() -> int:
    parser = argparse.ArgumentParser(prog="grid_ingest")
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="load one UTC day and the 48 hours before it")
    run.add_argument("--date", required=True, type=_utc_day, metavar="YYYY-MM-DD")
    run.add_argument(
        "--chaos",
        nargs="*",
        choices=KINDS,
        metavar="KIND",
        help=f"inject failures: {', '.join(KINDS)} (default: all but expired_key)",
    )
    args = parser.parse_args()

    this_hour = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
    start, end = args.date - LOOKBACK, min(args.date + timedelta(days=1), this_hour)
    if args.date >= this_hour:
        parser.error("--date has no data yet")

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    # httpx logs full URLs at INFO, which would print the EIA key. httpx2 is Claude's client.
    for name in ("httpx", "httpx2"):
        logging.getLogger(name).setLevel(logging.WARNING)

    api_key = settings.eia_api_key.get_secret_value()
    if not api_key:
        print("EIA_API_KEY is not set. Add it to .env.", file=sys.stderr)
        return 2

    chaos = args.chaos is not None
    transport = ChaosTransport(args.chaos or SURVIVABLE) if chaos else None
    with Session(engine) as session, httpx.Client(timeout=10, transport=transport) as http:
        try:
            result = run_ingest(session, http, api_key, start, end, chaos=chaos)
        except EiaError as exc:
            print(f"Run failed: {exc}", file=sys.stderr)
            return 1
        claude_key = settings.anthropic_api_key.get_secret_value()
        claude = anthropic.Anthropic(api_key=claude_key, timeout=60) if claude_key else None
        triage_open_errors(session, result, claude)

        print(f"Run {result.id} {result.status}: {result.rows_upserted} rows new or changed")
        found = session.execute(
            select(Error.error_type, func.count())
            .where(Error.run_id == result.id)
            .group_by(Error.error_type)
            .order_by(Error.error_type)
        )
        for error_type, count in found:
            print(f"  {error_type}: {count}")
        print(
            f"Claude: {result.triage_calls} calls, {result.triage_input_tokens} tokens in, "
            f"{result.triage_output_tokens} tokens out"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
