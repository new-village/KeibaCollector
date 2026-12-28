# Cloud Run へのリリース

東京リージョン（asia-northeast1）で、[GitHub Actions](../.github/workflows/image.yml) がテストしたイメージを Artifact Registry に保存します。Cloud Run への反映はコミット SHA を指定して行います。GitHub にデプロイ権限やバケットの読み書き権限は付与しません。

## 初回のみ

課金を有効にした Google Cloud プロジェクトと、リソースを作成できる gcloud アカウントを用意してください。既に構築したプロジェクトで setup.sh を再実行する必要はありません。

```bash
export PROJECT_ID="$(gcloud config get-value project)"
export GITHUB_REPOSITORY="new-village/KeibaCollector"  # フォーク時は変更
export REPOSITORY_ID="$(curl -fsS "https://api.github.com/repos/$GITHUB_REPOSITORY" | python3 -c 'import json,sys; print(json.load(sys.stdin)["id"])')"
gcloud services enable --project="$PROJECT_ID" run.googleapis.com artifactregistry.googleapis.com \
  storage.googleapis.com iam.googleapis.com iamcredentials.googleapis.com sts.googleapis.com cloudscheduler.googleapis.com
./cloud/setup.sh
```

最後に表示された `GCP_TARGET` の値を GitHub の Settings → Secrets and variables → Actions → Variables でリポジトリ変数に登録します。値は `プロジェクトID:プロジェクト番号` です。これは秘密情報の保管場所ではありません。

