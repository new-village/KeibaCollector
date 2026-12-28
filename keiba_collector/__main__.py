import argparse
import json
import logging
import os
import re
from datetime import timedelta
from pathlib import Path


class CloudFormatter(logging.Formatter):
    def format(self, record):
        return json.dumps(
            {
                "severity": record.levelname,
                "message": super().format(record),
                **getattr(record, "fields", {}),
            },
            ensure_ascii=False,
        )


def numeric(pattern, label):
    def parse(value):
        if not re.fullmatch(pattern, value):
            raise argparse.ArgumentTypeError(f"Expected {label}")
        return value

    return parse


def main():
    parser = argparse.ArgumentParser(prog="keiba-collector")
    commands = parser.add_subparsers(required=True, dest="command")
    history = commands.add_parser(
        "history", help="Collect results, odds, votes, then horses"
    )
    period = history.add_mutually_exclusive_group(required=True)
    period.add_argument(
        "year", nargs="?", metavar="YYYY", type=numeric("[1-9][0-9]{3}", "YYYY")
    )
    period.add_argument(
        "--previous-month",
        action="store_true",
        help="Collect the previous calendar month in Japan",
    )
    history.add_argument(
        "month",
        metavar="MM",
        nargs="?",
        type=numeric("0?[1-9]|1[0-2]", "1-12 or 01-12"),
    )
    mode = history.add_mutually_exclusive_group()
    mode.add_argument(
        "--votes-only",
        action="store_true",
        help="Collect only missing final ticket reports for saved results in the past 60 days",
    )
    mode.add_argument(
        "--quick-load",
        action="store_true",
        help="Skip horse profiles and history for horse IDs already in horses/data.parquet",
    )
    weekly = commands.add_parser(
        "weekly", help="Collect published entries and horses through JST today + 7 days"
    )
    live = commands.add_parser(
        "live", help="Collect today's entries, odds and results (JST)"
    )
    live.add_argument(
        "--config", type=Path, default=Path(__file__).with_name("live.toml")
    )
    live.add_argument(
        "--recover-only",
        action="store_true",
        help="Replay pending live observations without contacting JRA",
    )
    entry = commands.add_parser("entry", help="Update one race card")
    odds = commands.add_parser("odds", help="Save one odds snapshot")
    for cmd in (entry, odds):
        cmd.add_argument(
            "race_id",
            metavar="RACE_ID",
            type=numeric("[0-9]{16}", "a 16-digit race ID"),
        )
    api = commands.add_parser("api", help="Serve collection summaries")
    for cmd in (history, weekly, live, entry, odds, api):
        cmd.add_argument(
            "--data-dir", type=Path, default=os.getenv("DATA_DIR", "./data")
        )
    args = parser.parse_args()
    if args.command in ("history", "weekly", "live") and os.getenv("CLOUD_RUN_JOB"):
        handler = logging.StreamHandler()
        handler.setFormatter(CloudFormatter())
        logging.basicConfig(level=logging.INFO, handlers=[handler])
    else:
        logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    if args.command == "api":
        import uvicorn

        from .api import create_app

        bucket = None
        if name := os.getenv("STATS_BUCKET"):
            from google.cloud import storage

            bucket = storage.Client().bucket(name)
        uvicorn.run(
            create_app(args.data_dir, bucket=bucket),
            host="0.0.0.0",
            port=int(os.getenv("PORT", "8080")),
        )
        return

    from . import jobs

    if args.command == "history":
        if args.previous_month:
            if args.month is not None:
                history.error("--previous-month cannot be combined with MM")
            last = jobs.today().replace(day=1) - timedelta(days=1)
            year, month = last.year, last.month
        else:
            year = int(args.year)
            month = int(args.month) if args.month else None
        jobs.history(
            args.data_dir,
            year,
            month,
            quick_load=args.quick_load,
            votes_only=args.votes_only,
        )
    elif args.command == "weekly":
        jobs.weekly(args.data_dir)
    elif args.command == "live":
        from .live import run

        if args.recover_only:
            from .live_writer import live_writer

            with live_writer(args.data_dir):
                pass
        else:
            run(args.data_dir, args.config)
    elif args.command == "entry":
        jobs.entry(args.data_dir, args.race_id)
    elif args.command == "odds":
        jobs.odds(args.data_dir, args.race_id)


if __name__ == "__main__":
    main()
