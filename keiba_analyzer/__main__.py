import argparse
import logging
import os
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(prog="keiba-analyzer")
    commands = parser.add_subparsers(required=True, dest="command")
    batch = commands.add_parser(
        "collect", help="Collect JRA results through yesterday (JST)"
    )
    batch.add_argument("--year", type=int, required=True, action="append")
    batch.add_argument("--month", type=int, choices=range(1, 13), action="append")
    batch.add_argument(
        "--limit", type=int, help="First N candidates of a single month for testing"
    )
    batch.add_argument("--refresh", action="store_true")
    single = commands.add_parser("ingest", help="Load selected race or horse IDs")
    single.add_argument("source", choices=("entry", "horse", "result", "odds"))
    single.add_argument("ids", nargs="+")
    api = commands.add_parser("api", help="Serve collection summaries")
    for cmd in (batch, single, api):
        cmd.add_argument(
            "--data-dir", type=Path, default=os.getenv("DATA_DIR", "./data")
        )
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    if args.command == "collect":
        from .collect import collect

        collect(args.data_dir, args.year, args.month, args.refresh, args.limit)
    elif args.command == "ingest":
        from .collect import ingest

        ingest(args.data_dir, args.source, args.ids)
    else:
        import uvicorn

        from .api import create_app

        uvicorn.run(
            create_app(args.data_dir),
            host="0.0.0.0",
            port=int(os.getenv("PORT", "8080")),
        )


if __name__ == "__main__":
    main()
