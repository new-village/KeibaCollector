# Cloud Run へのリリース

東京リージョン（asia-northeast1）で、[GitHub Actions](../.github/workflows/image.yml) がテストしたイメージを Artifact Registry に保存します。Cloud Run への反映はコミット SHA を指定して行います。GitHub にデプロイ権限やバケットの読み書き権限は付与しません。

## 初回のみ

課金を有効にした Google Cloud プロジェクトと、リソースを作成できる gcloud アカウントを用意してください。既に構築したプロジェクトで setup.sh を再実行する必要はありません。

```bash
export PROJECT_ID="$(gcloud config get-value project)"
export GITHUB_REPOSITORY="new-village/KeibaAnalyzer"  # フォーク時は変更
export REPOSITORY_ID="$(curl -fsS "https://api.github.com/repos/$GITHUB_REPOSITORY" | python3 -c 'import json,sys; print(json.load(sys.stdin)["id"])')"
gcloud services enable --project="$PROJECT_ID" run.googleapis.com artifactregistry.googleapis.com \
  storage.googleapis.com iam.googleapis.com iamcredentials.googleapis.com sts.googleapis.com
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

対象は専用の Job `keiba-analyzer` と認証必須の Service `keiba-analyzer-api` です。スクリプトはこの2リソースのボリューム・環境変数を設定し直します。バケット `gs://$PROJECT_ID-keiba-analyzer` を [Cloud Storage FUSE](https://cloud.google.com/run/docs/configuring/jobs/cloud-storage-volume-mounts) で /data にマウントします。Job は書き込み可能、Service は読み取り専用です。バケット上で同じ月への同時書き込みは避けてください。

## 動作確認

ジョブは実行時に [引数を上書き](https://cloud.google.com/run/docs/execute/jobs) します。引数なしの起動では年が未指定のためエラーになります。

```bash
gcloud run jobs execute keiba-analyzer --project="$PROJECT_ID" --region=asia-northeast1 \
  --args=collect,--year,2025,--month,6,--limit,1 --wait
gcloud storage ls --recursive "gs://$PROJECT_ID-keiba-analyzer/results/"
URL=$(gcloud run services describe keiba-analyzer-api --project="$PROJECT_ID" \
  --region=asia-northeast1 --format='value(status.url)')
curl -fsS -H "Authorization: Bearer $(gcloud auth print-identity-token)" "$URL/results/2025"
```

同じ年・月を件数制限なしで再実行すれば、保存済みの分を再利用して残りを収集できます。実行時間、ストレージ、イメージ保管などに料金が発生する場合があります。定期実行は設定しません。
