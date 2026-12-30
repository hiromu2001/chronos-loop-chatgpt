# Chronos-Loop ChatGPT版 v2 設計書

- 対象: hiromu2001/chronos-loop-chatgpt（HEAD d0662af、公開MIT）
- 作成: 2026-12-29 Claude Code Opus 5.5（設計のみ・未実装）
- 方針: Muse版の「考え方」（壊さない台帳・証拠必須・二重実行防止・担当選択・段階制許可・公開除外）を移すが、部品は5スクリプト＋テストに収める。標準ライブラリのみ、Python 3.10+、POSIX（Linux/macOS）。

## 0. 現状の不具合（v2で必ず直す）

| # | 現状 | 問題 |
|---|---|---|
| B1 | `save()` が `write_text` 直書き | 書き込み途中の中断で台帳が壊れる |
| B2 | ロックなし | 2プロセス同時の add/start で後勝ち・消失 |
| B3 | `load()` で JSONDecodeError → 例外終了。setup は「無ければ作る」 | 破損ファイル退避の仕組みがなく、手で消すと空台帳で再作成されうる |
| B4 | `done --evidence " x"` や `"false"` が通る。存在しないファイル名も通る | 証拠の実体確認なし |
| B5 | done→start→done、ready→done（startなし）が可能 | 状態遷移が未定義 |
| B6 | 実行中の所有権・世代がない | 遅れて返ってきた古い実行が done を上書きできる |
| B7 | setup が `config/domains.local.json` に書き、AGENTS/INSTALL は `private/` と書く | 個人設定の置き場所が2つある |
| B8 | 自己テストは `ledger.py list` だけ。INSTALLは「追加→開始→完了→一覧」と記載 | 記載が実装より多い。本番台帳を汚さずに試す経路もない |
| B9 | .gitignore に SQLite/バックアップ/ロック/証拠の除外がなく、検査もない | 公開コピーに個人データが混ざりうる |

## 1. 台帳の堅牢化

### 1.1 JSONかSQLiteか → **JSONのまま（schema 2）**

判断理由:
1. ChatGPTワークモードのファイルはセッションをまたいで残る保証がない［推定。確認手段なし→doctorは「不明」と表示］。生き残る手段は「チャットに出す／ダウンロードする」なので、外へ出す形はどうせ1つのテキストファイルが要る。JSONならそのファイルがそのまま台帳になる。
2. SQLiteのWALモードでは `-wal`/`-shm` が別ファイルになり、`.sqlite` だけコピーすると中身が欠ける。ファイルを持ち運ぶ前提の環境とは相性が悪い。
3. 想定規模は数百件程度。ChatGPTが `cat` で読めて、人が差分を見られる利点のほうが大きい。
4. 同時書き込みは flock＋revision で十分に防げる（同時に書くのは数プロセスまで）。

SQLiteへ移す条件（README の「設計判断」に1行書く）: タスクが5,000件を超える、または常時3つ以上のプロセスが同時に書く。それでも .gitignore には SQLite 系を先に入れておく（§4）。

### 1.2 ファイル配置（すべて `private/`、gitignore対象）

```
private/                     (mode 0700)
  ledger.json                台帳本体
  ledger.json.bak            直前の「読めた」世代（1世代）
  settled.json               確定記録（台帳・.bak と独立。確定結果・失敗回数・消費済み承認・元証拠・未解決の復旧情報。台帳置換の直前に先行更新し、成功後に確定印。削除しない）
  settled.<hash>.json        別台帳へ切り替えた際の確定記録の保管（自動削除しない）
  ledger.lock                flock用（中身は空）
  ledger.corrupt-<UTC>.json  破損時の退避（自動削除しない）
  evidence/<task>-<n>.<ext>  証拠の実体（テキスト証拠もここにファイル化）
  handoff/<task>.md          外部担当への引き渡しメモ
  domains.local.json         分野・目標
  settings.json              担当選択・CLI許可
```

`CHRONOS_PRIVATE_DIR` 環境変数で置き場所を差し替えられるようにする（テストと自己テストで使う。本番台帳を汚さない）。

### 1.3 スキーマ

```json
{
  "schema": 2,
  "ledger_id": "uuid4（台帳の同一性。import時の照合に使う）",
  "revision": 17,
  "updated": "ISO8601 UTC",
  "tasks": [{
    "id": "8桁hex",
    "key": "正規化した title/domain のペア（業務キー）",
    "title": "...", "domain": "勉強|null", "role": "design|implement|review|null",
    "owner": "担当ID（例 chatgpt, cli:codex, external:muse）",
    "status": "ready|running|waiting|unknown|done|failed|cancelled",
    "generation": 0,
    "lease": {"token": "uuid4", "holder": "pid@host", "expires": "ISO8601"} ,
    "attempts": 0,
    "evidence": [{"kind": "file", "path": "...", "sha256": "...", "size": 123, "recorded": "..."}],
    "note": "失敗理由・待ち理由など",
    "history": [{"at": "...", "rev": 17, "from": "running", "to": "done", "by": "holder", "why": "..."}]
  }]
}
```

`lease` は running のときだけ値を持ち、それ以外は null。読み込みのたびに型・列挙値・必須キーを検証し、1つでも外れたら「破損」として扱う（§1.5）。

### 1.4 原子的保存とプロセス間ロック（`scripts/clcore.py`）

- `with ledger_tx(expect_rev=None) as data:` の1関数に集約する。台帳を書き換えるコマンドは必ずこれを通す。
  1. `private/ledger.lock` に `fcntl.flock(LOCK_EX)` をかける。0.05秒以下の間隔で試し、9.5秒で諦めて終了コード4（プロセス起動・終了を含めて10秒以内を保証）。
  2. 読み込み→検証（破損なら終了コード2、何も書かない）。
  3. `expect_rev` が指定されていて現在の revision と違えば終了コード3（競合）。
  4. 変更を適用し、`revision += 1` と `updated` を更新する。
  5. 書き込み: 同じディレクトリに `tempfile.mkstemp` → 書いて `flush` → `os.fsync` → 現行ファイルを `.bak` へ `os.replace`（現行が検証を通った場合だけ）→ tmp を `ledger.json` へ `os.replace` → ディレクトリも fsync。
  6. 例外が出たら tmp を消し、本体には触れない。
