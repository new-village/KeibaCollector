# 保存データをAPIで確認する

コマンドを実行したディレクトリで、参照用のサーバーを起動します。

```sh
.venv/bin/python -m keiba_collector api
```

[APIの操作画面](http://127.0.0.1:8080/docs) で `/races` に開催日を入力すると、保存したレースが分かります。学習用のデータは `/quality` で欠損を確認できます。サーバーは保存済みのファイルだけを読み、収集を起動しません。終了するには Ctrl+C を押してください。

ローカルではこの端末からのみ接続できます。[Cloud Runでの利用](../cloud/README.md)には認証が必要です。

## エンドポイント

| GET | 内容 |
|---|---|
| `/races?date=2026-11-01` | 日本時間の指定日に開催される保存済みレース。発走時刻順、時刻未定は最後 |
| `/races/{race_id}` | 数字16桁のJRA ID または疑似IDで `race`、馬番順の `runners`、`has_result` を取得 |
| `/stats` | 全期間または指定期間の件数とデータの鮮度 |
| `/stats/yearly` | 年別の配列（`year` は数値） |
| `/stats/monthly?year=2026` | 年月別の配列。年を省略すると全期間 |
| `/stats/daily?year=2026&month=11` | 開催日別の配列 |
| `/stats/votes?year=2026&month=12` | 発売票数の券種別集計。全期間・年・年月に対応 |
| `/live/{race_id}` | 追加ジョブの[収集記録と処理状況](live.md) |
| `/votes/{race_id}?bet_type=win&limit=50` | 全券種の集計と、指定条件の買い目別明細 |
| `/stats/storage` | 全体とデータ別のファイル数、バイト数、最終更新日時 |
| `/quality?year=2026&month=11&limit=100` | 取得率、欠損件数・ID、重複件数 |
| `/schema` | 論理データごとの一意キーと Parquet の列型 |
| `/health` | 稼働確認 |
| `/openapi.json`、`/docs` | OpenAPI 定義と対話形式の API ドキュメント |

### レースの検索

ローカルで指定日の一覧から先頭のレースを選び、出走馬を確認する例です。

```python
import requests

base = "http://127.0.0.1:8080"
response = requests.get(f"{base}/races", params={"date": "2026-11-01"}, timeout=30)
response.raise_for_status()
cards = response.json()["races"]
if cards:
    detail = requests.get(f"{base}/races/{cards[0]['race_id']}", timeout=30)
    detail.raise_for_status()
    print(detail.json())
```

一覧は `date`、`count`、`races` を返します。該当日が未収集の場合も一覧は空配列です。詳細は未登録なら HTTP 404、不正な日付や ID は HTTP 422 です。時刻は日本時間の `HH:MM`、不明な値は `null` です。出馬表や馬の過去走だけが保存されたレースは `has_result=false` で、出走馬が一部しか登録されていない場合があります。

### 発売票数を調べる

MCP の `vote_statistics(year=2026, month=12)` と `votes(race_id="2026122007040601", bet_type="win")` は上記の集計と明細に対応します。

`bet_type` は `win`・`place`・`bracket`・`quinella`・`wide`・`exacta`・`trio`・`trifecta` から指定します。省略すると全券種です。`winners_only=true` は的中分だけに絞ります。`markets` は常に全発売券種、`total` は絞り込み後の明細数です。明細は `tickets` に既定50件、最大500件を返します。`next_offset` を次の `offset` に指定し、`null` で終了します。`limit=0` は集計のみです。未取得レースは HTTP 404 です。

`votes` は100円単位の票数、`amount_yen` は円、`vote_share` は得票率（0〜1）、`popularity` は人気順、`is_winner` は的中、`refunded` は返還を示します。返還票は有効票に含めません。票数表示なしの `null` と0票を区別します。買い目に繰り返される `total_votes` は券種全体の値なので、合計には `markets` を使います。

### 集計と品質の読み方

`/stats`、`/stats/daily`、`/quality` は全期間、年指定、年月指定に対応します。月だけの指定はできません。期間別の配列にはデータまたは欠損記録がある期間だけが入ります。

全体・年別・月別・日別で返す主な項目です。MCP の `statistics` は `period` に `total`（既定）、`yearly`、`monthly`、`daily` を指定できます。年別一覧は `yearly`、1年の合計は `total` と `year` を使います。

| 項目 | 計算方法 |
|---|---|
| `races` | 月別ファイルの全レース数。以下の2項目の合計 |
| `jra_races` | 数字16桁のJRAレース数 |
| `synthetic_races` | 地方・海外などの疑似IDのレース数 |
| `results` | 結果取得済みのJRAレース数 |
| `runners` | 延べ出走記録数 |
| `horses` | 全期間では馬プロフィールの実頭数。期間別では、その期間の出走記録に登場し、プロフィールもある馬の実頭数。年内に複数月出走しても年別では1頭 |
| `payouts` | 払戻明細数 |
| `vote_races` / `vote_selections` | 発売票数を保存したレース数・買い目明細数 |
| `total_votes` / `vote_amount_yen` | 返還分を除いた有効票数・金額（円） |
| `refunded_votes` | 返還された票数 |

鮮度の5項目は対象データがなければ `null` です。

- `earliest_race_date` は保存済みレースの最古の開催日で、疑似IDを含みます。
- `latest_result_date` は結果取得済みJRAレースの最新開催日です。
- `latest_entry_date` は保存中の出馬表の最新開催日です。取得元の列がないため、結果未取得で発走時刻があるJRAレースから判定します。結果に置き換わった出馬表や時刻不明の行は含みません。
- `latest_vote_date` は発売票数を保存した最新の開催日です。
- `latest_odds_at` は日別履歴の実際の取得日時 `collected_at` の最大値（日本時間）です。

年別集計は `/stats/yearly`、月次の処理状況は `/stats/monthly?year=2026`、欠損IDは `/quality?year=2026&month=11` で確認できます。月別の `closed` は過去月の処理が済んだかどうか、`before` は直近の月次処理の対象外となる最初の日付です。未処理の場合はそれぞれ `false` と `null` です。

#### `/quality` の確認順

1. `result_failures` は月別ファイルに結果の取得失敗が記録され、未解消のレースです。`pending_results` はそれ以外の結果未取得分で、馬の過去走から登録されたレースなどを含みます。この2つの `count` の合計が `results.missing` です。
2. `cancelled` は保存データまたは月別の記録から判別できた取りやめ分です。結果が保存済みの場合は結果を優先します。
3. `odds` は月別結果に含まれるオッズ、`final_odds` は日別の `9999` について、結果取得済みレースのうち何件に保存されているかを確認します。

4. `votes` の分母は昨日までの60日間にある結果取得済みのJRAレースです。期間指定時はその範囲との共通部分を使います。月次バッチ前の未取得分や、まだ公開されていない分も欠損に含みます。

- 取得率 `coverage_pct` は 0〜100 で、分母がゼロなら `null` です。結果は昨日までの保存済みJRAレース、取得済みの結果と月別の欠損 ID の和集合から確認済みの取りやめを除いた数が分母です。今日以降の未確定の出馬表は欠損に含めません。オッズは結果取得済みのレース、馬は出走データの異なる馬 ID が分母です。保存記録が一切ない開催は判定できません。
- `limit` は各 `missing_ids` または `ids` の最大表示件数（既定 100、0〜1000）です。欠損件数や取得率には影響しません。`duplicates` は同じキーの2件目以降の件数です。馬プロフィールの重複は常にマスタ全体を調べます。
