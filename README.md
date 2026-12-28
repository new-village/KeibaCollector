# KeibaCollector

KeibaCollector は、[KeibaScraper](https://github.com/new-village/KeibaScraper) をバッチ実行するためのツールです。
学習用にJRAの過去の出走履歴を一括取得できます。予想用には出馬表や発走直前のデータを定期的に取得できます。
取得したデータは、Pythonで読み込めるParquetファイルに保存します。

| やりたいこと | 使うコマンド |
|---|---|
| [学習用に過去のレース結果と競走馬の成績を集める](#学習用の過去データを集める) | `history` |
| [予想用に今後の出馬表を準備する](#予想用の出馬表を定期的に更新する) | `weekly` |
| [開催日に出馬表と結果を更新する](#開催日にも更新する) | `live` |

## 利用上の注意

- JRAの利用条件を確認し、良識の範囲内でご利用ください。サイトに過度な負荷をかけないよう、実行間隔を十分に空け、同時実行数を抑えてください。
- 書き込みの競合を防ぐため、同じ保存先で複数の収集を同時に実行しないでください。
- 本ツールはご自身の責任でご利用ください。開発者は、本ツールの利用により生じた損害やトラブルについて責任を負いません。

## 準備

[uv](https://docs.astral.sh/uv/getting-started/installation/) と Git を使います。以下は macOS・Linux での実行例です。

```sh
git clone https://github.com/new-village/KeibaCollector.git
cd KeibaCollector
uv venv --python 3.13
uv pip install --python .venv/bin/python -r requirements.txt
```

## 学習用の過去データを集める

2025年6月のレース結果、出走馬ごとの着順、競走馬のプロフィールと過去の成績を集めます。1か月分の収集には **40分〜1時間** ほどかかります。

```sh
.venv/bin/python -m keiba_collector history 2025 06 --quick-load
```

`--quick-load` を付けると、登録済みの競走馬のプロフィールと過去の成績は再取得しません。

月を省くと年単位で取得できます。対象は日本時間の昨日までです。

- レース結果は `data/results/year=2025/month=06/results.parquet` に保存されます。
- 競走馬のプロフィールは `data/horses/data.parquet` に保存されます。

[Pythonで出走馬と着順を読み込む](docs/data.md)

## 予想用の出馬表を定期的に更新する

まず `weekly` を実行します。日本時間の今日から7日後までの公開済み出馬表を、競走馬のプロフィールや過去の成績と一緒に取得します。

```sh
.venv/bin/python -m keiba_collector weekly
```

発走時刻や出走馬は、開催年月ごとの `results.parquet` に保存されます。繰り返し実行すると出馬表を更新し、取得済みの結果は残します。

### 開催日にも更新する

朝に `live` を起動すると、当日の各レースで発走30分前に出馬表を更新し、20分後に結果を取り込みます。最後の更新が終わると終了します。開催がない日はすぐに終了します。

```sh
.venv/bin/python -m keiba_collector live
```

### 定期実行する

`crontab -e` に必要な行を登録します。下の例では毎週金曜18時に出馬表を準備し、毎朝8時に当日の更新を開始します。時刻はパソコンのタイムゾーンに従います。`/path/to/KeibaCollector` は `pwd` で確認した絶対パスに置き換えてください。

```cron
0 18 * * 5 cd /path/to/KeibaCollector && .venv/bin/python -m keiba_collector weekly
0 8 * * * cd /path/to/KeibaCollector && .venv/bin/python -m keiba_collector live
```

## 関連ガイド

[当日の更新時刻を変える](docs/live.md) · [保存したデータを読む](docs/data.md) · [Google Cloudで定期実行する](cloud/README.md) · [設計方針](docs/architecture.md)

### 更新完了を任意の Cloud Run サービスに伝える

GCS 利用時に環境変数 `UPDATE_SERVICE_URL` に Cloud Run の HTTPS オリジン（末尾のスラッシュなし）を設定すると、完了ファイルの保存後に `POST /events/update` で `bucket` と `name`（オブジェクト名）を送ります。既定は無効です。受信側で実行アカウントに呼び出しを許可し、オリジンを対象とする Google ID トークンで認証してください。ローカルファイルへの保存時は送信しません。

通知は別スレッドで行い、一時障害の場合は最大2回再送します。終了時や混雑時などに通知が届かない可能性があります。受信側は同じオブジェクト名の重複を除き、保存済みの完了ファイルと照合してください。
