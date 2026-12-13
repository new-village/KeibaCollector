# KeibaAnalyzer

[KeibaScraper 4.0.0](https://github.com/new-village/KeibaScraper) で JRA のレース結果、出走馬の成績、払戻、全8券種のオッズを収集し、月別の Parquet に保存します。1つのコンテナを `collect`（Cloud Run Job）と `api`（Cloud Run Service）で使い分けます。

## API と保存先の対応（設計案）

現行の `collect` は `result` と `odds` を取得し、[月別の results.parquet](#データ形式) にまとめて保存します。次の表は、今後データを5つの論理テーブルに統合する際の書き込み規則です。各セルは同じキーのデータが届いたときの処理を示します。「—」のテーブルは更新しません。

| KeibaScraper API | races | runners | payouts | odds | horses |
|---|---|---|---|---|---|
| `load("entry")` | 出馬表の情報を追加・更新 | 出走予定馬を追加・更新 | — | — | — |
| `load("result")` | 施行情報を最優先で反映 | 全馬の成績を最優先で反映 | レース単位で差し替え | — | — |
| `load("odds")` | — | — | — | 時系列を追加・確定値を更新 | — |
| `load("horse")` | 過去走から追加・補完 | 対象馬の過去走を追加・補完 | — | — | 馬IDごとに登録・更新 |

たとえば `horse` から16頭立てのレースを見つけたら、`races` に1件、`runners` に対象馬の1件を登録します。後で `result` を取得したときは同じ馬の行に成績を統合し、残り15頭を追加します。**レースの登録だけでは結果の収集を完了にしません。**

[テーブル別のマージ規則](docs/merge-rules.md) に、照合キー、項目の優先順位、訂正時の扱い、重複判定の例をまとめています。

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

## Google Cloud

初期構築とリリース手順は [cloud/README.md](cloud/README.md) を参照してください。デプロイ後、年を指定してジョブを起動します。

```bash
gcloud run jobs execute keiba-analyzer --region=asia-northeast1 \
  --args=collect,--year,2025
```

- 複数年を順に処理する場合は `--args=collect,--year,2024,--year,2025` を指定します。大量取得は時間がかかるため、24時間のタスク上限を考慮して年ごとに分けることを推奨します。
- `--month,6` で対象月を限定できます。`--limit,1` は単一年・単一月の先頭1候補を試すための指定です。
- 実行開始時の日本時間で前日までが対象です。当日・未来のレースは取得しません。KeibaScraper の既定のアクセス間隔と再試行を使用します。JRA の利用条件を確認し、複数ジョブを同時実行しないでください。
- 再実行すると完了した過去月をスキップし、当月・件数制限した月・欠損のある月では保存済みのレースを再利用します。訂正反映などで取り直すには `--refresh` を追加します。
- 月別候補には未掲載レースも含まれます。結果未掲載は `missing`、オッズ未掲載は `missing_odds` に記録して次回再試行します。発売のない券種は空配列です。通信・解析エラーや過去月で結果が全件ない場合は異常終了します。失敗した月の取得途中のデータは保存しません。
- `closed` は過去月を件数制限なしで処理したことを示します。欠損の有無は別途確認してください。

## データ形式

保存先は `DATA_DIR`（ローカル既定値は `./data`、Cloud Run はバケットをマウントした `/data`）です。`--data-dir` で上書きできます。

```text
results/year=2024/month=12/results.parquet
results/year=2025/month=01/results.parquet
```

1行が1レースです。16桁の文字列 `race_id` をキーとし、Race の各フィールドに加えて、全馬の `runners` と券種別の `odds` をネストしています。買い目の `numbers` は枠連だけ枠番で、それ以外は馬番です。複勝とワイドは `odds_min`・`odds_max` を使います。取得したオッズは取得時点のスナップショットです。

```python
import pyarrow.dataset as ds

results = ds.dataset("data/results", format="parquet", partitioning="hive")
table = results.to_table(
    columns=["race_id", "race_name", "runners", "odds.win"],
    filter=ds.field("year").isin([2024, 2025]),
)
print(table.slice(0, 1).to_pylist())
```
