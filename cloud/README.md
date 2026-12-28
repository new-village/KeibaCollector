# Google Cloud で定期実行する

パソコンが停止している間も収集したい場合は、Cloud Scheduler から Cloud Run Jobs を起動できます。保存先は Cloud Storage です。実行時間や保存容量に応じて料金が発生します。[手元で実行する手順](../README.md)もあります。

| ジョブ | 用途 | 引数を省略した場合 |
|---|---|---|
| `keiba-collector-history` | 学習用の過去データ | 日本時間の前月分 |
| `keiba-collector-entries` | 予想用の出馬表 | 日本時間の今日から7日後まで |

## 初回のみ

課金を有効にした Google Cloud プロジェクトと、リソースを作成できる gcloud アカウントを用意してください。既に構築したプロジェクトで setup.sh を再実行する必要はありません。

```bash
export PROJECT_ID="$(gcloud config get-value project)"
export GITHUB_REPOSITORY="YOUR_GITHUB_ACCOUNT/KeibaCollector"  # 自分のフォークに変更
export REPOSITORY_ID="$(curl -fsS "https://api.github.com/repos/$GITHUB_REPOSITORY" | python3 -c 'import json,sys; print(json.load(sys.stdin)["id"])')"
gcloud services enable --project="$PROJECT_ID" run.googleapis.com artifactregistry.googleapis.com \
  storage.googleapis.com iam.googleapis.com iamcredentials.googleapis.com sts.googleapis.com cloudscheduler.googleapis.com
./cloud/setup.sh
```

最後に表示された `GCP_TARGET` の値を GitHub の Settings → Secrets and variables → Actions → Variables でリポジトリ変数に登録します。値は `プロジェクトID:プロジェクト番号` です。これは秘密情報の保管場所ではありません。

[Workload Identity Federation](https://github.com/google-github-actions/auth) で認証します。専用プロバイダはリポジトリ ID、所有者を含む名前、main ブランチ、ワークフローのパス、イベント種別を検査します。サービスアカウント鍵は不要です。公開リポジトリのログに認証情報や収集データを出さないでください。

## イメージとジョブの更新

自分のフォークで [GitHub Actions](../.github/workflows/image.yml) を有効にします。main への push または main を指定した手動実行で、テスト後にイメージが Artifact Registry に登録されます。プルリクエストではテストだけを実行します。公開されたコミットをチェックアウトして次を実行します。

```sh
export PROJECT_ID="$(gcloud config get-value project)"
JOBS_ONLY=1 ./cloud/deploy.sh "$(git rev-parse HEAD)"
```

`JOBS_ONLY=1` を外すと IAM 認証が必要な[参照API](../docs/api.md)も更新します。ジョブには保存先 `gs://$PROJECT_ID-keiba-collector` への読み書き権限、APIには読み取り権限を与えます。データは `/data` にマウントします。

## 動作確認

次のコマンドはヘルプを表示して終了します。実際に収集するときは `--args=--help` を外します。過去の特定の月だけを取得するには `history` に `--args=2025,06` を指定します。

```sh
for job in history entries; do
  gcloud run jobs execute "keiba-collector-$job" --project="$PROJECT_ID" \
    --region=asia-northeast1 --args=--help --wait
done
```

## 定期実行

例では日本時間の毎日18時に出馬表を更新し、毎月3日の午前4時に前月分を取り込みます。必要な行だけを実行してください。

```sh
ENTRIES_CRON='0 18 * * *' ./cloud/schedule.sh
HISTORY_CRON='0 4 3 * *' ./cloud/schedule.sh
gcloud scheduler jobs list --project="$PROJECT_ID" --location=asia-northeast1
```

指定したジョブにだけ実行権限を付与し、同名のスケジュールを作成または更新します。指定しなかった既存のスケジュールは残ります。構成を切り替える場合は重複した起動がないか一覧で確認してください。

## 保存と再実行

- Scheduler の成功は起動要求が受理されたことを示します。収集の結果は Cloud Run の実行履歴と Cloud Logging で確認します。部分的な取得失敗は正常終了時にも `severity=ERROR` に記録されます。
- 同じ保存先で収集を重ねないでください。ファイルの世代を照合し、他の実行が先に更新していた場合は上書きを避けます。`Concurrent update` が出たら競合相手の終了後に再実行します。
- ローカルで `BATCH_BUCKET`、`LIVE_BUCKET`、`STATS_BUCKET` を設定する必要はありません。デプロイ時に実行先のバケットに合わせて設定します。

## 既存の構成を引き継ぐ場合

従来のジョブ名は引き続き利用できます。`COLLECTOR_JOBS` に空白区切りで対象を指定します。省略時は `history entries` です。既存の `weekly` には `WEEKLY_CRON` を利用できます。単独の `entry` と `odds` には実行時に16桁のレースIDを渡します。

`live` を利用する環境では、更新前に手元の設定をリポジトリ外に保管します。ローカルでは `live --config PATH`、Cloud Run では `LIVE_CONFIG_SECRET` に Secret Manager の `名前:数値バージョン` を指定します。実行サービスアカウントに対象のシークレットの読み取り権限が必要です。起動時刻は `LIVE_CRON` で指定します。`LIVE_ONLY=1` は当該ジョブだけを更新します。イメージには環境別の実行計画を含めません。

処理が中断した場合は `_live/pending/v1/` の一時記録を残してください。次回起動時に未反映分を再処理します。通常の実行が止まっているときは、引数を `--recover-only` に置き換えて復旧だけを実行できます。

個別の[収集記録と復旧](../docs/live.md)は保存先の読み取り権限で確認できます。Cloud Logging では `jsonPayload.failed_items` が部分失敗の件数です。追加記録の品質検査は `jsonPayload.quality_flags`、保存失敗は `jsonPayload.receipt_failures` で確認します。

## REST と MCP のゲートウェイを追加する

`keiba-collector-gateway` は読み取り専用の REST と MCP（Streamable HTTP）を提供します。MCP クライアントにはゲートウェイの URL に `/mcp` を付けて設定し、キーは認証情報の専用入力欄に保存します。通常のチャット、URL、ソースコードには入れないでください。

- `X-API-Key: <キー>` を指定します。Bearer 形式のみ対応のクライアントでは `Authorization: Bearer <キー>` を使えます。どちらか片方だけを送ってください。
- MCP のツールは `statistics`、`vote_statistics`、`votes`、`list_races`、`race_detail`、`live_snapshots`、`quality`、`storage`、`schema` です。同じホストの [REST API](../docs/api.md) と `/openapi.json` にもキーが必要です。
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
