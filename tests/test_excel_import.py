"""samples/README.md の「v1 から v2 への違い」の表を正解として、取り込みを確かめる。"""

from __future__ import annotations

from pathlib import Path

import pytest
from openpyxl import load_workbook

from reqdb.db import connect
from reqdb.edit import ReadOnlyRecord, add_requirement, edit_requirement
from reqdb.excel_import import ImportRejected, compare_imports, import_excel

SAMPLES = Path(__file__).resolve().parent.parent / "samples"
V1 = SAMPLES / "chatgpt_export_v1.xlsx"
V2 = SAMPLES / "chatgpt_export_v2.xlsx"


@pytest.fixture
def conn(tmp_path):
    c = connect(tmp_path / "t.db")
    yield c
    c.close()


def _req(conn, rid):
    return conn.execute("SELECT * FROM requirements WHERE id = ?", (rid,)).fetchone()


def test_v1_を取り込むと28件が新規になる(conn):
    res = import_excel(conn, V1)
    assert res.row_count == 28
    assert len(res.of_type("新規")) == 28
    assert res.warnings == []
    layers = dict(conn.execute("SELECT layer, COUNT(*) FROM requirements GROUP BY layer").fetchall())
    assert layers == {"要望": 5, "要求": 8, "要件": 15}
    assert _req(conn, "S-006")["parent_id"] == "R-004"
    assert {r["origin"] for r in conn.execute("SELECT origin FROM requirements")} == {"chatgpt"}
    # 承認済みの要件だけが Issue の対象。レビュー中の S-013、下書きの S-015 は入らない。
    targets = {c.req_id for c in res.issue_targets}
    assert len(targets) == 13
    assert "S-013" not in targets and "S-015" not in targets


def test_v2_の差分が_README_の表どおりになる(conn):
    import_excel(conn, V1)
    res = import_excel(conn, V2)

    got = {c.req_id: (c.change_type, c.changed_fields) for c in res.changes}
    assert got == {
        "S-001": ("変更", ["本文"]),
        "S-006": ("変更", ["タイトル", "本文", "版", "更新日", "根拠ルール", "承認日"]),
        "S-010": ("廃止", ["状態", "版", "更新日"]),
        "S-013": ("変更", ["状態", "更新日", "承認日", "承認者"]),
        "S-015": ("消失", ["状態"]),
        "S-016": ("新規", []),
    }
    assert res.unchanged == 23

    warnings = dict(res.warnings)
    assert "版が上がっていない" in warnings["S-001"]
    assert "消えた" in warnings["S-015"]
    assert len(res.warnings) == 2

    assert {c.req_id for c in res.issue_targets} == {"S-013", "S-016"}
    assert {c.req_id for c in res.suspect_targets} == {"S-001", "S-006", "S-010"}

    s015 = _req(conn, "S-015")
    assert s015["state"] == "廃止" and s015["missing_from_source"] == 1
    assert _req(conn, "S-006")["version"] == 2
    assert _req(conn, "S-013")["state"] == "承認済み"


def test_取り込みは版として残り後から比べられる(conn):
    import_excel(conn, V1)
    import_excel(conn, V2)
    assert conn.execute("SELECT COUNT(*) FROM imports").fetchone()[0] == 2
    diff = {rid: kind for rid, kind, _ in compare_imports(conn, 1, 2)}
    assert diff == {"S-001": "変更", "S-006": "変更", "S-010": "廃止", "S-013": "変更",
                    "S-015": "消失", "S-016": "新規"}
    history = conn.execute("SELECT change_type FROM changes WHERE req_id = 'S-006' ORDER BY id")
    assert [r[0] for r in history] == ["新規", "変更"]


def test_同じファイルをもう一度取り込んでも変化はない(conn):
    import_excel(conn, V1)
    import_excel(conn, V2)
    res = import_excel(conn, V2)
    assert res.changes == [] and res.unchanged == 28


def test_dry_run_は_DB_を変えない(conn):
    import_excel(conn, V1)
    res = import_excel(conn, V2, dry_run=True)
    assert len(res.changes) == 6
    assert _req(conn, "S-006")["version"] == 1
    assert conn.execute("SELECT COUNT(*) FROM imports").fetchone()[0] == 1


def test_ChatGPT_が正本の行は本システムで編集できない(conn):
    import_excel(conn, V1)
    with pytest.raises(ReadOnlyRecord):
        edit_requirement(conn, "S-006", title="個人情報は3年で削除する")
    assert _req(conn, "S-006")["title"] == "個人情報は1年で削除する"


def test_本システムが正本の行は編集でき_承認済みの中身を変えるとレビュー中に戻る(conn):
    import_excel(conn, V1)
    add_requirement(conn, id="FR-0001", kind="機能要件", title="要約する",
                    body="本文の要約を作ること。", parent_id="R-001")
    edit_requirement(conn, "FR-0001", state="承認済み")
    assert _req(conn, "FR-0001")["state"] == "承認済み"
    fields = edit_requirement(conn, "FR-0001", body="本文を200字以内で要約すること。")
    r = _req(conn, "FR-0001")
    assert fields == ["本文", "状態"]
    assert (r["state"], r["version"], r["approved_on"]) == ("レビュー中", 2, "")
    # ChatGPT の書き出しを取り込んでも、本システムが正本の行は消失扱いにしない。
    import_excel(conn, V2)
    assert _req(conn, "FR-0001")["missing_from_source"] == 0


def test_本システムが正本の_ID_を_ChatGPT_の書き出しで上書きしない(conn, tmp_path):
    add_requirement(conn, id="S-001", kind="機能要件", title="x", body="y")
    with pytest.raises(ImportRejected, match="正本は本システムにある"):
        import_excel(conn, V1)
    assert conn.execute("SELECT COUNT(*) FROM imports").fetchone()[0] == 0


def _broken_copy(tmp_path, edit):
    wb = load_workbook(V1)
    edit(wb["正本"])
    path = tmp_path / "broken.xlsx"
    wb.save(path)
    return path


def test_必須列がなければ何も書かずに止める(conn, tmp_path):
    path = _broken_copy(tmp_path, lambda ws: ws.delete_cols(6))  # 状態の列
    with pytest.raises(ImportRejected, match="必須の列がない: 状態"):
        import_excel(conn, path)
    assert conn.execute("SELECT COUNT(*) FROM requirements").fetchone()[0] == 0


def test_ID_の重複や知らない状態はエラーになる(conn, tmp_path):
    def edit(ws):
        ws["A3"] = "N-001"
        ws["F4"] = "保留"

    with pytest.raises(ImportRejected) as e:
        import_excel(conn, _broken_copy(tmp_path, edit))
    msg = "\n".join(e.value.errors)
    assert "N-001 が 2行目と重複" in msg and "知らない状態「保留」" in msg


def test_親の不整合は警告にとどめる(conn, tmp_path):
    def edit(ws):
        ws["E7"] = "R-999"  # R-001 の親を存在しない ID に

    res = import_excel(conn, _broken_copy(tmp_path, edit))
    assert ("R-001", "親ID R-999 が正本にない") in res.warnings
