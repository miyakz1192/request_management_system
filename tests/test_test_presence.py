"""段階6: 「テストを書いていない」と「テストを書いたが未実行」を区別する。"""

from __future__ import annotations

from pathlib import Path

import pytest

from reqdb.db import connect
from reqdb.excel_import import import_excel
from reqdb.suspects import scan_code, test_refs_by_req
from reqdb.test_results import import_junit
from reqdb.views import detail, ensure_schemas, matrix

SAMPLES = Path(__file__).resolve().parent.parent / "samples"
V1 = SAMPLES / "chatgpt_export_v1.xlsx"

TEST_FILE = '''
import pytest


@pytest.mark.req("S-001")
def test_問い合わせを登録できる():
    assert True


@pytest.mark.req("S-002", "S-012")
@pytest.mark.parametrize("x", [1, 2])
def test_分類(x):
    assert x


def test_S_003_の名前で拾う():
    assert True


@pytest.mark.req("S-999")
def test_DB_にない_ID_は拾わない():
    assert True


def test_印のないテスト():
    assert True


@pytest.mark.req("S-004")
X = 1


def test_印のあとに別の行があれば拾わない():
    assert True
'''


@pytest.fixture
def conn(tmp_path):
    c = connect(tmp_path / "t.db")
    import_excel(c, V1)
    ensure_schemas(c)
    yield c
    c.close()


def _repo(tmp_path):
    root = tmp_path / "repo"
    (root / "tests").mkdir(parents=True)
    (root / "tests" / "test_app.py").write_text(TEST_FILE, encoding="utf-8")
    (root / "app.py").write_text('@pytest.mark.req("S-005")\ndef test_x(): ...\n', encoding="utf-8")
    return root


def _gaps(conn):
    return {row["sys"]["id"]: row for row in matrix(conn)["rows"] if row.get("sys")}


def test_テストのコードから要件_ID_を拾う(conn, tmp_path):
    found = scan_code(conn, _repo(tmp_path), label="feat/x", commit_sha="abc1234")
    tests = sorted((f["req_id"], f["test_name"]) for f in found if f["kind"] == "test")
    assert tests == [
        ("S-001", "test_問い合わせを登録できる"),
        ("S-002", "test_分類"),
        ("S-003", "test_S_003_の名前で拾う"),
        ("S-012", "test_分類"),
    ]
    # テストのファイルでなければ拾わない（app.py の S-005）。
    assert "S-005" not in test_refs_by_req(conn)


def test_書いたが結果がなければ未実行_結果を取り込めば成否が出る(conn, tmp_path):
    rows = _gaps(conn)
    assert "no-test" in rows["S-001"]["gaps"]

    scan_code(conn, _repo(tmp_path), label="feat/x")
    rows = _gaps(conn)
    assert "test-not-run" in rows["S-001"]["gaps"] and "no-test" not in rows["S-001"]["gaps"]
    assert rows["S-001"]["written_tests"] == 1
    assert "no-test" in rows["S-007"]["gaps"]  # 書いていない要件はそのまま
    d = detail(conn, "S-001")
    assert "test-not-run" in d["gaps"] and d["written_tests"][0]["test_name"] == "test_問い合わせを登録できる"

    junit = tmp_path / "junit.xml"
    junit.write_text('<testsuite><testcase classname="tests.test_app" name="test_問い合わせを登録できる">'
                     '<properties><property name="req" value="S-001"/></properties></testcase></testsuite>',
                     encoding="utf-8")
    import_junit(conn, junit)
    rows = _gaps(conn)
    assert not {"no-test", "test-not-run"} & set(rows["S-001"]["gaps"])
    assert rows["S-001"]["test"]["passed"] == 1


def test_同じラベルで読み直すと前回分は置き換わる(conn, tmp_path):
    root = _repo(tmp_path)
    scan_code(conn, root, label="feat/x")
    (root / "tests" / "test_app.py").write_text("def test_なし():\n    pass\n", encoding="utf-8")
    scan_code(conn, root, label="feat/x")
    assert test_refs_by_req(conn) == {}
