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
- 復旧は台帳本体・`.bak` とは独立した確定記録 `private/settled.json`（保護対象・手で消さない）も使います。`restore` は、確定済み（done/cancelled）の結果と元証拠の保護、業務キーごとの失敗回数、消費済み承認、`.bak` より後に追加された作業（unknown として戻す）を巻き戻しません。確定記録を読めない場合は ready の作業も unknown へ隔離します。壊れた確定記録は `settled.corrupt-*.json` へ退避してから作り直し（退避できなければ作り直しを中止します）、退避した記録に読める範囲で残る元証拠のパスは、上書きの保護に引き続き使います。`import` も確定記録の続きでなければ拒否します（失敗回数の上限は `restore`/`.bak` のみの `import` でも迂回できません）。解除前に再度 `restore` しても未解決の隔離・消失実行・消失作業は引き継がれます。
- `recovery-ack` は、台帳へ戻らなかった消失作業は `--confirm-lost-task <ID>`、実行ロックが無く終了を確認できない外部実行は `--confirm-lost-exec <ID>` を、確認したIDごとに付けたときだけ解除できます（`--why` も必要）。timeout・終了確認不能の実行記録は終了の確定とみなしません。
- `waiting` への `done`/`fail` は現行の `--handoff-id`＋`--generation`、`--token`、または `--manual-confirm --why <5文字以上>` が必要です。
- 3回失敗後の再実行は `retry` だけでなく `start` でも `--new-approach` が必要です（取消し＋再追加でも回避できません）。
- `roles.py exec` は台帳の running 作業（`--task`/`--token`）に連動し、同じ世代の再送はしません。送信開始時の台帳ID・epoch・世代・実行権・exec_id を終了時に照合し、遅延結果は新世代を変更せず照合記録として保全します。遅延した結果（成功・失敗・認証失敗）は、本文を成功出力として返さず、終了コード3で終わり、CLI設定も変更しません。許可の取消しと起動は同じ設定ロックの下で確定順序が決まり、起動直前の最終確認から起動までの間に取消し・再許可は割り込めません。外部処理は実行ロックを継承するため、実行親が失われても外部処理が終了するまで再送・手動確定は拒否されます。許可は固定した実行ファイルと `args` を含む署名に結び付きます。
- **実外部CLIは、版確認（`--version`）を含め一切起動しません**（実機の通信遮断下の版確認・実行引数形状が未検証のため、ソース上の固定値で保留。環境変数・設定・運用では解除できません）。未検証の実CLIは段2以上へ昇格させず、`auto` でも選びません。試験用の模擬モード（`CHRONOS_EXEC_SIMULATION=1`、本人が明示した試験時のみ）でも、起動できるのは `private/sim-bin/` 直下のデータ駆動の模擬仕様（JSON、`"format": "chronos-sim-cli-1"`、リンク不可・64KB以下）だけです（固定の専用ワーカーが空の環境で読み、仕様の中身をシェルとして実行しません）。模擬仕様の `signal_file` は新規作成のみで、既に存在するファイルは（空でも）開き直さず起動を拒否し、`mark_file` は模擬専用の印だけのファイルにしか追記しません（新規は排他作成、既存は開いた同じファイル記述子をその場で検査して追記するので、検査と追記の間にパスを差し替えても別のファイルは汚染されません）。PATH上の実CLIは探しも起動もしません。外部担当には手動引渡し（`external:*`）を使います。
- 外部実行の開始・終了は台帳とは別に `private/exec/begin-*.json` / `end-*.json` へ永続記録され、`import --replace` は、生存中の外部実行がある間は拒否（コード3）、台帳が現行の『続き』（同じ台帳ID・履歴の前方一致・確定済みdone・試行数・実行IDを保持）でなければ拒否します（古いexportで実行履歴・完了・失敗回数は戻せません）。別の台帳へ置換する場合は、本人が現行の `ledger.json` と `.bak` を退避してから取り込みます。
- 新しい方法（`--new-approach`）の承認は、業務キーと試行番号に固定され、一回の開始で消費されます（再利用できません）。
- `show`/`list`/`export` は実行権トークンを出力しません（`start` の応答だけが返します）。`export --out` は台帳登録済みの証拠ファイルも上書きできません。
- `verify` は未検証の旧証拠（LEGACY）のみでも終了コード1を返し、`--json` では `status: "LEGACY"` / `verified: false` で区別します。検証対象（証拠を持つ作業）が0件のときは終了コード0のまま `verified: false` / `status: "NO_TARGETS"` を返し、「不一致が無い」ことを「検証に成功した」と扱いません。`--json` には `target_count`（検証対象の作業数）・`verified_count`（全証拠が実在・一致した作業数）・`unverified_count`・`unknown_count`（結果不明の作業数）を別々に返します。`setup_chatgpt.py --check` の「証拠」も、検証対象が無ければ UNKNOWN（未検証）で、「実在・一致」とは表示しません。
- `reconcile --outcome not_done` は、未実行と判断した理由 `--why`（5文字以上）が必須です。**外部実行を伴う作業**では、さらに操作が成立していないと確認した人 `--confirmed-by` と、その根拠 `--evidence-file`/`--evidence-text` が必須で（根拠は作業の証拠として保存され、履歴に `basis_task`・`basis_generation`・`basis_exec_ids`・`basis_evidence`・`confirmed_at`・`confirmed_by`・`not_performed_confirmed` が固定されます）、不足なら unknown のまま何も書きません。外部処理の終了確認（`--confirm-exec-ended`）と操作未成立の確認は別物で、前者だけでは not_done にできません。
- 匿名化で業務キーが変わる作業（個人パスを含むタイトル等）を `export`→`import` した移行先では、元のタイトルで `add` しても、匿名化された移行済みの未解決作業（ready/running/waiting/unknown/failed）と同一の可能性があるため自動では新規作成しません（終了コード1）。同じ作業ならそのIDを使い、別の作業なら `add --confirm-distinct --why <確認内容>`（履歴に `distinct_from` として固定）を付けます。完了・取消し済みの場合は `--again` が必要です。
- `export` の匿名化は `/home/<利用者名>` を、英数字以外（日本語など）・大文字小文字違い（`/HOME/`）・末尾に区切りが無い形も含めて、タイトル・分野・注記・履歴・証拠テキストなど持ち出す全テキスト項目で `/home/<user>` へ置き換えます。
- `recovery-ack` で個別確認した作業ID・実行ID（`recovery.lost_confirmed`）と、解決済みの復旧履歴（`recovery.resolved`。解除時刻・理由・確認したID）は export/import で保持され、後の `restore`/`import` でも消えません。過去の確認は、新しい復旧の確認として再利用されません（IDごとに `--confirm-lost-*` を付け直します）。
- `roles.py show` / `ledger.py start` は、担当として選択できるか（`selectable`）と、モデル利用枠・応答可否の実測状態（`model_quota`。現行版は `unmeasured`＝未計測）を別項目で返します。選択できることは、モデルが今応答できることを意味しません。
- `check_public.py` はコミット予定の内容（git index）とステージ済み `.gitignore` を検査し、検査不能なものは例外にできず NG にします（公開判定は検査不能0件）。例外は `.publiccheck-allow` に `rule|path|行のsha256|理由` で書きます（NG行に書き方が出ます）。`--release` はコミットメタデータも検査し、未公開コミットの作者・コミッター・Co-authored-by のメールが noreply でなければ NG です（公開済みの履歴は書き換えず注記。`--strict-history` で NG 扱い。`--check-ident` で次のコミットの署名も検査）。公開前は、確定インデックス（`--release`）・作業ツリー（`--release --worktree`）・配布ツリー（`--compare-dist <DIR>`：一覧とSHA-256の一致、必須ファイル全件、バイトコード0）を全て実行します。

