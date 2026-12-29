# request_management_system

要望・要求・要件をトレース管理し、GitHub のソースコード・テストとつなぐ仕組みの PoC。
IPA「AI時代の要求管理ハンドブック」をもとにした提案書の付録A（外部の正本との連携）を試す。

正本（承認された要求の原本）が ChatGPT の正本管理エージェントにある前提で、
その Excel 書き出しを本システムの要求管理DBに取り込む。
ChatGPT が正本の行は取り込み専用で、本システムでは編集も承認もしない。

試す題材は [inquiry-triage-poc](https://github.com/miyakz1192/inquiry-triage-poc)（問い合わせ受付・振り分け）。

## 進め方

| 段階 | 内容 | 状態 |
|---|---|---|
| 0 | ダミーの正本 Excel（v1・v2）を作る | 済み（`samples/`） |
| 1 | 要求管理DB（SQLite）と Excel 取り込み | 済み（`reqdb/`） |
| 2 | 承認済みの要件を GitHub Issue にし、PR の `Closes #N` を読む | 済み（`reqdb issues` / `prs` / `trace`） |
| 3 | テストの要件タグと JUnit XML の結果を取り込む | 済み（`reqdb tests`） |
| 4 | トレースマトリクスと要件詳細の画面（閲覧のみ） | 済み（`reqdb serve`） |
| 5 | 中身が変わった要件の下流を要再確認にする | 済み（`reqdb suspects` / `review` / `code-scan`） |
| 6 | テストを書いていない／書いたが未実行 を区別する（複数リポジトリ対応は保留） | 一部済み（`reqdb code-scan` がテストも読む） |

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
export REQDB_GITHUB_REPO=miyakz1192/inquiry-triage-poc
uv run python -m reqdb issues --dry-run      # 何をするかだけ見る
uv run python -m reqdb issues                # 承認済みの要件を Issue にする・直す・閉じる
uv run python -m reqdb prs                   # PR の Closes #N を読んで要件とつなぐ
uv run python -m reqdb trace                 # 要望→要求→要件→Issue→PR→テスト の一覧と抜け

# テスト結果（JUnit XML）を取り込む
uv run python -m reqdb tests junit.xml --commit <SHA> --label <ブランチ名>

# コード中の `req: <ID>` コメントを記録する（安全・法令に関わる要件だけに付ける運用）
uv run python -m reqdb code-scan ../inquiry-triage-poc --label <ブランチ名> --commit <SHA>

# 要再確認を見る・見直したら確認済みにする
uv run python -m reqdb suspects
uv run python -m reqdb review S-006 --kind test --note "3年で確かめるよう直した"

# DB を作り直したとき、GitHub を変えずに既存の Issue を対応付けるだけ行う
uv run python -m reqdb issues --link-only

# 閲覧専用の画面。ポートは portreg が決める（番号はコードにも README にも書かない）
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
| トレースマトリクス | `/` | 要望→要求→要件→Issue→PR→テスト を1行ずつ。抜けを赤い印で出し、種類ごとに絞り込める |
| 要件詳細 | `/req/<ID>` | 本文・項目、上位（要望・要求）と下位、Issue・PR・テストの実行ごとの結果、変更履歴（前後の差分）、取り込み時の警告 |
| 取り込み履歴 | `/imports` | 取り込んだ書き出しの一覧 |

マトリクスで出す抜け: 有効な要件がない要求 / Issue がない / PR がない /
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
