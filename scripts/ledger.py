#!/usr/bin/env python3
"""作業台帳CLI: 二重実行防止と証拠付き完了のための最小台帳。"""
import argparse, json, sys, uuid
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LEDGER = ROOT / "private" / "ledger.json"

def load():
    if LEDGER.exists():
        return json.loads(LEDGER.read_text(encoding="utf-8"))
    return {"tasks": []}

def save(data):
    LEDGER.parent.mkdir(parents=True, exist_ok=True)
    LEDGER.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

def now():
    return datetime.now(timezone.utc).isoformat()

def main():
    p = argparse.ArgumentParser(description="Chronos-Loop 作業台帳")
    sub = p.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("add"); a.add_argument("title"); a.add_argument("--owner", default="chatgpt")
    s = sub.add_parser("start"); s.add_argument("id")
    d = sub.add_parser("done"); d.add_argument("id"); d.add_argument("--evidence", required=True)
    sub.add_parser("list")
    args = p.parse_args()
    data = load()
    if args.cmd == "add":
        for t in data["tasks"]:
            if t["title"] == args.title and t["status"] in ("ready", "running"):
                print(f"重複防止: 既に存在します id={t['id']} status={t['status']}"); return
        t = {"id": uuid.uuid4().hex[:8], "title": args.title, "owner": args.owner,
             "status": "ready", "created": now(), "evidence": None}
        data["tasks"].append(t); save(data); print(f"追加 id={t['id']} {t['title']}")
    elif args.cmd in ("start", "done"):
        for t in data["tasks"]:
            if t["id"] == args.id:
                if args.cmd == "start":
                    if t["status"] == "running":
                        print("重複防止: 既に実行中です"); return
                    t["status"] = "running"; t["started"] = now()
                else:
                    if not args.evidence.strip():
                        print("証拠なしに完了できません"); sys.exit(1)
                    t["status"] = "done"; t["evidence"] = args.evidence; t["finished"] = now()
                save(data); print(f"{t['status']} id={t['id']} {t['title']}"); return
        print("見つかりません"); sys.exit(1)
    elif args.cmd == "list":
        if not data["tasks"]:
            print("(タスクなし)")
        for t in data["tasks"]:
            print(f"{t['id']} [{t['status']}] owner={t['owner']} {t['title']}")

if __name__ == "__main__":
    main()
