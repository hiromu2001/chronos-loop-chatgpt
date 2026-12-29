#!/usr/bin/env python3
"""冪等セットアップ: 設定作成・台帳初期化・自己テスト。"""
import json, subprocess, sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

def main():
    (ROOT / "config").mkdir(exist_ok=True)
    (ROOT / "private").mkdir(exist_ok=True)
    cfg = ROOT / "config" / "domains.local.json"
    if not cfg.exists():
        sample = ROOT / "templates" / "domains.example.json"
        cfg.write_text(sample.read_text(encoding="utf-8"), encoding="utf-8")
        print("設定を作成:", cfg)
    else:
        print("設定は既存を保持:", cfg)
    ledger = ROOT / "private" / "ledger.json"
    if not ledger.exists():
        ledger.write_text(json.dumps({"tasks": []}, indent=2), encoding="utf-8")
        print("台帳を初期化:", ledger)
    # 自己テスト
    out = subprocess.run([sys.executable, str(ROOT / "scripts" / "ledger.py"), "list"],
                         capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    print("自己テスト合格")
    print("導入完了。分野と目標を private/domains.local.json に設定してください。")

if __name__ == "__main__":
    main()
