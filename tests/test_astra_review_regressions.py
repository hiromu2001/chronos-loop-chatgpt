"""Astra最大レビュー（2026-12-30 21:17判定）ChatGPT版 必須修正 GP-01〜GP-10・AST-05・PUB-01 の回帰テスト。

方針: 指摘の再現条件をそのまま再現し、受け入れ条件を満たすことを確認する（条件を緩めて通さない）。
個人情報は含めない。個人名・個人メールに見える文字列は実在しない試験値で、行内で連結して作る（公開検査に例外を作らない）。
外部送信・課金は行わない。
"""
import json, os, re, shutil, subprocess, sys, unittest
from pathlib import Path
from helpers import Base, REPO, SCRIPTS, run

sys.path.insert(0, str(SCRIPTS))
import check_public  # noqa: E402
import clcore as core  # noqa: E402
import roles  # noqa: E402

# 実在しない試験用の利用者名（ASCII・日本語）。行内に /home/<名前>/ の連続形を書かず、実行時に組み立てる
ASCII_NAME = "zq9" + "tester"
JA_NAME = "試験" + "太郎"
OTHER_NAME = "wx7" + "other"
AT = "@"


def forms(name):
    """GP-02 の再現形式: 末尾にスラッシュなし／ファイル付き／大文字の /HOME/。"""
    return [f"/home/{name}", f"/home/{name}/report.csv", f"/HOME/{name}/report.csv", f"/Home/{name}/x"]


class GP01PublicCheckTests(unittest.TestCase):
    def test_workflow_tests_use_placeholder_home_names_without_exceptions(self):
        """GP-01: 試験値は /home/user/ 等へ置換済みで、例外登録・検査除外に頼らない。"""
        rel = "tests/test_workflow_regressions.py"
        text = (REPO / rel).read_text(encoding="utf-8")
        self.assertEqual(check_public.scan_text(rel, text, set()), [])
        for old in ("alice", "bob"):
            self.assertNotIn(old, text.lower())
        self.assertIn("/home/user/", text)
        self.assertIn("/home/example/", text)
        self.assertIn("/HOME/USER/", text)
        allow = (REPO / ".publiccheck-allow").read_text(encoding="utf-8")
        entries, bad = check_public.parse_allow(allow)
        self.assertEqual(bad, [])
        self.assertEqual({e for e in entries if e[0] == "home-path"}, set(), "home-path の例外登録で通してはならない")
        self.assertNotIn("test_workflow_regressions", allow)

    def test_real_personal_home_path_is_still_detected(self):
        """GP-01: 実在しうる個人パスの検出は維持される（置換・例外で検査を弱めていない）。"""
        for name in (ASCII_NAME, "someone.else", "a-b_c"):
            line = "path = '/home/" + name + "/x'"
            hits = check_public.scan_text("a.py", line, set())
            self.assertTrue(any("home-path" in h for h in hits), (name, hits))
        for ok in ("user", "example", "USER", "<user>"):
            self.assertEqual(check_public.scan_text("a.py", "p = '/home/" + ok + "/x'", set()), [], ok)


