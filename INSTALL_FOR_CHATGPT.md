# INSTALL_FOR_CHATGPT.md — 導入手順

## 前提

- Python 3.10以上
- 追加パッケージ不要（標準ライブラリのみ）

## 手順

```bash
git clone https://github.com/hiromu2001/chronos-loop-chatgpt.git
cd chronos-loop-chatgpt
python3 scripts/setup_chatgpt.py
```

セットアップが行うこと:

1. `config/domains.local.json` をサンプルから作成（既存は保持）
2. `private/`（個人設定置き場、git管理外）を作成
3. `private/ledger.json`（作業台帳）を初期化
4. 自己テスト（台帳の追加→開始→完了→一覧）を実行して合格を確認

何度実行しても安全です（冪等）。

## 分野・目標の設定

`templates/domains.example.json` を参考に、自分の分野と目標を `private/domains.local.json` に書きます。
分野の例: 研究／勉強／健康／予定・生活／個人開発／趣味／キャリア。自由に追加・変更できます。

## 日常の使い方

```bash
python3 scripts/ledger.py add "タスク名" --owner chatgpt
python3 scripts/ledger.py start <id>
python3 scripts/ledger.py done <id> --evidence "証拠（ファイル名や出力）"
python3 scripts/ledger.py list
```