[Workload Identity Federation](https://github.com/google-github-actions/auth) で認証します。専用プロバイダはリポジトリ ID、所有者を含む名前、main ブランチ、ワークフローのパス、イベント種別を検査します。サービスアカウント鍵は不要です。公開リポジトリのログに認証情報や収集データを出さないでください。

## イメージの更新

main への push、または Actions の Test and publish → Run workflow（main）でテスト後にイメージが登録されます。プルリクエストではテストのみ実行します。

```bash
export PROJECT_ID="$(gcloud config get-value project)"
./cloud/deploy.sh "$(git rev-parse HEAD)"
```

[一覧](../README.md#ジョブ一覧) の5つの Job と認証必須の Service `keiba-collector-api` を更新します。Job だけの更新は `JOBS_ONLY=1 ./cloud/deploy.sh "$(git rev-parse HEAD)"` で行えます。バケット `gs://$PROJECT_ID-keiba-collector` を [Cloud Storage FUSE](https://cloud.google.com/run/docs/configuring/jobs/cloud-storage-volume-mounts) で /data にマウントします。Job は書き込み可能、Service は読み取り専用です。

### 同時更新の扱い

`deploy.sh` は `history`・`weekly`・`entry`・`odds` に `BATCH_BUCKET`、`live` に `LIVE_BUCKET` を設定します。それぞれマウント先と同じバケットを指定します。ローカルで作業する場合はこれらの環境変数を設定しないでください。

- 更新対象のファイルを一時領域に読み出し、その世代が変わっていない場合だけ書き戻します。新規作成は対象がまだ存在しない場合だけ成功します。一度に処理するファイルのサイズに応じて一時領域が必要です。
- `live` は競合時に読み直して再試行し、反映できない場合は一時記録を残します。それ以外のジョブでは競合したファイルを上書きせず異常終了します。`Concurrent update` のファイル名とジョブの終了を確認し、競合相手が終了した後で再実行してください。
- ファイル単位で反映します。競合前に保存した他のファイルは残ります。意図的な同時実行や `live` の二重起動は避けてください。

### 参照APIの集計

`deploy.sh` は参照APIのみに `STATS_BUCKET=$PROJECT_ID-keiba-collector` を設定します。集計と容量確認は既存の読み取り権限で Cloud Storage の一覧を取得します。レース検索は従来の読み取り専用マウントを使うため、両方に同じバケットを指定してください。ローカルでは変数を未設定にするとデータディレクトリを使います。

- 各インスタンスは初回に対象ファイルから必要な列を最大10並列で読みます。次回以降も毎回一覧を確認し、変更された世代のファイルだけを読み直します。削除されたファイルは集計から外れます。
- 同じインスタンスでの同時要求は読み込みを共有します。`/stats/storage` は一覧のサイズと更新時刻だけを使います。集計時の対象数、再読込数、読込時間は Cloud Logging の `Stats files=`、`refreshed=`、`seconds=` で確認できます。

## 定期実行の設定

初回のデプロイ後、または時刻の変更時に以下を実行します。既存プロジェクトでは Cloud Scheduler API を有効にしておきます。

```bash
./cloud/schedule.sh
gcloud scheduler jobs list --project="$PROJECT_ID" --location=asia-northeast1
```

[定期実行](../README.md#定期実行) の3件を作成または更新します。専用サービスアカウント `keiba-collector-scheduler` に、対象3ジョブの `roles/run.invoker` を付与します。Cloud Scheduler は OAuth で Cloud Run の実行 API を呼びます。年月は `history` の既定引数 `--previous-month` により起動時に日本時間で計算します。手動で `--args=2025,06` のように指定すると既定引数を上書きできます。

Scheduler の成功は起動リクエストの受理を示します。収集の成否は Cloud Run の実行履歴で確認してください。重複起動のリスクを減らすため、Scheduler の失敗時の再試行は0回です。同じ時間帯の手動実行は避けてください。

### live のみ更新する場合

Python 3.13 の仮想環境で実行します。開始時刻は [live.toml](../keiba_collector/live.toml) の `start_time` を読み取り、毎日同じ日本時間に Scheduler が起動します。設定ファイルはイメージに含まれるため、変更後はイメージの公開と再デプロイが必要です。開始時刻を変更した際は Scheduler にも反映します。

```bash
LIVE_ONLY=1 ./cloud/deploy.sh "$(git rev-parse HEAD)"
LIVE_ONLY=1 ./cloud/schedule.sh
```

8:30〜17:00 の処理時間に余裕を持たせ、Cloud Run のタスク上限を9時間にしています。17:00 の終了判定はアプリで行います。収集中に手動で再起動する際は先行する実行の終了を確認してください。

### live の保存と監視

`deploy.sh` は `live` にだけ `LIVE_BUCKET=$PROJECT_ID-keiba-collector` を設定します。設定時は Cloud Storage クライアントでバケット直下のデータを直接読み書きします。`--data-dir` で出力先のバケットは変更できません。ローカル開発では `LIVE_BUCKET` を未設定にして、データディレクトリ内に一時記録と Parquet を保存します。

- 実行サービスアカウントにはオブジェクトの一覧・読み取り・作成・削除が必要です。通常の Parquet 更新に加え、取得ごとに一時オブジェクトの操作が発生します。`_live/pending/v1/` の未処理ファイルは削除しないでください。
- `live` は読み取った世代番号を条件に Parquet を更新します。競合時は再読込して最大3回まで保存を試みます。他ジョブには共通のロックがないため、同じファイルの同時更新は避けてください。
- Cloud Logging では `delay_seconds` が取得開始の遅れ、`Live journal` が一時記録の所要時間、`Live saved` が保存時間と待機中の予定数、`Live recovery pending` が起動時の未反映件数です。保存失敗時は原因を解消し、[復旧手順](../README.md#保存と異常終了からの復旧)に従ってください。
- 一時記録の作成時に Cloud Storage が返す作成時刻を、送信開始から応答受信までの区間と比較します。区間から2秒を超えて外れる場合は `Live clock skew` を警告します。時計の自動補正は行いません。取得遅延は別途 `delay_seconds` で確認します。

### 収集の抜けを後から調べる

[予定枠と保存版](../docs/live.md)は既存バケットに保存します。通常は成功1件につき圧縮した入力と小さな JSON の2オブジェクト、失敗時は JSON だけが増えます。バケットのバージョニングは不要です。保存期間を決める場合は `live/rows/v1/` と `live/events/v1/` を同じ期間残します。

ジョブの終了状態にかかわらず、Cloud Logging で次の条件に該当する実行を調べられます。`weekly` と `history` の個別エラーは従来どおり `api` と `target` を持ちます。`live` の本文は `jsonPayload.message` にあります。追加記録の失敗は `Live receipt` を含む警告です。品質の検知件数は `jsonPayload.quality_flags`、追加記録の保存失敗件数は `jsonPayload.receipt_failures` に集計します。アラートの設定はありません。

```text
resource.type="cloud_run_job"
resource.labels.job_name=~"^keiba-collector-(weekly|history|live)$"
(jsonPayload.failed_items>0 OR jsonPayload.missed_slots>0 OR jsonPayload.late_slots>0
 OR jsonPayload.unconfirmed>0 OR jsonPayload.interrupted=true
 OR jsonPayload.message:"Live receipt")
```

### 任意の Pub/Sub 連携

通常の収集と参照は Pub/Sub を使用しません。既存の購読先に保存完了を渡したい場合だけ、バケットの Cloud Storage サービスエージェントが発行権限を持つトピックを用意します。同じ設定の重複登録を避け、次の一度限りの設定をデプロイから分離してください。

```sh
gcloud storage buckets notifications create "gs://${PROJECT_ID}-keiba-collector" \
  --project="$PROJECT_ID" --event-types=OBJECT_FINALIZE \
  --object-prefix=live/events/v1/ --payload-format=none \
  --topic="projects/$PROJECT_ID/topics/keiba-live" --skip-topic-setup
```

通知の `attributes.objectId` は JSON への参照です。失敗や中止も含むため、入力の有無は本文の `status` と `snapshot` で確認してください。配信順や回数には依存せず、レース単位で保存済みの版を読み直します。再配信でもファイル名の `event_id` は同じです。人への通知や常駐の受信サービスは作成しません。

## 動作確認

各ジョブはコマンドを固定し、[実行時の引数](https://cloud.google.com/run/docs/execute/jobs) には対象期間やレースIDだけを渡します。次の例では収集せずに起動を確認できます。

```bash
for job in history weekly live entry odds; do
  gcloud run jobs execute "keiba-collector-$job" --project="$PROJECT_ID" --region=asia-northeast1 --args=--help --wait
done
URL=$(gcloud run services describe keiba-collector-api --project="$PROJECT_ID" \
  --region=asia-northeast1 --format='value(status.url)')
curl -fsS -H "Authorization: Bearer $(gcloud auth print-identity-token)" "$URL/health"
```

[収集ジョブの実行例](../README.md#cloud-run-での実行) を参照してください。タイムアウトは過去データ取得が72時間、週間出馬表が4時間、当日収集が9時間、個別の出馬表・オッズが各10分です。Cloud Run タスクの自動リトライは無効です。実行時間、ストレージ、イメージ保管などに料金が発生する場合があります。

## API キーで Muse に接続

`keiba-collector-gateway` は読み取り専用の REST と MCP（Streamable HTTP）を提供します。Muse のカスタムコネクターにはゲートウェイの URL に `/mcp` を付けて設定し、キーは認証情報の専用入力欄に保存します。通常のチャット、URL、ソースコードには入れないでください。

- `X-API-Key: <キー>` を指定します。Bearer 形式のみ対応のクライアントでは `Authorization: Bearer <キー>` を使えます。どちらか片方だけを送ってください。
- MCP のツールは `statistics`、`vote_statistics`、`votes`、`list_races`、`race_detail`、`live_snapshots`、`quality`、`storage`、`schema` です。同じホストの [REST API](../README.md#参照api) と `/openapi.json` にもキーが必要です。
- ゲートウェイはリクエストごとにキーを検証します。内部 API は引き続き IAM 認証を必須とし、ゲートウェイのサービスアカウントで GET のみを送ります。クライアントのキーは転送しません。

### 構築とキーの交換

1. `PROJECT_ID` を設定します。Secret Manager の `keiba-collector-api-key` に、暗号学的な乱数32バイト以上から生成した URL セーフな文字列を保存します。初回は以下のように作成できます。

```bash
python3 -c 'import secrets, sys; sys.stdout.write(secrets.token_urlsafe(32))' | \
  gcloud secrets create keiba-collector-api-key --project="$PROJECT_ID" --replication-policy=automatic --data-file=-
```

2. 専用サービスアカウント `keiba-collector-gateway` に、このシークレットの `roles/secretmanager.secretAccessor` と参照 API サービス上の `roles/run.invoker` を付与します。収集バケットやジョブへの権限は不要です。
3. GitHub Actions がイメージを登録した後、`SECRET_VERSION=1 ./cloud/deploy-gateway.sh "$(git rev-parse HEAD)"` でゲートウェイだけを更新します。キーは起動時にマウントされたファイルから読み取ります。
4. キーに自動の有効期限はありません。交換する際はシークレットに新しいバージョンを追加し、`SECRET_VERSION` にその番号を指定して再デプロイします。接続先のキーも更新し、新版の疎通確認後に旧バージョンを無効化してください。
