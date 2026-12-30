"""段階6: 複数リポジトリ。リポジトリの登録、要件への割り当て、子要件、親要件の完了。"""

from __future__ import annotations

from pathlib import Path

import pytest

from reqdb.db import connect
from reqdb.edit import add_requirement, edit_requirement
from reqdb.excel_import import import_excel
from reqdb.github_sync import sync_issues, sync_pulls, trace_rows
from reqdb.repos import RepoError, add_repo, assign, default_repo, list_repos, placement
from reqdb.test_results import import_junit
from reqdb.views import detail, ensure_schemas, matrix
from reqdb.web import create_app
from tests.test_github_sync import FakeGitHub

SAMPLES = Path(__file__).resolve().parent.parent / "samples"
V1 = SAMPLES / "chatgpt_export_v1.xlsx"
V2 = SAMPLES / "chatgpt_export_v2.xlsx"
TRIAGE, NOTIFY = "owner/triage", "owner/notify"


@pytest.fixture
def conn(tmp_path):
    c = connect(tmp_path / "t.db")
    ensure_schemas(c)
    import_excel(c, V1)
    yield c
    c.close()


def _split_s003(conn):
    """S-003「担当部署へ通知する」を、振り分け側と通知側の子要件に分ける。"""
    add_repo(conn, TRIAGE, default=True)
    add_repo(conn, NOTIFY)
    for rid, title in (("SUB-031", "通知先の部署を決める"), ("SUB-032", "部署へ通知を送る")):
        add_requirement(conn, id=rid, kind="機能要件", title=title, body=title, parent_id="S-003",
                        state="承認済み")
    assign(conn, "SUB-032", NOTIFY)


def _row(conn, rid):
    return next(r for r in matrix(conn)["rows"] if r.get("sys") and r["sys"]["id"] == rid)


# ---------------------------------------------------------------- 登録と割り当て


def test_割り当てのない要件は既定のリポジトリに置く(conn):
    add_repo(conn, TRIAGE, default=True)
    add_repo(conn, NOTIFY)
    assign(conn, "S-003", NOTIFY)
    place = placement(conn)
    assert place["S-001"] == {"parent": False, "repo": TRIAGE, "assigned": False, "children": []}
    assert place["S-003"]["repo"] == NOTIFY and place["S-003"]["assigned"]
    assert default_repo(conn) == TRIAGE
    # 既定を変えると、割り当てのない要件の行き先も変わる。
    add_repo(conn, NOTIFY, default=True)
    assert placement(conn)["S-001"]["repo"] == NOTIFY
    assert [r["name"] for r in list_repos(conn)] == [NOTIFY, TRIAGE]


def test_割り当てできないもの(conn):
    add_repo(conn, TRIAGE, default=True)
    with pytest.raises(RepoError, match="登録されていない"):
        assign(conn, "S-001", NOTIFY)
    with pytest.raises(RepoError, match="要件だけ"):
        assign(conn, "R-001", TRIAGE)
    with pytest.raises(RepoError, match="ない"):
        assign(conn, "S-999", TRIAGE)
    with pytest.raises(RepoError, match="owner/name"):
        add_repo(conn, "triage")
    _split_s003(conn)
    with pytest.raises(RepoError, match="親要件"):
        assign(conn, "S-003", NOTIFY)


def test_要件の親に要件を認めるが_輪と層の誤りは断る(conn):
    _split_s003(conn)
    assert placement(conn)["S-003"] == {"parent": True, "repo": None, "assigned": False,
                                        "children": ["SUB-031", "SUB-032"]}
    with pytest.raises(ValueError, match="要求の親は要望"):
        add_requirement(conn, id="R-099", kind="要求", title="x", body="x", parent_id="S-003")
    add_requirement(conn, id="SUB-033", kind="機能要件", title="孫", body="孫", parent_id="SUB-032")
    with pytest.raises(ValueError, match="輪"):
        edit_requirement(conn, "SUB-032", parent_id="SUB-033")
    with pytest.raises(ValueError, match="ない"):
        add_requirement(conn, id="SUB-034", kind="機能要件", title="x", body="x", parent_id="S-998")


def test_取り込みで割り当てと子要件が消えない(conn):
    _split_s003(conn)
    import_excel(conn, V2)
    place = placement(conn)
    assert place["SUB-032"]["repo"] == NOTIFY
    assert place["S-003"]["parent"]


