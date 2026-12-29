"""段階5: 要件が変わったら、その先の PR・テスト・コードを要再確認にする。"""

from __future__ import annotations

from pathlib import Path

import pytest

from reqdb.db import connect
from reqdb.edit import add_requirement, edit_requirement
from reqdb.excel_import import import_excel
from reqdb.github_sync import sync_issues, sync_pulls
from reqdb.suspects import find_suspects, review, scan_code
from reqdb.test_results import import_junit
from tests.test_github_sync import FakeGitHub

SAMPLES = Path(__file__).resolve().parent.parent / "samples"
V1 = SAMPLES / "chatgpt_export_v1.xlsx"
V2 = SAMPLES / "chatgpt_export_v2.xlsx"


def _junit(tmp_path, cases, name="junit.xml"):
    body = "".join(
        f'<testcase classname="t" name="{n}"><properties><property name="req" value="{r}"/>'
        f'</properties></testcase>' for n, r in cases)
    path = tmp_path / name
    path.write_text(f"<testsuite>{body}</testsuite>", encoding="utf-8")
    return path


@pytest.fixture
def world(tmp_path):
    """v1 の時点で、PR・テスト・コードが要件につながっている状態を作る。"""
    conn = connect(tmp_path / "t.db")
    gh = FakeGitHub()
    import_excel(conn, V1)
    sync_issues(conn, gh)
    gh.add_pr("保存期間", f"Closes #{gh.issue_of('S-006')['number']}")
    gh.add_pr("分類", f"Closes #{gh.issue_of('S-002')['number']}")
    gh.add_pr("一覧", f"Closes #{gh.issue_of('S-010')['number']}")
    sync_pulls(conn, gh)
    import_junit(conn, _junit(tmp_path, [("test_retention", "S-006"), ("test_categories", "S-002"),
                                         ("test_other", "S-016"), ("test_list", "S-010")]))
    src = tmp_path / "src"
    src.mkdir()
    (src / "retention.py").write_text("# req: S-006  個人情報保護規程 第12条\nRETENTION_DAYS = 365\n",
                                      encoding="utf-8")
    scan_code(conn, src, label="main")
    yield conn, gh, tmp_path
    conn.close()


# 偽の GitHub は Issue と PR で番号を共有する。Issue #1〜#13 のあとに PR #14〜#16 ができる。
PR_S006, PR_S010 = "14", "16"


def _short(s):
    if s["kind"] == "pr":
        return s["ref"].rsplit("#", 1)[1]  # owner/app#1 → 1
    if s["kind"] == "code":
        return s["ref"].split(":", 1)[1]  # main:retention.py → retention.py
    return s["ref"]


def _keys(sus):
    return {(s["req_id"], s["kind"], _short(s)) for s in sus}


def test_v1_のままなら要再確認はない(world):
    conn, _, _ = world
    assert find_suspects(conn) == []


def test_v2_で中身が変わった_S_006_と廃止された_S_010_の先が要再確認になる(world):
    conn, _, _ = world
    import_excel(conn, V2)
    sus = find_suspects(conn)
    assert _keys(sus) == {
        ("S-006", "pr", PR_S006), ("S-006", "test", "t::test_retention"), ("S-006", "code", "retention.py"),
        ("S-010", "pr", PR_S010), ("S-010", "test", "t::test_list"),
    }
    s006 = next(s for s in sus if s["req_id"] == "S-006")
    assert s006["reasons"] == ["中身が変わった"]
    assert (s006["baseline_version"], s006["current_version"]) == (1, 2)
    assert {"column": "本文", "before": "氏名と連絡先は、受付から1年を過ぎたら削除すること。",
            "after": "氏名と連絡先は、受付から3年を過ぎたら削除すること。"} in s006["diff"]
    assert next(s for s in sus if s["req_id"] == "S-010")["reasons"] == ["廃止された"]
    # 中身の変わらない S-002 と、v2 で初めて現れた S-016 は要再確認にならない。
    assert not any(s["req_id"] in ("S-002", "S-016", "S-013") for s in sus)


def test_テストを走らせ直しても要再確認は消えない(world):
    conn, _, tmp_path = world
    import_excel(conn, V2)
    import_junit(conn, _junit(tmp_path, [("test_retention", "S-006")], "rerun.xml"))
    assert ("S-006", "test", "t::test_retention") in _keys(find_suspects(conn))


def test_確認済みにすると基準が今の版に進む(world):
    conn, _, _ = world
    import_excel(conn, V2)
    done = review(conn, "S-006", kind="test", note="3年で確かめるよう直した")
    assert len(done) == 1
    left = _keys(find_suspects(conn))
    assert ("S-006", "test", "t::test_retention") not in left
    assert ("S-006", "pr", PR_S006) in left and ("S-006", "code", "retention.py") in left
    review(conn, "S-006", note="PR とコードも直した")
    assert not any(s["req_id"] == "S-006" for s in find_suspects(conn))
    log = conn.execute("SELECT kind, from_version, to_version FROM reviews ORDER BY id").fetchall()
    assert [tuple(r) for r in log] == [("test", 1, 2), ("code", 1, 2), ("pr", 1, 2)]


def test_もう一度変わったらまた要再確認になる(world, tmp_path):
    conn, _, _ = world
    import_excel(conn, V2)
    review(conn, "S-006")
    assert not any(s["req_id"] == "S-006" for s in find_suspects(conn))
    import_excel(conn, V1)  # 戻した書き出し（版は下がるが、中身は変わる）
    assert any(s["req_id"] == "S-006" for s in find_suspects(conn))


def test_PR_の_Closes_が消えたら要再確認からも消える(world):
    conn, gh, _ = world
    import_excel(conn, V2)
    gh.prs = [p for p in gh.prs if p["title"] != "保存期間"]
    sync_pulls(conn, gh)
    assert ("S-006", "pr", PR_S006) not in _keys(find_suspects(conn))


def test_本システムが正本の要件を編集しても要再確認になる(world, tmp_path):
    conn, _, _ = world
    add_requirement(conn, id="FR-0001", kind="機能要件", title="要約", body="要約する。",
                    parent_id="R-001", state="承認済み")
    import_junit(conn, _junit(tmp_path, [("test_summary", "FR-0001")], "fr.xml"))
    assert find_suspects(conn) == []
    edit_requirement(conn, "FR-0001", body="200字以内で要約する。")
    assert ("FR-0001", "test", "t::test_summary") in _keys(find_suspects(conn))


def test_コードの走査は前回分を置き換える(world):
    conn, _, tmp_path = world
    (tmp_path / "src" / "retention.py").write_text("RETENTION_DAYS = 365\n", encoding="utf-8")
    assert scan_code(conn, tmp_path / "src", label="main") == []
    assert conn.execute("SELECT COUNT(*) FROM code_refs").fetchone()[0] == 0


def test_画面に要再確認が出る(world):
    from reqdb.web import create_app

    conn, _, tmp_path = world
    import_excel(conn, V2)
    client = create_app(tmp_path / "t.db").test_client()
    html = client.get("/?gap=suspect").get_data(as_text=True)
    assert 'href="/req/S-006"' in html and "⚠ 要再確認" in html
    assert 'href="/req/S-002"' not in html
    detail = client.get("/req/S-006").get_data(as_text=True)
    assert "要再確認 3 件" in detail and "retention.py" in detail
    assert "reqdb review S-006" in detail
