import argparse
import logging
import sys
from datetime import UTC, datetime, timedelta

import httpx
from sqlalchemy.orm import Session

from grid_ingest.chaos import KINDS, SURVIVABLE, ChaosTransport
from grid_ingest.config import settings
from grid_ingest.db import engine
from grid_ingest.eia import EiaError
from grid_ingest.ingest import run_ingest


def _utc_day(value: str) -> datetime:
    return datetime.strptime(value, "%Y-%m-%d").replace(tzinfo=UTC)


def main() -> int:
    parser = argparse.ArgumentParser(prog="grid_ingest")
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="load one UTC day for every region")
    run.add_argument("--date", required=True, type=_utc_day, metavar="YYYY-MM-DD")
    run.add_argument(
        "--chaos",
        nargs="*",
        choices=KINDS,
        metavar="KIND",
        help=f"inject failures: {', '.join(KINDS)} (default: all but expired_key)",
    )
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    # httpx logs full URLs at INFO, which would print the API key.
    logging.getLogger("httpx").setLevel(logging.WARNING)

    api_key = settings.eia_api_key.get_secret_value()
    if not api_key:
        print("EIA_API_KEY is not set. Add it to .env.", file=sys.stderr)
        return 2

    chaos = args.chaos is not None
    transport = ChaosTransport(args.chaos or SURVIVABLE) if chaos else None
    with Session(engine) as session, httpx.Client(timeout=10, transport=transport) as http:
        try:
            result = run_ingest(
                session, http, api_key, args.date, args.date + timedelta(days=1), chaos=chaos
            )
        except EiaError as exc:
            print(f"Run failed: {exc}", file=sys.stderr)
            return 1
        print(f"Run {result.id} {result.status}: {result.rows_upserted} rows new or changed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
