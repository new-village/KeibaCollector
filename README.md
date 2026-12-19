# KeibaCollector

KeibaCollector は、[KeibaScraper 4.0.7](https://github.com/new-village/KeibaScraper) を使って JRA の競馬データを収集し、Parquet 形式で保存する**データ収集用のバッチ**です。出馬表、レース結果、払戻、全8券種のオッズ、競走馬のプロフィールと過去走を扱います。

ローカルでは Python から実行して指定のディレクトリに保存できます。Google Cloud では同じコンテナイメージから5つの Cloud Run Job を実行し、Cloud Storage に保存します。統計・収集状況・レースを確認する[参照用 API](#参照api) は、別の Cloud Run Service `keiba-collector-api` で動作します。

## ジョブ一覧

| 処理 | Cloud Run Job | 引数 | 取得する API と順序 |
|---|---|---|---|
| 過去データ取得 | `keiba-collector-history` | `YYYY`、`YYYY,MM` または `--previous-month`。いずれも `--quick-load` を追加可能 | 各レースの `result` と `odds` を全対象月で処理した後に `horse` |
| 今後1週間の出馬表取得 | `keiba-collector-weekly` | なし | 公開済みの `entry` → 翌日分の `odds` → `horse` |
| 開催当日の収集 | `keiba-collector-live` | 通常はなし。復旧のみ `--recover-only` | 全会場の発走時刻に合わせて `entry`・`odds`・`result` を取得 |
| 出馬表更新 | `keiba-collector-entry` | `RACE_ID` | 指定した1レースの `entry` のみ |
| オッズ取得 | `keiba-collector-odds` | `RACE_ID` | 指定した1レースの `odds` のみ。全8券種を1時点分 |

- `history` の対象は日本時間の昨日までです。年は4桁、月は `01`〜`12` で指定します。月を省略すると年単位で処理します。複数年は1年ずつ順に実行します。
- `weekly` は起動日の日本時間で今日から7日後まで、両端を含む8日分の開催日を調べます。未掲載の出馬表はスキップします。
- `history` と `weekly` は、対象レースの馬IDを重複排除して1頭につき1回だけ `horse` を呼びます。過去走に登場する馬を再帰的に取得することはありません。
- `RACE_ID` は数字16桁のJRAレースIDです。疑似IDは収集ジョブには指定できません。出馬表の更新には掲載中のレースを指定します。

### 登録済みの馬をスキップする（history）

`--quick-load` を付けると、全対象月の `result` と `odds` を通常どおり処理した後、`horses/data.parquet` の `horse_id` 列を一度だけ読み、未登録の馬だけに `horse` を実行します。出走記録に馬IDがあってもプロフィールが未保存なら取得対象です。初回などプロフィールのファイルがない場合は全頭を取得します。ログの `horses`、`skipped`、`to_fetch` で対象・スキップ・取得予定の頭数を確認できます。

登録済みの馬のプロフィールと過去走は更新されません。以前スキップした地方・海外の履歴を補完するときはこのオプションを外してください。毎月の定期実行と `weekly` は従来どおり全対象馬を更新します。

```bash
python -m keiba_collector history 2025 06 --quick-load
gcloud run jobs execute keiba-collector-history --region=asia-northeast1 --args=2025,06,--quick-load --wait
```

Cloud Run で年単位なら `--args=2025,--quick-load`、前月分なら `--args=--previous-month,--quick-load` を使います。

## 定期実行

Cloud Scheduler から次の3ジョブを日本時間（`Asia/Tokyo`）で起動します。

| ジョブ | 実行日時 | 対象 |
|---|---|---|
| `history` | 毎月2日 00:00 | 前月の1か月分。1月2日は前年12月分 |
| `weekly` | 毎週金曜・土曜 20:00 | 起動日から7日後までの公開済み出馬表と競走馬、翌日開催分の前日オッズ |
| `live` | 毎日 08:30 | 当日分。非開催日は一覧を確認して終了 |

Cloud Run の `history` は引数を上書きしない場合に `--previous-month` で起動します。ローカルで同じ期間を指定するには `python -m keiba_collector history --previous-month` を使います。個別の `entry` と `odds` は手動用です。

### 前日オッズ（weekly）

出馬表を保存した後、馬プロフィールの取得前に、日本時間で翌日開催のレースだけを対象に全8券種のオッズを1回ずつ取得します。開催日別の履歴に `race_id + 0000` で保存し、再取得時は前日分だけを置換します。土曜夜は日曜分のみがオッズ取得の対象です。

[JRA の発売時間](https://www.jra.go.jp/dento/direct/instructions/hatsubai.html) は開催日によって異なります。未発売・時刻不明・全券種が空の場合はスキップします。20時の実行で未掲載の場合の自動再取得や、日曜夜の月曜分収集は設定していません。

### 開催当日の収集（live）

毎朝 `race_list` で当日のレースIDを取得し、各会場の第1レースから順に出馬表で発走時刻を確認します。`weekly` の保存データがなくても動作します。1つのプロセスが当日の予定を管理し、次の処理まで待機します。

| 処理 | 発走時刻を基準にしたタイミング | 15:40 発走の例 |
|---|---|---|
| 出馬表の更新 | 50分前 | 14:50 |
| 全8券種のオッズ取得 | 60・30・10分前に各1回 | 14:40、15:10、15:30 |
| 発走直前の全8券種のオッズ取得 | 5〜1分前の各分の10秒・40秒に各1回 | 15:35:10、15:35:40、…、15:39:10、15:39:40 |
| 出馬表での時刻・中止の再確認 | 50・30・10分前 | 14:50、15:10、15:30 |
| レース結果・払戻・返還と全8券種のオッズ（`result`・`odds`） | 20分後 | 16:00 |

- 3会場 × 12レースでは、通常の取得予定は出馬表更新36回、オッズ504回（発走前468回、発走後36回）、結果36回です。50分前は出馬表更新と再確認を1回の取得で行います。同一レースで代表時刻（`source_time`）が同じ場合は、値が変わっていても後の取得分だけを残します。取得予定時刻と実際の取得日時、代表時刻は `Live quote` ログで比較できます。
- 出馬表で最後に確認した発走時刻の20分後に `result` と `odds` を1回ずつ取得します。片方が未掲載でも取得できた方は保存します。結果は月別ファイル、オッズは開催日別の履歴に保存します。
- 発走後のオッズは、代表時刻が取得した結果の発走時刻と一致する場合に月別結果にも反映します。未取得の結果・月別オッズは対象月の `history` で補います。
- 同じ分で予定時刻を迎えた処理は発走前の取得を結果取得より優先し、発走が近い順に実行します。30分前と10分前はそのレースの出馬表で変更・中止を確認してからオッズを取得します。KeibaScraper のアクセス間隔を保ち、取得済みのデータは次の予定時刻を待たずに保存処理に渡します。通信状況によっては予定時刻から遅れることがあります。
- 発走時刻の変更を確認したら、そのレースの出馬表を更新し、新しい時刻から残りの予定を計算し直します。出馬表の掲載終了、時刻不明、全頭取消・除外などを検知したレースはスキップします。変更や中止の検知は取得時の情報に依存します。
- 9:30発走の60分前は、8:30台の起動直後に取得します。8:31以降に再起動しても過去の予定をさかのぼりません。発走前は、10秒の回が未着手のまま40秒になれば40秒の回だけを実行し、分を過ぎた予定は飛ばします。発走前に要求したオッズが発走後に届いた場合は破棄します。通信・解析エラーがあっても他の予定を続行し、最後に失敗を報告します。
- 全予定の完了で終了します。17:00以降は取得を開始しません。16:30発走なら16:50に結果とオッズを取得します。16:40以降の発走は発走後の処理を `history` に任せます。同時に同じ Parquet を更新する手動ジョブや `live` の二重起動は避けてください。

時刻はすべて日本時間（`Asia/Tokyo`）です。各予定は発走時刻から逆算し、待機中も最長5秒ごとに現在時刻を確認します。[live.toml](keiba_collector/live.toml) で稼働時間と取得・再確認の間隔を変更できます。`odds_seconds_last_5_minutes = [10, 40]` は `odds_minutes_before` のうち5〜1分前にだけ適用します。秒の設定がない旧設定ファイルでは毎分0秒の1回です。ローカルでは `python -m keiba_collector live --config PATH` で別の設定ファイルも指定できます。

#### 保存と異常終了からの復旧

`live` は取得した出馬表・オッズ・結果を1件ずつ Cloud Storage の `_live/pending/v1/` に一時記録します。取得側が待つのは一時記録の完了までです。保存専用のスレッドが同じ予定時刻の記録をまとめ、これまでどおり日別の `odds.parquet` と月別の `results.parquet` に反映します。取得終了後も保存完了まで待ちます。

- 対象ファイルがすべて更新できた分だけ一時記録を削除します。強制終了で残った分は、非開催日や時間外を含めて次の起動時に自動で再処理します。既存のユニークキーを使い、復旧時は取得済みの結果や、より新しく取得した同一時刻のオッズを保護します。
- 一時記録が完了する前に停止したデータや、停止中の未取得分は復旧できません。復旧処理は過去の時刻のオッズを再取得しません。
- 手動で復旧する場合は、同じファイルを更新するジョブが停止していることを確認し、次のコマンドを実行します。JRA へのアクセスはありません。

```bash
gcloud run jobs execute keiba-collector-live --region=asia-northeast1 --args=--recover-only --wait
```

## APIと保存先のマージマトリックス

**REPLACE** はユニークキー単位の DELETE & INSERT です。未登録なら追加し、登録済みならレコード全体を置換します。項目単位の補完はしません。表の「—」は書き込みなしです。

| KeibaScraper API | races | runners | payouts・refunds | odds | horses |
|---|---|---|---|---|---|
| `entry` | REPLACE | REPLACE | — | — | — |
| `result` | REPLACE | REPLACE | REPLACE | — | — |
| `horse` | 結果未取得のみ REPLACE | 結果未取得のみ REPLACE | — | — | REPLACE |
| `odds` | — | — | — | REPLACE | — |

**`horse` の過去走と `weekly` の出馬表更新は、保存済みの `result` があるレースを丸ごと除外します。** 手動の `entry` ジョブは従来どおり指定レースを置換します。 実際に `horse` を呼んだ馬のプロフィールは毎回更新します。対象期間外でも結果未取得の過去走は開催年月のファイルに保存します。JRAレースは後日 `history` で結果を取得するとその成績が反映されます。

## 疑似レースID

KeibaScraper 4.0.5 から、地方・海外などJRAの結果リンクがない過去走にも開催日があれば疑似IDが付きます。例は園田の `20260522XLW5Q23W` です。先頭8桁が開催日、9文字目が `X`、末尾7文字は英大文字と数字2～7です。JRAの数字16桁のIDと同じ月別ファイルに保存し、一覧・詳細から参照できます。疑似IDだけで中央・地方・海外の開催区分を断定することはできません。

- 疑似IDの行は `horse` からのみ保存し、`has_result=false` です。出走馬は取得した馬に限られます。結果・オッズの取得対象や月次の完了判定には含めません。
- [ID生成規則](https://github.com/new-village/KeibaScraper/blob/v4.0.5/Schema.md#synthetic-race-ids) の5項目が同じ別レースは同一IDになり得ます。取り込み時は同じレースとして扱うため、出走馬を比較する際には注意してください。
- 既存ファイルの変換は不要です。以前スキップした履歴は対象馬の次回取得時に保存します。収集済みの月を指定して `--quick-load` なしで `history` を再実行すると、JRAの結果とオッズが揃っている月も対象馬の履歴を更新します。

## ユニークキー

| 保存対象 | ユニークキー | 置換単位 |
|---|---|---|
| `races` | `race_id` | 1レース |
| `runners` | `race_id + horse_id` | 1レースの1頭。片方の馬IDがない場合のみ馬番で照合 |
| `payouts`・`refunds` | `race_id` | レースの払戻・返還一覧 |
| `odds` | `race_id + source_time` | 代表時刻（日本時間の4桁 `HHmm`）ごとの全8券種 |
| `horses` | `horse_id` | 1頭のプロフィール・血統 |

取得元をキーに含めません。同じレースでも、今回受け取っていない馬の行や別時刻のオッズは保持します。[判定例と例外](docs/merge-rules.md)

## Cloud Run での実行

[初期構築とリリース手順](cloud/README.md) に従ってデプロイします。実行例はそれぞれ独立しています。同じファイルへの同時書き込みを避けるため、実行完了を待ってから次を起動してください。

```bash
gcloud run jobs execute keiba-collector-history --region=asia-northeast1 --args=2025,06 --wait
gcloud run jobs execute keiba-collector-history --region=asia-northeast1 --args=2025 --wait
gcloud run jobs execute keiba-collector-weekly --region=asia-northeast1 --wait
gcloud run jobs execute keiba-collector-live --region=asia-northeast1 --wait
gcloud run jobs execute keiba-collector-entry --region=asia-northeast1 --args="$RACE_ID" --wait
gcloud run jobs execute keiba-collector-odds --region=asia-northeast1 --args="$RACE_ID" --wait
```

### 再実行と欠損

- `history` は保存済みの結果と月別オッズを再利用します。処理済みの月も馬IDを読み出すため、馬の取得中に停止した場合は同じ引数でやり直せます。通常は馬プロフィールも再取得します。`--quick-load` では未登録の馬だけを取得します。
- 月別ファイルの `pending_results` は出馬表や過去走だけがあるJRAレース、`missing` は結果の取得に失敗したレース、`missing_odds` は結果取得済みで月別オッズがないレースです。次回の対象期間に含まれる場合に再試行します。`closed` は過去月の処理を終えたことを示し、欠損の有無は別に確認します。
- `history` は KeibaScraper の取得エラー（未掲載・通信・解析など）があっても、成功したデータを保存し、残りの処理を続けます。`race_list` が失敗した月はスキップし、`result` が失敗した場合はそのレースのオッズも次回に回します。`odds` が失敗しても結果は保存し、`horse` が失敗しても次の馬を取得します。
- `weekly` も KeibaScraper の取得エラーを記録して後続の処理を続けます。`race_list` は失敗した日だけを飛ばします。`entry` や前日 `odds` の失敗は他のレースに影響しません。翌日のレースIDが分かれば、出馬表に失敗しても前日オッズを取得します。`horse` は失敗した馬だけを飛ばし、成功した馬の情報を保存します。
- `history` と `weekly` は、終了時に失敗があれば、合計件数と失敗一覧を `ERROR` で出力します。1件ごとに API 名、対象の年月・日付・レースID・馬IDのいずれか、例外名、理由を記録します。取得エラーだけの場合は正常終了するため、収集漏れはログで確認してください。
- 保存はファイル単位です。書き込みの失敗、ID の不一致、過去月のレース一覧が空の場合などは異常終了します。JRA の利用条件を確認し、KeibaScraper の既定のアクセス間隔を守ってください。

Cloud Logging で `weekly` の失敗一覧を確認するには、対象の実行時間を指定し、次の条件で検索します。`history` の場合はジョブ名を `keiba-collector-history` に変更します。馬のみに絞る場合は `jsonPayload.api="horse"` を追加します。

```text
resource.type="cloud_run_job"
resource.labels.job_name="keiba-collector-weekly"
severity=ERROR
```

## ローカル実行

Python 3.13 を使用します。Cloud Run と同じ5つの処理をサブコマンドで選択します。

```bash
python3.13 -m venv .venv
source .venv/bin/activate
pip install -r requirements-dev.txt
python -m pytest -q
python -m keiba_collector history 2025 06
python -m keiba_collector weekly
python -m keiba_collector live
python -m keiba_collector entry "$RACE_ID"
python -m keiba_collector odds "$RACE_ID"
python -m keiba_collector api
```

別の端末で `curl "http://localhost:8080/stats/monthly?year=2025"` を実行すると、月ごとの件数と処理状況が確認できます。ヘルスチェックは `GET /health`、API 仕様は `/docs` です。ローカルでは認証を行いません。

### オッズを時系列で保存する

`odds` は1回につき、指定した各レースの現時点のオッズを取得します。出馬表や結果の先行登録は不要です。発売中に同じレースIDで繰り返し実行すると履歴が増えます。過去の発走前オッズを遡って取得することはできません。

同じレースを前日から追うと、前日以前のオッズは最後に取得した1回分、当日のオッズは更新時刻ごとに1回分が残ります。次は発走時刻が9時40分の場合です。

| 取得したオッズ | 代表時刻 | 保存の動作 | 累計行数 |
|---|---|---|---|
| 前日 09:05 | `0000` | 前日分を追加 | 1 |
| 前日 18:00 | `0000` | 前日分を置換 | 1 |
| 当日 09:05 | `0905` | 当日分を追加 | 2 |
| 当日 09:10 | `0910` | 当日分を追加 | 3 |
| 最終・確定 | `0940` | 最終値を追加 | 4 |

キーには KeibaScraper の `OddsData["source_time"]` を使います。発走時刻は最終値を並べるための時刻です。実際に取得した日時は `collected_at` で確認できます。代表時刻が不明な場合や全券種が空の場合は履歴を追加しません。発走直前と最終値のキーが同じ場合は、後から取得した内容が残ります。

## 参照API

[API キーで Muse に接続](cloud/README.md#api-キーで-muse-に接続) する場合は、読み取り専用ゲートウェイの `/mcp` を指定します。REST も同じキーで利用できます。

`keiba-collector-api` は保存済みの Parquet とそのメタデータだけを読みます。参照時に JRA への問い合わせやバッチ起動は行いません。Cloud Run は IAM 認証が必要です。呼び出し例は [Cloud Run の動作確認](cloud/README.md#動作確認) を参照してください。

| GET | 内容 |
|---|---|
| `/races?date=2026-11-01` | 日本時間の指定日に開催される保存済みレース。発走時刻順、時刻未定は最後 |
| `/races/{race_id}` | 数字16桁のJRA ID または疑似IDで `race`、馬番順の `runners`、`has_result` を取得 |
| `/stats` | 全期間または指定期間の件数とデータの鮮度 |
| `/stats/yearly` | 年別の配列（`year` は数値） |
| `/stats/monthly?year=2026` | 年月別の配列。年を省略すると全期間 |
| `/stats/daily?year=2026&month=11` | 開催日別の配列 |
| `/stats/storage` | 全体とデータ別のファイル数、バイト数、最終更新日時 |
| `/quality?year=2026&month=11&limit=100` | 取得率、欠損件数・ID、重複件数 |
| `/schema` | 論理データごとの一意キーと Parquet の列型 |
| `/health` | 稼働確認 |
| `/openapi.json`、`/docs` | OpenAPI 定義と対話形式の API ドキュメント |

### レースの検索

ローカルで指定日の一覧から先頭のレースを選び、出走馬を確認する例です。

```python
import requests

base = "http://localhost:8080"
response = requests.get(f"{base}/races", params={"date": "2026-11-01"}, timeout=30)
response.raise_for_status()
cards = response.json()["races"]
if cards:
    detail = requests.get(f"{base}/races/{cards[0]['race_id']}", timeout=30)
    detail.raise_for_status()
    print(detail.json())
```

一覧は `date`、`count`、`races` を返します。該当日が未収集の場合も一覧は空配列です。詳細は未登録なら HTTP 404、不正な日付や ID は HTTP 422 です。時刻は日本時間の `HH:MM`、不明な値は `null` です。出馬表や馬の過去走だけが保存されたレースは `has_result=false` で、出走馬が一部しか登録されていない場合があります。詳細に時系列オッズは含みません。

### 集計と品質の読み方

`/stats`、`/stats/daily`、`/quality` は全期間、年指定、年月指定に対応します。月だけの指定はできません。時系列の配列にはデータまたは欠損記録がある期間だけが入ります。

全体・年別・月別・日別で次の9項目を返します。MCP の `statistics` は `period` に `total`（既定）、`yearly`、`monthly`、`daily` を指定できます。年別一覧は `yearly`、1年の合計は `total` と `year` を使います。

| 項目 | 計算方法 |
|---|---|
| `races` | 月別ファイルの全レース数。以下の2項目の合計 |
| `jra_races` | 数字16桁のJRAレース数 |
| `synthetic_races` | 地方・海外などの疑似IDのレース数 |
| `results` | 結果取得済みのJRAレース数 |
| `runners` | 延べ出走記録数 |
| `horses` | 全期間では馬プロフィールの実頭数。期間別では、その期間の出走記録に登場し、プロフィールもある馬の実頭数。年内に複数月出走しても年別では1頭 |
| `payouts` | 払戻明細数 |
| `odds` | 日別オッズ履歴の保存行数。1レースの1時点が1件 |
| `odds_races` | 日別オッズ履歴にある `race_id` の種類数。確定分だけでも1レース。結果未取得のレースも含む |

例えば2レースでそれぞれ3時点と1時点を保存した場合、`odds=4`、`odds_races=2` です。集計期間は開催日で決まります。買い目の明細は集計時に読み込みません。

鮮度の4項目は対象データがなければ `null` です。

- `earliest_race_date` は保存済みレースの最古の開催日で、疑似IDを含みます。
- `latest_result_date` は結果取得済みJRAレースの最新開催日です。
- `latest_entry_date` は保存中の出馬表の最新開催日です。取得元の列がないため、結果未取得で発走時刻があるJRAレースから判定します。結果に置き換わった出馬表や時刻不明の行は含みません。
- `latest_odds_at` は日別履歴の実際の取得日時 `collected_at` の最大値（日本時間）です。

年別集計は `/stats/yearly`、月次の処理状況は `/stats/monthly?year=2026`、欠損IDは `/quality?year=2026&month=11` で確認できます。月別の `closed` は過去月の処理が済んだかどうか、`before` は直近の月次処理の対象外となる最初の日付です。未処理の場合はそれぞれ `false` と `null` です。

- 取得率 `coverage_pct` は 0〜100 で、分母がゼロなら `null` です。結果は昨日までの保存済みJRAレース、取得済みの結果と月別の欠損 ID の和集合が分母です。今日以降の未確定の出馬表は欠損に含めません。オッズは結果取得済みのレース、馬は出走データの異なる馬 ID が分母です。保存記録が一切ない開催は判定できません。
- `limit` は各 `missing_ids` の最大表示件数（既定 100、0〜1000）です。欠損件数や取得率には影響しません。`duplicates` は同じキーの2件目以降の件数です。馬プロフィールの重複は常にマスタ全体を調べます。

## データ形式

保存先は `DATA_DIR`（ローカル既定値は `./data`、Cloud Run はバケットをマウントした `/data`）です。`--data-dir` で上書きできます。

```text
horses/data.parquet
odds/year=2025/month=06/day=01/odds.parquet
results/year=2024/month=12/results.parquet
results/year=2025/month=01/results.parquet
```

`horses/data.parquet` は1行が1頭のプロフィールです。`results.parquet` は1行が1レースです。16文字の文字列 `race_id` をキーとし、Race の各フィールドに加えて、取得済みの `runners` と券種別の `odds` をネストしています。買い目の `numbers` は枠連だけ枠番で、それ以外は馬番です。複勝とワイドは `odds_min`・`odds_max` を使います。月別の `odds` には `live` の発走後または `history` で取得した1回分が入ります。`odds` ジョブは日別の履歴だけを更新します。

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
