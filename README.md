# KeibaAnalyzer

[KeibaScraper 4.0.3](https://github.com/new-village/KeibaScraper) で JRA のレース結果、出走馬の成績、払戻、全8券種のオッズを Parquet に保存します。レース結果は月別、オッズの履歴は開催日別です。同じコンテナで年別収集（`collect`）、ID 指定の取り込み（`ingest`）、参照 API（`api`）を実行できます。

## ジョブ一覧

Cloud Run Job は **`keiba-analyzer` 1件** です。実行ごとに `--args` で処理を選びます。バッチコマンドは `collect` と `ingest` の2つで、`ingest` は取得対象を4種類から選べます。

| 処理 | Cloud Run の引数例 | 取得内容 | 本番（2026年12月13日確認） |
|---|---|---|---|
| 年・月別の一括収集 | `--args=collect,--year,2025,--month,6` | 日本時間の前日までのレース結果、出走馬、払戻、全8券種のオッズ | 利用可 |
| 出馬表の取り込み | `--args=ingest,entry,RACE_ID` | 掲載中の出馬表と出走予定馬 | 未反映 |
| 競走馬の取り込み | `--args=ingest,horse,HORSE_ID` | プロフィール、血統、過去走 | 未反映 |
| レース結果の取り込み | `--args=ingest,result,RACE_ID` | 指定レースの成績、払戻、返還 | 未反映 |
| オッズの取り込み | `--args=ingest,odds,RACE_ID` | 全8券種のオッズを1時点分 | 未反映 |

`collect` は年が必須です。月を省くと年全体が対象になります。`RACE_ID` は16桁、`HORSE_ID` は10桁のIDに置き換えます。

確認時の本番イメージは [15e29e2](https://github.com/new-village/KeibaAnalyzer/commit/15e29e23194d195f65bc9163d2d174dc87b43b61) です。本番の `collect` は月別の結果ファイルにオッズを保存します。`ingest` と日別のオッズ履歴を使うには、[リリース手順](cloud/README.md) に従って対応版をデプロイします。定期実行は未設定です。参照 API は別の Cloud Run Service `keiba-analyzer-api` で動作します。

## APIと保存先のマージマトリックス

**全APIで、受け取ったレコードをキー単位で DELETE → INSERT します。** 同じキーがなければ新規追加、あれば行全体を置換します。— は書き込みなしです。

| KeibaScraper API | races | runners | payouts | odds | horses |
|---|---|---|---|---|---|
| `entry` | REPLACE | REPLACE | — | — | — |
| `horse` | REPLACE | REPLACE | — | — | REPLACE |
| `result` | REPLACE | REPLACE | REPLACE | — | — |
| `odds` | — | — | — | REPLACE | — |

- `races` は `race_id`、`runners` は `race_id + horse_id`、`horses` は `horse_id` で判定します。取得元をキーに含めません。
- **同じキーは最後に取り込んだ行が残ります。** `result` の後に `entry` や `horse` を取り込むと、着順や馬番などが空欄に戻ることがあります。確定成績が必要なら最後に `ingest result` または対象期間の `collect` を実行してください。
- `payouts` はレースごとに `result` だけが一覧を置換します。`odds` は `race_id + source_time`（日本時間の4桁 `HHmm`）ごとに全8券種をまとめて置換します。

[キーの例外・再実行時の動作・具体例](docs/merge-rules.md)

## ローカル実行

Python 3.13 を使用します。初回は1レースで動作確認できます。

```bash
python3.13 -m venv .venv
source .venv/bin/activate
pip install -r requirements-dev.txt
python -m pytest -q
python -m keiba_analyzer collect --year 2025 --month 6 --limit 1
python -m keiba_analyzer api
```

別の端末で `curl http://localhost:8080/results/2025` を実行すると、収集済みの月ごとの件数と欠損IDが確認できます。ヘルスチェックは `GET /health`、API 仕様は `/docs` です。ローカルでは認証を行いません。

### ID を指定して取り込む

`ingest` は指定した API だけを呼び出します。ID は空白区切りで複数指定できます。`entry` は掲載中のレースIDに置き換えてください。

```bash
python -m keiba_analyzer ingest entry "$RACE_ID"
python -m keiba_analyzer ingest horse 2022105102
python -m keiba_analyzer ingest result 2025060105021201
python -m keiba_analyzer ingest odds 2025060105021201
```

### オッズを時系列で保存する

`ingest odds` は1回につき、指定した各レースの現時点のオッズを取得します。出馬表や結果の先行登録は不要です。発売中に同じレースIDで繰り返し実行すると履歴が増えます。過去の発走前オッズを遡って取得することはできません。

同じレースを前日から追うと、前日以前のオッズは最後に取得した1回分、当日のオッズは更新時刻ごとに1回分が残ります。次は発走時刻が9時40分の場合です。

| 取得したオッズ | 代表時刻 | 保存の動作 | 累計行数 |
|---|---|---|---|
| 前日 09:05 | `0000` | 前日分を追加 | 1 |
| 前日 18:00 | `0000` | 前日分を置換 | 1 |
| 当日 09:05 | `0905` | 当日分を追加 | 2 |
| 当日 09:10 | `0910` | 当日分を追加 | 3 |
| 最終・確定 | `0940` | 最終値を追加 | 4 |

キーには KeibaScraper の `OddsData["source_time"]` を使います。発走時刻は最終値を並べるための時刻です。実際に取得した日時は `collected_at` で確認できます。代表時刻が不明な場合や全券種が空の場合は履歴を追加しません。発走直前と最終値のキーが同じ場合は、後から取得した内容が残ります。

## Google Cloud

初期構築とリリース手順は [cloud/README.md](cloud/README.md) を参照してください。デプロイ後、年を指定してジョブを起動します。

```bash
gcloud run jobs execute keiba-analyzer --region=asia-northeast1 \
  --args=collect,--year,2025
```

オッズだけを1回取得する場合は次のように実行します。定期実行は設定されません。

```bash
gcloud run jobs execute keiba-analyzer --region=asia-northeast1 \
  --args=ingest,odds,2025060105021201
```

以下は `collect` の動作です。

- 複数年を順に処理する場合は `--args=collect,--year,2024,--year,2025` を指定します。大量取得は時間がかかるため、24時間のタスク上限を考慮して年ごとに分けることを推奨します。
- `--month,6` で対象月を限定できます。`--limit,1` は単一年・単一月の先頭1候補を試すための指定です。
- 実行開始時の日本時間で前日までが対象です。当日・未来のレースは取得しません。KeibaScraper の既定のアクセス間隔と再試行を使用します。JRA の利用条件を確認し、複数ジョブを同時実行しないでください。
- 再実行すると完了した過去月をスキップし、当月・件数制限した月・欠損のある月では保存済みの結果を再利用します。`entry`・`horse` で置換したレースは `pending_results` に入り、対象になった時点で結果を再取得します。訂正反映などで取り直すには `--refresh` を追加します。
- 月別候補には未掲載レースも含まれます。結果未掲載は `missing`、オッズ未掲載は `missing_odds` に記録して次回再試行します。発売のない券種は空配列です。通信・解析エラーや過去月で結果が全件ない場合は異常終了します。月別結果と日別履歴の書き込みはファイル単位です。保存中に失敗した場合は同じ指定で再実行できます。
- `closed` は過去月を件数制限なしで処理したことを示します。欠損の有無は別途確認してください。

## データ形式

保存先は `DATA_DIR`（ローカル既定値は `./data`、Cloud Run はバケットをマウントした `/data`）です。`--data-dir` で上書きできます。

```text
horses/data.parquet
odds/year=2025/month=06/day=01/odds.parquet
results/year=2024/month=12/results.parquet
results/year=2025/month=01/results.parquet
```

`horses/data.parquet` は1行が1頭のプロフィールです。`results.parquet` は1行が1レースです。16桁の文字列 `race_id` をキーとし、Race の各フィールドに加えて、取得済みの `runners` と券種別の `odds` をネストしています。買い目の `numbers` は枠連だけ枠番で、それ以外は馬番です。複勝とワイドは `odds_min`・`odds_max` を使います。取得したオッズは取得時点のスナップショットです。

```python
import pyarrow.dataset as ds

results = ds.dataset("data/results", format="parquet", partitioning="hive")
table = results.to_table(
    columns=["race_id", "race_name", "runners", "odds.win"],
    filter=ds.field("year").isin([2024, 2025]),
)
print(table.slice(0, 1).to_pylist())
```


### オッズ履歴の読み込み

`odds.parquet` の各行には `race_id`、`source_time`、`collected_at` と、`win` から `trifecta` まで8つの買い目リストが入ります。単勝だけを読む例です。

```python
import pyarrow.dataset as ds

history = ds.dataset("data/odds", format="parquet", partitioning="hive")
table = history.to_table(
    columns=["race_id", "source_time", "collected_at", "win"],
    filter=ds.field("race_id") == "2025060105021201",
)
for row in table.sort_by("collected_at").to_pylist():
    print(row["source_time"], row["win"][:1])
```
