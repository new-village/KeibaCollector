# KeibaAnalyzer

[KeibaScraper 4.0.1](https://github.com/new-village/KeibaScraper) で JRA のレース結果、出走馬の成績、払戻、全8券種のオッズを月別の Parquet に保存します。同じコンテナで年別収集（`collect`）、ID 指定の取り込み（`ingest`）、参照 API（`api`）を実行できます。

## APIと保存先のマージマトリックス

各セルは **キー未登録時 / 登録済み時** の処理です。— は書き込みなしを表します。

| KeibaScraper API | races | runners | payouts | odds | horses |
|---|---|---|---|---|---|
| `entry` | 追加 / 維持 | 追加 / 維持 | — | — | — |
| `horse` | 追加 / 維持 | 追加 / 維持 | — | — | 追加 / 維持 |
| `result` | 追加 / 置換 | 追加 / 置換 | 追加 / 置換 | — | — |
| `odds` | — | — | — | 保存 / 再取得時に置換 | — |

- **追加** は INSERT、**維持** は何もしない、**置換** は同じキーの行を DELETE して INSERT する処理です。カラム単位の補完は行いません。
- `races` は `race_id`、`runners` は `race_id + horse_id`、`horses` は `horse_id` で個別に判定します。既存レースにも未登録の馬を追加できます。
- `payouts` はレース行に含まれ、`result` と一緒に一覧ごと置き換わります。`odds` は独立して扱い、`result` の取り込みだけでは変更しません。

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
```

## Google Cloud

初期構築とリリース手順は [cloud/README.md](cloud/README.md) を参照してください。デプロイ後、年を指定してジョブを起動します。

```bash
gcloud run jobs execute keiba-analyzer --region=asia-northeast1 \
  --args=collect,--year,2025
```

ID 指定の例は `--args=ingest,result,2025060105021201` です。以下は `collect` の動作です。

- 複数年を順に処理する場合は `--args=collect,--year,2024,--year,2025` を指定します。大量取得は時間がかかるため、24時間のタスク上限を考慮して年ごとに分けることを推奨します。
- `--month,6` で対象月を限定できます。`--limit,1` は単一年・単一月の先頭1候補を試すための指定です。
- 実行開始時の日本時間で前日までが対象です。当日・未来のレースは取得しません。KeibaScraper の既定のアクセス間隔と再試行を使用します。JRA の利用条件を確認し、複数ジョブを同時実行しないでください。
- 再実行すると完了した過去月をスキップし、当月・件数制限した月・欠損のある月では保存済みのレースを再利用します。訂正反映などで取り直すには `--refresh` を追加します。
- 月別候補には未掲載レースも含まれます。結果未掲載は `missing`、オッズ未掲載は `missing_odds` に記録して次回再試行します。発売のない券種は空配列です。通信・解析エラーや過去月で結果が全件ない場合は異常終了します。失敗した月の取得途中のデータは保存しません。
- `closed` は過去月を件数制限なしで処理したことを示します。欠損の有無は別途確認してください。

## データ形式

保存先は `DATA_DIR`（ローカル既定値は `./data`、Cloud Run はバケットをマウントした `/data`）です。`--data-dir` で上書きできます。

```text
horses/data.parquet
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
