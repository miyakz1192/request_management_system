"""段階4: 閲覧専用の画面。Flask のテストクライアントで中身を確かめる。"""

from __future__ import annotations

from pathlib import Path

import pytest

from reqdb.db import connect
from reqdb.excel_import import import_excel
from reqdb.test_results import import_junit
from reqdb.views import ensure_schemas, matrix
from reqdb.web import create_app

SAMPLES = Path(__file__).resolve().parent.parent / "samples"


@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / "t.db"
    conn = connect(path)
    import_excel(conn, SAMPLES / "chatgpt_export_v1.xlsx")
    import_excel(conn, SAMPLES / "chatgpt_export_v2.xlsx")
    xml = tmp_path / "junit.xml"
    xml.write_text('<testsuite><testcase classname="t" name="test_a"><properties>'
                   '<property name="req" value="S-002"/></properties></testcase>'
                   '<testcase classname="t" name="test_b"><properties>'
                   '<property name="req" value="S-004"/></properties><failure message="遅い"/>'
                   '</testcase></testsuite>', encoding="utf-8")
    import_junit(conn, xml, commit_sha="abcdef1234")
    conn.close()
    return path


@pytest.fixture
def client(db_path):
    app = create_app(db_path)
    app.config["TESTING"] = True
    return app.test_client()


def test_マトリクスに抜けが出る(db_path):
    conn = connect(db_path)
    ensure_schemas(conn)
    data = matrix(conn)
    conn.close()
    gaps = {(r["req"]["id"] if r["req"] else None, r["sys"]["id"] if r["sys"] else None): r["gaps"]
            for r in data["rows"]}
    assert gaps[("R-006", None)] == ["no-sys"]  # S-010 の廃止で、R-006 に有効な要件がない
    assert "missing" in gaps[("R-001", "S-015")]
    assert "test-fail" in gaps[("R-002", "S-004")]
    assert "no-test" not in gaps[("R-001", "S-002")]
    # リポジトリを1つも登録していないので、Issue の置き場が決まらない（Issue がない、とは別に出す）
    assert gaps[("R-001", "S-002")] == ["no-repo"]
    assert data["summary"]["needs"] == 5 and data["summary"]["systems"] == 16


def test_マトリクスの画面(client):
    html = client.get("/").get_data(as_text=True)
    assert "トレースマトリクス" in html
    assert 'href="/req/S-006"' in html
    assert "有効な要件がない要求" in html


def test_抜けで絞り込む(client):
    html = client.get("/?gap=test-fail").get_data(as_text=True)
    assert 'href="/req/S-004"' in html
    assert 'href="/req/S-002"' not in html
    html = client.get("/?hide_retired=1").get_data(as_text=True)
    assert 'href="/req/S-010"' not in html


def test_要件詳細に変更前後と取り込み専用の注意が出る(client):
    html = client.get("/req/S-006").get_data(as_text=True)
    assert "受付から1年を過ぎたら" in html and "受付から3年を過ぎたら" in html
    assert "取り込み専用" in html
    assert "N-003" in html and "R-004" in html  # 上位をたどれる


def test_要求の詳細に要件がない印が出る(client):
    html = client.get("/req/R-006").get_data(as_text=True)
    assert "有効な要件がない要求" in html


def test_テスト結果が詳細に出る(client):
    html = client.get("/req/S-004").get_data(as_text=True)
    assert "失敗" in html and "@abcdef1" in html


def test_ない_ID_は_404(client):
    assert client.get("/req/NOPE").status_code == 404


def test_画面を見ても_DB_は変わらない(client, db_path):
    import hashlib

    digest = lambda: hashlib.sha256(Path(db_path).read_bytes()).hexdigest()  # noqa: E731
    before = digest()
    for url in ("/", "/?gap=no-test", "/req/S-006", "/req/R-006", "/imports", "/req/NOPE"):
        client.get(url)
    assert digest() == before