def test_段階5までの_DB_は_Issue_のリポジトリを既定として登録する(tmp_path):
    path = tmp_path / "old.db"
    c = connect(path)
    c.execute("CREATE TABLE issue_links (repo TEXT, req_id TEXT, number INTEGER, url TEXT, state TEXT,"
              " synced_version INTEGER, synced_hash TEXT, synced_change_id INTEGER, synced_at TEXT,"
              " PRIMARY KEY (repo, req_id))")
    c.execute("INSERT INTO issue_links VALUES ('owner/old', 'S-001', 1, 'u', 'open', 1, 'h', 0, 't')")
    c.commit()
    ensure_schemas(c)
    assert default_repo(c) == "owner/old"
    c.close()


# ---------------------------------------------------------------- 同期


def test_子要件はそれぞれのリポジトリに_Issue_を置き_親要件の_Issue_は閉じる(conn):
    add_repo(conn, TRIAGE, default=True)
    add_repo(conn, NOTIFY)
    triage, notify = FakeGitHub(TRIAGE), FakeGitHub(NOTIFY)
    sync_issues(conn, triage)
    s003 = triage.issue_of("S-003")
    assert sync_issues(conn, notify) == []  # 割り当てがないので、通知側には何も置かない

    for rid, title in (("SUB-031", "通知先の部署を決める"), ("SUB-032", "部署へ通知を送る")):
        add_requirement(conn, id=rid, kind="機能要件", title=title, body=title, parent_id="S-003",
                        state="承認済み")
    assign(conn, "SUB-032", NOTIFY)

    actions = {a.req_id: (a.action, a.note) for a in sync_issues(conn, triage)}
    assert actions == {"S-003": ("閉じる", "子要件に分けた"), "SUB-031": ("作成", "通知先の部署を決める")}
    assert triage.issues[s003["number"]]["state"] == "closed"
    assert triage.issues[s003["number"]]["state_reason"] == "not_planned"
    assert "要件廃止" not in triage.issues[s003["number"]]["labels"]
    assert "`SUB-031`, `SUB-032`" in triage.comments[s003["number"]][0]
    assert "`S-003`" in triage.issue_of("SUB-031")["body"]  # 親は要件

    assert {a.req_id: a.action for a in sync_issues(conn, notify)} == {"SUB-032": "作成"}
    assert sync_issues(conn, triage) == [] and sync_issues(conn, notify) == []

    trace = {t["req"]["id"]: t for t in trace_rows(conn)}
    assert trace["S-003"]["parent"] and trace["S-003"]["issue"] is None
    assert trace["SUB-032"]["issue"]["repo"] == NOTIFY
    assert trace["SUB-032"]["need_id"] == trace["S-003"]["need_id"] != ""
    # 親要件の詳細には、子要件に分ける前の Issue を出す。
    assert [i["number"] for i in detail(conn, "S-003")["old_issues"]] == [s003["number"]]


def test_担当を変えると古い_Issue_は注意だけ出す(conn):
    add_repo(conn, TRIAGE, default=True)
    add_repo(conn, NOTIFY)
    triage, notify = FakeGitHub(TRIAGE), FakeGitHub(NOTIFY)
    sync_issues(conn, triage)
    assign(conn, "S-003", NOTIFY)
    actions = {a.req_id: a for a in sync_issues(conn, triage)}
    assert actions["S-003"].action == "注意" and NOTIFY in actions["S-003"].note
    assert triage.issue_of("S-003")["state"] == "open"  # 勝手には閉じない
    assert {a.req_id: a.action for a in sync_issues(conn, notify)} == {"S-003": "作成"}
    # 画面は新しいリポジトリの Issue を出す
    assert _row(conn, "S-003")["issue"]["repo"] == NOTIFY


def test_リポジトリが決まらない要件は抜けとして出す(conn):
    row = _row(conn, "S-001")
    assert "no-repo" in row["gaps"] and "no-issue" not in row["gaps"] and row["repo"] is None


# ---------------------------------------------------------------- 完了


def _junit(tmp_path, results: dict[str, bool], name="junit.xml"):
    cases = "".join(
        f'<testcase classname="t" name="test_{rid.replace("-", "_").lower()}">'
        f'<properties><property name="req" value="{rid}"/></properties>'
        + ("" if ok else '<failure message="x"/>') + "</testcase>"
        for rid, ok in results.items())
    path = tmp_path / name
    path.write_text(f"<testsuite>{cases}</testsuite>", encoding="utf-8")
    return path