class GP08GP09RequiredFilesTests(Base):
    def candidate(self):
        root = self.make_root(full=True, git=True)
        subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
        return root

    def check(self, root, *args):
        return run("check_public.py", "--tree", root, *args, root=root)

    def test_gp08_required_list_covers_every_test_file(self):
        """GP-08: tests/ 配下の全テストファイルが必須一覧に入っている（新規回帰テストの置き忘れを検出）。"""
        present = {f"tests/{p.name}" for p in (REPO / "tests").glob("*.py")}
        self.assertLessEqual(present, set(check_public.REQUIRED_FILES))
        self.assertIn("tests/test_workflow_regressions.py", check_public.REQUIRED_FILES)
        self.assertIn("tests/test_astra_review_regressions.py", check_public.REQUIRED_FILES)

    def test_gp08_release_fails_when_workflow_regressions_file_missing(self):
        root = self.candidate()
        self.assertEqual(self.check(root, "--release").returncode, 0)
        subprocess.run(["git", "-C", str(root), "rm", "-q", "--cached", "tests/test_workflow_regressions.py"], check=True)
        r = self.check(root, "--release")
        self.assertEqual(r.returncode, 1)
        self.assertIn("公開予定の必須ファイルが検査対象に無い: tests/test_workflow_regressions.py", r.stdout)
        (root / "tests" / "test_workflow_regressions.py").unlink()
        r = self.check(root, "--release", "--worktree")
        self.assertEqual(r.returncode, 1)
        self.assertIn("tests/test_workflow_regressions.py", r.stdout)

    def test_gp09_allow_file_documents_the_real_format(self):
        """GP-09: 説明が実装の書式（rule|path|行のsha256|理由）と一致している。"""
        allow = (REPO / ".publiccheck-allow").read_text(encoding="utf-8")
        self.assertIn("rule|path|行のsha256|理由", allow)
        self.assertNotIn("パス:行番号:理由", allow)
        design = (REPO / "DESIGN_V2.md").read_text(encoding="utf-8")
        self.assertNotIn("パス:行番号:理由", design)
        self.assertIn("rule|path|行のsha256|理由", design)
        # 実装も同じ書式だけを受け付ける（行番号形式は無効）
        _, bad = check_public.parse_allow("tests/x.py:12:理由\n")
        self.assertEqual(len(bad), 1)
        h = check_public.line_hash("p = '/home/" + ASCII_NAME + "/x'")
        ok, bad = check_public.parse_allow(f"home-path|a.py|{h}|説明\n")
        self.assertEqual((len(ok), bad), (1, []))

    def test_gp09_allow_exception_matches_content_not_line_number(self):
        root = self.candidate()
        line = "p = '/home/" + ASCII_NAME + "/x'"
        (root / "extra.py").write_text(line + "\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(root), "add", "extra.py"], check=True)
        r = self.check(root)
        self.assertEqual(r.returncode, 1)
        self.assertIn("home-path", r.stdout)
        h = check_public.line_hash(line)
        with open(root / ".publiccheck-allow", "a", encoding="utf-8") as f:
            f.write(f"home-path|extra.py|{h}|試験用の架空名\n")
        subprocess.run(["git", "-C", str(root), "add", ".publiccheck-allow"], check=True)
        self.assertEqual(self.check(root).returncode, 0)
        (root / "extra.py").write_text("# moved\n" + line + "\n", encoding="utf-8")  # 行番号が変わっても同じ内容の行は除外のまま
        subprocess.run(["git", "-C", str(root), "add", "extra.py"], check=True)
        self.assertEqual(self.check(root).returncode, 0)


class GP10ReadmeTests(unittest.TestCase):
    def test_readme_states_real_cli_execution_is_held(self):
        text = (REPO / "README.md").read_text(encoding="utf-8")
        self.assertIn("REAL_CLI_EXEC_VERIFIED=False", text)
        self.assertIn("一切起動しません", text)
        self.assertIn("段3の許可・環境変数・設定では解除できません", text)
        self.assertNotIn("段3の許可が無い限りできません", text)  # 段3で実CLIを起動できると読める旧文言は残さない
        self.assertIs(roles.REAL_CLI_EXEC_VERIFIED, False)  # 保留は解除していない


class PUB01CommitMetadataTests(Base):
    PERSONAL = "person" + AT + "mail.invalid"
    NOREPLY = "12345+user" + AT + "users.noreply.github.com"

    def repo(self):
        root = self.make_root(full=True, git=True)
        subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
        return root

    def commit(self, root, author, committer=None, *extra_msgs):
        env = dict(os.environ, GIT_AUTHOR_NAME="Dummy", GIT_AUTHOR_EMAIL=author,
                   GIT_COMMITTER_NAME="Dummy", GIT_COMMITTER_EMAIL=committer or author)
        msgs = [x for m in ("c",) + extra_msgs for x in ("-m", m)]
        r = subprocess.run(["git", "-C", str(root), "-c", "commit.gpgsign=false", "commit", "-q", "--allow-empty", *msgs],
                           env=env, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)

    def check(self, root, *args, env=None):
        return run("check_public.py", "--tree", root, *args, root=root, env=env)

    def test_is_public_email(self):
        for ok in (self.NOREPLY, "noreply" + AT + "anthropic.com", "x" + AT + "example.com", "x" + AT + "a.example.com"):
            self.assertTrue(check_public.is_public_email(ok), ok)
        for ng in (self.PERSONAL, "", "no-at-sign", "x" + AT + "icloud.com", "x" + AT + "gmail.com"):
            self.assertFalse(check_public.is_public_email(ng), ng)

    def test_noreply_history_passes_release(self):
        root = self.repo()
        self.commit(root, self.NOREPLY)
        r = self.check(root, "--release")
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn("コミットメタデータ: 1 件を検査", r.stdout)
        self.assertEqual(self.check(root, "--release", "--worktree").returncode, 0)

    def test_unpublished_commit_with_personal_author_fails_without_echoing_the_address(self):
        root = self.repo()
        self.commit(root, self.PERSONAL, self.NOREPLY)
        r = self.check(root, "--release")
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("コミット署名", r.stdout)
        self.assertNotIn(self.PERSONAL, r.stdout)  # 実メールを検査結果に再掲しない
        self.assertIn("p***" + AT + "mail.invalid", r.stdout)
        self.assertEqual(self.check(root, "--release", "--worktree").returncode, 1)

    def test_unpublished_commit_with_personal_committer_only_fails(self):
        root = self.repo()
        self.commit(root, self.NOREPLY, self.PERSONAL)
        self.assertEqual(self.check(root, "--release").returncode, 1)

    def test_personal_address_in_trailer_fails(self):
        root = self.repo()
        self.commit(root, self.NOREPLY, None, "Co-authored-by: Dummy <" + self.PERSONAL + ">")
        r = self.check(root, "--release")
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertNotIn(self.PERSONAL, r.stdout)

    def test_noreply_trailer_passes(self):
        root = self.repo()
        self.commit(root, self.NOREPLY, None, "Co-Authored-By: Tool <noreply" + AT + "anthropic.com>")
        self.assertEqual(self.check(root, "--release").returncode, 0)

    def test_published_history_is_not_rewritten_but_is_reported_and_strict_fails(self):
        root = self.repo()
        self.commit(root, self.PERSONAL)
        subprocess.run(["git", "-C", str(root), "update-ref", "refs/remotes/origin/main", "HEAD"], check=True)
        r = self.check(root, "--release")
        self.assertEqual(r.returncode, 0, r.stdout)  # 既存の公開履歴は書き換えない方針: 注記のみ
        self.assertIn("PUB-01", r.stdout)
        self.assertIn("公開済みの 1 件", r.stdout)
        self.assertNotIn(self.PERSONAL, r.stdout)
        s = self.check(root, "--release", "--strict-history")
        self.assertEqual(s.returncode, 1, s.stdout)
        self.assertIn("コミット署名", s.stdout)
        # 公開済みの後に追加した未公開コミットは、公開済みの例外にならない
        self.commit(root, self.PERSONAL)
        self.assertEqual(self.check(root, "--release").returncode, 1)

    def test_no_commits_yet_is_not_a_failure(self):
        root = self.repo()
        r = self.check(root, "--release")
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn("コミットが無い", r.stdout)

    def test_check_ident_validates_the_next_commit_signature(self):
        root = self.repo()
        good = {"GIT_AUTHOR_NAME": "D", "GIT_AUTHOR_EMAIL": self.NOREPLY, "GIT_COMMITTER_NAME": "D", "GIT_COMMITTER_EMAIL": self.NOREPLY}
        self.assertEqual(self.check(root, "--check-ident", env=good).returncode, 0)
        bad = dict(good, GIT_COMMITTER_EMAIL=self.PERSONAL)
        r = self.check(root, "--check-ident", env=bad)
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("GIT_COMMITTER_IDENT", r.stdout)
        self.assertNotIn(self.PERSONAL, r.stdout)

    def test_hook_runs_the_identity_check(self):
        self.assertIn("--check-ident", check_public.HOOK)

    def test_distribution_tree_without_git_is_not_affected(self):
        root = self.repo()
        self.commit(root, self.PERSONAL)
        dist = self.tmp / "dist"
        shutil.copytree(root, dist, ignore=shutil.ignore_patterns(".git", "__pycache__"))
        r = run("check_public.py", "--tree", dist, "--release", root=root)
        self.assertEqual(r.returncode, 0, r.stdout)


class GP02ExportRedactionTests(Base):
    def setUp(self):
        super().setUp()
        self.init()

    def export_text(self, private=None):
        out = self.tmp / f"export-{len(list(self.tmp.glob('export-*.json')))}.json"
        r = run("ledger.py", "export", "--out", out, private=private or self.priv)
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        return out.read_text(encoding="utf-8")

    def test_redact_note_covers_name_end_unicode_and_case(self):
        for name in (ASCII_NAME, JA_NAME):
            for form in forms(name):
                with self.subTest(form=form):
                    red = core.redact_note(f"see {form} now")
                    self.assertNotIn(name, red)
                    self.assertIn("/home/<user>", red)
                    self.assertEqual(core.redact_note(red), red)  # 冪等
                    norm_red = core.redact_note(f"see {form} now", normalized=True)
                    self.assertNotIn(name.casefold(), norm_red)
                    self.assertEqual(core.redact_note(norm_red, normalized=True), norm_red)

    def test_redact_keeps_non_home_text_and_placeholders(self):
        for text in ("/homework/x", "/home/<user>/x", "relative/path", "/home/" + ".." + "/x"):
            self.assertEqual(core.redact_note(text), text)
        self.assertEqual(core.redact_note("(see /home/" + ASCII_NAME + "), ok"), "(see /home/<user>), ok")

    def test_export_has_no_name_in_title_domain_key_note_history(self):
        for name in (ASCII_NAME, JA_NAME):
            for i, form in enumerate(forms(name)):
                with self.subTest(form=form):
                    fresh = self.tmp / f"p-{name}-{i}"
                    run("ledger.py", "init", private=fresh)
                    def L(*a, **k):
                        r = run("ledger.py", *a, private=fresh, **k)
                        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
                        return r
                    r = L("add", f"Check {form}", "--domain", f"area {form}", "--json")
                    tid = json.loads(r.stdout)["task"]["id"]
                    tok = json.loads(L("start", tid, "--json").stdout)["task"]["lease"]["token"]
                    L("fail", tid, "--token", tok, "--why", f"failed while reading {form}")
                    L("retry", tid, "--new-approach", f"use {form} snapshot")
                    r2 = L("add", f"Other {form}", "--json")
                    t2 = json.loads(r2.stdout)["task"]["id"]
                    L("cancel", t2, "--why", f"not needed for {form}")
                    out = self.tmp / f"x-{name}-{i}.json"
                    L("export", "--out", out)
                    raw = out.read_text(encoding="utf-8")
                    self.assertNotIn(name.casefold(), raw.casefold())
                    doc = json.loads(raw)
                    self.assertTrue(all("/home/<user>" in t["title"] for t in doc["ledger"]["tasks"]))
                    # 業務キーと可搬ラベルは再 export しても安定する
                    dst = self.tmp / f"dst-{name}-{i}"
                    r = run("ledger.py", "import", out, private=dst)
                    self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
                    out2 = self.tmp / f"x2-{name}-{i}.json"
                    r = run("ledger.py", "export", "--out", out2, private=dst)
                    self.assertEqual(r.returncode, 0, r.stderr)
                    a = {t["id"]: (t["title"], t["key"], t["domain"]) for t in doc["ledger"]["tasks"]}
                    b = {t["id"]: (t["title"], t["key"], t["domain"]) for t in json.loads(out2.read_text())["ledger"]["tasks"]}
                    self.assertEqual(a, b)
                    self.assertNotIn(name.casefold(), out2.read_text(encoding="utf-8").casefold())

    def test_distinct_names_stay_distinct_after_redaction(self):
        a = json.loads(run("ledger.py", "add", f"Check /home/{ASCII_NAME}/r.csv", "--json", private=self.priv).stdout)["task"]["id"]
        b = json.loads(run("ledger.py", "add", f"Check /HOME/{OTHER_NAME}/r.csv", "--json", private=self.priv).stdout)["task"]["id"]
        doc = json.loads(self.export_text())
        rows = {t["id"]: t for t in doc["ledger"]["tasks"]}
        self.assertNotEqual(rows[a]["key"], rows[b]["key"])
        self.assertNotEqual(rows[a]["title"], rows[b]["title"])


class GP03MigratedIdentityTests(Base):
    """GP-03: 匿名化で同一性が変わった移行済みの未解決作業を、元のタイトルでの再追加で重複させない。"""

    def setUp(self):
        super().setUp()
        self.init()
        self.title = f"Check /home/{ASCII_NAME}/report.csv"
        self.src = self.tmp / "src"
        self.dst = self.tmp / "dst"

    def L(self, *a, private=None, rc=0):
        r = run("ledger.py", *a, private=private or self.dst, env=None)
        self.assertEqual(r.returncode, rc, r.stderr + r.stdout)
        return r

    def migrate(self, status="unknown"):
        """元の環境で作業を作り、状態を進めて export→別環境へ import する。移行先での作業IDを返す。"""
        def S(*a):
            r = run("ledger.py", *a, private=self.src)
            self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
            return r
        S("init")
        tid = json.loads(S("add", self.title, "--json").stdout)["task"]["id"]
        if status == "unknown":  # 実行中のまま export すると unknown になる（結果不明の移行）
            S("start", tid)
        elif status == "done":
            tok = json.loads(S("start", tid, "--json").stdout)["task"]["lease"]["token"]
            S("done", tid, "--token", tok, "--evidence-text", "finished the report work")
        out = self.tmp / "mig.json"
        S("export", "--out", out)
        self.assertNotIn(ASCII_NAME, out.read_text(encoding="utf-8"))
        self.L("import", out, private=self.dst)
        return tid

    def tasks(self):
        return json.loads(self.L("list", "--json").stdout)["tasks"]

    def test_readding_original_title_does_not_create_second_ready_task(self):
        tid = self.migrate("unknown")
        self.assertEqual({t["id"]: t["status"] for t in self.tasks()}, {tid: "unknown"})
        r = self.L("add", self.title, rc=1)
        self.assertIn(tid, r.stderr)
        self.assertIn("新規作業を自動で作りません", r.stderr)
        self.assertEqual({t["id"]: t["status"] for t in self.tasks()}, {tid: "unknown"})  # 新しい ready は成立していない
        # 大文字小文字・空白違いでも同じ
        self.L("add", f"  CHECK /HOME/{ASCII_NAME.upper()}/REPORT.CSV ", rc=1)
        self.assertEqual(len(self.tasks()), 1)

    def test_portable_id_can_be_used_to_resolve_the_migrated_task(self):
        tid = self.migrate("unknown")
        self.L("start", tid, rc=1)  # 結果不明は再実行しない（照合が先）
        self.L("reconcile", tid, "--outcome", "not_done", "--why", "結果物が無いことを確認した")
        self.assertEqual({t["id"]: t["status"] for t in self.tasks()}, {tid: "ready"})
        self.L("add", self.title, rc=1)  # ready のまま残っている間も重複させない
        self.L("start", tid)

    def test_explicit_distinct_confirmation_is_required_and_recorded(self):
        tid = self.migrate("unknown")
        self.L("add", self.title, "--confirm-distinct", rc=1)  # 確認内容(--why)なしは拒否
        self.L("add", self.title, "--confirm-distinct", "--why", "短い", rc=1)
        self.assertEqual(len(self.tasks()), 1)
        r = self.L("add", self.title, "--confirm-distinct", "--why", "別の利用者の同名作業と確認した", "--json")
        new = json.loads(r.stdout)["task"]
        self.assertNotEqual(new["id"], tid)
        self.assertEqual(new["history"][0]["distinct_from"], [tid])
        self.assertEqual(new["attempts"], 0)
        self.assertEqual(len(self.tasks()), 2)
        # 以後は同じ元タイトルの再追加は通常の重複防止（既存の稼働作業を返す）
        r2 = self.L("add", self.title, "--json")
        self.assertEqual(json.loads(r2.stdout)["task"]["id"], new["id"])
        self.assertEqual(len(self.tasks()), 2)
        # 元の個人パスは export に復活しない。確認したIDは履歴に残る
        out = self.tmp / "again.json"
        self.L("export", "--out", out)
        raw = out.read_text(encoding="utf-8")
        self.assertNotIn(ASCII_NAME, raw)
        rows = {t["id"]: t for t in json.loads(raw)["ledger"]["tasks"]}
        self.assertEqual(rows[new["id"]]["history"][0]["distinct_from"], [tid])
        self.assertNotEqual(rows[new["id"]]["key"], rows[tid]["key"])

    def test_different_users_are_not_merged(self):
        tid = self.migrate("unknown")
        other = f"Check /home/{OTHER_NAME}/report.csv"
        # 別の利用者の同名作業も、移行済みの作業とは自動統合されず、確認なしには作られない
        self.L("add", other, rc=1)
        self.assertEqual({t["id"] for t in self.tasks()}, {tid})
        r = self.L("add", other, "--confirm-distinct", "--why", "別の利用者の作業と確認した", "--json")
        self.assertNotEqual(json.loads(r.stdout)["task"]["id"], tid)
        self.assertEqual({t["status"] for t in self.tasks() if t["id"] == tid}, {"unknown"})  # 移行済みの作業は変わらない

    def test_inputs_not_changed_by_redaction_keep_normal_identity(self):
        self.migrate("unknown")
        r = self.L("add", "Check /home/<user>/report.csv", "--json")  # 匿名化で変わらない入力は通常の同一性
        self.assertEqual(json.loads(r.stdout)["task"]["status"], "ready")
        self.L("add", "Unrelated work", "--domain", "x")

    def test_done_migrated_task_requires_again(self):
        tid = self.migrate("done")
        self.L("add", self.title, rc=1)
        r = self.L("add", self.title, "--again", "--json")
        self.assertNotEqual(json.loads(r.stdout)["task"]["id"], tid)
        self.assertEqual(len(self.tasks()), 2)


def open_exec_row(gen, eid, ledger_id):
    return {"at": "2026-12-30T00:00:00+00:00", "rev": 1, "from": "running", "to": "running", "by": "roles.exec",
            "why": "exec_begin", "kind": "exec_begin", "exec_id": eid, "generation": gen, "epoch": 0, "ledger_id": ledger_id}


class GP04VerifyTests(Base):
    def verify(self, *a):
        r = self.led("verify", "--json", *a)
        return r.returncode, json.loads(r.stdout)

    def test_empty_ledger_is_not_verified(self):
        self.init()
        rc, j = self.verify()
        self.assertFalse(j["verified"])
        self.assertEqual(j["status"], "NO_TARGETS")
        self.assertEqual((j["target_count"], j["verified_count"], j["unverified_count"], j["unknown_count"]), (0, 0, 0, 0))
        self.assertIn("未検証", j["message"])
        self.assertEqual(rc, 0)  # 不一致は無いので終了コードは0だが、成功実績ではない

    def test_tasks_without_evidence_are_counted_separately_and_unverified(self):
        self.init()
        a, b, c_ = self.add("ready one"), self.add("running one"), self.add("unknown one")
        self.start(b)
        self.start(c_)
        d = self.data()
        for t in d["tasks"]:
            if t["id"] == c_:
                t["status"], t["lease"] = "unknown", None
        self.ledger_file.write_text(json.dumps(d))
        rc, j = self.verify()
        self.assertFalse(j["verified"])
        self.assertEqual(j["status"], "NO_TARGETS")
        self.assertEqual((j["target_count"], j["verified_count"], j["unverified_count"], j["unknown_count"]), (0, 0, 3, 1))

    def test_verified_requires_at_least_one_matching_evidence(self):
        self.init()
        a = self.add("with evidence")
        tok = self.start(a)
        ev = self.evfile("e.txt", "real evidence body")
        self.assertEqual(self.led("done", a, "--token", tok, "--evidence-file", str(ev)).returncode, 0)
        waiting = self.add("still ready")
        rc, j = self.verify()
        self.assertEqual((rc, j["verified"], j["status"]), (0, True, "OK"))
        self.assertEqual((j["target_count"], j["verified_count"], j["unverified_count"]), (1, 1, 1))
        ev.write_text("changed after registration", encoding="utf-8")
        rc, j = self.verify()
        self.assertEqual((rc, j["verified"], j["status"]), (1, False, "FAIL"))
        self.assertEqual(j["verified_count"], 0)
        self.assertGreaterEqual(j["bad_count"], 1)

    def test_unknown_tasks_reported_in_their_own_count_and_never_verified_by_default(self):
        self.init()
        a = self.add("will be unknown")
        self.start(a)
        d = self.data(); d["tasks"][0]["status"] = "unknown"; d["tasks"][0]["lease"] = None
        self.ledger_file.write_text(json.dumps(d))
        rc, j = self.verify()
        self.assertEqual(j["unknown_count"], 1)
        self.assertFalse(j["verified"])
        self.assertIn("結果不明", j["message"])

    def test_explicit_id_without_evidence_is_still_noevidence_failure(self):
        self.init()
        a = self.add("no ev")
        rc, j = self.verify(a)
        self.assertEqual((rc, j["verified"], j["status"]), (1, False, "FAIL"))
        self.assertIn("NOEVIDENCE", j["message"])

    def test_doctor_does_not_claim_evidence_matches_when_nothing_is_verified(self):
        root = self.make_root()
        r = run("setup_chatgpt.py", "--skip-selftest", private=self.priv, root=root)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        r = run("setup_chatgpt.py", "--check", "--json", private=self.priv, root=root)
        items = {i["item"]: i for i in json.loads(r.stdout)["items"]}
        self.assertEqual(items["証拠"]["level"], "UNKNOWN")
        self.assertIn("未検証", items["証拠"]["reason"])
        self.assertNotIn("実在・sha256一致（", items["証拠"]["reason"])
        # 実在・一致が確認できた後だけ OK になる
        tid = self.add("with evidence")
        tok = self.start(tid)
        self.assertEqual(self.led("done", tid, "--token", tok, "--evidence-text", "real evidence text").returncode, 0)
        r = run("setup_chatgpt.py", "--check", "--json", private=self.priv, root=root)
        items = {i["item"]: i for i in json.loads(r.stdout)["items"]}
        self.assertEqual(items["証拠"]["level"], "OK")
        self.assertIn("1 件", items["証拠"]["reason"])


class GP05ReconcileNotDoneTests(Base):
    EID = "deadbeef12345678"

    def exec_unknown(self):
        """外部実行を伴う unknown（履歴の exec_begin と永続記録 begin-*.json がある。実行ロックは無い）。"""
        self.init()
        tid = self.add("exec work")
        self.start(tid)
        d = self.data()
        t = d["tasks"][0]
        t["history"].append(open_exec_row(t["generation"], self.EID, d["ledger_id"]))
        t["status"], t["lease"] = "unknown", None
        self.ledger_file.write_text(json.dumps(d))
        ex = self.priv / "exec"; ex.mkdir(exist_ok=True)
        (ex / f"begin-{self.EID}.json").write_text(json.dumps(
            {"exec_id": self.EID, "ledger_id": d["ledger_id"], "epoch": 0, "task": tid, "generation": t["generation"],
             "cli": "codex", "role": "review", "at": "2026-12-30T00:00:00+00:00"}))
        return tid

    def plain_unknown(self):
        self.init()
        tid = self.add("plain work")
        self.start(tid)
        d = self.data(); d["tasks"][0]["status"] = "unknown"; d["tasks"][0]["lease"] = None
        self.ledger_file.write_text(json.dumps(d))
        return tid

    def assert_untouched_unknown(self, tid, before):
        self.assertEqual(self.ledger_file.read_bytes(), before)
        self.assertEqual(self.task(tid)["status"], "unknown")

    def test_empty_reason_keeps_unknown(self):
        tid = self.plain_unknown()
        before = self.ledger_file.read_bytes()
        for args in (("--outcome", "not_done"), ("--outcome", "not_done", "--why", "  "), ("--outcome", "not_done", "--why", "短い")):
            r = self.led("reconcile", tid, *args)
            self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
            self.assert_untouched_unknown(tid, before)
        self.assertEqual(self.led("reconcile", tid, "--outcome", "not_done", "--why", "結果物が無いことを確認した").returncode, 0)
        self.assertEqual(self.task(tid)["status"], "ready")

    def test_external_exec_requires_confirmer_and_evidence(self):
        tid = self.exec_unknown()
        before = self.ledger_file.read_bytes()
        base = ("reconcile", tid, "--outcome", "not_done", "--why", "操作が成立していないことを確認した")
        cases = {
            "ended only": (*base, "--confirm-exec-ended"),
            "no evidence": (*base, "--confirm-exec-ended", "--confirmed-by", "reviewer-1"),
            "no confirmer": (*base, "--confirm-exec-ended", "--evidence-text", "provider console shows no request"),
            "short confirmer": (*base, "--confirm-exec-ended", "--confirmed-by", "x", "--evidence-text", "provider console shows no request"),
        }
        for name, args in cases.items():
            with self.subTest(name):
                r = self.led(*args)
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                self.assert_untouched_unknown(tid, before)
                self.assertFalse((self.priv / "exec" / f"end-{self.EID}.json").exists())  # 終了確認も書かれない
        # 根拠と確認者があっても、外部処理の終了確認が無ければ従来どおり拒否（終了確認と未成立確認は別）
        r = self.led(*base, "--confirmed-by", "reviewer-1", "--evidence-text", "provider console shows no request")
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assert_untouched_unknown(tid, before)

    def test_basis_is_pinned_and_survives_export_import(self):
        tid = self.exec_unknown()
        gen_before = self.task(tid)["generation"]
        ev = self.evfile("proof.txt", "provider console export: zero requests for this task")
        r = self.led("reconcile", tid, "--outcome", "not_done", "--why", "操作が成立していないことを確認した", "--confirm-exec-ended",
                     "--confirmed-by", "reviewer-1", "--evidence-file", str(ev), "--evidence-text", "second proof text body")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        t = self.task(tid)
        self.assertEqual(t["status"], "ready")
        h = t["history"][-1]
        self.assertEqual((h["kind"], h["outcome"]), ("reconcile", "not_done"))
        self.assertEqual(h["basis_task"], tid)
        self.assertEqual(h["basis_generation"], gen_before)
        self.assertEqual(h["basis_exec_ids"], [self.EID])
        self.assertEqual(h["confirmed_by"], "reviewer-1")
        self.assertTrue(h["not_performed_confirmed"])
        self.assertTrue(h["exec_ended_confirmed"])  # 終了確認は別の記録として残る
        self.assertRegex(h["confirmed_at"], r"^\d{4}-\d\d-\d\dT")
        eids = [e["eid"] for e in t["evidence"]]
        self.assertEqual(len(eids), 2)
        self.assertEqual(sorted(h["basis_evidence"]), sorted(eids))
        self.assertTrue(all(self.led("verify", tid).returncode == 0 for _ in (0,)))
        # export しても根拠の参照が残り、import 後も保持される
        out = self.tmp / "e.json"
        self.assertEqual(self.led("export", "--out", out).returncode, 0)
        eh = [x for x in json.loads(out.read_text())["ledger"]["tasks"][0]["history"] if x.get("kind") == "reconcile"][-1]
        for k in ("basis_task", "basis_generation", "basis_exec_ids", "basis_evidence", "confirmed_at", "confirmed_by", "not_performed_confirmed"):
            self.assertEqual(eh[k], h[k], k)
        dst = self.tmp / "dst"
        self.assertEqual(run("ledger.py", "import", out, private=dst).returncode, 0)
        d2 = json.loads((dst / "ledger.json").read_text())["tasks"][0]["history"][-1]
        self.assertEqual(d2["basis_evidence"], h["basis_evidence"])

    def test_basis_is_kept_after_restore_from_backup(self):
        tid = self.exec_unknown()
        self.assertEqual(self.led("reconcile", tid, "--outcome", "not_done", "--why", "操作が成立していないことを確認した",
                                  "--confirm-exec-ended", "--confirmed-by", "reviewer-1",
                                  "--evidence-text", "provider console shows nothing").returncode, 0)
        self.add("later write so that the backup holds the reconciled state")
        self.ledger_file.write_bytes(b"{broken")
        self.assertEqual(self.led("restore", "--from-backup").returncode, 0)
        h = [x for x in self.task(tid)["history"] if x.get("kind") == "reconcile"][-1]
        self.assertEqual(h["basis_exec_ids"], [self.EID])
        self.assertTrue(h["not_performed_confirmed"])

    def test_failed_evidence_leaves_unknown_and_no_artifact(self):
        tid = self.exec_unknown()
        before = self.ledger_file.read_bytes()
        r = self.led("reconcile", tid, "--outcome", "not_done", "--why", "操作が成立していないことを確認した", "--confirm-exec-ended",
                     "--confirmed-by", "reviewer-1", "--evidence-text", "short")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assert_untouched_unknown(tid, before)

    def test_other_outcomes_unchanged(self):
        tid = self.plain_unknown()
        self.assertEqual(self.led("reconcile", tid, "--outcome", "unknown").returncode, 0)
        self.assertEqual(self.task(tid)["status"], "unknown")
        self.assertEqual(self.led("reconcile", tid, "--outcome", "done", "--evidence-text", "result evidence body").returncode, 0)
        self.assertEqual(self.task(tid)["status"], "done")


class GP06RecoveryConfirmationTests(Base):
    LOST = "losttask123"

    def pending_recovery(self):
        self.init()
        tid = self.add("pending work")
        d = self.data()
        d["tasks"][0]["status"] = "unknown"
        d["recovery"] = {"pending": True, "at": "2026-12-30T00:00:00+00:00", "restored_revision": 0, "quarantined": [tid],
                         "reconciled": [], "lost_execs": [], "lost_tasks": [self.LOST]}
        self.ledger_file.write_text(json.dumps(d))
        return tid

    def ack_flow(self):
        tid = self.pending_recovery()
        self.assertEqual(self.led("reconcile", tid, "--outcome", "not_done", "--why", "結果物が無いことを確認した").returncode, 0)
        r = self.led("recovery-ack", "--why", "消失作業の結果物の有無を確認した", "--confirm-lost-task", self.LOST)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return tid

    def test_confirmed_ids_are_exported_and_imported(self):
        self.ack_flow()
        self.assertEqual(self.data()["recovery"]["lost_confirmed"], {"execs": [], "tasks": [self.LOST]})
        out = self.tmp / "e.json"
        self.assertEqual(self.led("export", "--out", out).returncode, 0)
        rec = json.loads(out.read_text())["ledger"]["recovery"]
        self.assertEqual(rec["lost_confirmed"], {"execs": [], "tasks": [self.LOST]})
        self.assertEqual(rec["lost_tasks"], [self.LOST])
        self.assertIn("cleared", rec)
        self.assertIn("why", rec)
        dst = self.tmp / "dst"
        r = run("ledger.py", "import", out, private=dst)
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        self.assertEqual(json.loads((dst / "ledger.json").read_text())["recovery"]["lost_confirmed"],
                         {"execs": [], "tasks": [self.LOST]})

    def test_nested_confirmation_is_restricted_to_ids(self):
        """持ち出すのは確認済みの作業ID・実行IDだけ。不正な構造は台帳として拒否される。"""
        self.ack_flow()
        d = self.data()
        d["recovery"]["lost_confirmed"] = {"execs": [], "tasks": [self.LOST], "secret": "/tmp/x"}
        self.ledger_file.write_text(json.dumps(d))
        self.assertEqual(self.led("list").returncode, 2)  # 台帳検証で拒否（許可外のキー）
        d["recovery"]["lost_confirmed"] = {"execs": ["bad id with space"], "tasks": []}
        self.ledger_file.write_text(json.dumps(d))
        self.assertEqual(self.led("list").returncode, 2)

    def test_resolved_history_survives_a_later_restore(self):
        self.ack_flow()
        self.add("later write so that the backup holds the acknowledged state")
        self.ledger_file.write_bytes(b"{broken")
        self.assertEqual(self.led("restore", "--from-backup").returncode, 0)
        rec = self.data()["recovery"]
        self.assertTrue(rec["pending"])  # 新しい未解決
        self.assertEqual(len(rec["resolved"]), 1)  # 過去の解除記録は別欄に保持
        self.assertEqual(rec["resolved"][0]["lost_confirmed"], {"execs": [], "tasks": [self.LOST]})
        self.assertIn("cleared", rec["resolved"][0])
        self.assertNotIn("lost_confirmed", rec)  # 未解決側に過去の確認は混ざらない
        out = self.tmp / "e.json"
        self.assertEqual(self.led("export", "--out", out).returncode, 0)
        erec = json.loads(out.read_text())["ledger"]["recovery"]
        self.assertEqual(erec["resolved"][0]["lost_confirmed"], {"execs": [], "tasks": [self.LOST]})

    def test_past_confirmation_never_approves_a_new_recovery(self):
        self.ack_flow()
        self.add("later write so that the backup holds the acknowledged state")
        self.ledger_file.write_bytes(b"{broken")
        self.assertEqual(self.led("restore", "--from-backup").returncode, 0)
        for t in self.data()["tasks"]:
            if t["status"] == "unknown":
                self.assertEqual(self.led("reconcile", t["id"], "--outcome", "not_done", "--why", "結果物が無いことを確認した").returncode, 0)
        d = self.data()
        d["recovery"]["lost_tasks"] = [self.LOST]  # 同じIDの作業がもう一度消えた（新しい世代の操作）
        self.ledger_file.write_text(json.dumps(d))
        r = self.led("recovery-ack", "--why", "全て確認した")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("--confirm-lost-task", r.stderr)
        self.assertTrue(self.data()["recovery"]["pending"])
        r = self.led("recovery-ack", "--why", "全て確認した", "--confirm-lost-task", self.LOST)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        rec = self.data()["recovery"]
        self.assertEqual(rec["lost_confirmed"]["tasks"], [self.LOST])
        self.assertEqual(len(rec["resolved"]), 1)  # 解決済みの履歴は消えない

    def test_replace_import_keeps_current_resolved_record(self):
        self.ack_flow()
        out = self.tmp / "plain.json"
        # 復旧履歴を持たない別 export（同じ台帳の続き）で置換しても、現行の解除記録を失わない
        d = self.data()
        d2 = json.loads(json.dumps(d)); d2.pop("recovery")
        self.assertEqual(self.led("export", "--out", out).returncode, 0)
        doc = json.loads(out.read_text())
        doc["ledger"].pop("recovery")
        doc.pop("sha256")
        doc["sha256"] = __import__("hashlib").sha256(json.dumps(doc, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        out2 = self.tmp / "norec.json"
        out2.write_text(json.dumps(doc), encoding="utf-8")
        r = self.led("import", out2, "--replace")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        rec = self.data()["recovery"]
        self.assertEqual(rec["resolved"][0]["lost_confirmed"], {"execs": [], "tasks": [self.LOST]})


class GP07RetryAfterAgainTests(Base):
    def test_new_work_after_again_can_be_retried_despite_old_done(self):
        self.init()
        a = self.add("report job")
        tok = self.start(a)
        self.assertEqual(self.led("done", a, "--token", tok, "--evidence-text", "first run finished fine").returncode, 0)
        b = self.add("report job", "--again")
        self.assertNotEqual(a, b)
        tok = self.start(b)
        self.assertEqual(self.led("fail", b, "--token", tok, "--why", "second run failed").returncode, 0)
        r = self.led("retry", b)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)  # 修正前は過去の done のため拒否されていた
        self.assertEqual(self.task(b)["status"], "ready")
        self.assertEqual(self.task(a)["status"], "done")

    def test_attempt_floor_is_kept(self):
        self.init()
        a = self.add("report job")
        tok = self.start(a)
        self.led("done", a, "--token", tok, "--evidence-text", "first run finished fine")
        b = self.add("report job", "--again")
        for n in range(3):
            tok = self.start(b)
            self.assertEqual(self.led("fail", b, "--token", tok, "--why", f"failure {n}").returncode, 0)
            if n < 2:
                self.assertEqual(self.led("retry", b).returncode, 0)
        self.assertEqual(self.task(b)["attempts"], 3)
        self.assertEqual(self.led("retry", b).returncode, 1)  # 3回失敗後は新しい方法が必要
        self.assertEqual(self.led("retry", b, "--new-approach", "different method").returncode, 0)

    def test_older_task_is_still_blocked_by_a_newer_done_task(self):
        """古い失敗作業の再開は、より新しい同名の完了があれば従来どおり拒否する。"""
        self.init()
        a = self.add("report job")
        tok = self.start(a)
        self.led("fail", a, "--token", tok, "--why", "first failed")
        d = self.data()
        newer = json.loads(json.dumps(d["tasks"][0]))
        newer.update(id="newer001", status="done", attempts=0, history=[dict(newer["history"][0], rev=d["revision"] + 5)],
                     evidence=[{"kind": "legacy", "text": "x", "verified": False}], legacy_unverified=True)
        d["tasks"].append(newer)
        self.ledger_file.write_text(json.dumps(d))
        r = self.led("retry", a)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("newer001", r.stderr)

    def test_active_same_name_task_blocks_retry(self):
        self.init()
        a = self.add("report job")
        tok = self.start(a)
        self.led("fail", a, "--token", tok, "--why", "first failed")
        d = self.data()
        other = json.loads(json.dumps(d["tasks"][0]))
        other.update(id="active01", status="ready", attempts=0)
        d["tasks"].append(other)
        self.ledger_file.write_text(json.dumps(d))
        self.assertEqual(self.led("retry", a).returncode, 1)


class AST05AssignmentVsQuotaTests(Base):
    def setUp(self):
        super().setUp()
        self.init()

    def show(self, env=None):
        r = run("roles.py", "show", "--json", private=self.priv, env=env)
        return r.returncode, {x["role"]: x for x in json.loads(r.stdout)}

    def test_selectable_and_model_quota_are_separate_fields(self):
        rc, rows = self.show()
        for role, row in rows.items():
            self.assertIs(row["selectable"], True, role)
            self.assertEqual(row["model_quota"]["state"], "unmeasured")
            self.assertEqual(row["model_quota"]["observation_kind"], "none")
            self.assertIsNone(row["model_quota"]["observed_at"])
            self.assertIsNone(row["model_quota"]["reset_at"])
            self.assertIsNone(row["model_quota"]["evidence_ref"])
            for cd in row["candidates"]:
                self.assertIn("selectable", cd)
                self.assertIn("model_quota", cd)
                self.assertNotEqual(cd["model_quota"]["state"], "response_confirmed")
            chatgpt = [cd for cd in row["candidates"] if cd["id"] == "chatgpt"][0]
            self.assertIs(chatgpt["selectable"], True)
            self.assertNotIn("常に可", chatgpt["why"])
            self.assertIn("未計測", chatgpt["why"])

    def test_reported_unavailable_is_not_a_measurement_of_reset_or_success(self):
        self.assertEqual(run("setup_chatgpt.py", "--skip-selftest", private=self.priv, root=self.make_root()).returncode, 0)
        s = json.loads((self.priv / "settings.json").read_text())
        s["cli"]["codex"] = {"tier": 1, "unavailable": "未ログインの可能性"}
        (self.priv / "settings.json").write_text(json.dumps(s))
        rc, rows = self.show()
        cd = [x for x in rows["review"]["candidates"] if x["id"] == "cli:codex"][0]
        self.assertIs(cd["selectable"], False)
        self.assertEqual(cd["model_quota"]["state"], "reported_unavailable")
        self.assertEqual(cd["model_quota"]["observation_kind"], "reported")
        self.assertIsNone(cd["model_quota"]["reset_at"])

    def test_text_output_shows_both_and_start_response_carries_both(self):
        r = run("roles.py", "show", private=self.priv)
        self.assertIn("選択可", r.stdout)
        self.assertIn("モデル利用枠: unmeasured", r.stdout)
        tid = self.add("assigned work", "--role", "design")
        r = self.led("start", tid, "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        j = json.loads(r.stdout)
        self.assertIs(j["selectable"], True)
        self.assertEqual(j["model_quota"]["state"], "unmeasured")

    def test_handoff_memo_says_quota_is_unmeasured(self):
        r = run("roles.py", "set", "review", "external:partner", "--pin", private=self.priv)
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        tid = self.add("handoff work", "--role", "review")
        r = self.led("start", tid, "--json")
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        j = json.loads(r.stdout)
        self.assertEqual(j["task"]["status"], "waiting")
        self.assertEqual(j["model_quota"]["state"], "unmeasured")
        memo = next((self.priv / "handoff").glob("handoff-*.md")).read_text(encoding="utf-8")
        self.assertIn("モデル利用枠・応答可否: 未計測", memo)
        self.assertIn("未計測", j["message"])


if __name__ == "__main__":
    unittest.main()
