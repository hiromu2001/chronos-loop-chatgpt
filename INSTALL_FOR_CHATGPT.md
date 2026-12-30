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
python3 scripts/ledger.py recovery-ack --why "結果物なしを確認した"
python3 scripts/roles.py show
python3 scripts/roles.py set review external:muse --pin
python3 scripts/roles.py set review auto
python3 scripts/roles.py allow codex --tier 2
python3 scripts/roles.py revoke codex
python3 scripts/roles.py exec codex --role review --task <id> --token <token> --prompt-file prompt.txt
python3 scripts/check_public.py
python3 scripts/check_public.py --release
python3 scripts/check_public.py --release --worktree
python3 scripts/check_public.py --compare-dist <配布ツリー>
```

`import --replace`、`roles.py allow ... --tier 3`（`--ack-external-send --ack-billing` 必須）は本人承認が必要な操作です。

- `restore` は実行権を戻しません（running/waiting および開始有無を確定できない ready を unknown に隔離）。`reconcile`（done/not_done）で照合し、`recovery-ack` するまで `start` は拒否されます（cancel だけでは解除できません）。
- 復旧は台帳本体・`.bak` とは独立した確定記録 `private/settled.json`（保護対象・手で消さない）も使います。`restore` は、確定済み（done/cancelled）の結果と元証拠の保護、業務キーごとの失敗回数、消費済み承認、`.bak` より後に追加された作業（unknown として戻す）を巻き戻しません。確定記録を読めない場合は ready の作業も unknown へ隔離します。`import` も確定記録の続きでなければ拒否します（失敗回数の上限は `restore`/`.bak` のみの `import` でも迂回できません）。解除前に再度 `restore` しても未解決の隔離・消失実行・消失作業は引き継がれます。
- `recovery-ack` は、台帳へ戻らなかった消失作業は `--confirm-lost-task <ID>`、実行ロックが無く終了を確認できない外部実行は `--confirm-lost-exec <ID>` を、確認したIDごとに付けたときだけ解除できます（`--why` も必要）。timeout・終了確認不能の実行記録は終了の確定とみなしません。
- `waiting` への `done`/`fail` は現行の `--handoff-id`＋`--generation`、`--token`、または `--manual-confirm --why <5文字以上>` が必要です。
- 3回失敗後の再実行は `retry` だけでなく `start` でも `--new-approach` が必要です（取消し＋再追加でも回避できません）。
- `roles.py exec` は台帳の running 作業（`--task`/`--token`）に連動し、同じ世代の再送はしません。送信開始時の台帳ID・epoch・世代・実行権・exec_id を終了時に照合し、遅延結果は新世代を変更せず照合記録として保全します。遅延した結果（成功・失敗・認証失敗）は、本文を成功出力として返さず、終了コード3で終わり、CLI設定も変更しません。許可の取消しと起動は同じ設定ロックの下で確定順序が決まり、起動直前の最終確認から起動までの間に取消し・再許可は割り込めません。外部処理は実行ロックを継承するため、実行親が失われても外部処理が終了するまで再送・手動確定は拒否されます。許可は固定した実行ファイルと `args` を含む署名に結び付きます。
- **実外部CLIは、版確認（`--version`）を含め一切起動しません**（実機の通信遮断下の版確認・実行引数形状が未検証のため、ソース上の固定値で保留。環境変数・設定・運用では解除できません）。未検証の実CLIは段2以上へ昇格させず、`auto` でも選びません。試験用の模擬モード（`CHRONOS_EXEC_SIMULATION=1`、本人が明示した試験時のみ）でも、起動できるのは `private/sim-bin/` 直下のデータ駆動の模擬仕様（JSON、`"format": "chronos-sim-cli-1"`、リンク不可・64KB以下）だけです（固定の専用ワーカーが空の環境で読み、仕様の中身をシェルとして実行しません）。模擬仕様の `signal_file` は新規作成のみで、既に存在するファイルは（空でも）開き直さず起動を拒否し、`mark_file` は模擬専用の印だけのファイルにしか追記しません。PATH上の実CLIは探しも起動もしません。外部担当には手動引渡し（`external:*`）を使います。
- 外部実行の開始・終了は台帳とは別に `private/exec/begin-*.json` / `end-*.json` へ永続記録され、`import --replace` は、生存中の外部実行がある間は拒否（コード3）、台帳が現行の『続き』（同じ台帳ID・履歴の前方一致・確定済みdone・試行数・実行IDを保持）でなければ拒否します（古いexportで実行履歴・完了・失敗回数は戻せません）。別の台帳へ置換する場合は、本人が現行の `ledger.json` と `.bak` を退避してから取り込みます。
- 新しい方法（`--new-approach`）の承認は、業務キーと試行番号に固定され、一回の開始で消費されます（再利用できません）。
- `show`/`list`/`export` は実行権トークンを出力しません（`start` の応答だけが返します）。`export --out` は台帳登録済みの証拠ファイルも上書きできません。
- `verify` は未検証の旧証拠（LEGACY）のみでも終了コード1を返し、`--json` では `status: "LEGACY"` / `verified: false` で区別します。
- `check_public.py` はコミット予定の内容（git index）とステージ済み `.gitignore` を検査し、検査不能なものは例外にできず NG にします（公開判定は検査不能0件）。例外は `.publiccheck-allow` に `rule|path|行のsha256|理由` で書きます（NG行に書き方が出ます）。公開前は、確定インデックス（`--release`）・作業ツリー（`--release --worktree`）・配布ツリー（`--compare-dist <DIR>`：一覧とSHA-256の一致、必須ファイル全件、バイトコード0）を全て実行します。

## 終了コード

| コード | 意味 |
|---|---|
| 0 | 成功／冪等（既に存在） |
| 1 | 入力・遷移・証拠の拒否 |
| 2 | 未初期化・破損（何も書き換えない） |
| 3 | 競合（revision・実行中・遅延書き込み） |
| 4 | ロック待ち時間切れ（10秒） |
| 5 | 置換済みだが永続化（fsync）を確認できない／I/O失敗 |

全コマンドに `--json` を付けると `{"ok","code","revision","task","message"}` を出力します。

## 本番台帳を汚さずに試す

```bash
CHRONOS_PRIVATE_DIR=/tmp/chronos-try python3 scripts/ledger.py init
CHRONOS_PRIVATE_DIR=/tmp/chronos-try python3 scripts/ledger.py add "試し"
python3 -m unittest discover -s tests -q
```

`CHRONOS_PRIVATE_DIR` を付けると、`private/` の代わりにそのディレクトリを使います。
