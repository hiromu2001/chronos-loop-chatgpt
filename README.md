# Chronos-Loop for ChatGPT Work Mode

ChatGPTのワークモード（作業モード／エージェント作業）に渡すだけで使える、ループエンジニアリング型の個人エージェント基盤です。

Muse向け版: https://github.com/hiromu2001/chronos-loop

## 使い方（ChatGPTに渡すだけ）

1. このリポジトリのURLをChatGPTに渡す
2. こう言うだけ:

> このリポジトリを読んで導入して。設定も任せる。私の分野と目標は聞いて決めて。

ChatGPTが `AGENTS.md` と `INSTALL_FOR_CHATGPT.md` を読んで、設定ファイル作成・台帳初期化・動作確認まで自動で行います。

## 何ができるか

目標 → 観測 → 計画 → 実行 → 検証 → 学習 → 次目標、の閉ループで作業を回します。

- **止まらない**: 結果待ちの間も、依存しない作業を先回りして進める
- **二重に実行しない**: 作業台帳（ledger）で所有権と実行履歴を一元管理
- **証拠なしに完了としない**: 完了には証拠（ファイル・出力・確認結果）が必須
- **安全ゲート**: 課金・公開・削除・外部送信は、あなたの承認なしに実行しない
- **分野は自由に設定**: 研究／勉強／健康／予定・生活／個人開発／趣味／キャリアなど、使う人が自分の分野・目標を設定できます。個人設定は `private/`（git管理外）に分離されます

## 構成

| ファイル | 役割 |
|---|---|
| `AGENTS.md` | ChatGPTへの自動導入・常時運用指示 |
| `INSTALL_FOR_CHATGPT.md` | 導入手順の詳細 |
| `scripts/setup_chatgpt.py` | 冪等セットアップ（設定作成・台帳初期化・自己テスト） |
| `scripts/ledger.py` | 作業台帳CLI（追加・開始・完了・一覧） |
| `templates/` | 分野設定・目標・振り返りのテンプレート |
| `examples/` | 設定例 |

## 手動セットアップ

```bash
python3 scripts/setup_chatgpt.py
python3 scripts/ledger.py list
```

## ライセンス

MIT