- 読むだけのコマンド（list/show/verify）は `LOCK_SH` を使う。
- `fcntl` が無い環境（Windows）では、書き換え系コマンドを拒否して「未対応環境」と表示する。ロックなしで黙って動かすことはしない。

### 1.5 破損時に空で上書きしない

| 状態 | 動作 |
|---|---|
| `ledger.json` が無く、`.bak` も無い | `init`（setup経由）だけが新規作成できる。その他のコマンドは「未初期化：setupを実行」と出して終了コード2 |
| `ledger.json` が無いのに `.bak` はある | 異常として終了コード2。案内は「`ledger.py restore --from-backup`」。自動で新規作成しない |
| 0バイト、JSONとして読めない、スキーマ違反 | 終了コード2。どのファイルにも書かない。案内は restore |
| `restore --from-backup` | 破損ファイルを `ledger.corrupt-<UTC>.json` へ**コピー**し、`.bak` を検証して通れば本体へ原子置換。`.bak` も壊れていれば何もしない |
| `init` で台帳が既にある | 何もせず「既存を保持」と出して終了コード0（冪等）。壊れている場合も上書きせず終了コード2 |

### 1.6 証拠の実体確認

- `done` に必要なのは、検証を通った証拠1件以上。指定方法は次の2つ（併用・複数指定可）。
  - `--evidence-file PATH`: 実在する通常ファイル（シンボリックリンクは解決してから判定）で、サイズが1バイト以上であること。sha256・size・絶対パスを記録する。ディレクトリは拒否する。リポジトリと `/mnt/data` 以外の場所なら「消える可能性」と警告し、記録はする。
  - `--evidence-text TEXT`: strip 後に空白以外が10文字以上であること。NFKC・casefold した値が偽値リスト `{"false","true","none","null","nil","0","1","no","yes","n/a","na","-","todo","tbd","なし","未","済","ok"}` に入っていないこと。通れば `private/evidence/<id>-<n>.txt` に保存し、file 証拠として記録する。
- 旧オプション `--evidence` は `--evidence-text` の別名として残す。v1の手順書がそのまま動くようにするためで、同じ検証を通す。
- `verify [id]`: 記録済みの証拠について、実在とsha256を再計算して照合する。消えていれば MISSING、変わっていれば CHANGED と表示する（状態は変えない）。終了コードは、問題があれば1。

### 1.7 二重実行防止（追加キー＋所有権リース＋世代）

- **add**: title と domain をそれぞれ NFKC → casefold → 空白の正規化し、区切り文字に依存しないペアで同一性を判定。新版キーは JSON 配列を文字列化したもの（旧schema 2の区切り文字形式も読める。旧版へのダウングレードは非対応）。同じ key の作業が ready/running/waiting/unknown にあれば新しく作らない。既存の id を出して終了コード0（冪等）。同じ key が done/cancelled にある場合は `--again` を付けたときだけ追加する。
- **start ID [--role R] [--lease-min 30]**: ready のときだけ受け付ける。`generation += 1`、`lease.token = uuid4` を発行し、標準出力に `token=... generation=N` を出す。running に対しては、リースが有効でも切れていても終了コード3（期限切れなら reconcile へ誘導する）。
- **renew ID --token T**: token が一致し、running で期限内のときだけ延長する。start/renew の `--lease-min` は有効範囲の正の整数のみ。0・負数・日時範囲外は変更前に拒否する。
- **done / fail / wait ID --token T**: token と generation が現行と一致したときだけ受け付ける。一致しなければ「遅延書き込みを拒否」として終了コード3。台帳は変えず、拒否したことも history に残さない（無関係な実行に書かせない）。
- **期限切れの扱い**: 書き換え系コマンドは、ロックを取った直後に「running でリース期限切れ」の作業を unknown へ移す（history の why は `lease_expired`）。**この回収は後続の要求の成否と独立に先に確定（コミット）する**ため、要求が拒否された・重複で変更0件だった場合でも unknown は保存される（要求自身の変更は従来どおり0件）。ただし不正なリース期間のような事前引数検査で拒否する場合は台帳を開く前に終了する。自動で ready に戻さない。その作業の副作用（ファイル生成・送信など）が起きたかどうか分からないため。

### 1.8 unknown（照合待ち）と三値照合

- unknown に入る経路は3つ: リース期限切れ、v1からの移行時に running だった作業、import 時に running だった作業。
- `reconcile ID --outcome {done|not_done|unknown} [--evidence-*] [--why]`
  - `done`: §1.6 の証拠が必須。通れば done。
  - `not_done`: 実行されていないことを確認できた場合。ready へ戻し、generation を +1（古いトークンを無効化）。
  - `unknown`: まだ確認できない場合。unknown のまま note を更新する。
- unknown の作業は start できない。AGENTS.md には「unknown を見つけたら、作業を再実行する前に結果物を探して reconcile する」と書く。

### 1.9 状態遷移（この表に無い遷移はすべて終了コード1）

| from \ cmd | start | wait | done | fail | reconcile | cancel | retry |
|---|---|---|---|---|---|---|---|
| ready | →running | – | ✗（start必須） | – | – | →cancelled | – |
| running | ✗(3) | →waiting※ | →done※ | →failed※ | – | ✗（先に fail） | – |
| waiting | – | – | →done（証拠） | →failed | – | →cancelled | →ready |
| unknown | ✗ | – | – | – | →done / ready / unknown | →cancelled（--why必須） | – |
| failed | – | – | – | – | – | →cancelled | →ready（attempts<3。3回目以降は `--new-approach "..."` 必須） |
| done | ✗ | ✗ | ✗ | ✗ | ✗ | ✗ | ✗（終端。やり直しは `add --again`） |
| cancelled | ✗ | ✗ | ✗ | ✗ | ✗ | ✗ | ✗（終端） |

