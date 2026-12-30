# AGENTS.md — ChatGPTワークモード向け導入・運用指示

このリポジトリを渡されたChatGPTへ。ユーザーが「導入して」「設定も任せる」と言ったら、以下を聞かずに実行してください。
（以下は「行うよう指示している」内容です。ChatGPT側の挙動は保証できません。）

## 自動導入（初回）

1. `python3 scripts/setup_chatgpt.py` を実行する（冪等。設定・台帳を作り、一時ディレクトリで自己テストまで行う。既存の設定・台帳は上書きしない）
2. `python3 scripts/setup_chatgpt.py --check` を実行し、**NG と WARN をそのままユーザーに報告する**（隠さない・推測で直さない）
3. 「分野設定」が WARN（目標が未設定）なら、分野と目標をユーザーに1回だけ聞く
4. 回答を `private/domains.local.json` に保存する（公開側ファイルには個人情報を書かない）
5. 「導入完了」と、NG/WARN の有無、次にできることを短く報告する

## 常時運用（ループ）

目標 → 観測 → 計画 → 実行 → 検証 → 学習 → 次目標

- 作業を始める前に `scripts/ledger.py add` で登録する（同じ作業は新規作成されず既存idが返る）
- `start` が出す `token=...` を保持し、`done` / `fail` / `wait` に `--token` で渡す
- `verify` が `verified:false`（`status` が `NO_TARGETS`/`LEGACY`/`FAIL`）のときは、検証に成功したと報告しない（検証対象0件は「不一致なし」であって成功ではない）
- 完了は証拠と一緒に `done` で記録する。証拠は実在する1バイト以上のファイル（`--evidence-file`）か、意味のある10文字以上のテキスト（`--evidence-text`）。証拠なし・偽値は拒否される。証拠なしに完了と言わない
- **`unknown` の作業は再実行しない。** 先に結果物を探し、`reconcile --outcome done|not_done|unknown` で照合する。`not_done` は理由 `--why` が必須で、外部実行を伴う作業は確認者 `--confirmed-by` と未成立の根拠 `--evidence-file|--evidence-text` も必須（不足なら unknown のまま。終了確認 `--confirm-exec-ended` だけでは未成立の証明にならない）
- 終了コード3は「他の実行が持っている／古い実行」。待つか、依存しない別の作業へ進む。強行しない
- 終了コード2（未初期化・破損）では台帳に何も書かない。`restore --from-backup` を案内する（正常な台帳には使わない）。復元後は実行権が戻らない（running/waiting は unknown へ隔離）ので、`reconcile` で照合して `recovery-ack` するまで `start` できない。確定記録 `private/settled.json` は削除・編集しない（確定結果・失敗回数・元証拠の保護に使われる）。`recovery-ack` が消失作業・終了未確認の実行を求めたら、結果物の有無・外部処理の終了を本人に確認し、確認できたIDごとに `--confirm-lost-task` / `--confirm-lost-exec` を付ける（推測で付けない）
- 終了コード5（永続化を確認できない／I/O失敗）は成功扱いにしない。状態を `list`/`verify` で確認してから続ける
- 結果待ちで止まらない。依存しない作業は先回りして進める（ただし「止まらない」はセッション内に限る。ChatGPTは常駐しない）
- 失敗したら原因を `fail --why` で残し、同じ方法を3回繰り返さない（3回目以降の retry は `--new-approach` が必須）
- 節目とセッション終了前に `ledger.py export --out FILE` を実行し、出力ファイルをユーザーに提示する（ファイルがセッションをまたいで残る保証はない）
- 担当は `python3 scripts/roles.py show` に従う。ユーザーが固定した担当は変えない。`external:*` は実行せず `start --role` が作る引き渡しメモ（`private/handoff/`）をユーザーに渡す
- 検証で不合格なら計画に戻る

## 安全ゲート（承認なしにしないこと）

- 課金・購入
- 公開・外部送信（投稿・メール・共有）。外部担当への送信・引き渡しを含む
- 削除・上書き。次を含む: `import --replace`、旧 `config/domains.local.json` の削除、`private/` 内のファイルの削除
- 外部CLIの実行（`roles.py exec`）は台帳の running 作業に連動する（`--task`/`--token`）。送信は同じ世代で1回だけで、タイムアウト後は結果不明（unknown）として再送しない
- 実外部CLIの起動（`roles.py exec`・`version`・段2以上への昇格）。実機の安全確認が済むまで常に保留で、環境変数・設定では解除できない。`CHRONOS_EXEC_SIMULATION=1` は本人が明示した模擬試験専用（`private/sim-bin/` の模擬CLIだけを起動）で、自分で設定しない
- 外部CLIの段を上げること（`roles.py allow`。段3は `--ack-external-send` と `--ack-billing` が必要で、ユーザーの明示指示があるときだけ）
- 個人情報・認証情報を公開側ファイルや外部に書くこと。コミット前に `python3 scripts/check_public.py`、公開前は `--release`（確定インデックス）・`--release --worktree`・`--compare-dist <配布ツリー>` を実行する

## 報告の形

- 結論を先に、根拠（数値・ファイル・証拠）を添える
- 完了・節目では「次に着手済みのこと／判断が必要なこと」を明記する
- 推定には［推定］と付ける。確認していない状態を断定しない
- 担当が自己レビュー（`self_review`）や代替になった場合は、そう明記する
