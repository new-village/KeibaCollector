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
    parser = argparse.ArgumentParser(
        prog="python -m keiba_collector",
        description="JRAの過去のレース結果や公開済みの出馬表をParquetに保存します。",
    )
    commands = parser.add_subparsers(required=True, dest="command")
    history = commands.add_parser(
        "history",
        help="学習用に過去のレース結果と競走馬の情報を集める",
        description="日本時間の昨日までのレースが対象です。例　history 2025 06",
    )
    period = history.add_mutually_exclusive_group(required=True)
    period.add_argument(
        "year",
        nargs="?",
        metavar="YYYY",
        type=numeric("[1-9][0-9]{3}", "YYYY"),
        help="開催年（4桁）",
    )
    period.add_argument(
        "--previous-month",
        action="store_true",
        help="日本時間の前月分を取得する",
    )
    history.add_argument(
        "month",
        metavar="MM",
        help="開催月（1〜12）。省略時は年単位",
        nargs="?",
        type=numeric("0?[1-9]|1[0-2]", "1-12 or 01-12"),
    )
    mode = history.add_mutually_exclusive_group()
    mode.add_argument(
        "--votes-only",
        action="store_true",
        help="過去60日間の結果取得済みレースで、未取得の確定発売票数だけを補う",
    )
    mode.add_argument(
        "--quick-load",
        action="store_true",
        help="登録済みの競走馬のプロフィールと過去走の更新を省く",
    )
    entries = commands.add_parser(
        "entries",
        help="予想用に公開済みの出馬表だけを更新する",
        description="日本時間の今日から7日後までの出馬表を1回更新します。取得済みの結果は保護します。",
    )
    weekly = commands.add_parser(
        "weekly", help="出馬表と競走馬などの関連情報をまとめて更新する"
    )
    live = commands.add_parser("live", help="指定の設定で当日の収集を実行する")
    mode = live.add_mutually_exclusive_group(required=True)
    mode.add_argument("--config", type=Path, help="当日収集用のTOMLファイル")
    mode.add_argument(
        "--recover-only", action="store_true", help="未反映のデータの復旧だけを行う"
    )
    entry = commands.add_parser("entry", help="指定した1レースの出馬表を更新する")
    odds = commands.add_parser("odds", help="指定した1レースのオッズを取得する")
    for cmd in (entry, odds):
        cmd.add_argument(
            "race_id",
            metavar="RACE_ID",
            type=numeric("[0-9]{16}", "a 16-digit race ID"),
        )
    api = commands.add_parser("api", help="保存データを参照するAPIを起動する")
    for cmd in (history, entries, weekly, live, entry, odds, api):
        cmd.add_argument(
            "--data-dir",
            type=Path,
            default=os.getenv("DATA_DIR", "./data"),
            help="保存先（環境変数 DATA_DIR または ./data）",
        )
    args = parser.parse_args()
    if args.command in ("history", "entries", "weekly", "live") and os.getenv(
        "CLOUD_RUN_JOB"
    ):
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
            host="0.0.0.0" if os.getenv("K_SERVICE") else "127.0.0.1",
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
    elif args.command == "entries":
        jobs.entries(args.data_dir)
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
