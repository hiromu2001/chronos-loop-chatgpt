#!/usr/bin/env python3
"""担当（モデル）選択: auto推奨・手動固定・外部CLIの段階制許可。

段0 未検出 / 段1 検出のみ（起動しない） / 段2 --version のみ可 / 段3 工程を指定して実行可
（段3は --ack-external-send と --ack-billing の両方が必要）。login/auth/課金系は一切呼ばない。
"""
import argparse, json, re, shutil, subprocess, sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import clcore as c  # noqa: E402
from clcore import ChronosError  # noqa: E402

DEFAULTS = {
    "schema": 1,
    "roles": {r: {"mode": "auto", "assignee": None, "fallback_ok": False} for r in c.ROLES},
    "preference": ["cli:codex", "cli:claude", "cli:gemini"],
    "detect": ["codex", "claude", "gemini"],
    "cli": {},
}
FORBIDDEN = {"login", "logout", "auth", "signin", "sign-in", "signup", "billing", "purchase", "subscribe",
             "upgrade", "pay", "payment", "checkout", "buy", "token", "setup-token"}
AUTH_HINTS = ("not logged in", "login required", "please log in", "please login", "unauthorized", "not authenticated", "api key")
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*$")
ASSIGNEE_RE = re.compile(r"^(chatgpt|cli:[a-z0-9][a-z0-9._-]*|external:[a-z0-9][a-z0-9._-]*)$")


def settings_path(): return c.private_dir() / "settings.json"

def deep_fill(cur, defaults):
    """足りないキーだけ既定値で埋める（既存値は変えない）。"""
    if not isinstance(cur, dict):
        return cur
    out = dict(cur)
    for k, v in defaults.items():
        if k not in out:
            out[k] = json.loads(json.dumps(v))
        elif isinstance(v, dict) and isinstance(out[k], dict) and v:
            out[k] = deep_fill(out[k], v)
    return out

def load_settings():
    p = settings_path()
    if not p.exists():
        return deep_fill({}, DEFAULTS)
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
        assert isinstance(d, dict)
    except (ValueError, AssertionError, OSError):
        raise ChronosError(2, f"settings.json が壊れています: {p}（書き換えません）")
    return deep_fill(d, DEFAULTS)

def save_settings(d):
    c.ensure_private()
    c.atomic_write_text(settings_path(), json.dumps(d, ensure_ascii=False, indent=2) + "\n")


def cli_info(s, name):
    """段・パス・不可理由。起動はしない。"""
    path = shutil.which(name) if NAME_RE.match(name) else None
    rec = s["cli"].get(name, {})
    if not path:
        return {"tier": 0, "path": None, "roles": [], "unavailable": rec.get("unavailable")}
    tier = rec.get("tier", 1) if isinstance(rec.get("tier", 1), int) else 1
    return {"tier": max(1, min(3, tier)), "path": path, "roles": rec.get("roles", []) if tier >= 3 else [],
            "unavailable": rec.get("unavailable"), "version": rec.get("version")}

def availability(s, assignee, role):
    if assignee == "chatgpt":
        return True, "常に可"
    if assignee.startswith("external:"):
        return True, "引き渡し（実行せず handoff メモ→waiting）"
    name = assignee[4:]
    i = cli_info(s, name)
    if i["tier"] == 0:
        return False, "未検出（段0）"
    if i["tier"] < 3:
        return False, f"段{i['tier']}（段3の許可なし）"
    if role not in i["roles"]:
        return False, f"段3だが {role} 工程は許可されていない"
    if i["unavailable"]:
        return False, f"unavailable: {i['unavailable']}"
    return True, f"段3許可済み（{','.join(i['roles'])}）"

def auto_pick(s, role, avoid=None):
    """決定的。(assignee, self_review, reason)"""
    cands = [a for a in s["preference"] if a.startswith("cli:") and availability(s, a, role)[0]] + ["chatgpt"]
    if role == "review" and avoid:
        others = [a for a in cands if a != avoid]
        if others:
            return others[0], False, "auto: implementと別の担当を優先"
        return cands[0], True, "auto: 別担当が使えないため自己レビュー"
    if cands[0] == "chatgpt":
        return "chatgpt", False, "auto: 許可済みCLIなし→chatgpt"
    return cands[0], False, "auto: 許可済みCLIをpreference順で選択"

