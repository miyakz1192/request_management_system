"""本システムが正本の行を追加・編集する。

正本が ChatGPT にある行は取り込み専用で、ここからは書き換えない（付録A.2）。
直したいときは ChatGPT 側の正本を直し、次の書き出しで取り込む。
"""

from __future__ import annotations

import datetime as dt
import json
import sqlite3

from .model import (
    APPROVED,
    COLUMN_OF,
    CONTENT_FIELDS,
    FIELD_MAP,
    KIND_LAYER,
    ORIGIN_INTERNAL,
    ORIGIN_LABEL,
    REVIEW,
    STATES,
    content_hash,
)

EDITABLE = ["kind", "title", "body", "parent_id", "state", "importance", "rule", "approver"]


class ReadOnlyRecord(Exception):
    """正本が本システムにない行を書き換えようとした。"""


def _today() -> str:
    return dt.date.today().isoformat()


def _check(values: dict) -> None:
    if "kind" in values and values["kind"] not in KIND_LAYER:
        raise ValueError(f"知らない種別「{values['kind']}」（{', '.join(KIND_LAYER)}）")
    if "state" in values and values["state"] not in STATES:
        raise ValueError(f"知らない状態「{values['state']}」（{', '.join(STATES)}）")


# 親として認める層。要件の親には要件も認める（複数リポジトリにまたがる要件を子要件に分けるため。段階6）。
PARENT_LAYERS = {"要求": ("要望",), "要件": ("要求", "要件")}


def _check_parent(conn, rid: str, layer: str, parent_id: str) -> None:
    if not parent_id:
        return
    p = conn.execute("SELECT layer FROM requirements WHERE id = ?", (parent_id,)).fetchone()
    if p is None:
        raise ValueError(f"親 {parent_id} はない")
    allowed = PARENT_LAYERS.get(layer, ())
    if p["layer"] not in allowed:
        raise ValueError(f"{layer}の親は{'か'.join(allowed) or 'なし'}（{parent_id} は{p['layer']}）")
    # 親をたどって自分に戻るなら輪になる。
    seen, cur = {rid}, parent_id
    while cur:
        if cur in seen:
            raise ValueError(f"親子が輪になる（{parent_id} の親をたどると {rid} に戻る）")
        seen.add(cur)
        row = conn.execute("SELECT parent_id FROM requirements WHERE id = ?", (cur,)).fetchone()
        cur = row["parent_id"] if row else ""


def _record_change(conn, rid, kind, fields, content_changed, before, after):
    conn.execute(
        "INSERT INTO changes (import_id, req_id, change_type, changed_fields, content_changed,"
        " before, after, recorded_at) VALUES (NULL, ?, ?, ?, ?, ?, ?, ?)",
        (
            rid,
            kind,
            json.dumps(fields, ensure_ascii=False),
            int(content_changed),
            json.dumps(before, ensure_ascii=False) if before else None,
            json.dumps(after, ensure_ascii=False),
            dt.datetime.now().isoformat(timespec="seconds"),
        ),
    )


def add_requirement(conn: sqlite3.Connection, **values) -> dict:
    """本システムを正本とする行を追加する。最初は下書き。"""
    values = {k: v for k, v in values.items() if v is not None}
    _check(values)
    rid = values["id"]
    if conn.execute("SELECT 1 FROM requirements WHERE id = ?", (rid,)).fetchone():
        raise ValueError(f"{rid} はもうある")
    rec = {f: "" for f in FIELD_MAP.values()}
    rec.update(values)
    rec.update(version=1, updated_on=_today(), layer=KIND_LAYER[rec["kind"]])
    _check_parent(conn, rid, rec["layer"], rec["parent_id"])
    rec["state"] = rec["state"] or "下書き"
    if rec["state"] == APPROVED:
        rec["approved_on"] = _today()
    cols = ["id", "layer", *[f for f in FIELD_MAP.values() if f != "id"]]
    with conn:
        conn.execute(
            f"INSERT INTO requirements ({', '.join(cols)}, origin, content_hash)"
            f" VALUES ({', '.join('?' * len(cols))}, ?, ?)",
            [*(rec[c] for c in cols), ORIGIN_INTERNAL, content_hash(rec)],
        )
        _record_change(conn, rid, "追加", [], True, None, {**rec, "origin": ORIGIN_INTERNAL})
    return rec


def edit_requirement(conn: sqlite3.Connection, rid: str, **values) -> list[str]:
    """本システムが正本の行を編集する。中身が変われば版を1つ上げる。変わった列名を返す。"""
    row = conn.execute("SELECT * FROM requirements WHERE id = ?", (rid,)).fetchone()
    if row is None:
        raise KeyError(f"{rid} はない")
    if row["origin"] != ORIGIN_INTERNAL:
        raise ReadOnlyRecord(
            f"{rid} の正本は{ORIGIN_LABEL[row['origin']]}にあるので、本システムでは編集できない。"
            f"{ORIGIN_LABEL[row['origin']]}側の正本を直して、次の書き出しを取り込むこと"
        )
    values = {k: v for k, v in values.items() if v is not None and k in EDITABLE}
    _check(values)
    before = dict(row)
    after = {**before, **values}
    after["layer"] = KIND_LAYER[after["kind"]]
    if "parent_id" in values or "kind" in values:
        _check_parent(conn, rid, after["layer"], after["parent_id"])
    fields = [f for f in values if before[f] != after[f]]
    if not fields:
        return []
    content_changed = any(f in CONTENT_FIELDS for f in fields)
    if content_changed:
        from .suspects import refresh_baselines  # 変更前の版を基準に残す

        refresh_baselines(conn)
        after["version"] = before["version"] + 1
        # 承認済みの中身を変えたら、承認し直すまでレビュー中に戻す（IPA ハンドブック 6.8）。
        if before["state"] == APPROVED and "state" not in values:
            after["state"] = REVIEW
            after["approved_on"] = ""
            fields.append("state")
    after["updated_on"] = _today()
    if after["state"] == APPROVED and before["state"] != APPROVED:
        after["approved_on"] = _today()
    if after["state"] != APPROVED:
        after["approved_on"] = ""
    after["content_hash"] = content_hash(after)
    cols = ["layer", "version", "updated_on", "approved_on", "content_hash", *fields]
    with conn:
        conn.execute(
            f"UPDATE requirements SET {', '.join(f'{c} = ?' for c in dict.fromkeys(cols))} WHERE id = ?",
            [*(after[c] for c in dict.fromkeys(cols)), rid],
        )
        _record_change(conn, rid, "編集", [COLUMN_OF[f] for f in fields], content_changed, before, after)
    return [COLUMN_OF[f] for f in fields]
