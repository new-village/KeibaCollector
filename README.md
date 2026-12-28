# KeibaCollector

KeibaCollector は、[KeibaScraper 4.2.0](https://github.com/new-village/KeibaScraper) を使って JRA の競馬データを収集し、Parquet 形式で保存する**データ収集用のバッチ**です。出馬表、レース結果、払戻、全8券種のオッズと確定発売票数、競走馬のプロフィールと過去走を扱います。

ローカルでは Python から実行して指定のディレクトリに保存できます。Google Cloud では同じコンテナイメージから5つの Cloud Run Job を実行し、Cloud Storage に保存します。統計・収集状況・レースを確認する[参照用 API](#参照api) は、別の Cloud Run Service `keiba-collector-api` で動作します。

## ジョブ一覧

| 処理 | Cloud Run Job | 引数 | 取得する API と順序 |
|---|---|---|---|
| 過去データ取得 | `keiba-collector-history` | `YYYY`、`YYYY,MM` または `--previous-month`。いずれも `--quick-load` または `--votes-only` を追加可能 | 各月の `result`・`odds`・`votes` を処理した後に `horse` |
| 今後1週間の出馬表取得 | `keiba-collector-weekly` | なし | 公開済みの `entry` → 翌日分の `odds` → `horse` |
| 開催当日の収集 | `keiba-collector-live` | 通常はなし。復旧のみ `--recover-only` | 全会場の発走時刻に合わせて `entry`・`odds`・`result` を取得 |
| 出馬表更新 | `keiba-collector-entry` | `RACE_ID` | 指定した1レースの `entry` のみ |
| オッズ取得 | `keiba-collector-odds` | `RACE_ID` | 指定した1レースの `odds` のみ。全8券種を1時点分 |

- `history` の対象は日本時間の昨日までです。年は4桁、月は `1`〜`12` で指定します。`9` と `09` はどちらも9月です。月を省略すると年単位で処理します。複数年は1年ずつ順に実行します。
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

### 確定発売票数（votes）

`history` は [JRAの発売票数PDF](https://www.jra.go.jp/datafile/seiseki/report/) の通常の公開期間に合わせ、日本時間で昨日までの60日間と指定期間が重なる範囲を処理します。対象は結果取得済みのJRAレースです。毎月2日の前月分の定期実行にも含みます。発走前や当日の予測には利用できません。

- 同じ会場・開催日のレースをID順に処理し、KeibaScraper のPDF解析結果を再利用します。発売された券種ごとに全買い目を一括で保存します。未発売の枠連は保存しません。
- 結果がそろった月も票数の未取得分は確認します。すでに票数を保存したレースは再取得しません。1件の取得・解析失敗は他のレースを止めず、最後に `api=votes` と対象IDを記録します。未掲載の場合は公開期間内に再実行してください。
- `--votes-only` は保存済みの結果を参照し、発売票数だけを補います。結果・オッズ・競走馬は変更しません。`--quick-load` との併用はできません。

```bash
python -m keiba_collector history 2026 12 --votes-only
gcloud run jobs execute keiba-collector-history --region=asia-northeast1 --args=2026,12,--votes-only --wait
```

## 定期実行

Cloud Scheduler から次の3ジョブを日本時間（`Asia/Tokyo`）で起動します。

| ジョブ | 実行日時 | 対象 |
|---|---|---|
| `history` | 毎月2日 00:00 | 前月の結果・オッズ・発売票数・馬。1月2日は前年12月分 |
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
| 全8券種のオッズ取得 | 60分前・30分前・10分前の各分の00秒 | 14:40、15:10、15:30 |
| 全8券種の時系列オッズ | 5分前から発走時刻（0分）を経て1分後まで毎分00秒 | 15:35、15:36、15:37、15:38、15:39、15:40、15:41 |
| 出馬表での時刻・中止の再確認 | 50・30・10分前 | 14:50、15:10、15:30 |
| レース結果・払戻・返還と全8券種のオッズ（`result`・`odds`） | 20分後 | 16:00 |

- オッズは通常1レース11回です。3会場 × 12レースでは、出馬表更新36回、オッズ396回（発走前288回、発走時刻と1分後の計72回、20分後36回）、結果36回を予定します。50分前は出馬表更新と再確認を1回の取得で行います。ログの `Live quote` には予定時刻、取得日時、JRAの代表時刻（`source_time`）、日別ファイルの保存キー（`stored_time`）を記録します。
- 出馬表で最後に確認した発走時刻の20分後に `result` と `odds` を1回ずつ取得します。片方が未掲載でも取得できた方は保存します。結果は月別ファイル、オッズは開催日別の履歴に保存します。
- 発走時刻（0分）と1分後のオッズは日別の時系列としてのみ保存します。20分後の代表時刻と、買い目がある全券種の発表時刻が結果の発走時刻（結果未取得なら最後に確認した発走時刻）と一致すれば日別の `9999` に保存し、取得済みの結果にも反映します。一致しない場合は取得分のキーで保存し、月別の欠損は後日の `history` で補います。
- 同時に実行できる処理は、発走前の取得、発走直後の時系列、20分後の結果・確定オッズの順に優先します。各グループでは発走が近い順に実行します。30分前と10分前はそのレースの出馬表で変更・中止を確認してからオッズを取得します。KeibaScraper のアクセス間隔を保ち、取得済みのデータは次の予定時刻を待たずに保存処理に渡します。通信状況によっては予定時刻から遅れることがあります。
- 発走時刻の変更を確認したら、そのレースの出馬表を更新し、新しい時刻から残りの予定を計算し直します。出馬表の掲載終了、時刻不明、全頭取消・除外などを検知したレースはスキップします。変更や中止の検知は取得時の情報に依存します。
- 9:30発走の60分前は、8:30台の起動直後に取得します。8:31以降に再起動しても過去の予定をさかのぼりません。時系列取得は予定の分を過ぎたら開始しません。発走前に要求したオッズが発走後に届いた場合は破棄します。通信・解析エラーがあっても他の予定を続行し、最後に失敗を報告します。
- 全予定の完了で終了します。17:00以降は取得を開始しません。16:30発走なら16:50に結果とオッズを取得します。16:40以降の発走は結果と最終オッズの取得を `history` に任せます。同時に同じ Parquet を更新する手動ジョブや `live` の二重起動は避けてください。

時刻はすべて日本時間（`Asia/Tokyo`）です。待機中も最長5秒ごとに現在時刻を確認します。[live.toml](keiba_collector/live.toml) の `odds_minutes_before` と `odds_minutes_after` は発走前・発走後の分を指定します。後者の0は発走の分です。`odds_window_second = 0` は発走前10分以内と発走時刻以降の観測を各分の00秒に設定します。旧設定の `odds_seconds_last_5_minutes` とは併用できません。ローカルでは `python -m keiba_collector live --config PATH` で別の設定ファイルも指定できます。

[予定枠と保存版の確認](docs/live.md)では、再起動をまたいだ取得状況、同じ分に取得した複数の出馬表やオッズ、券種別の発表時刻を確認できます。取得が重なるときは残り時間に応じてタイムアウトと再試行を減らします。アクセス頻度の設定と予定枠は変えません。

#### 開催後の確認

取得と保存を終えると `Live summary` に今回の実行分を出力します。36レースの全予定が実行時間内に収まり、最初から取得して変更・中止がなければ `odds_due=396` です。前日分や過去の実行分は含みません。再起動前や予定変更で取り消した取得枠は対象外です。

| ログ項目 | 確認内容 |
|---|---|
| `odds_due` / `odds_received` / `missed` | 対象になった取得枠、保存処理に渡した件数、その差。未掲載や期限切れも差に含む |
| `late` / `collisions` | 期限を過ぎて届いた保存対象の件数と、同じ保存キーに重なった余分な件数 |
| `distinct_keys` | この実行で取得した異なる `race_id + source_time` の数 |
| `missing_results` / `missing_finals` | 取得予定があった結果・確定オッズのうち取得できなかったレースID。20分後の時刻不一致も確定分の未取得に含む |
| `skipped` / `errors` / `interrupted` | 出馬表を確認できなかったレース等のID、失敗・期限切れ件数、中断の有無 |

保存処理が失敗したときは完了の集計を出しません。エラーと一時記録の残りを確認してください。保存済みの日別件数は [参照API](#参照api) で確認できます。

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

| KeibaScraper API | races | runners | payouts・refunds | odds | horses | votes |
|---|---|---|---|---|---|---|
| `entry` | REPLACE | REPLACE | — | — | — | — |
| `result` | REPLACE | REPLACE | REPLACE | — | — | — |
| `horse` | 結果未取得のみ REPLACE | 結果未取得のみ REPLACE | — | — | REPLACE | — |
| `odds` | — | — | — | REPLACE | — | — |
| `votes` | — | — | — | — | — | 未取得レースのみ追加 |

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
| `odds` | `race_id + source_time` | 前日 `0000`、実取得分 `HHmm`（JST）、最終 `9999` ごとの全8券種 |
| `votes` | `race_id + bet_type` | 券種の全買い目。明細キーはさらに `numbers` を加える |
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

- `history` は当日分の保存済み結果を維持して昨日までを収集します。過去分の一覧から保存済みの結果が消えたときは引き続き停止します。
- JRA が取りやめを発表した [2026年2月7日の東京8〜12R](https://www.jra.go.jp/news/202602/020708.html) と [2月8日の小倉4R](https://www.jra.go.jp/news/202602/020809.html) は結果の取得・再試行と取得率の分母から除きます。確認したIDは [ids.py](keiba_collector/ids.py) に公式発表とともに登録します。未掲載・解析失敗だけで中止とは判定しません。旧ファイルの `missing` も読込時に区別できます。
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

日別履歴の行の `source_time` は保存用の4桁の文字列です。時系列には実際に取得した日本時間 `collected_at` の時分を使い、秒以下は `collected_at` に保持します。次は9:40発走の例です。

| 取得日時（JST） | JRAの代表時刻 | 行の `source_time` | 保存の動作 |
|---|---|---|---|
| 前日 20:01:04 | 00:00 | `0000` | 前日分を置換 |
| 当日 09:38:01 | 09:37 | `0938` | 時系列を追加 |
| 当日 09:39:02 | 09:37 | `0939` | 代表時刻が同じでも別の分として追加 |
| 当日 09:40:01 | 09:40 | `0940` | 発走時刻の観測 |
| 当日 09:41:02 | 09:40 | `0941` | 発走1分後の観測 |
| 当日 10:00:04 | 09:40 | `9999` | 最終値を追加。再取得時は最終値だけ置換 |

`9999` は時刻に変換しません。買い目内の `source_time` は従来どおりJRA由来の時刻です。最終値とするには、買い目がある全券種で発表時刻が既知で、代表時刻と一致している必要があります。発走前の分析では、[保存版](docs/live.md)の `available_at` も判断時点以前であることを確認します。旧ファイルでは取得日時しか分かりません。

`history` は過去の最終値を `9999` で保存します。単独の `odds` は、全券種の時刻がそろった過去日の値を最終値として扱います。保存済みの発走時刻があれば一致も確認します。当日は保存済みの発走時刻を過ぎ、その時刻に一致することも必要です。過去日の未確定候補、代表時刻不明、全券種が空の場合は保存しません。旧ファイルの行は自動変換しません。旧方式の行の `source_time` は代表時刻で、最終値には発走時刻が入っています。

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
| `/stats/votes?year=2026&month=12` | 発売票数の券種別集計。全期間・年・年月に対応 |
| `/live/{race_id}` | 予定枠・取得履歴・品質。出馬表と結果は `event_id`、オッズはさらに `bet_type` を指定 |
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

### 発売票数を調べる

MCP の `vote_statistics(year=2026, month=12)` と `votes(race_id="2026122007040601", bet_type="win")` は上記の集計と明細に対応します。

`bet_type` は `win`・`place`・`bracket`・`quinella`・`wide`・`exacta`・`trio`・`trifecta` から指定します。省略すると全券種です。`winners_only=true` は的中分だけに絞ります。`markets` は常に全発売券種、`total` は絞り込み後の明細数です。明細は `tickets` に既定50件、最大500件を返します。`next_offset` を次の `offset` に指定し、`null` で終了します。`limit=0` は集計のみです。未取得レースは HTTP 404 です。

`votes` は100円単位の票数、`amount_yen` は円、`vote_share` は得票率（0〜1）、`popularity` は人気順、`is_winner` は的中、`refunded` は返還を示します。返還票は有効票に含めません。票数表示なしの `null` と0票を区別します。買い目に繰り返される `total_votes` は券種全体の値なので、合計には `markets` を使います。

### 集計と品質の読み方

`/stats`、`/stats/daily`、`/quality` は全期間、年指定、年月指定に対応します。月だけの指定はできません。時系列の配列にはデータまたは欠損記録がある期間だけが入ります。

全体・年別・月別・日別で次の件数を返します。MCP の `statistics` は `period` に `total`（既定）、`yearly`、`monthly`、`daily` を指定できます。年別一覧は `yearly`、1年の合計は `total` と `year` を使います。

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
| `advance_odds_races` | 前日以前のオッズ（`0000`）があるレース数 |
| `intraday_odds_races` | 当日の時系列（`HHmm`、発走直後を含む）が1件以上あるレース数 |
| `intraday_odds` | 当日の時系列の行数。前日分と確定分を除く |
| `final_odds_races` | 日別ファイルに確定オッズ（`9999`）があるレース数 |
| `vote_races` / `vote_selections` | 発売票数を保存したレース数・買い目明細数 |
| `total_votes` / `vote_amount_yen` | 返還分を除いた有効票数・金額（円） |
| `refunded_votes` | 返還された票数 |

同じレースに前日・当日・確定があれば各区分に1回ずつ数えます。3区分は取得分をキーとする新形式を前提にしています。旧形式が残る環境では発走時刻で保存した確定値も当日時系列に数えられます。

例えば2レースでそれぞれ3時点と1時点を保存した場合、`odds=4`、`odds_races=2` です。集計期間は開催日で決まります。買い目の明細は集計時に読み込みません。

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

## データ形式

保存先は `DATA_DIR`（ローカル既定値は `./data`、Cloud Run はバケットをマウントした `/data`）です。ローカルでは `--data-dir` で上書きできます。Cloud Run の書き込みは[世代を照合](cloud/README.md#同時更新の扱い)します。

```text
horses/data.parquet
odds/year=2025/month=06/day=01/odds.parquet
votes/year=2026/month=12/day=20/votes.parquet
results/year=2024/month=12/results.parquet
results/year=2025/month=01/results.parquet
```

`votes.parquet` は日別で、1行が1レースの1券種です。票数統計では集計列だけを読み、ネストされた `tickets` は明細取得時に読みます。

KeibaScraper 4.0 系の月別ファイルはそのまま読めます。既存の `incidents`（競走中の出来事等）、`training_center`（調教師の所属）、`blinkers`（ブリンカー着用）のない行は `null` を返します。未記録は非着用の `false` と異なります。次回の月別保存時に新形式にそろえます。結果取得済みのレースを自動で再取得することはありません。

`horses/data.parquet` は1行が1頭のプロフィールです。`results.parquet` は1行が1レースです。16文字の文字列 `race_id` をキーとし、Race の各フィールドに加えて、取得済みの `runners` と券種別の `odds` をネストしています。買い目の `numbers` は枠連だけ枠番で、それ以外は馬番です。複勝とワイドは `odds_min`・`odds_max` を使います。月別の `odds` には `live` の発走20分後または `history` で取得した1回分が入ります。`odds` ジョブは日別の履歴だけを更新します。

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
