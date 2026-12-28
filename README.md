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

まず `weekly` を実行します。日本時間の今日から7日後までの公開済み出馬表を、競走馬のプロフィールや過去の成績と一緒に取得します。

```sh
.venv/bin/python -m keiba_collector weekly
```

発走時刻や出走馬は、開催年月ごとの `results.parquet` に保存されます。繰り返し実行すると出馬表を更新し、取得済みの結果は残します。

開催日にも更新する場合は、朝に `live` を起動します。当日のレースを調べて発走30分前に出馬表を更新し、20分後に結果を取り込みます。最終更新後に終了し、開催がない日はすぐに終了します。[更新時刻の変更方法](docs/live.md)もあります。

```sh
.venv/bin/python -m keiba_collector live
```

毎日自動で実行するには、`crontab -e` に必要な行を登録します。下の例はパソコンの時刻で夕方に `weekly`、朝に `live` を起動します。`/path/to/KeibaCollector` は `pwd` で確認した絶対パスに置き換えてください。

```cron
0 18 * * * cd /path/to/KeibaCollector && .venv/bin/python -m keiba_collector weekly
0 8 * * * cd /path/to/KeibaCollector && .venv/bin/python -m keiba_collector live
```

## 関連ガイド

[Pythonで出走馬と着順を読み込む](docs/data.md) · [収集状況をAPIで確認する](docs/api.md) · [Google Cloudで定期実行する](cloud/README.md) · [設計方針](docs/architecture.md)

収集には [KeibaScraper](https://github.com/new-village/KeibaScraper) を使用します。JRAの利用条件を確認し、同じ保存先で複数の収集を同時に実行しないでください。