※ token が必要。waiting は「外部の結果待ち、または外部担当への引き渡し中」を表す（リースを解放するので他の作業を進められる）。waiting→done は token 不要で証拠は必須。`attempts` は fail のたびに+1。

### 1.10 永続性の弱さへの対策（export/import）

- `export [--out FILE]`: 台帳と証拠ファイルのメタ情報（実体は含めない）を1つのJSONにまとめ、`sha256` 行を付けて出力する。AGENTS.md には「セッションの節目と終了前に export し、ファイルを提示する」と書く。外部への送信ではなく本人への提示にとどまる。
- `import FILE [--replace]`: sha256・スキーマ・ledger_id を検証する。現行台帳が空なら取り込む。空でなく ledger_id も違う場合は `--replace` が必要で、AGENTS.md 上は上書き＝本人承認の対象。現行台帳は必ず `ledger.replaced-<UTC>.json` へコピー退避してから置換する（自動削除しない。.gitignore の `ledger*.json` で除外される）。取り込んだ running は unknown にし、generation を +1 する。
- 証拠の実体は import では戻らない。`verify` の MISSING で見えるようにする（この点はREADMEにも書く）。

### 1.11 v1からの移行

schema キーが無い台帳は v1 とみなす。setup／`ledger.py migrate` が `ledger.v1-<UTC>.json` へコピーしてから変換する。
ready→ready、running→unknown、done→done（文字列証拠は `{"kind":"legacy","text":...,"verified":false}` として保持し、`verify` では LEGACY と表示）。移行は1回だけで、二度目は何もしない。

### 1.12 共通の終了コードと出力

0=成功／冪等の既存、1=入力・遷移・証拠の拒否、2=未初期化・破損、3=競合（revision・リース・遅延書き込み）、4=ロック待ち時間切れ。
全コマンドに `--json` を付け、機械向けに `{"ok":..,"code":..,"revision":..,"task":{..},"message":".."}` を出す。

## 2. セットアップ（`scripts/setup_chatgpt.py`）

| 呼び方 | 動作 |
|---|---|
| `setup_chatgpt.py`（install） | 冪等。以下 1〜6 を実行する |
| `setup_chatgpt.py --check`（doctor） | 何も書かない。診断だけ行う |
| `--json` | 機械向けの出力 |

install の手順:
1. `private/` を作る（0700）。
2. **旧パスの移行（B7）**: `config/domains.local.json` がある場合。
   - `private/domains.local.json` が無ければ**コピー**する。元は消さず、「旧ファイルが残っています。中身を確認したら削除してください（削除は本人承認）」と表示する。
   - 両方あって中身が同じなら、何もせず同じ警告だけ出す。
   - 両方あって中身が違うなら、何もせずWARN「衝突：どちらを正にするか本人に確認」を出す。
   - 以後、コードは `config/` を一切読まない。`config/` ディレクトリは作らない。
3. `private/domains.local.json` が無ければテンプレートから作る。既にあれば一切書かない。
4. `private/settings.json` は「足りないキーだけ既定値で埋める」深いマージで作る。既存の値（固定担当・CLI許可）は変えない。書くのは差分があるときだけ（原子保存）。
5. 台帳: 無ければ init、v1なら migrate、壊れていれば**何もしない**で NG を表示する。
6. 自己テスト: `CHRONOS_PRIVATE_DIR=<一時ディレクトリ>` で `python3 -m unittest discover -s tests -q` を実行する。本番の `private/` には触れない。

doctor（`--check`）は、各項目を `OK / WARN / NG / UNKNOWN ＋理由1行` で出す。

| 項目 | 判定 |
|---|---|
| Python ≥3.10 | 未満なら NG |
| fcntl | 無ければ NG「書き換え不可の環境」 |
| private/ への書き込み権限 | 書けなければ NG |
| 台帳 | 正常で rev=N なら OK／v1 は WARN「移行が必要」／破損は NG「restore を案内」／未初期化は WARN |
| `.bak` | 無ければ WARN |
| unknown・期限切れ running の件数 | 1件以上なら WARN |
| 証拠 | `verify` で MISSING／CHANGED があれば WARN |
| 分野設定 | goal が空でない分野が0件なら WARN「未設定：分野と目標を聞く」 |
| 旧パス `config/domains.local.json` | 残っていれば WARN／衝突していれば NG |
| 担当（工程ごと） | 解決した担当と理由。固定担当が使えなければ NG |
| 外部CLI | §3 の段の値と理由 |
| ファイル永続性 | 常に UNKNOWN「ChatGPT環境では残る保証がない。export を推奨」 |
| 公開除外 | `check_public.py` の結果 |

終了コードは、NGが1つでもあれば1、無ければ0。

## 3. 担当（モデル）選択（`scripts/roles.py`）

### 3.1 工程と候補

工程は `design`（設計）・`implement`（実装）・`review`（レビュー）の3つ。

| 候補ID | 種別 | 実行 | 備考 |
|---|---|---|---|
| `chatgpt` | 自分自身 | 常に可 | 既定 |
| `cli:<name>` | 外部CLI（codex / claude / gemini など、検出リストは settings で変更可） | 段3のときだけ | 下記の段階制 |
| `external:muse`・`external:human` など | 引き渡し | **実行しない** | `private/handoff/<task>.md` に引き渡しメモを作り、作業を waiting にする。結果は本人が持ち帰り、`done --evidence-file` で受け取る |

### 3.2 外部CLIの段階制許可（settings.json の `cli.<name>.tier`）

| 段 | 意味 | 上がる条件 | 実際に行うこと |
|---|---|---|---|
| 0 未検出 | `shutil.which` で見つからない | – | 何もしない |
| 1 検出のみ（既定の上限） | PATH にある | 自動 | **起動しない**。パスを表示するだけ |
| 2 版確認可 | `<cli> --version` を、ネットワーク不要・5秒タイムアウトで実行してよい | `roles.py allow <cli> --tier 2`（本人の指示） | 版文字列を記録する |
| 3 担当可 | 指定した工程の作業内容を、そのCLIへ渡して実行してよい | `roles.py allow <cli> --tier 3 --roles review --ack-external-send --ack-billing`（2つの ack がどちらも無ければ拒否） | その工程でだけ担当候補になる |

