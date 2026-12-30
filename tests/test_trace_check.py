"""PR の trace チェック（提案書 4.2・4.3）。GitHub の代わりに手元の偽物を使う。"""

from __future__ import annotations

from pathlib import Path

import pytest

from reqdb.db import connect
from reqdb.edit import add_requirement
from reqdb.excel_import import import_excel
from reqdb.github_sync import sync_issues
from reqdb.repos import add_repo
from reqdb.suspects import scan_code
from reqdb.trace_check import MARKER, check_pulls, evaluate
from reqdb.views import ensure_schemas
from tests.test_github_sync import FakeGitHub

SAMPLES = Path(__file__).resolve().parent.parent / "samples"


class FakeWithChecks(FakeGitHub):
    def __init__(self, repo="owner/app", status_ok=True):
        super().__init__(repo)
        self.files: dict[int, list[str]] = {}
        self.statuses: list[tuple[str, str, str]] = []
        self.status_ok = status_ok
        self.edits = 0

    def add_pr(self, title, body, merged=False, files=(), labels=()):
        n = super().add_pr(title, body, merged)
        self.prs[-1]["labels"] = [{"name": x} for x in labels]
        self.prs[-1]["head"] = {"sha": f"sha{n}"}
        self.files[n] = list(files)
        return n

    def pull_files(self, number):
        return self.files[number]

    def issue_comments(self, number):
        return [{"id": (number, i), "body": b} for i, b in enumerate(self.comments.get(number, []))]

    def update_comment(self, comment_id, body):
        number, i = comment_id
        self.comments[number][i] = body
        self.edits += 1

    def create_status(self, sha, state, description, context):
        if not self.status_ok:
            raise RuntimeError("403 Resource not accessible by personal access token")
        self.statuses.append((sha, state, context))


@pytest.fixture
def env(tmp_path):
    conn = connect(tmp_path / "t.db")
    ensure_schemas(conn)
    import_excel(conn, SAMPLES / "chatgpt_export_v1.xlsx")
    gh = FakeWithChecks()
    add_repo(conn, gh.repo, default=True)
    sync_issues(conn, gh)
    # S-006（重要度 高）のコードに req: コメントがある
    src = tmp_path / "src"
    (src / "triage").mkdir(parents=True)
    (src / "triage" / "retention.py").write_text("# req: S-006\nDAYS = 365\n", encoding="utf-8")
    scan_code(conn, src, label="main")
    yield conn, gh
    conn.close()


def _check(conn, gh, n):
    pr = next(p for p in gh.prs if p["number"] == n)
    return evaluate(conn, gh.repo, pr, gh.files[n])


def _levels(check):
    return [f.level for f in check.findings]


def test_承認済みの要件に紐付けば成功(env):
    conn, gh = env
    n = gh.add_pr("登録", f"Closes #{gh.issue_of('S-001')['number']}", files=["triage/intake.py"])
    c = _check(conn, gh, n)
    assert c.state == "success" and _levels(c) == ["ok"]
    assert [r["id"] for r in c.linked] == ["S-001"]
    assert "| `S-001` | 問い合わせを登録できる |" in c.comment


def test_req_の書き方でも紐付く(env):
    conn, gh = env
    n = gh.add_pr("途中まで", "req: S-002 の前半", files=["triage/classify.py"])
    assert [r["id"] for r in _check(conn, gh, n).linked] == ["S-002"]


def test_紐付けもラベルもなければ失敗(env):
    conn, gh = env
    n = gh.add_pr("なんとなく直す", "直した", files=["README.md"])
    c = _check(conn, gh, n)
    assert c.state == "failure" and "要件に紐付いていない" in c.findings[0].message


def test_trace_none_は理由区分があれば成功(env):
    conn, gh = env
    ok = gh.add_pr("依存を上げる", "理由: 依存更新", files=["uv.lock"], labels=["trace:none"])
    no_reason = gh.add_pr("片付け", "片付けた", files=["a.py"], labels=["trace:none"])
    c = _check(conn, gh, ok)
    assert c.state == "success" and c.none_reason == "依存更新"
    assert _check(conn, gh, no_reason).state == "failure"


def test_未承認_廃止_親要件は警告(env):
    conn, gh = env
    add_requirement(conn, id="SUB-031", kind="機能要件", title="子", body="子", parent_id="S-003", state="承認済み")
    with conn:
        conn.execute("UPDATE requirements SET state = '廃止' WHERE id = 'S-010'")
    n = gh.add_pr("通知", f"Closes #{gh.issue_of('S-003')['number']}\nreq: S-013\nreq: S-010")
    c = _check(conn, gh, n)
    msgs = " / ".join(f.message for f in c.findings)
    assert c.state == "success" and _levels(c) == ["warn", "warn", "warn"]
    assert "子要件（SUB-031）に分けた親要件" in msgs and "まだ承認されていない（レビュー中）" in msgs
    assert "廃止された要件" in msgs


