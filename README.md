# Chronos-Loop for ChatGPT Work Mode

ChatGPTのワークモード（作業モード／エージェント作業）に渡すだけで使える、ループエンジニアリング型の個人エージェント基盤です。

Muse向け版: https://github.com/hiromu2001/chronos-loop

## 使い方（ChatGPTに渡すだけ）

1. このリポジトリのURLをChatGPTに渡す
2. こう言うだけ:

> このリポジトリを読んで導入して。設定も任せる。私の分野と目標は聞いて決めて。

ChatGPTが `AGENTS.md` と `INSTALL_FOR_CHATGPT.md` を読んで、設定ファイル作成・台帳初期化・動作確認まで自動で行います。

## できること

目標 → 観測 → 計画 → 実行 → 検証 → 学習 → 次目標、の閉ループで作業を回すよう、`AGENTS.md` で ChatGPT に指示します（ChatGPT側の挙動は保証できません）。道具側が保証するのは、テストで確認した次の機能です。

| 機能 | 内容 |
|---|---|
| 壊れない台帳 | 原子的保存・直前世代の `.bak`・破損時は空で上書きしない・`restore` |
| 二重実行防止 | 同じ作業は追加されない／start は1つだけ成功／token と世代で遅延した実行の書き込みを拒否 |
| 証拠必須 | 実在する1バイト以上のファイルか、偽値でない10文字以上のテキストだけが完了の証拠。`verify` で再照合 |
| 照合待ち（unknown） | リース期限切れは自動で再実行せず、結果物を探して `reconcile` する |
| 担当選択 | `roles.py`: auto推奨・手動固定・外部CLIは段階制許可（既定は起動しない。実外部CLIは現行版では固定保留）。「担当として選択できる(selectable)」と「モデル利用枠・応答可否の実測状態(model_quota。現行版は常に未計測)」は別項目 |
| 公開除外 | `check_public.py` と `.gitignore` で個人データ・秘密の混入を検査 |
| 持ち運び | `export` / `import`（sha256付き。sha256は鍵なしの破損検出用で、真正性の保証ではありません。範囲は `INSTALL_FOR_CHATGPT.md` の「export/import の同一性の保証範囲」） |

## できないこと・制約

| 制約 | 内容 |
|---|---|
| 自動継続 | ChatGPTは常駐・定期起動しません。「止まらない」は**セッション内で**依存しない作業を先に進める、という意味に限ります |
| ファイル永続性 | ChatGPT環境でファイルがセッションをまたいで残る保証はありません［推定］。節目に `export` で補います |
| 外部AIの自動起動 | **現行の公開版では、実外部CLIは版確認（`--version`）を含め一切起動しません**（実機の通信遮断下の版確認・実行引数形状が未検証のため、ソース上の固定値 `REAL_CLI_EXEC_VERIFIED=False` で保留。段3の許可・環境変数・設定では解除できません）。模擬モードも `private/sim-bin/` の模擬仕様だけです。多くの場合 chatgpt 単独で動きます［推定］。`external:*` は引き渡しメモを作るだけで、手渡しです |
| Windows | 書き換え系コマンドは未対応（`fcntl` が必要）。拒否して終了します |
| 証拠の実体 | `import` では証拠ファイルの中身は戻りません（`verify` で MISSING と表示） |

## 構成

| ファイル | 役割 |
|---|---|
| `AGENTS.md` | ChatGPTへの導入・運用指示 |
| `INSTALL_FOR_CHATGPT.md` | 導入手順・コマンド早見表・終了コード |
| `scripts/clcore.py` | パス・検証・原子的保存・ロック |
| `scripts/ledger.py` | 作業台帳CLI |
| `scripts/roles.py` | 担当（モデル）選択 |
| `scripts/setup_chatgpt.py` | 冪等セットアップと診断（`--check`） |
| `scripts/check_public.py` | 公開除外検査 |
| `templates/` | 分野設定・担当設定のテンプレート |
| `tests/` | 受入テスト（unittest） |

## 設計判断

- 台帳はJSON（schema 2）のまま。ファイルを持ち運ぶ前提の環境ではSQLiteのWALファイルが扱いにくく、数百件規模なら読める・差分が見えるJSONが有利なためです。
- 同時書き込みは flock と revision で防ぎます。
- タスクが5,000件を超える、または常時3つ以上のプロセスが同時に書く場合はSQLiteへの移行を検討します（`.gitignore` には先にSQLite系を入れてあります）。

## 手動セットアップ

```bash
python3 scripts/setup_chatgpt.py
python3 scripts/setup_chatgpt.py --check
python3 scripts/ledger.py list
python3 -m unittest discover -s tests -q
```

## ライセンス

MIT