- どの段でも `login` / `auth` / 購入・課金系のサブコマンドは呼ばない（コードに禁止リストを置く）。ログインしているかどうかは調べず「不明」とする。段3の初回実行が認証エラーなら、その CLI を `unavailable: 未ログインの可能性（本人がログインしてください）` とし、§3.3 の規則で扱う。
- 許可は `{tier, roles, granted_at, granted_by:"user"}` として記録する。`revoke <cli>` で段1へ戻す。setup を再実行しても許可は消えず、増えることもない。
- ChatGPTワークモードの実行環境には、通常これらのCLIもネットワークも無い［推定］。READMEには「多くの場合 chatgpt 単独で動く」と正直に書く。

### 3.3 お任せ推奨と手動固定

settings の形は `roles.<工程> = {"mode": "auto"|"pinned", "assignee": "...", "fallback_ok": false}`。

- **auto（既定）** の解決規則（決定的、乱数なし）:
  1. その工程が許可された段3 CLI があれば、settings の `preference` 順で選ぶ。
  2. 無ければ `chatgpt`。
  3. `review` だけは、implement と別の担当が利用可能ならそれを優先する。同じ担当になる場合は `self_review: true` を付け、報告に「自己レビュー」と書かせる。
  4. `external:*` は auto では選ばない。実行できない担当を勝手に選ぶと作業が止まるため。推奨として「Museに出すなら pin を」と表示するだけにする。
- **pinned**: `roles.py set review external:muse --pin`。auto による解決・setup の再実行・CLI 検出の変化があっても書き換えない。固定した担当が使えないとき、`fallback_ok=false`（既定）なら黙って差し替えず、その工程は `blocked` になり、doctor が NG を出す。`--fallback-ok` を付けて固定した場合だけ auto の規則で代わりを選び、報告に「代替」と明記する。
- `roles.py show` は工程ごとに「解決した担当／mode／理由／候補一覧（段・不可の理由）」を表示する。`roles.py set <工程> auto` で固定を外す。
- 台帳との連携: `ledger.py start ID --role review` で roles を解決し、`owner` に担当IDを記録する。結果が `external:*` なら start は running にせず waiting にして、handoff メモを作る。

## 4. 公開除外

`.gitignore`（全置換）:
```
private/
config/*.local.json
*.local.json
!templates/*.example.json
ledger*.json
*.bak
*.lock
*.corrupt-*
*.sqlite
*.sqlite3
*.db
*-wal
*-shm
*-journal
evidence/
handoff/
.env
.env.*
*.pem
*.key
__pycache__/
*.pyc
```

`scripts/check_public.py [--tree DIR]`（既定はリポジトリ。git が無い ZIP 展開先なども `--tree` で検査できる）:
1. **追跡ファイル**（`git ls-files`、git が無ければ `--tree` 以下の全ファイル）のうち、上の拒否パターンに当たるものがあれば NG。
2. **ステージ済み**（`git diff --cached --name-only`）にも同じ検査をかける。
3. **内容**: 追跡テキストを走査し、メールアドレス（`noreply@` と `example.com` は除く）・`sk-`/`ghp_`/`github_pat_`/`AKIA`/`xox[bp]-` 形式のトークン・`/home/<実名>/` 形式の絶対パス・`-----BEGIN .*PRIVATE KEY` が見つかれば NG。誤検出は `.publiccheck-allow` に `rule|path|行のsha256|理由`（行番号ではなく行内容のSHA-256。理由必須）で書いて除外し、この許可ファイル自体は公開してよい。ファイル丸ごと・ディレクトリ丸ごと・検査の無効化・検査不能の例外は認めない。`--release` はコミットメタデータ（未公開コミットの作者・コミッター・Co-authored-by のメールが noreply であること）も検査する（PUB-01。公開済みの履歴は書き換えず注記、`--strict-history` でNG）。
4. **ignore の効き確認**: `git check-ignore` で `private/x`、`ledger.json`、`a.sqlite-wal`、`config/domains.local.json` がすべて無視されることを確かめる（.gitignore の書き換えミス検出）。
5. 終了コードは、NGがあれば1。setup の doctor から呼ぶ。pre-commit フックは `--install-hook` で本人が選んだときだけ入れる（自動では入れない）。

## 5. ドキュメント更新方針

共通: できると書くのは、テストが通った機能だけ。推定には［推定］を付ける。v1の誇張（B8）を消す。

- **README.md**
  - 「何ができるか」を「できること」と「できないこと・制約」の2表にする。
  - できないこと: セッション終了後の自動継続（ChatGPTは常駐・定期起動しない。「止まらない」は**セッション内で**依存しない作業を先に進める意味に限る）、ファイル永続性の保証（export/import で補う）、外部AIの自動起動（段3許可が無い限り不可。Muse は手渡し）、Windows の書き換え系コマンド、証拠ファイル実体の import 復元。
  - 「ChatGPTが自動で行います」→「行うよう AGENTS.md で指示しています（ChatGPT側の挙動は保証できません）」。
  - 設計判断（JSON を選んだ理由と SQLite へ移す条件）を3行で書く。
- **AGENTS.md**
  - 導入手順を `setup_chatgpt.py` → `--check` を見て NG/WARN を報告 → 分野と目標が未設定なら1回だけ聞く、の順に改める。
  - 運用ルールを追加: start で受け取った token を保持して done/fail に渡す／unknown は再実行せず reconcile／終了コード3は「他の実行が持っている」なので待つか別の作業へ／節目と終了前に export／担当は `roles.py show` に従い、固定された担当を変えない。
  - 安全ゲートを追加: CLI の段を上げること、`import --replace`、旧 config の削除、外部担当への送信は本人承認が必要。
- **INSTALL_FOR_CHATGPT.md**
  - セットアップの手順を §2 に合わせる（`config/` の記述は「旧パス移行」の節だけに残す）。
  - コマンド早見表（add/start/done/fail/wait/reconcile/verify/export/import、roles show/set/allow）と終了コード表を載せる。
  - `CHRONOS_PRIVATE_DIR` を使った試し方を載せる。

