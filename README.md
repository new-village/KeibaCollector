# KeibaCollector

JRAのレース結果と出馬表を収集し、Pythonで読めるParquetファイルに保存するツールです。

- [学習用に、過去のレース結果と競走馬の成績を集める](#学習用の過去データを集める)
- [予想用に、公開済みの出馬表を定期的に更新する](#予想用の出馬表を定期的に更新する)

## 準備

[uv](https://docs.astral.sh/uv/getting-started/installation/) と Git を使います。以下は macOS・Linux での実行例です。

```sh
git clone https://github.com/new-village/KeibaCollector.git
cd KeibaCollector
uv venv --python 3.13
uv pip install --python .venv/bin/python -r requirements.txt
```

## 学習用の過去データを集める

2025年6月のレース結果、出走馬ごとの着順、競走馬のプロフィールと過去の成績を集めます。

```sh
.venv/bin/python -m keiba_collector history 2025 06
```

レース結果は `data/results/year=2025/month=06/results.parquet`、競走馬のプロフィールは `data/horses/data.parquet` に保存されます。月を省くと年単位で取得できます。対象は日本時間の昨日までです。

## 予想用の出馬表を定期的に更新する

まず1回実行します。日本時間の今日から7日後までに開催されるレースのうち、公開済みの出馬表だけを取得します。

```sh
.venv/bin/python -m keiba_collector entries
```

発走時刻や出走馬は、開催年月ごとの `results.parquet` に保存されます。同じコマンドで最新の出馬表に更新でき、結果を取得済みのレースはそのまま残ります。

毎日18時に更新するには、`crontab -e` で次の1行を登録します。`/path/to/KeibaCollector` は `pwd` で確認した絶対パスに置き換えてください。実行時刻はパソコンのタイムゾーンに従います。

```cron
0 18 * * * cd /path/to/KeibaCollector && .venv/bin/python -m keiba_collector entries
```

## 関連ガイド

[Pythonで出走馬と着順を読み込む](docs/data.md) · [収集状況をAPIで確認する](docs/api.md) · [Google Cloudで定期実行する](cloud/README.md) · [設計方針](docs/architecture.md)

収集には [KeibaScraper](https://github.com/new-village/KeibaScraper) を使用します。JRAの利用条件を確認し、同じ保存先で複数の収集を同時に実行しないでください。
