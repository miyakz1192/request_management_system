"""段階3: JUnit XML の取り込みと、テストと要件のつながり。"""

from __future__ import annotations

from pathlib import Path

import pytest

from reqdb.db import connect
from reqdb.excel_import import import_excel
from reqdb.test_results import TestImportRejected, import_junit, latest_test_status

SAMPLES = Path(__file__).resolve().parent.parent / "samples"


@pytest.fixture
def conn(tmp_path):
    c = connect(tmp_path / "t.db")
    import_excel(c, SAMPLES / "chatgpt_export_v1.xlsx")
    import_excel(c, SAMPLES / "chatgpt_export_v2.xlsx")
    yield c
    c.close()


def _xml(tmp_path, body, name="junit.xml"):
    path = tmp_path / name
    path.write_text(f'<?xml version="1.0" encoding="utf-8"?>\n<testsuites>'
                    f'<testsuite name="pytest">{body}</testsuite></testsuites>', encoding="utf-8")
    return path


def _case(name, req=None, failure=False, classname="tests.test_x"):
    props = f'<properties><property name="req" value="{req}"/></properties>' if req else ""
    fail = '<failure message="assert 1 == 2">trace</failure>' if failure else ""
    return f'<testcase classname="{classname}" name="{name}" time="0.01">{props}{fail}</testcase>'


def test_property_のタグで要件とつなぐ(conn, tmp_path):
    path = _xml(tmp_path, _case("test_a", "S-002") + _case("test_b", "S-002,S-016")
                + _case("test_c"))
    res = import_junit(conn, path, commit_sha="abc123", label="feat/x")
    assert {rid: len(cs) for rid, cs in res.by_requirement().items()} == {"S-002": 2, "S-016": 1}
    assert [c.test_id for c in res.untagged] == ["tests.test_x::test_c"]
    assert res.warnings == []
    status = latest_test_status(conn)
    assert (status["S-002"]["passed"], status["S-002"]["total"]) == (2, 2)
    assert status["S-002"]["commit_sha"] == "abc123"


def test_名前に入れた要件_ID_も拾う_DB_にない_ID_は拾わない(conn, tmp_path):
    path = _xml(tmp_path, _case("test_S_006_保存期間") + _case("test_HTTP_200_を返す")
                + _case("test_S-003_通知"))
    res = import_junit(conn, path)
    assert set(res.by_requirement()) == {"S-006", "S-003"}


def test_失敗とエラーを数える(conn, tmp_path):
    path = _xml(tmp_path, _case("test_a", "S-006") + _case("test_b", "S-006", failure=True))
    import_junit(conn, path)
    s = latest_test_status(conn)["S-006"]
    assert (s["passed"], s["failed"], s["total"]) == (1, 1, 2)


def test_要件ごとに一番新しい実行の結果を見る(conn, tmp_path):
    import_junit(conn, _xml(tmp_path, _case("test_a", "S-002", failure=True), "1.xml"))
    import_junit(conn, _xml(tmp_path, _case("test_b", "S-006"), "2.xml"))
    import_junit(conn, _xml(tmp_path, _case("test_a", "S-002"), "3.xml"))
    status = latest_test_status(conn)
    assert status["S-002"]["failed"] == 0  # 3回目で直った
    assert status["S-006"]["run_id"] == 2  # S-006 のテストは2回目にしかない


def test_おかしなタグは警告する(conn, tmp_path):
    path = _xml(tmp_path, _case("test_a", "S-999") + _case("test_b", "S-010")
                + _case("test_c", "R-001"))
    warnings = "\n".join(import_junit(conn, path).warnings)
    assert "S-999: 要求管理DB にない ID" in warnings
    assert "S-010: 廃止された要件のテストが残っている" in warnings
    assert "R-001: 要件ではなく要求を指す" in warnings


def test_JUnit_XML_でなければ止める(conn, tmp_path):
    bad = tmp_path / "bad.xml"
    bad.write_text("<html></html>", encoding="utf-8")
    with pytest.raises(TestImportRejected):
        import_junit(conn, bad)
    with pytest.raises(TestImportRejected):
        import_junit(conn, _xml(tmp_path, ""))
