# INSTALL_FOR_CHATGPT.md — 導入手順

## 前提

- Python 3.10以上、Linux/macOS（書き換え系コマンドは `fcntl` が必要。Windowsでは拒否されます）
- 追加パッケージ不要（標準ライブラリのみ）

## 手順

```bash
git clone https://github.com/hiromu2001/chronos-loop-chatgpt.git
cd chronos-loop-chatgpt
python3 scripts/setup_chatgpt.py
python3 scripts/setup_chatgpt.py --check
```

`setup_chatgpt.py`（install）は冪等で、次を行います。

1. `private/`（個人データ置き場、git管理外、権限0700）を作成
2. 旧パス `config/domains.local.json` があれば `private/` へ**コピー**（元は消さない。衝突時は何も変更せずNG）
3. `private/domains.local.json` をテンプレートから作成（既存は触らない）
4. `private/settings.json` に足りないキーだけ補う（既存の値・固定した担当・CLI許可は変えない）
5. 台帳を初期化（v1なら移行、破損なら**何もせず**NGを表示）
6. 自己テストを**一時ディレクトリ**で実行（本番の `private/` には触れない）

`--check`（診断）は何も書かず、各項目を `OK / WARN / NG / UNKNOWN` と理由で表示します。NGがあれば終了コード1。

## 分野・目標の設定

`templates/domains.example.json` を参考に、自分の分野と目標を `private/domains.local.json` に書きます。
分野の例: 研究／勉強／健康／予定・生活／個人開発／趣味／キャリア。

## 旧パス移行

v1は設定を `config/domains.local.json` に作っていました。v2は `private/` だけを読みます。旧ファイルが残っている場合、中身を確認してから削除してください（削除は本人承認）。両方あって内容が違うときは、どちらを正にするか本人が決めます。

## コマンド早見表

```bash
python3 scripts/ledger.py init
python3 scripts/ledger.py add "タスク名" --owner chatgpt --domain 勉強
python3 scripts/ledger.py start <id> --role review --lease-min 30
python3 scripts/ledger.py renew <id> --token <token>
python3 scripts/ledger.py wait <id> --token <token> --why "結果待ち"
python3 scripts/ledger.py done <id> --token <token> --evidence-file path/to/result.txt
python3 scripts/ledger.py done <id> --token <token> --evidence-text "実行して12件合格を確認した"
python3 scripts/ledger.py fail <id> --token <token> --why "原因"
python3 scripts/ledger.py retry <id> --new-approach "別の方法"
python3 scripts/ledger.py reconcile <id> --outcome not_done --why "結果物なしを確認"
python3 scripts/ledger.py cancel <id> --why "不要になった"
python3 scripts/ledger.py list
python3 scripts/ledger.py show <id>
python3 scripts/ledger.py verify
python3 scripts/ledger.py export --out ledger-export.json
python3 scripts/ledger.py import ledger-export.json
python3 scripts/ledger.py migrate
python3 scripts/ledger.py restore --from-backup
python3 scripts/roles.py show
python3 scripts/roles.py set review external:muse --pin
python3 scripts/roles.py set review auto
python3 scripts/roles.py allow codex --tier 2
python3 scripts/roles.py revoke codex
python3 scripts/check_public.py
```

`import --replace`、`roles.py allow ... --tier 3`（`--ack-external-send --ack-billing` 必須）は本人承認が必要な操作です。

## 終了コード

| コード | 意味 |
|---|---|
| 0 | 成功／冪等（既に存在） |
| 1 | 入力・遷移・証拠の拒否 |
| 2 | 未初期化・破損（何も書き換えない） |
| 3 | 競合（revision・実行中・遅延書き込み） |
| 4 | ロック待ち時間切れ（10秒） |

全コマンドに `--json` を付けると `{"ok","code","revision","task","message"}` を出力します。

## 本番台帳を汚さずに試す

```bash
CHRONOS_PRIVATE_DIR=/tmp/chronos-try python3 scripts/ledger.py init
CHRONOS_PRIVATE_DIR=/tmp/chronos-try python3 scripts/ledger.py add "試し"
python3 -m unittest discover -s tests -q
```

`CHRONOS_PRIVATE_DIR` を付けると、`private/` の代わりにそのディレクトリを使います。