## 6. 受入テスト（`tests/`、unittest。全件で `CHRONOS_PRIVATE_DIR` を一時ディレクトリにする）

| ID | 項目 | 合格条件 |
|---|---|---|
| T01 | 原子保存 | `os.replace` の直前で例外を注入した後も `ledger.json` が元の内容のまま読め、tmp ファイルが残らない |
| T02 | .bak 更新 | 書き込みが成功するたびに `.bak` が直前の revision と一致する。**例外（明文化）**: `import` と `restore` の確定書込みだけは、書込み後の台帳そのものを `.bak` にも原子的に書く（直後の破損→restore で import／復旧前へ巻き戻さない・未解決の復旧情報を失わない）。復旧前の `.bak` 原文は `ledger.restored-raw-*` / `ledger.bak-before-import-*` に保全する。確定結果・失敗回数・承認消費・元証拠は `.bak` に依存せず `settled.json` が保持する（G-1） |
| T03 | 同時追加 | 8プロセスが別タイトルを各10件 add した後、80件・revision=80・JSONとして正常 |
| T04 | 同時 start | 同じ id に4プロセスが start すると、成功は1つだけで、残りは終了コード3 |
| T05 | ロック待ち時間切れ | 他プロセスが lock を保持している間の書き込みが10秒以内に終了コード4になり、台帳は変わらない |
| T06 | revision 競合 | `--expect-rev` が古ければ終了コード3で、変更なし |
| T07 | 破損で上書きしない | 0バイト／不正JSON／スキーマ違反の各ケースで、add・init・setup が終了コード2（setupはNG表示）になり、ファイルのバイト列が変わらない |
| T08 | 本体欠落＋bakあり | 終了コード2で、新しい空台帳ができない |
| T09 | restore | 破損ファイルが `corrupt-*` に残り、本体が `.bak` の内容になる。`.bak` も壊れていれば何も変わらない |
| T10 | 証拠: 存在しない | `--evidence-file /nope` で終了コード1、状態は running のまま |
| T11 | 証拠: 空 | 0バイトのファイル、ディレクトリ、`--evidence-text "  "` がすべて終了コード1 |
| T12 | 証拠: 偽値 | `"false"`、`"FALSE"`、`"ｆａｌｓｅ"`（全角）、`"None"`、`"なし"`、`"0"` がすべて終了コード1 |
| T13 | 証拠: 正常 | ファイル証拠の sha256 と size が記録される。テキスト証拠が `evidence/` にファイル化される |
| T14 | verify | 証拠を削除すると MISSING、書き換えると CHANGED が出て終了コード1。状態は変わらない |
| T15 | add の冪等 | 全角・大文字・空白違いの同じタイトルで既存 id が返り、件数が増えない。done 済みのタイトルは `--again` 無しで追加されない |
| T16 | トークン必須 | token を誤る／省略すると done・fail・wait が終了コード3 |
| T17 | 遅延書き込みの拒否 | start(token A) → 期限切れ → reconcile not_done → start(token B) → done(token A) が終了コード3、generation=3、状態は running(B)（世代の内訳: 最初の start=1、reconcile not_done=+1 で 2、次の start=+1 で 3。§1.7 と §1.8 の +1 規則から導かれる値で、旧記述の「2」は誤り。2026-12-30 Astra指摘で訂正） |
| T18 | 期限切れ→unknown | 時刻を注入して期限を過ぎた後、任意の書き換えコマンドで unknown になり、history の why が lease_expired |
| T19 | 三値照合 | reconcile の done は証拠なしなら拒否／not_done は ready になり generation+1／unknown は状態据え置き |
| T20 | 遷移表 | §1.9 の全セルを総当たりし、✗は終了コード1または3、許可されたものだけ成功する |
| T21 | done は終端 | done に対する start・fail・retry・reconcile・cancel がすべて拒否される |
| T22 | 再試行の上限 | 3回失敗した後の retry は `--new-approach` が無いと拒否される |
| T23 | v1移行 | v1 の台帳が `ledger.v1-*` に残り、running は unknown、done の文字列証拠は legacy になる。2回目の移行は何もしない |
| T24 | export/import | export→空台帳へ import で内容一致（running は unknown）。sha256 を改ざんすると拒否。ledger_id が違う台帳への import は `--replace` 無しだと拒否 |
| T25 | setup の冪等 | 2回実行してもすべてのファイルの sha256 が変わらない（settings の差分が無い場合） |
| T26 | 既存設定の保持 | 本人が編集した domains・pin・CLI許可が setup 再実行後も1バイトも変わらない |
| T27 | 旧パス移行 | private 側が無ければコピーして元を残す／同じ内容なら警告だけ／違う内容なら両方を変えず NG |
| T28 | 自己テストの隔離 | setup 実行後も本番 `private/ledger.json` の revision が変わらない |
| T29 | doctor は書かない | `--check` の前後でリポジトリ内の全ファイルの mtime が変わらない。各項目が4種の判定と理由を持つ |
| T30 | CLI 段1は起動しない | PATH に偽 CLI（起動されると印を書くスクリプト）を置いて roles show・doctor を実行しても、印が書かれない |
| T31 | 段の昇格条件 | ack が2つとも無ければ段3を拒否する。段2では `--version` だけが呼ばれる。login/auth は段3でも一切呼ばれない |
| T32 | auto 解決 | 段3 CLI が無ければ全工程が chatgpt、review に self_review=true。external は auto で選ばれない |
| T33 | 固定の保護 | pin した担当が使えないと blocked と doctor の NG になり、差し替えられない。`--fallback-ok` を付けたときだけ代わりを選び、その旨を表示する |
| T34 | 外部担当への引き渡し | `start --role` が external に解決されると waiting と handoff メモができ、外部への送信は起きない |
| T35 | .gitignore の効き | §4-4 の4つのパスがすべて ignore される |
| T36 | 公開検査 | private ファイルや偽トークン入りファイルを追跡させると NG になる。`--tree` で git の無いディレクトリも検査できる |
| T37 | リポジトリが清潔 | 現在のリポジトリで `check_public.py` が終了コード0 |
| T38 | 記載と実装の一致 | INSTALL/README に書いたコマンドが `--help` にすべて存在する（文書内のコードブロックからコマンド名を抽出して照合） |