## export/import の同一性の保証範囲
- title/domain はそれぞれ正規化したペアで識別します。従来の区切り文字形式の v2 台帳も読み込めますが、新形式から旧版へのダウングレードはサポートしません。
- export のパス匿名化で正規化した表示名が変わる作業には、単独の export でも最初の作業IDから作る非機密の区別ラベルを付けます。同じ作業の再追加履歴は同じラベルを維持し、後から別の作業が増えても変えません。本人の入力が区別ラベルと完全一致する例外は、統合や改名をせず拒否します。匿名化で業務キーが変わる作業を含む export は新規環境への移行用です。既存の元台帳を置換する import では引き続き元の業務キー・履歴と照合します。
- 旧版の匿名化済み export の取り込み・既に取り込んだ表示名の再 export は従来どおりです。旧版で匿名化ラベルが異なる形に変換された元台帳から新版で再 export し、旧版の移行先を置換しようとすると、業務キー不一致で拒否する場合があります。その場合は置換・キーの手編集をせず、既存の移行先を使い続けてください。過去の匿名化前後の対応が記録されていないため、自動的な名前統合は行いません。



`export` の `sha256` は**鍵を持たない自己チェックサム**です。目的は破損・取り違えの検出で、改ざん防止・作成者の証明ではありません。内容を書き換えて `sha256` を計算し直せば、そのまま通ります。鍵付き署名は実装していません。保証する範囲と、しない範囲は次のとおりです。

