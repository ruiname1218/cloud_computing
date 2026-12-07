# AWS会話ロボット

ラズパイのマイクに話しかけると、日本語で音声が返ります。話し終わりはブラウザが自動で検知します。「会話を終える」を押すと、その回の要約をLINE公式アカウントの友だち全員に送ります。

ラズパイのChromiumで `http://localhost:18997/aws-voice/fast` を開き、「会話を始める」を押します。声は会話の合間に切り替えられます。会話用のMacサーバーやEC2は不要です。

[アーキテクチャ図（単体で開けるHTML）](voice-robot/architecture.html)

## 構成

```mermaid
flowchart LR
    Pi["Raspberry Pi<br/>Chromium・USBマイク・HDMI"]
    Auth["AWS IoT Core<br/>認証情報プロバイダー"]
    App["対話用 Lambda<br/>Function URL"]
    ASR["Amazon Transcribe Streaming"]
    Text["Amazon Bedrock<br/>Nova Micro"]
    TTS["Fish Audio<br/>Mizukiのみ Amazon Polly"]
    IoT["AWS IoT Core<br/>要約のトピック"]
    Notify["通知用 Lambda"]
    Line["LINE Messaging API"]
    Pi -->|端末証明書| Auth
    Auth -->|一時認証情報| Pi
    Pi <-->|IAMで署名したHTTPS| App
    App --> ASR
    App --> Text
    App --> TTS
    App -->|会話終了時に要約を発行| IoT
    IoT -->|ルールで起動| Notify
    Notify -->|友だち全員に配信| Line
```

リージョンは `us-east-1` です。ラズパイではローカルの接続プログラムが端末証明書でAWSの一時認証情報を取得し、リクエストに署名します。音声認識・返答生成・要約生成はAWS上で行います。通常の会話ではカメラや映像を使いません。

## ファイル

| ファイル | 役割 |
|---|---|
| [cloud_conversation.py](voice-robot/cloud_conversation.py) | 会話画面を提供するLambda。音声の処理と要約の発行 |
| [aws_conversation.py](voice-robot/aws_conversation.py) | 音声認識、声ごとの口調、応答・要約生成、読み上げの共通処理 |
| [line_delivery.py](voice-robot/line_delivery.py) | IoT Coreから通知を受けるLambda。LINEへの配信 |
| [pi_aws_bridge.py](voice-robot/pi_aws_bridge.py) | ラズパイ内だけで待ち受ける認証付きAWS接続 |
| [conversation/](voice-robot/conversation/) | 会話画面、ハンズフリー録音、音声再生 |
| [deploy/](deploy/) | AWSへのデプロイとラズパイの初期設定 |

## 新しい環境でセットアップ

AWS CLI v2と `uv` を入れた管理端末、AWS側を配備できる認証済みプロファイル、LINE Messaging APIのチャネルアクセストークン、Fish AudioのAPIキーを用意します。ラズパイ側は64ビット版Raspberry Pi OS、Python 3、OpenSSL、SigV4に対応したcurl、Chromiumを使います。

### 1. ラズパイで証明書の申請ファイルを作る

ラズパイにこのリポジトリをクローンし、ルートで実行します。

```bash
sh deploy/pi_setup.sh csr
```

表示された `device.csr` だけを管理端末へコピーします。秘密鍵 `device.key` はラズパイ内に置きます。

### 2. AWSに配備する

管理端末で実行します。`--account-id` と `--profile` は配備先に合わせ、キーとトークンはそれぞれ1行のローカルファイルに入れます。

```bash
uv run deploy/aws_deploy.py \
  --profile robot-admin \
  --account-id 123456789012 \
  --fish-key-file /path/to/fish-api-token \
  --line-token-file /path/to/line-channel-token \
  --device-csr /path/to/device.csr \
  --device-out .device
```

配備スクリプトは2つのLambda、IoT Coreのルール、ラズパイ用のIoT証明書と権限を設定します。LINEとFish Audioのトークンは、AWS Systems Manager Parameter Storeの標準 `SecureString` に保存します。配備時にはLINEメッセージを送りません。同じラズパイを再配備するときは、同じ出力ディレクトリを使うと発行済み証明書を再利用できます。

### 3. ラズパイで起動する

`.device/device.crt` と `.device/aws-bridge-config.json` をラズパイの任意のフォルダへコピーします。ラズパイのリポジトリで実行します。

```bash
sh deploy/pi_setup.sh install /path/to/device-artifacts
```

ラズパイのChromiumで会話画面を開きます。初回はマイクを許可してください。サービスはラズパイのユーザーがログインすると起動します。

## 確認と料金

- ラズパイの端末で `curl -fsS http://localhost:18997/voices` を実行すると、認証付きAWS接続を通じて声の一覧が返ります。
- 会話の要約を送るときだけLINE配信が起きます。LINE公式アカウントの友だちとしてテスト通知の到着を確認できます。
- 配信を伴わない接続確認では、IoT Coreのトピック `cc26/voice-robot/line-summary` に `event_type` が `summary_approved`、`notification_id` がUUID v4、`summary` がテスト用の文字列、`dry_run` が `true` のJSONを発行します。通知用LambdaのCloudWatchログに `line_dry_run_ok` が出れば、LINE APIまで接続できています。
- AWSサービス、Fish Audioの有料低遅延モード、LINEの送信枠は各サービスの利用条件に従います。待機中のマイク音声はラズパイで判定し、発話を検知したときに録音をAWSへ送ります。