## 7. 変更ファイルと実装順序

| ファイル | 種別 | 目安の行数 |
|---|---|---|
| `scripts/clcore.py` | 新規: パス解決、原子的保存、flock、検証、時刻（テスト用の注入は `CHRONOS_TEST=1` のときだけ有効） | ~150 |
| `scripts/ledger.py` | 全面改修: schema 2、§1 のコマンド群 | ~350 |
| `scripts/roles.py` | 新規: §3 | ~180 |
| `scripts/setup_chatgpt.py` | 全面改修: install/doctor | ~200 |
| `scripts/check_public.py` | 新規: §4 | ~120 |
| `templates/settings.example.json` | 新規 | – |
| `templates/domains.example.json` | そのまま（整形のみ） | – |
| `tests/test_store.py`（T01-09）、`test_ledger.py`（T10-24）、`test_setup.py`（T25-29）、`test_roles.py`（T30-34）、`test_public.py`（T35-38） | 新規 | 計~700 |
| `.gitignore`、`.publiccheck-allow` | 改修・新規 | – |
| `README.md`、`AGENTS.md`、`INSTALL_FOR_CHATGPT.md` | 改修（§5） | – |

実装順序（各段でそこまでのテストを通してから次へ進む）:
1. `.gitignore` 全置換と `check_public.py`。T35-37 を先に通し、以後の作業で個人データが混ざらないようにする。
2. `clcore.py` と T01-09。
3. `ledger.py` の schema 2・遷移・証拠・リース・reconcile、T10-22。
4. 移行と export/import、T23-24。
5. `roles.py`、T30-34。
6. `setup_chatgpt.py` の install/doctor、T25-29。
7. ドキュメント3本、T38。
8. 全テストと `check_public.py` を実行し、HEAD との差分をレビューする（実装者とは別の担当が行う）。公開リポジトリへの push は本人承認の後。

移植しないもの（軽量化）: Muse版の常駐・cron・detector・判定連鎖・クォータ管理・外部AI自動呼び出し。ChatGPT版は「台帳＋担当解決＋公開検査」に絞る。

## 8. v2.1: Astra必須修正（2026-12-30）

Astra の最大強度レビュー（NO-GO）の必須修正を次のとおり取り込んだ。仕様は上の各節に優先する。

| 指摘 | 仕様 |
|---|---|
| P0-01 外部CLI | 段2/3にできるのは対応CLI（codex/claude/gemini）のみ。許可時に実行ファイルを realpath＋sha256＋サイズ/mtime/inode で固定し、HMAC署名（`private/settings.key`）付きで保存。実行時はPATHを再探索せず固定ファイルのみ起動し、sha256が違えば起動しない。手編集した段・工程は署名不一致で無効。版確認（--version）に失敗したら許可しない。設定の読み書きは `settings.lock` で排他。`exec` は台帳の running 作業（`--task`/`--token`）・作業の工程と担当（`cli:<name>`）・現在の担当解決・許可工程が全て一致したときだけ。引数は CLI ごとの完全一致の許可リスト。送信の前後を history（`exec_begin`/`exec_end`）に永続化し、同じ世代の再送はしない。タイムアウトは unknown（副作用不明）。`start` は `--role` 省略でも保存済みの工程で担当解決する。 |
| P0-02 意味検証・移行・復旧 | done は証拠必須（スキーマ不変条件）。v1 は厳密判定（未知の要素・状態は読み飛ばさず拒否）。v1 の done は `legacy_unverified`。`restore` は .bak 原文を `ledger.restored-raw-*` に保全し、本体は revision+1・epoch+1・running/waiting を unknown へ隔離・旧トークン無効・`recovery.pending`（`reconcile` 後に `recovery-ack` するまで start 不可）。`import` は revision を巻き戻さず、破損/v1 の現行台帳には進めない。`--expect-rev` は確認できる全コマンドで確認し、確認できない更新コマンド（init/migrate/restore）は受け付けない。 |
| P0-03 証拠・handoff | 作業IDは `^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$`。保存先は private 直下の専用ディレクトリ内（リンク拒否・既存は上書きしない）。証拠は読取中の変更・差し替え（O_NOFOLLOW・fstat照合）を拒否し、保護対象（台帳・設定・鍵）は証拠にできない。取り込んだ証拠は `imported` と印を付け、実体が無ければ MISSING。 |
| P0-04 期限切れ・遅延 | 上の §1.7。waiting への返却は `--generation`/`--token`/`--handoff-id` を提示したら現行と一致が必要（手動受領は維持）。failed の同名再追加は拒否、取消し経由の再追加も試行回数を引き継ぐ。同名の active/done があれば旧作業の retry は拒否。 |
| P0-05 公開検査 | gitリポジトリでは **インデックス（コミット予定の内容）** を git から直接読む（`--worktree` で作業ツリーを検査）。大きすぎる・バイナリ・非UTF-8・読めない・リンク・サブモジュール・git失敗・存在しない検査対象は PASS にせず NG（検査不能）。例外は `.publiccheck-allow` のインデックス内容の `rule|path|行のsha256|理由` のみ。 |
| P0-06 トークン | `show`/`list`/`--json`/重複 add/export から `lease.token` を除外（発行する `start` の応答だけが返す）。export は running を unknown に変換し、handoff の照合値も除く。export 先に台帳・退避・ロック・設定・証拠/引き渡し置き場・スクリプトは指定できない。 |
| P1-01 setup/診断 | install は事前検査（読取のみ）を先に行い、破損台帳・壊れた settings・旧パス衝突があれば設定を含め変更0件で停止。スクリプトは `sys.dont_write_bytecode` を設定し、通常起動でも診断は何も書かない。ロック待ちは9.5秒（起動込みで10秒以内に終了コード4）、ディレクトリ同期の失敗は終了コード5で報告（FSが非対応を明示する errno のみ許容）。 |

