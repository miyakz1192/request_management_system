# request_management_system

要望・要求・要件をトレース管理し、GitHub のソースコード・テストとつなぐ仕組みの PoC。
IPA「AI時代の要求管理ハンドブック」をもとにした提案書の付録A（外部の正本との連携）を試す。

正本（承認された要求の原本）が ChatGPT の正本管理エージェントにある前提で、
その Excel 書き出しを本システムの要求管理DBに取り込む。
ChatGPT が正本の行は取り込み専用で、本システムでは編集も承認もしない。

試す題材は [inquiry-triage-poc](https://github.com/miyakz1192/inquiry-triage-poc)（問い合わせ受付・振り分け）と
[inquiry-notify-poc](https://github.com/miyakz1192/inquiry-notify-poc)（部署への通知）。

## 進め方

| 段階 | 内容 | 状態 |
|---|---|---|
| 0 | ダミーの正本 Excel（v1・v2）を作る | 済み（`samples/`） |
| 1 | 要求管理DB（SQLite）と Excel 取り込み | 済み（`reqdb/`） |
| 2 | 承認済みの要件を GitHub Issue にし、PR の `Closes #N` を読む | 済み（`reqdb issues` / `prs` / `trace`） |
| 3 | テストの要件タグと JUnit XML の結果を取り込む | 済み（`reqdb tests`） |
| 4 | トレースマトリクスと要件詳細の画面（閲覧のみ） | 済み（`reqdb serve`） |
| 5 | 中身が変わった要件の下流を要再確認にする | 済み（`reqdb suspects` / `review` / `code-scan`） |
| 6 | テストを書いていない／書いたが未実行 を区別する。複数リポジトリと子要件 | 済み（`reqdb code-scan` がテストも読む、`reqdb repo` / `assign`） |
| 7 | PR の trace チェック（要件への紐付けを判定し、PR にコメントと結果の印を返す） | 済み（`reqdb check-prs`） |
| 8 | コードの読み取りと CI のテスト結果の取り込みを自動にする | 済み（`reqdb collect`、`samples/ci/reqdb-tests.yml`） |

## 使い方

```sh
uv sync

# 正本の Excel を取り込む（--dry-run で差分だけ見る）
uv run python -m reqdb import samples/chatgpt_export_v1.xlsx
uv run python -m reqdb import samples/chatgpt_export_v2.xlsx --dry-run
uv run python -m reqdb import samples/chatgpt_export_v2.xlsx

uv run python -m reqdb list --layer 要件     # 一覧
uv run python -m reqdb show S-006            # 詳細と変更履歴
uv run python -m reqdb imports               # 取り込みの履歴
uv run python -m reqdb diff 1 2              # 取り込み同士を比べる

# 本システムが正本の行（ChatGPT が正本の行は編集できない）
uv run python -m reqdb add FR-0001 --kind 機能要件 --title 要約する --body 本文の要約を作ること。 --parent R-001
uv run python -m reqdb edit FR-0001 --state 承認済み

# GitHub（題材のリポジトリ）との連携。トークンは GITHUB_TOKEN か gh auth token から取る
uv run python -m reqdb repo add miyakz1192/inquiry-triage-poc --default   # 管理対象を登録（既定）
uv run python -m reqdb repo add miyakz1192/inquiry-notify-poc
uv run python -m reqdb repo                  # 登録の一覧
uv run python -m reqdb assign SUB-032 miyakz1192/inquiry-notify-poc   # 要件にリポジトリを割り当てる
uv run python -m reqdb issues --dry-run      # 何をするかだけ見る（--repo なしは登録済みすべて）
uv run python -m reqdb issues                # 承認済みの要件を Issue にする・直す・閉じる
uv run python -m reqdb prs                   # PR の Closes #N を読んで要件とつなぐ
uv run python -m reqdb trace                 # 要望→要求→要件→Issue→PR→テスト の一覧と抜け
uv run python -m reqdb check-prs --dry-run --show-comment   # open の PR の trace チェック（判定だけ）
uv run python -m reqdb check-prs             # 結果を PR のコメントと commit status に書く

# テスト結果（JUnit XML）を取り込む
uv run python -m reqdb tests junit.xml --commit <SHA> --label <ブランチ名> --repo <owner/name>

# コード中の `req: <ID>` コメントを記録する（安全・法令に関わる要件だけに付ける運用）
uv run python -m reqdb code-scan ../inquiry-triage-poc --label <ブランチ名> --commit <SHA> --repo <owner/name>

# 要再確認を見る・見直したら確認済みにする
uv run python -m reqdb suspects
uv run python -m reqdb review S-006 --kind test --note "3年で確かめるよう直した"

# DB を作り直したとき、GitHub を変えずに既存の Issue を対応付けるだけ行う
uv run python -m reqdb issues --link-only

# 閲覧専用の画面。ポートは portreg が決める（番号はコードにも README にも書かない）
# 常用は systemd（下の「自動起動と定期同期」）。手で動かすときは:
portreg exec request_management_system -- uv run python -m reqdb serve
portreg show request_management_system       # 割り当てたポートの確認

uv run pytest                                # テスト（GitHub は偽物を使う）
```

DB は `data/requirements.db` にできる。場所は `--db` か環境変数 `REQDB_PATH` で変えられる。

## 取り込みの決まり

- シート `正本` の必須列（ID・種別・タイトル・本文・親ID・状態・版）が欠けていたら、何も書かずに止める。
- ID の重複、知らない種別や状態、版が整数でない行があれば、何も書かずに止める。
- 親 ID が正本にない、層が合わない（要件の親が要望など）ときは、警告して取り込む。
- 前回と比べて 新規 / 変更 / 廃止 / 消失 を判定し、取り込み1回を1つの版として残す。
- 中身（種別・タイトル・本文・親・重要度・根拠ルール）のハッシュで変更を見るので、版が上がっていない変更にも気づき、警告する。
- 書き出しから消えた行は DB から消さず、廃止とみなして印を付ける。
- 本システムが正本の ID が書き出しに含まれていたら、上書きせずに止める。

## GitHub 連携の決まり

- 承認済みの要件（層が「要件」のもの）1件につき Issue を1つ作り、ラベル `要件` と `req:<ID>` を付ける。
  要望と要求は Issue にしない。下書き・レビュー中も作らない。
- Issue のタイトルと本文は DB から作る。GitHub 側で直しても、次の同期で上書きされる。
- 要件の中身が変わったら（版が上がっていなくても）、Issue を書き直し、変わった項目の前後をコメントする。
- 廃止・消失した要件の Issue は、コメントとラベル `要件廃止` を付けて閉じる（not planned）。
  廃止が取り消されたら開き直す。
- PR のマージなどで閉じた Issue は、要件が変わっていなければ閉じたままにする。閉じたあとに要件が
  変わったら、開き直して変わった項目の前後をコメントする。
- 同期と PR の読み取りの前に、GitHub から Issue の開閉を読み直して DB に写す。
- 閉じているのにマージ済みの PR がない Issue（誤って閉じた、やらないと判断して閉じた など）は、
  開き直さずに抜け「Issue が閉じているのにマージ済みの PR がない」として出す。
- 本システムが正本の要件がレビュー中に戻ったときは、承認されるまで Issue を直さない。
- DB を作り直しても、`req:<ID>` ラベルの Issue があれば引き継ぎ、二重に作らない。
  Issue の本文に書かれた版が今の版と同じなら、書き直しも開き直しもしない。
- PR はタイトルと本文の `Closes #N`（`Fixes` / `Resolves` なども）を読み、PR → Issue → 要件 をたどる。
- PoC では GitHub App や Webhook を使わず、コマンドを実行したときに読みに行く。

## 自動起動と定期同期（systemd ユーザーユニット）

定義の正は `deploy/` にあり、`sh deploy/install.sh` で `~/.config/systemd/user/` に置いて有効にする（sudo は要らない）。

| ユニット | すること |
|---|---|
| `reqdb-web.service` | 閲覧画面を常に動かす。VM を再起動しても立ち上がる |
| `reqdb-sync.timer` → `reqdb-sync.service` | 5 分おきに `issues` → `prs` → `collect` → `check-prs` を順に行う（`deploy/reqdb-sync.sh`） |

- ポートは portreg が置く drop-in（`reqdb-web.service.d/override.conf`）の env ファイルが決める。ユニットには書かない。
- 定期同期は GitHub に書く（Issue の作成・書き直し・クローズ、PR のコメントと commit status）。
  書かせたくなければ `deploy/reqdb-sync.sh` から `issues` と `check-prs` の行を消す。
- コードの読み取りとテスト結果の取り込みは `collect` が行う（下の「コードとテスト結果の自動取り込み」）。
- ユニットは作業ディレクトリのコードを動かす。ブランチを切り替えると、動くコードも変わる。
  コードを変えたら `systemctl --user restart reqdb-web`。

```sh
systemctl --user status reqdb-web reqdb-sync.timer
journalctl --user -u reqdb-sync -n 50          # 同期と trace チェックの結果
systemctl --user start reqdb-sync.service      # 今すぐ同期する
systemctl --user disable --now reqdb-sync.timer # 定期同期を止める
```

## コードとテスト結果の自動取り込み（段階8）

`reqdb collect` が、登録済みのリポジトリごとに次を行う（5 分おきの同期に入っている）。

1. **コードの読み取り**: main（既定のブランチ）と open の PR の先頭コミットを、`data/repos/` の bare リポジトリに
   取ってきて、`code-scan` と同じ読み取り（`req:` コメントとテストの要件 ID）を行う。前回と同じコミットなら読まない。
   閉じた PR のブランチの記録は消す。ラベルは既定のリポジトリならブランチ名、それ以外は「リポジトリ名:ブランチ名」。
2. **テスト結果の取り込み**: GitHub Actions が残した成果物 `reqdb-junit`（JUnit XML）を、main と open の PR の
   先頭コミットごとに一番新しい実行から取り、`tests` と同じ取り込みを行う。取り込んだ成果物は二度取り込まない。

テストは GitHub Actions で走らせる（このホストで PR のコードを実行しない）。管理対象のリポジトリに
`samples/ci/reqdb-tests.yml` を `.github/workflows/` として置く。PR と main への push で pytest を走らせ、
JUnit XML を成果物として残す。

GitHub のトークンに要る権限（fine-grained の場合、管理対象のリポジトリごと）:

| 権限 | 用途 |
|---|---|
| Contents: Read | コードを取ってくる |
| Issues: Read and write | 要件の Issue |
| Pull requests: Read and write | PR を読む、trace チェックのコメント |
| Commit statuses: Read and write | trace チェックの結果の印 |
| Actions: Read | テスト結果の成果物を取る |
| Workflows: Read and write | `reqdb-tests.yml` を置くときだけ（利用者が自分で置くなら要らない） |

## PR の trace チェック（段階7）

提案書 4.2 の判定と 4.3 のコメントを試す。`reqdb check-prs` が open の PR を判定し、PR にコメント
（1つを書き直して使う）と commit status `reqdb/trace` を書く。前回と同じコミット・同じ結果なら書かない。

| 条件 | 結果 |
|---|---|
| PR が承認済みの要件に紐付く | 成功 |
| 紐付く要件が下書き・レビュー中 | 警告（未承認の要件を実装している） |
| 紐付く要件が要再確認 | 警告 |
| 紐付く要件が廃止・消失、または子要件に分けた親要件（PoC で足した） | 警告 |
| 紐付けがなく、ラベル `trace:none` と本文の `理由: <区分>` がある | 成功（理由を `trace_checks` に記録） |
| 紐付けもラベルもない、または `trace:none` に理由区分がない | 失敗 |
| 重要度「高」の要件に紐付くコード（`req:` コメントのあるファイル）を、その要件に紐付かない PR が変えている | 失敗 |

- 紐付け方: PR のタイトルか本文の `Closes #N`（N はそのリポジトリの要件の Issue）。Issue を閉じない PR は、
  本文に `req: <要件 ID>`。
- 理由区分: リファクタリング / 依存更新 / ビルド・CI / ドキュメント。不具合の修正は `trace:none` にせず、
  元の要件に紐付ける（提案書 4.2）。
- 警告は失敗にしない。commit status には警告の状態がないので「成功」とし、説明とコメントに警告を書く。
- コメントには、判定の一覧、紐付いた要件（ID・表題・版・状態・重要度・本文）、別の要件に紐付くファイルの変更、
  影響を受ける可能性があるテスト（コードに書かれたテストと、取り込んだ結果のテスト）を書く。
- 提案書の GitHub App（Checks API、PR を開いたときに実行）の代わりに、個人のトークンで commit status を書く。
  トークンに commit status を書く権限がなければ、コメントだけ書いて理由を出す。
- まだしないこと: 要件オーナーへのレビュー依頼の自動化（コメントに書くだけ）、AI による関連要件の候補、
  「是正」種別の紐付け、画面への表示。

### マージの必須条件にする

inquiry-triage-poc と inquiry-notify-poc の main は、ブランチ保護で `reqdb/trace` の成功を必須にしている（管理者も例外にしない）。
- PR にプッシュした直後は判定がないので、次の同期（最大 5 分）までマージできない
- reqdb や同期が止まっている間は、main 向けのどの PR もマージできない。急ぐときは保護を一時的に外す
- main 以外に向けた PR には効かない

### 画面での見方

- 上のメニューの「PR の trace チェック」（`/prs`）に、判定した PR の一覧（判定・紐付いた要件・判定の中身）と、
  trace:none 率（提案書 6.5。マージされた PR のうち trace:none の割合）と理由の内訳を出す。
- トレースマトリクスと要件詳細の PR の横に、判定の印（✓ 成功・⚠ 成功だが警告あり・✗ 失敗）を出す。

## 複数リポジトリと子要件（段階6）

仕様は提案書の付録B「B.7」で決めたもの。

- 管理対象のリポジトリを `reqdb repo add` で登録する。`issues` と `prs` は、`--repo` を付けなければ
  登録済みのリポジトリすべてを順に同期する。`--repo`（か `REQDB_GITHUB_REPO`）で1つに絞れる。
  登録していないリポジトリを `--repo` で同期すると登録し、既定のリポジトリがなければ既定にする。
- 要件とリポジトリの対応は、正本の項目とは別の表（`req_repos`）に持つ。取り込みでは消えない。
  割り当てのない要件は、既定のリポジトリに Issue を置く。既定もなければ抜け「リポジトリが決まっていない」。
- 複数のリポジトリにまたがる要件は、本システムで子要件を作って分ける（`reqdb add <ID> --parent <要件 ID>`）。
  要件の親には要件も認める。深さは制限しない。親子が輪になる編集は断る。
  子要件の ID も `S-001` と同じ形（英大文字1〜4字-数字2〜5桁、例 `SUB-031`）にする。
  テストの印やコードの `req:` コメントで拾うため。
- 子要件1つに付けるリポジトリは1つだけ。親要件（廃止されていない子要件を持つ要件）には、
  リポジトリも Issue も付けない。Issue を持っていた要件を子要件に分けたら、その Issue は
  「子要件に分けた」とコメントして閉じる（not planned。ラベル `要件廃止` は付けない）。
- 割り当てを別のリポジトリに変えたら、新しいリポジトリに Issue を作る。古い Issue は勝手に閉じず、
  同期で「注意」を出す（手で閉じる）。
- 子要件の完了: Issue が完了として閉じている（not planned の close は含めない）、`Closes` で指す PR に
  マージ済みが1本以上あり、open の PR が残っていない（マージせずに閉じた PR は数えない）、
  テストが1件以上あり最新の実行ですべて成功、要再確認が残っていない。
- 親要件の完了: 廃止されていない子要件（孫以下も）がすべて完了したら完了。
- `code-scan` と `tests` は `--repo` を付けると、ラベルの前にリポジトリ名を付ける（`inquiry-notify-poc:main`）。
  リポジトリが違えばブランチ名（main など）が重なるため。
- 未決定: 子要件をすべて廃止して親が親でなくなったとき、閉じた元の Issue をどうするか
  （今は親でなくなった要件として扱い、閉じた Issue はそのまま。抜け「Issue が閉じているのに
  マージ済みの PR がない」が出る）。

## テストとのつなぎ方

テストと要件は、JUnit XML を通してつなぐ。JUnit XML はほとんどの言語のテストで出せるので、
テストの書き方には縛られない。つなぎ方は次の2つで、どちらか一方でも両方でもよい。

1. **testcase の property `req` に要件 ID を入れる**（カンマ区切りで複数可）。
   pytest なら、`conftest.py` で `@pytest.mark.req("S-002")` を property に変える
   （題材リポジトリの `conftest.py` を参照。`junit_family = "xunit1"` が要る）。
2. **テストの名前に要件 ID を入れる**（`S-006` や `S_006`）。要求管理DB にある ID だけを拾う。

```python
@pytest.mark.req("S-002", "S-016")
def test_どれにも当たらなければその他():
    assert classify("こんにちは") == "その他"
```

テストを書いたかどうかは、テスト結果とは別に `reqdb code-scan` で記録する。テストのファイル
（`test_*.py` / `*_test.py`）から、`@pytest.mark.req(...)` の直後の関数と、名前に要件 ID を含む関数を拾う。
結果が1件もない要件は、コードにテストがあれば「テスト未実行」、なければ「テストがない」と出す。
pytest 以外の書き方は、まだ読まない（未決定）。

- 取り込み1回を1つの実行として、コミットとラベル（ブランチ名など）と一緒に残す。
- 要件ごとに、その要件のテストを含む一番新しい実行の結果を見る。ブランチごとに取り込んでもよい。
- DB にない ID、要件でない ID（要望・要求）、廃止された要件・未承認の要件を指すテストは警告する。
- `trace` に、テストのない承認済み要件、失敗しているテスト、廃止されたのに残っているテストを出す。

## 画面（閲覧のみ）

| 画面 | URL | 中身 |
|---|---|---|
| トレースマトリクス | `/` | 要望→要求→要件（→子要件）→リポジトリ→Issue→PR→テスト→完了 を1行ずつ。抜けを赤い印で出し、抜けの種類とリポジトリで絞り込める |
| 要件詳細 | `/req/<ID>` | 本文・項目、上位（要望・要求・親要件）と下位、リポジトリ、Issue・PR・テストの実行ごとの結果、完了と未完了の理由、変更履歴（前後の差分）、取り込み時の警告。親要件は子要件ごとの完了 |
| 取り込み履歴 | `/imports` | 取り込んだ書き出しの一覧 |

マトリクスで出す抜け: 有効な要件がない要求 / リポジトリが決まっていない / Issue がない / PR がない /
Issue が閉じているのにマージ済みの PR がない / テストがない / テスト未実行 / テスト失敗 /
廃止なのにテストが残る / 正本から消えた。

画面は DB を読み取り専用（SQLite の `mode=ro`）で開き、編集の操作は持たない。
起動には環境変数 `PORT` と `BIND` が要り、どちらも `portreg exec` が入れる。

## 要再確認（suspect link）

PR・テスト・コード（`# req: <ID>` コメント）と要件のつながりを初めて見たとき、その時点の
要件の版を「基準」として記録する。要件の中身が基準から変わったか、要件が廃止されたら、
そのつながりは要再確認になる。

- 判定は中身（種別・タイトル・本文・親・重要度・根拠ルール）のハッシュで行う。状態や承認日だけの変更では付かない。
- 要件を取り込む・編集する前に基準を記録するので、変更の前からあったつながりは変更前の版を基準に持つ。
- **テストを走らせ直しても消えない。** テストが緑でも、確かめているのは古い中身かもしれないため。
  人が見直して `reqdb review` で確認済みにしたときだけ、基準を今の版に進める（記録が残る）。
- PR の `Closes` が消えた、テストが消えたなど、つながり自体がなくなったものは出さない。
- Issue は DB から作り直すので要再確認の対象にしない（`reqdb issues` で最新になる）。
- 取り込み結果・`reqdb trace`・`reqdb suspects`・画面（マトリクスの「要再確認」、要件詳細の枠）に出る。