| 区分 | 内容 |
|---|---|
| 保証する | export の破損・欠落の検出／同じ `ledger_id` の台帳に対し、確定記録（`private/settled.json`）が持つ失敗回数・確定結果・消費済み承認・実行ID・元証拠を巻き戻す／消す import の拒否／現行台帳が空でなければ `--replace`（本人承認）が必要 |
| 保証しない | export を作った者・時刻の真正性／`ledger_id` を書き換えた export の同一性。`ledger_id` が違えば別の台帳として扱い、その ID の確定記録が無ければ失敗回数の床などは掛かりません（上限3回の数え直しになります）。`private/` を書き換えられる相手（同じ利用者権限のプロセスを含む）への防御 |
| 運用 | `ledger_id` を手で変えない。別の台帳として取り込む場合は、本人が現行の `ledger.json` と `.bak` を退避したうえで `import --replace` を承認する（別台帳の取り込みは、失敗回数が新しく数え直されることを承知のうえで行う）。真正性が必要なら、export ファイルの `sha256` を別経路（本人の記録）で控えて照合する |

`import` は、確定印前（台帳へ置換される前に失敗した書込み）の確定行・証拠・実行ID・世代・試行回数を確定済みとして扱いません。台帳が置換されたと確認できる（台帳本体の revision が確定印前の revision に届いている）場合だけ、確定済みとして巻戻しを拒否します。失敗した書込みの残骸は、次に成功した書込みで確定記録から取り除かれます。

## 証拠IDが重複した旧台帳の移行手順

旧版の `import` で、同じ作業の `file` 証拠に同じ証拠ID（`eid`）を持った台帳は、現行版では検証に落ちます（`file証拠.eid が作業内で重複しています`）。`ledger.json` も `.bak` も同じ理由で開けないことがあります。検証を緩める自動修復はありません。本人の確認のうえ、次の手順で**重複した2件目以降の `eid` だけ**を外した複製を作って置き換えます（`eid` は任意項目で、無い証拠は旧証拠として登録操作ID・内容で一対一に照合されます。パス・sha256・サイズは変わりません）。

1. 書き込み系コマンドを実行しない。`private/` ディレクトリごと別の場所へコピーして退避する。
2. 次のスクリプトを `eid-repair.py` として保存し、複製を作る（元のファイルは変更せず、出力先が既にあれば何もしない）。

```python eid-repair
import json, os, sys
src, dst = sys.argv[1], sys.argv[2]
if os.path.exists(dst):
    sys.exit("出力先が既に存在します: " + dst)
doc = json.load(open(src, encoding="utf-8"))
fixed = []
for t in doc["tasks"]:
    seen = set()
    for e in t.get("evidence", []):
        eid = e.get("eid") if e.get("kind") == "file" else None
        if not eid:
            continue
        if eid in seen:
            del e["eid"]
            fixed.append((t["id"], eid))
        else:
            seen.add(eid)
if not fixed:
    sys.exit("重複した証拠IDはありません。何も作りません")
fd = os.open(dst, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
with os.fdopen(fd, "w", encoding="utf-8") as f:
    json.dump(doc, f, ensure_ascii=False, indent=2); f.write("\n")
for tid, eid in fixed:
    print("eid を外した:", tid, eid)
```

3. `python3 eid-repair.py private/ledger.json private/ledger.repaired.json` を実行し、表示された作業・証拠IDが想定どおりか本人が確認する。`ledger.json` が開けず `.bak` だけが正常な場合は `private/ledger.json.bak` を入力にする。
4. `private/ledger.json` を別名で退避してから、`ledger.repaired.json` を `private/ledger.json` へ置く。
5. `python3 scripts/ledger.py verify` と `list` が成功することを確認する。次に書き込みが成功すると `.bak` は正常な世代へ作り直される。確定記録（`settled.json`）は変更しない。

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