終了コードに 5（置換済みだが永続化を確認できない／I/O失敗）を追加。

## 第2回再レビュー（Astra）必須修正の取り込み（仕様は上の各節に優先する）

| 指摘 | 仕様 |
|---|---|
| P0-01 遅延終了 | 送信開始時に (ledger_id, epoch, task, generation, 実行権tokenのsha256, exec_id) を固定し、終了記録は全て一致し未終了の同一 exec のときだけ現行へ反映。不一致は新世代・状態・lease・noteを変えず `exec_stale_end` と `private/exec/stale-*.json` に照合記録だけ残す。生存中の外部実行がある間の fail/done/wait/reconcile/cancel/retry/start/重複exec は状態変更なしで終了コード3。生存プロセスのない未終了 exec は unknown へ隔離する。 |
| P0-01追加 実CLI | 実機CLIの版確認ネットワーク遮断・実行引数形状は未確認のため、**`roles.py exec` は既定で保留**（起動0回・台帳変更0件）。模擬CLIでの試験だけ、本人が `CHRONOS_EXEC_SIMULATION=1` を明示した場合に可（exec_begin に `simulation: true`）。AIが自分で設定してはならない。許可の署名に args を含め、起動直前に署名・固定ファイル・sha256・引数・担当・実行権・期限・世代を一括再確認。`--prompt-file` は保護対象とシンボリックリンクを拒否。認証失敗以外の非0終了は `failed`。 |
| G-1〜G-3（Astra第5回） 確定記録 | 台帳本体・`.bak` と独立した `private/settled.json`（`chronos-settled-1`）を、台帳置換の**直前に先行更新**し、成功後に確定印（`committed_rev`）を付ける。作業ごとに世代・失敗回数・消費/失効済み承認ID・実行ID・元証拠（eid/op/path/snapshot/sha256/size）、確定行（done/cancelled の全行と `final_rev`）、業務キーごとの最大失敗回数、未解決の `recovery` を単調に保持する。`restore` は確定印済みの確定行を適用して done/cancelled を巻き戻さず、台帳に無い作業は unknown として取り戻し（取り戻せない行は `lost_tasks`）、失敗回数・世代の床を適用し（waiting 経由の3回目失敗でも 2回へ戻らない）、確定印前の確定行・確定記録の読取不能は未確定として隔離する。`import` は確定記録の続きでなければ（失敗回数・確定結果・承認消費・実行ID・証拠・世代の巻戻しや欠落）`.bak` のみ・台帳欠落でも拒否。元証拠の保護は台帳の登録と独立に確定記録でも判定し（export先拒否・復旧保留中も有効）、証拠には証拠ごとの識別子 `eid` を付け、取込・照合は eid → op → 内容の一対一対応（同一内容の複数証拠の欠落も拒否）。 |
| G-2（Astra第5回） 未解決実行・消失作業 | `restore` は実行ロックの欠落（missing）で置換を止めないが、終了の確定が無い実行を `lost_execs` に残す。終了の確定は、永続終了記録の `ended_confirmed`・本人の個別確認（`confirm-<id>.json`）・履歴の `exec_ended_confirmed` だけ。timeout・終了確認不能（`unconfirmed_alive`）・`restored_final` の exec_end は根拠にならず、ロック欠落後は本人確認なしに reconcile/cancel/ack できない。再 `restore` は既存の `recovery`（隔離・`lost_execs`・`lost_tasks`）と確定記録の未解決情報を引き継ぐ。`recovery-ack` は消失作業を `--confirm-lost-task <ID>`、終了未確認の実行を `--confirm-lost-exec <ID>` で個別確認したときだけ解除する。 |
| G-4（Astra第5回） 配布ツリー | `compare_trees` は配布ツリーの全階層で名前が `.git` のもの（ディレクトリ・ファイル・リンク）を検出し不合格にする。 |
| P0-02 復旧・import | restore は .bak 原文を別名で保全し、running/waiting/unknown、未終了 exec、現行・退避台帳・exec記録・証拠・handoffに開始の痕跡がある作業、現行台帳が読めない場合の ready を全て unknown へ隔離。`recovery-ack` は照合（`reconcile --outcome done|not_done`）の記録が必須で、取消しだけでは解除できない。隔離中の unknown は照合前に cancel できない。import --replace は現行/.bak の実行中・未確定操作の消失・ready巻戻し・世代低下を拒否し、新しい epoch を発行する。台帳の意味検証（key と title/domain の一致、同一活動キーの重複稼働、handoff 世代）を行い、v1 の状態欠落は拒否する。 |
| P0-03 handoff・証拠 | handoff メモは引渡しごとの独立ID名で O_EXCL 新規作成（上書きしない）。証拠ファイルは登録時に保持FDで再検証し、**検証済みの内容を `private/evidence/<task>-snap*.bin`（読取専用・新規作成）へ固定**して sha256/サイズの一致を確認してから登録（`snapshot`）。`verify` は元ファイルと写しの両方を、取込済みの絶対パスにも通常登録時と同じ条件で検証する。LEGACY は終了コード1。 |
| P0-04 試行上限・遅延結果 | 活動キー単位で失敗数を持ち、`start`/`retry` の全入口で3回失敗後は `--new-approach` 必須（取消し→`add --again`でも引き継ぐ）。waiting への返却は現行の (--handoff-id と --generation)、--token、または `--manual-confirm --why`（5文字以上）が必須。書き換え系コマンドは入力検査で拒否される場合でも先に期限切れ回収を独立して確定する（`main()` で共通化、importも同様）。 |
| P0-05 公開検査 | ignore の検証は検査対象（インデックスならステージ済み `.gitignore`、`--worktree` なら作業ツリーのもの）の内容だけで行い、ローカル除外設定・グローバル設定に依存しない。`.gitignore` が検査対象に無ければ NG。git無しツリーは読取不能ディレクトリ・リンクも検査不能NG。検査不能を例外で通しても検査不能件数に数える。禁止ディレクトリ判定は templates 例外より先。 |
| P0-06 export | export 先に、台帳登録済みの証拠（元ファイルと写し）・保護対象は指定できない。持ち出しデータの絶対パス・実行者表記（pid@host）・noteのパスを最小化する。 |
| P1-01 設定 | 不正な mode・非bool の fallback_ok・不正な固定先は変更0件で拒否（自動代替しない）。読取ロックはロックファイルを新規作成しない。 |