def _resolve(s, role, avoid=None):
    cfg = s["roles"][role]
    res = {"role": role, "mode": cfg["mode"], "assignee": None, "reason": "", "self_review": False,
           "blocked": False, "substitute": False}
    if cfg["mode"] == "pinned":
        a = cfg.get("assignee") or ""
        ok, why = availability(s, a, role) if ASSIGNEE_RE.match(a) else (False, "固定先が不正")
        if ok:
            res.update(assignee=a, reason=f"pinned: {why}")
        elif cfg.get("fallback_ok"):
            alt, sr, r = auto_pick(s, role, avoid)
            res.update(assignee=alt, self_review=sr, substitute=True, reason=f"代替: 固定 {a} が使えない（{why}）→{r}")
        else:
            res.update(assignee=a, blocked=True, reason=f"blocked: 固定した担当 {a} が使えない（{why}）。差し替えません")
        if res["assignee"] and role == "review" and res["assignee"] == avoid:
            res["self_review"] = True
        return res
    a, sr, r = auto_pick(s, role, avoid)
    res.update(assignee=a, self_review=sr, reason=r)
    return res

def resolve(role, s=None):
    s = s or load_settings()
    avoid = None
    if role == "review":
        imp = _resolve(s, "implement")
        avoid = None if imp["blocked"] else imp["assignee"]
    return _resolve(s, role, avoid)

def candidates(s, role):
    out = [{"id": "chatgpt", "tier": "-", "available": True, "why": "常に可"}]
    names = list(dict.fromkeys(list(s["detect"]) + list(s["cli"])))
    for n in names:
        i = cli_info(s, n); ok, why = availability(s, f"cli:{n}", role)
        out.append({"id": f"cli:{n}", "tier": i["tier"], "available": ok, "why": why})
    out.append({"id": "external:*", "tier": "-", "available": False, "why": "autoでは選ばない（固定した場合のみ引き渡し）"})
    return out


# ---------- コマンド ----------
def cmd_show(a):
    s = load_settings()
    rows = []
    for r in c.ROLES:
        res = resolve(r, s); res["candidates"] = candidates(s, r); rows.append(res)
    if a.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2)); return 1 if any(x["blocked"] for x in rows) else 0
    for x in rows:
        flag = " [BLOCKED]" if x["blocked"] else ""
        sr = " 自己レビュー(self_review=true)" if x["self_review"] else ""
        print(f"{x['role']}: {x['assignee']} mode={x['mode']}{sr}{flag}\n  理由: {x['reason']}")
        for cd in x["candidates"]:
            print(f"    - {cd['id']} 段={cd['tier']} {'可' if cd['available'] else '不可'}: {cd['why']}")
    return 1 if any(x["blocked"] for x in rows) else 0

def cmd_set(a):
    s = load_settings()
    if a.assignee == "auto":
        s["roles"][a.role] = {"mode": "auto", "assignee": None, "fallback_ok": False}
        save_settings(s); print(f"{a.role}: auto に戻しました"); return 0
    if not ASSIGNEE_RE.match(a.assignee):
        raise ChronosError(1, "担当IDは chatgpt / cli:<name> / external:<name> / auto")
    if not a.pin:
        raise ChronosError(1, "固定するには --pin を付けてください（autoへ戻すなら 'auto'）")
    s["roles"][a.role] = {"mode": "pinned", "assignee": a.assignee, "fallback_ok": bool(a.fallback_ok)}
    save_settings(s)
    res = resolve(a.role, s)
    print(f"{a.role}: {a.assignee} に固定しました" + (f"（--fallback-ok: 使えない時は代替）" if a.fallback_ok else "")
          + (f"\n警告: {res['reason']}" if res["blocked"] else ""))
    return 0

def cmd_allow(a):
    s = load_settings()
    name = a.cli
    if not NAME_RE.match(name):
        raise ChronosError(1, "CLI名が不正です")
    if cli_info(s, name)["tier"] == 0:
        raise ChronosError(1, f"{name} は PATH に見つかりません（段0）")
    if a.tier == 1:
        return cmd_revoke(a)
    rec = {"tier": a.tier, "roles": [], "granted_at": c.iso(c.now()), "granted_by": "user"}
    if a.tier == 3:
        roles = [r for r in (a.roles or "").split(",") if r]
        if not roles or any(r not in c.ROLES for r in roles):
            raise ChronosError(1, "段3には --roles（design,implement,review のいずれか）が必要です")
        if not (a.ack_external_send and a.ack_billing):
            raise ChronosError(1, "段3には --ack-external-send と --ack-billing の両方が必要です。許可しません")
        rec["roles"] = roles
    old = s["cli"].get(name, {})
    if old.get("version"): rec["version"] = old["version"]
    s["cli"][name] = rec
    save_settings(s)
    print(f"{name}: 段{a.tier} を許可しました")
    if a.tier >= 2:
        run_version(name)
    return 0

