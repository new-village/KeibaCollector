# 出走馬と着順を読み込む

`history`、`weekly`、`live` は同じ形式で保存します。既定の保存先は `./data` です。`--data-dir` または環境変数 `DATA_DIR` で変更できます。

| ファイル | 内容 |
|---|---|
| `results/year=2025/month=06/results.parquet` | 2025年6月のレース。1行に1レース、`runners` に出走馬の一覧 |
| `horses/data.parquet` | 競走馬のプロフィールと血統。1行に1頭。過去走は開催月のレースに入る |

## 過去の成績を学習に使う

[READMEの例](../README.md#学習用の過去データを集める) で取得した月から、結果を取得済みのJRAレースだけを読みます。着順は予測する対象です。発走前に分からない着順や走破時計などを、そのレースの予測に使う入力列から外してください。

```python
import pyarrow.parquet as pq
from keiba_collector.storage import collection_metadata

with pq.ParquetFile("data/results/year=2025/month=06/results.parquet") as file:
    pending = set(collection_metadata(file).get("pending_results", []))
    races = file.read(columns=["race_id", "race_name", "runners"])

for race in races.to_pylist():
    rid = race["race_id"]
    if not rid.isdigit() or rid in pending:
        continue
    for horse in race["runners"]:
        print(rid, race["race_name"], horse["horse_id"], horse["rank"])
```

`pending_results` は結果未取得のレースIDです。出走取消や競走中止などで着順がない場合があるため、学習データを作る際は `rank` と `status` も確認してください。

## 開催日の出馬表を確認する

`weekly` または当日の `live` で出馬表を取得した後、確認したい開催日を指定します。月別のファイルから、結果を取り込む前のレースだけを読み込みます。

```python
import pyarrow.parquet as pq
from keiba_collector.storage import collection_metadata

day = "20261101"  # 取得した開催日に変更
path = f"data/results/year={day[:4]}/month={day[4:6]}/results.parquet"
with pq.ParquetFile(path) as file:
    pending = set(collection_metadata(file).get("pending_results", []))
    races = file.read(columns=["race_id", "race_time", "race_name", "runners"])

for race in races.to_pylist():
    rid = race["race_id"]
    if not rid.startswith(day) or rid not in pending:
        continue
    print(race["race_time"], race["race_name"])
    for horse in race["runners"]:
        print(horse["horse_number"], horse["horse_name"], horse["jockey_name"])
```

該当月のファイルがない場合は、保存先と開催日を確認してください。馬の過去走だけを取り込んだレースには、一部の出走馬しか登録されていないことがあります。出馬表は結果を取り込むと更新されます。

## 期間の追加と再実行

- `history 2025` は2025年分、`history --previous-month` は先月分を取得します。日本時間の昨日までが対象です。複数年は1年ずつ順に実行してください。
- `history 2025 06 --quick-load` は、保存済みの競走馬についてプロフィールと過去走の再取得を省きます。更新したい場合は外してください。
- `history` は [JRAの確定発売票数](https://www.jra.go.jp/datafile/seiseki/report/) も、直近60日間と指定期間が重なる範囲で取得します。`--votes-only` は結果を保存したレースの未取得分だけを補います。`--quick-load` との併用はできません。
- `weekly` は直近8日間（今日から7日後まで）の出馬表を更新し、翌日分の前日オッズと出走馬の情報も取得します。未掲載の出馬表は次回の実行時に再確認します。
- `history` と `weekly` は通信や解析に失敗した場合に他の対象の処理を続け、最後に失敗の一覧を出力します。終了コードだけで全件取得とは判断できません。失敗した期間は同じコマンドで再実行できます。
- 開催日には [live](live.md) が当日の出馬表と結果を更新します。結果が未掲載の場合は後日 `history` で補完します。

[取り込み規則](merge-rules.md) · [当日の更新状況を確認する](live.md#レースごとの確認) · [設計方針](architecture.md)