## 第3回再々レビュー（Astra）必須修正の取り込み（仕様は上の各節に優先する）

| 指摘 | 仕様 |
|---|---|
| P0-01 遅延結果・取消し競合 | 遅延（stale）判定後は照合記録だけを保存して終了コード3。結果本文は成功出力へ流さない。認証失敗による `unavailable` と `version` の書込みは、送信開始時の許可（grant_seq・署名・実行ファイルSHA）と現在の許可が同一のときだけ。起動直前の最終確認（署名・SHA・引数・担当解決・台帳）と実際の `Popen` を設定ロックを持ったまま行い、`revoke`/`allow`（同じ設定ロック）との確定順序を共通化。実行ロックのFDを子に継承し、実行親が失われても外部処理の終了まで再送を禁止。 |
| P0-01追加 実CLI保留 | 実外部CLIは版確認を含め起動しない（`REAL_CLI_EXEC_VERIFIED=False` はソース固定値）。未検証CLIは段2以上へ昇格させず、`auto` でも選ばない。模擬モード（`CHRONOS_EXEC_SIMULATION=1`）は独立した模擬実行器で、`private/sim-bin/` 直下のデータ駆動の模擬仕様（JSON `chronos-sim-cli-1`・リンク不可・64KB以下・承認SHAと一致した生バイトを1回だけ読む）を、固定の専用ワーカーが空の環境・隔離オプションで解釈する形だけを起動でき（仕様の中身はシェルとして実行しない）、`signal_file` は新規作成のみ（既存ファイルは空でも拒否）、`mark_file` は模擬専用の印だけのファイルにしか追記しない。PATH上の実CLIは探さない。doctor は「模擬CLIのみ・実外部送信は保留」と表示し「実行可」と書かない。 |
| P0-02 export巻戻し・復旧 | `import --replace` は、台帳ID・業務キー・全実行ID・試行・世代・確定済みdone/cancelled・証拠・履歴（rev/from/to/kind/exec_id）の前方一致で『現行の続き』であることを要求。生存中の外部実行があれば拒否（コード3）。`private/exec/begin-*.json`/`end-*.json` の永続記録と矛盾する置換は拒否。`.bak` だけからの import は restore と同等に ready を unknown へ隔離し recovery pending にする。復旧時、不完全な行を含む現行情報は読取不能として保守的に隔離し、確定済み（done/cancelled）は成果物の存在だけでは隔離しない。復旧解除の根拠は構造化した照合記録（`kind=reconcile`）のみで、理由文字列の接頭辞は使わない。 |
| P0-03 証拠確定 | テキスト証拠も `O_EXCL`・0400 で新規作成（確認と作成の競合でも置換しない）。保存した写し・テキスト証拠は確定直前に再ハッシュし、台帳への確定に失敗したら削除（コード5＝置換済みの可能性は削除しない）。`verify` は確認したパスと開いた実体の同一性（inode/dev）と読取後のパス差し替えを検査。 |
| P0-04 新しい方法 | 承認（`na_id`）は発行時の業務キー・試行番号に固定され、一回の `start` で消費（`na_consumed`）。識別子の無い自由記述は承認ではない。waiting→retry を挟んでも再利用できない。 |
| P0-05 配布候補 | `check_public.py --release` は必須23ファイルの存在とignore設定をgitの有無にかかわらず確認。`--compare-dist DIR` は確定インデックス（または `--worktree`）と配布ツリーの一覧・SHA-256を照合（バイトコード・余分・欠落は不合格）。検査不能は例外にできず常に不合格。試験の `make_root` は公開予定ファイルを全件コピーする。 |
| P0-06 export | 保存先の検査と書込みを台帳の排他ロック内で行う。持ち出し台帳は許可リストの項目だけを新規生成し、自由入力（`new_approach` 等）にも最小化を適用。相対の証拠パスは常に private 基準（リポジトリ基準の相対化はしない。リポジトリ内の証拠は `external/<名前>`）。 |
| P1-01 設定・ロック | 補完前に不完全設定（modeの欠落・pinnedでassignee無し）を拒否（`fallback_ok` の欠落だけ最安全のfalseで補完）。cli の tier・roles・対応CLI・重複を意味検証。`start` は設定ロック→台帳ロックの順で担当解決から確定までを保持。全コマンドのロック待ちは単調時計の共有期限（9.5秒）で合計を制限（`command_budget`）。 |
| 事前監査6 G1〜G6 | G1/G2: 確定記録は置換前の書込みで『直前に置換済みと確認できた内容（base）』を保持し、確定印で外す。次の書込みは、台帳本体の revision が確定印前の revision に届かなければ（置換されなかった）base から作り直し、失敗した書込み由来の証拠・実行ID・世代・試行回数・確定行を取り除く。import の forward 判定も同じ基準で、現行台帳が置換済みなら確定済みとして扱い（巻戻し拒否は維持）、未置換なら base で判定する。G3: 壊れた確定記録は退避できなければ作り直しを中止し、退避した記録の読める範囲の元証拠パスを上書き保護に使う。G4: export の sha256 は鍵なし自己チェックサムである旨と保証範囲を `INSTALL_FOR_CHATGPT.md` に明記（鍵付き署名は作らない）。G5: 証拠ID重複の旧台帳の移行手順（検証は緩めない）を `INSTALL_FOR_CHATGPT.md` に追加。G6（P2-3）: 模擬専用 mark_file は新規を O_EXCL で作り、既存は O_NOFOLLOW で開いた fd を検査してその fd へ追記（パスを開き直さない）。 |
