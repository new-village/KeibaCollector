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

## Google ログインと Muse 連携

`keiba-collector-oauth` は独立した Cloud Run サービスです。Google アカウント固有の `sub` を照合し、許可したユーザーにだけ読み取り用の OAuth アクセストークンを発行します。要求する Google スコープは `openid` だけです。API キーは使用しません。個別の Google 認証情報をチャットやリポジトリに貼り付けないでください。

- 接続確認はゲートウェイの `/` を開き、Google ログインと同意を行います。成功すると `/stats` の結果を表示します。
- Muse ではカスタムコネクターの接続先に `https://<ゲートウェイのホスト名>/mcp` を指定します。Streamable HTTP、OAuth 認可コード方式、PKCE S256、動的クライアント登録を使います。許可する戻り先は Muse の `https://agent.meta.ai/api/hatch/oauth/callback` と自身の `/connected` に限定しています。戻り先が異なる場合は事前に確認が必要です。
- ツールは `statistics`、`list_races`、`race_detail`、`quality`、`storage`、`schema` です。REST でも同じゲートウェイが発行したトークンを `Authorization: Bearer` で指定し、[参照API](../README.md#参照api) の JSON を取得できます。OAuth のメタデータは `/.well-known/oauth-authorization-server` と `/.well-known/oauth-protected-resource/mcp` で確認できます。
- ゲートウェイの認証開始画面と OAuth プロトコルに必要な経路は外部から利用できます。データ経路はトークンを検証し、固定された参照先にだけ、専用サービスアカウントの ID トークンで GET を送ります。`keiba-collector-api` の IAM 認証は維持します。

### 構築と更新

1. Google Auth Platform でウェブアプリ用クライアントを作成します。承認済みリダイレクト URI は `https://keiba-collector-oauth-PROJECT_NUMBER.asia-northeast1.run.app/auth/callback` の1件です。ダウンロードした JSON は Secret Manager の `keiba-collector-oauth` に登録します。
2. 同名の専用サービスアカウントに、このシークレットの `roles/secretmanager.secretAccessor` と、参照 API サービス上の `roles/run.invoker` を付与します。ジョブや収集バケットの権限は不要です。
3. 認証状態専用の非公開バケット `gs://$PROJECT_ID-keiba-collector-oauth` に限り同アカウントに `roles/storage.objectUser` を付与します。FastMCP の暗号化ストアをマウントし、[ライフサイクル設定](oauth-lifecycle.json)で古いオブジェクトを削除します。クライアントシークレットの交換時は再認証が必要です。
4. GitHub Actions のイメージ公開後、許可するアカウントの検証済み Google ID トークンの `sub` を環境変数 `GOOGLE_SUBJECT` に設定し、`PROJECT_ID`、必要に応じて `SECRET_VERSION`（既定 1）を設定して `./cloud/deploy-oauth.sh "$(git rev-parse HEAD)"` を実行します。許可先を変更するときはシークレットと保存済みの認証状態も切り替えてください。