def cmd_revoke(a):
    s = load_settings()
    s["cli"].pop(a.cli, None)
    save_settings(s); print(f"{a.cli}: 段1へ戻しました"); return 0

def run_version(name):
    s = load_settings(); i = cli_info(s, name)
    if i["tier"] < 2:
        raise ChronosError(1, f"{name} は段{i['tier']}です。--version を実行するには段2以上の許可が必要です")
    try:
        r = subprocess.run([i["path"], "--version"], capture_output=True, text=True, timeout=5, stdin=subprocess.DEVNULL)
        ver = (r.stdout or r.stderr).strip().splitlines()[0][:200] if (r.stdout or r.stderr).strip() else "(出力なし)"
    except (OSError, subprocess.TimeoutExpired) as e:
        ver = f"取得失敗: {type(e).__name__}"
    s["cli"][name]["version"] = ver
    save_settings(s); print(f"{name} version: {ver}")
    return ver

def cmd_version(a):
    run_version(a.cli); return 0

def cmd_exec(a):
    s = load_settings(); name = a.cli
    ok, why = availability(s, f"cli:{name}", a.role)
    if not ok:
        raise ChronosError(1, f"{name} を {a.role} 工程で実行できません: {why}")
    i = cli_info(s, name)
    argv = [str(x) for x in s["cli"][name].get("args", [])]
    if any(x.lower().lstrip("-") in FORBIDDEN for x in argv):
        raise ChronosError(1, "login/auth/課金系の引数は呼べません")
    try:
        prompt = Path(a.prompt_file).read_text(encoding="utf-8")
    except OSError:
        raise ChronosError(1, "prompt ファイルを読めません")
    try:
        r = subprocess.run([i["path"], *argv], input=prompt, capture_output=True, text=True, timeout=a.timeout)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise ChronosError(1, f"実行失敗: {type(e).__name__}")
    out = (r.stdout or "") + (r.stderr or "")
    if r.returncode != 0 and any(h in out.lower() for h in AUTH_HINTS):
        s["cli"][name]["unavailable"] = "未ログインの可能性（本人がログインしてください）"
        save_settings(s)
        raise ChronosError(1, f"unavailable: 未ログインの可能性（本人がログインしてください）。{name} は以後使えない扱いにしました")
    sys.stdout.write(r.stdout or "")
    return r.returncode

def build_parser():
    p = argparse.ArgumentParser(description="担当選択（auto推奨・固定・外部CLI段階制）")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("show", help="工程ごとの解決結果と候補"); s.add_argument("--json", action="store_true"); s.set_defaults(fn=cmd_show)
    s = sub.add_parser("set", help="担当を固定/autoへ戻す"); s.add_argument("role", choices=c.ROLES); s.add_argument("assignee")
    s.add_argument("--pin", action="store_true"); s.add_argument("--fallback-ok", action="store_true"); s.set_defaults(fn=cmd_set)
    s = sub.add_parser("allow", help="外部CLIの段を上げる（本人の指示でのみ）"); s.add_argument("cli"); s.add_argument("--tier", type=int, choices=[1, 2, 3], required=True)
    s.add_argument("--roles", help="段3で許可する工程（カンマ区切り）"); s.add_argument("--ack-external-send", action="store_true"); s.add_argument("--ack-billing", action="store_true"); s.set_defaults(fn=cmd_allow)
    s = sub.add_parser("revoke", help="外部CLIを段1へ戻す"); s.add_argument("cli"); s.set_defaults(fn=cmd_revoke)
    s = sub.add_parser("version", help="段2以上のCLIで --version を実行"); s.add_argument("cli"); s.set_defaults(fn=cmd_version)
    s = sub.add_parser("exec", help="段3のCLIへプロンプトを渡して実行"); s.add_argument("cli"); s.add_argument("--role", choices=c.ROLES, required=True)
    s.add_argument("--prompt-file", required=True); s.add_argument("--timeout", type=int, default=600); s.set_defaults(fn=cmd_exec)
    return p

def main(argv=None):
    a = build_parser().parse_args(argv)
    try:
        return a.fn(a)
    except ChronosError as e:
        print(e.msg, file=sys.stderr); return e.code

if __name__ == "__main__":
    sys.exit(main())
