import argparse
import logging
import os
import re
from pathlib import Path


def numeric(pattern, label):
    def parse(value):
        if not re.fullmatch(pattern, value):
            raise argparse.ArgumentTypeError(f"Expected {label}")
        return value

    return parse


def main():
    parser = argparse.ArgumentParser(prog="keiba-collector")
    commands = parser.add_subparsers(required=True, dest="command")
    history = commands.add_parser("history", help="Collect results, odds, then horses")
    history.add_argument("year", metavar="YYYY", type=numeric("[1-9][0-9]{3}", "YYYY"))
    history.add_argument(
        "month", metavar="MM", nargs="?", type=numeric("0[1-9]|1[0-2]", "01-12")
    )
    weekly = commands.add_parser(
        "weekly", help="Collect published entries and horses through JST today + 7 days"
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
    for cmd in (history, weekly, entry, odds, api):
        cmd.add_argument(
            "--data-dir", type=Path, default=os.getenv("DATA_DIR", "./data")
        )
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    if args.command == "api":
        import uvicorn

        from .api import create_app

        uvicorn.run(
            create_app(args.data_dir),
            host="0.0.0.0",
            port=int(os.getenv("PORT", "8080")),
        )
        return

    from . import jobs

    if args.command == "history":
        jobs.history(
            args.data_dir, int(args.year), int(args.month) if args.month else None
        )
    elif args.command == "weekly":
        jobs.weekly(args.data_dir)
    elif args.command == "entry":
        jobs.entry(args.data_dir, args.race_id)
    elif args.command == "odds":
        jobs.odds(args.data_dir, args.race_id)


if __name__ == "__main__":
    main()
