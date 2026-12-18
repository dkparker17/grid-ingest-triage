import argparse
import logging
import sys
from datetime import UTC, date, datetime
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from grid_ingest.chaos import KINDS, SURVIVABLE, ChaosTransport
from grid_ingest.config import settings
from grid_ingest.db import engine
from grid_ingest.eia import EiaError
from grid_ingest.ingest import RunInProgress, start_run
from grid_ingest.models import Error, IngestRun
from grid_ingest.pipeline import choose_window, execute
from grid_ingest.report import build_page


def main() -> int:
    parser = argparse.ArgumentParser(prog="grid_ingest")
    commands = parser.add_subparsers(dest="command", required=True)
    command = commands.add_parser("run", help="load grid data and triage any errors")
    command.add_argument(
        "--date",
        type=date.fromisoformat,
        metavar="YYYY-MM-DD",
        help="load this UTC day and the 48 hours before it (default: all since the last run)",
    )
    command.add_argument(
        "--chaos",
        nargs="*",
        choices=KINDS,
        metavar="KIND",
        help=f"inject failures: {', '.join(KINDS)} (default: all but expired_key)",
    )
    report = commands.add_parser("report", help="build the status page from the database")
    report.add_argument("--out", type=Path, default=Path("site/index.html"), metavar="FILE")
    args = parser.parse_args()

    if args.command == "report":
        with Session(engine) as session:
            page = build_page(session, datetime.now(UTC))
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(page, encoding="utf-8")
        print(f"Wrote {args.out}")
        return 0

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    logging.getLogger("httpx2").setLevel(logging.WARNING)  # one line per Claude call

    if not settings.eia_api_key.get_secret_value():
        print("EIA_API_KEY is not set. Add it to .env.", file=sys.stderr)
        return 2

    chaos = args.chaos is not None
    transport = ChaosTransport(args.chaos or SURVIVABLE) if chaos else None
    with Session(engine) as session:
        try:
            start, end = choose_window(session, args.date, datetime.now(UTC))
            run = start_run(session, start, end, chaos=chaos)
            execute(session, run, transport)
        except (ValueError, RunInProgress, EiaError) as exc:
            print(f"Run failed: {exc}", file=sys.stderr)
            return 1
        print_summary(session, run)
    return 0


def print_summary(session: Session, run: IngestRun) -> None:
    print(f"Run {run.id} {run.status}: {run.rows_upserted} rows new or changed")
    print(f"Hours: {run.window_start:%Y-%m-%d %H:%M} up to {run.window_end:%Y-%m-%d %H:%M} UTC")
    found = session.execute(
        select(Error.error_type, func.count())
        .where(Error.run_id == run.id)
        .group_by(Error.error_type)
        .order_by(Error.error_type)
    )
    for error_type, count in found:
        print(f"  {error_type}: {count}")
    print(
        f"Claude: {run.triage_calls} calls, {run.triage_input_tokens} tokens in, "
        f"{run.triage_output_tokens} tokens out"
    )


if __name__ == "__main__":
    sys.exit(main())