def _finish(gh, conn, rid):
    """PR を作ってマージし、GitHub が Issue を閉じた状態にする。"""
    n = gh.issue_of(rid)["number"]
    gh.add_pr(f"{rid} を作る", f"Closes #{n}", merged=True)
    gh.close_by_merge(n)
    sync_pulls(conn, gh)


def test_子要件がすべて完了したら親要件も完了する(conn, tmp_path):
    _split_s003(conn)
    triage, notify = FakeGitHub(TRIAGE), FakeGitHub(NOTIFY)
    sync_issues(conn, triage)
    sync_issues(conn, notify)

    row = _row(conn, "SUB-031")
    assert not row["done"]
    assert row["unfinished"] == ["Issue が開いている", "マージ済みの PR がない", "テスト結果がない"]

    _finish(triage, conn, "SUB-031")
    import_junit(conn, _junit(tmp_path, {"SUB-031": True}))
    assert _row(conn, "SUB-031")["done"]
    parent = _row(conn, "S-003")
    assert not parent["done"] and parent["rollup"]["done_children"] == 1
    assert parent["gaps"] == [] and parent["issue"] is None  # 親には Issue の抜けを出さない

    _finish(notify, conn, "SUB-032")
    import_junit(conn, _junit(tmp_path, {"SUB-032": False}, "j2.xml"))
    assert _row(conn, "SUB-032")["unfinished"] == ["テストがすべて成功していない"]
    import_junit(conn, _junit(tmp_path, {"SUB-032": True}, "j3.xml"))
    assert _row(conn, "S-003")["done"]
    assert matrix(conn)["summary"]["done"] == 2

    # 子要件の中身が変わって要再確認になれば、完了ではなくなる。
    edit_requirement(conn, "SUB-032", body="部署へメールで通知を送る", state="承認済み")
    assert "要再確認が残る" in _row(conn, "SUB-032")["unfinished"]
    assert not _row(conn, "S-003")["done"]


def test_実装せずに閉じた_Issue_とマージされていない_PR_は完了にしない(conn, tmp_path):
    _split_s003(conn)
    triage = FakeGitHub(TRIAGE)
    sync_issues(conn, triage)
    n = triage.issue_of("SUB-031")["number"]
    triage.add_pr("SUB-031", f"Closes #{n}", merged=True)
    triage.add_pr("SUB-031 の続き", f"Closes #{n}")  # open のまま
    triage.issues[n].update(state="closed", state_reason="not_planned")
    sync_pulls(conn, triage)
    import_junit(conn, _junit(tmp_path, {"SUB-031": True}))
    assert _row(conn, "SUB-031")["unfinished"] == ["Issue が実装せずに閉じられた", "マージされていない PR が残る"]


def test_子要件をすべて廃止すると親ではなくなる(conn):
    _split_s003(conn)
    for rid in ("SUB-031", "SUB-032"):
        edit_requirement(conn, rid, state="廃止")
    assert placement(conn)["S-003"] == {"parent": False, "repo": TRIAGE, "assigned": False, "children": []}


# ---------------------------------------------------------------- 画面


def test_画面にリポジトリと子要件の完了が出る(tmp_path):
    path = tmp_path / "t.db"
    c = connect(path)
    ensure_schemas(c)
    import_excel(c, V1)
    _split_s003(c)
    sync_issues(c, FakeGitHub(TRIAGE))
    c.close()
    client = create_app(path).test_client()
    html = client.get("/").get_data(as_text=True)
    assert "<th>リポジトリ</th>" in html and "子 0/2" in html
    assert "リポジトリで絞る" in html
    only = client.get("/?repo=owner/notify").get_data(as_text=True)
    assert 'href="/req/SUB-032"' in only and 'href="/req/S-003"' in only  # 子と、その親
    assert 'href="/req/SUB-031"' not in only and 'href="/req/S-001"' not in only
    page = client.get("/req/S-003").get_data(as_text=True)
    assert "子要件の完了" in page and "owner/notify" in page
    leaf = client.get("/req/SUB-031").get_data(as_text=True)
    assert "owner/triage" in leaf and "未完了の理由" in leaf

    c = connect(path)
    assert detail(c, "SUB-032")["progress"]["place"]["repo"] == NOTIFY
    c.close()