def test_重要度_高の要件のコードを別の要件の_PR_が変えると失敗(env):
    conn, gh = env
    n = gh.add_pr("登録を直す", f"Closes #{gh.issue_of('S-001')['number']}",
                  files=["triage/intake.py", "triage/retention.py"])
    c = _check(conn, gh, n)
    assert c.state == "failure"
    assert "重要度「高」の S-006" in c.findings[-1].message
    assert "`triage/retention.py` → `S-006`" in c.comment
    # 理由付きの trace:none でも、重要度 高のコードを変えるなら失敗
    m = gh.add_pr("整理", "理由: リファクタリング", files=["triage/retention.py"], labels=["trace:none"])
    assert _check(conn, gh, m).state == "failure"
    # その要件に紐付く PR なら成功
    k = gh.add_pr("3年に", f"Closes #{gh.issue_of('S-006')['number']}", files=["triage/retention.py"])
    assert _check(conn, gh, k).state == "success"


def test_結果を_PR_に書き_変化がなければ書かない(env):
    conn, gh = env
    n = gh.add_pr("登録", f"Closes #{gh.issue_of('S-001')['number']}")
    m = gh.add_pr("なんとなく", "直した")
    gh.add_pr("マージ済み", "x", merged=True)  # open でない PR は見ない
    res = check_pulls(conn, gh)
    assert [r.check.number for r in res] == [n, m] and all(r.posted for r in res)
    assert gh.statuses == [(f"sha{n}", "success", "reqdb/trace"), (f"sha{m}", "failure", "reqdb/trace")]
    assert gh.comments[m][0].startswith(MARKER)

    assert not any(r.posted for r in check_pulls(conn, gh))  # 同じなので書かない
    assert len(gh.statuses) == 2

    # 本文を直すと、同じコメントを書き直す（増やさない）
    next(p for p in gh.prs if p["number"] == m)["body"] = f"Closes #{gh.issue_of('S-002')['number']}"
    res = check_pulls(conn, gh, numbers=[m])
    assert res[0].posted and res[0].check.state == "success"
    assert len(gh.comments[m]) == 1 and gh.edits == 1 and "S-002" in gh.comments[m][0]
    row = conn.execute("SELECT state, req_ids FROM trace_checks WHERE pr_number = ?", (m,)).fetchone()
    assert tuple(row) == ("success", "S-002")


def test_status_を書けなくてもコメントは書く(env):
    conn, _ = env
    gh = FakeWithChecks(status_ok=False)
    n = gh.add_pr("なんとなく", "直した")
    res = check_pulls(conn, gh)
    assert res[0].posted and "403" in res[0].status_error
    assert gh.comments[n][0].startswith(MARKER)
    # 権限を足したら、次の実行で status を書く。コメントは同じなので書き直さない。
    gh.status_ok = True
    res = check_pulls(conn, gh)
    assert res[0].posted and not res[0].status_error
    assert gh.statuses == [(f"sha{n}", "failure", "reqdb/trace")] and gh.edits == 0 and len(gh.comments[n]) == 1
    assert not check_pulls(conn, gh)[0].posted


def test_試しでは書かない(env):
    conn, gh = env
    gh.add_pr("なんとなく", "直した")
    res = check_pulls(conn, gh, dry_run=True)
    assert not res[0].posted and gh.comments == {} and gh.statuses == []


def test_画面に判定と_trace_none_率を出す(env, tmp_path):
    from reqdb.trace_check import checks_list, none_rate
    from reqdb.web import create_app

    conn, gh = env
    ok = gh.add_pr("登録", f"Closes #{gh.issue_of('S-001')['number']}")
    dep = gh.add_pr("依存を上げる", "理由: 依存更新", labels=["trace:none"])
    bad = gh.add_pr("なんとなく", "直した")
    check_pulls(conn, gh)
    # 2件をマージ（GitHub 側で）。次の判定で状態だけ写る
    for p in gh.prs:
        if p["number"] in (ok, dep):
            p.update(state="closed", merged_at="2026-12-30T00:00:00Z")
    check_pulls(conn, gh)
    checks = {c["pr_number"]: c for c in checks_list(conn)}
    assert checks[ok]["pr_state"] == "merged" and checks[bad]["pr_state"] == "open"
    assert checks[bad]["findings"][0][0] == "fail" and checks[ok]["req_list"] == ["S-001"]
    rate = none_rate(list(checks.values()))
    assert rate["merged"] == {"total": 2, "none": 1, "pct": 50, "reasons": {"依存更新": 1}}

    from reqdb.github_sync import sync_pulls

    sync_pulls(conn, gh)  # マトリクスの PR 欄は PR の Closes から作る
    db = conn.execute("PRAGMA database_list").fetchone()["file"]
    client = create_app(db).test_client()
    html = client.get("/prs").get_data(as_text=True)
    assert "50%" in html and "要件に紐付いていない" in html and "依存更新 1 / 0" in html
    assert "マージ済み" in client.get("/prs?state=merged").get_data(as_text=True)
    # マトリクスの PR の横に判定の印
    assert 'title="trace チェック: 成功（S-001）"' in client.get("/").get_data(as_text=True)
