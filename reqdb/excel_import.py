"""正本の Excel を要求管理DBに取り込む。

流れ（付録A.3）:
  1. 列の確認  … 必須列が欠けていたら、何も書かずに止める
  2. 行の確認  … ID の重複・未知の種別や状態はエラー、親の不整合は警告
  3. 差分の検出 … 前回の取り込みと比べて 新規 / 変更 / 廃止 / 消失 を判定する
  4. 反映      … 1つのトランザクションで DB に書き、取り込みを1つの版として残す
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path

from openpyxl import load_workbook

from .model import (
    APPROVED,
    COLUMN_OF,
    FIELD_MAP,
    KIND_LAYER,
    ORIGIN_CHATGPT,
    ORIGIN_LABEL,
    PARENT_LAYER,
    REQUIRED_COLUMNS,
    RETIRED,
    SHEET_NAME,
    STATES,
    content_hash,
)


class ImportRejected(Exception):
    """取り込みを止めるエラー。DB には何も書かない。"""

    def __init__(self, errors: list[str]):
        super().__init__("\n".join(errors))
        self.errors = errors


@dataclass
class Change:
    req_id: str
    change_type: str  # 新規 / 変更 / 廃止 / 消失
    changed_fields: list[str]  # Excel の列名
    content_changed: bool
    before: dict | None
    after: dict


@dataclass
class ImportResult:
    import_id: int | None
    file_name: str
    row_count: int
    changes: list[Change] = field(default_factory=list)
    warnings: list[tuple[str | None, str]] = field(default_factory=list)
    unchanged: int = 0
    dry_run: bool = False

    def of_type(self, change_type: str) -> list[Change]:
        return [c for c in self.changes if c.change_type == change_type]

    @property
    def issue_targets(self) -> list[Change]:
        """新しく承認済みになった要件。段階2で Issue を作る対象になる。"""
        return [
            c
            for c in self.changes
            if c.after["layer"] == "要件"
            and c.after["state"] == APPROVED
            and (c.before is None or c.before["state"] != APPROVED)
        ]

    @property
    def suspect_targets(self) -> list[Change]:
        """承認済みだった行の中身が変わった、または廃止・消失したもの。
        段階5で、下流のリンクを要再確認にする対象になる。"""
        return [
            c
            for c in self.changes
            if c.before is not None
            and c.before["state"] == APPROVED
            and (c.content_changed or c.after["state"] == RETIRED)
        ]


# ---------------------------------------------------------------- 読み込み


def _cell(value) -> str | int:
    if value is None:
        return ""
    if isinstance(value, dt.datetime):
        return value.date().isoformat()
    if isinstance(value, dt.date):
        return value.isoformat()
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str):
        return value.strip()
    return value


def read_sheet(path: Path) -> tuple[list[dict], list[str]]:
    """Excel を読み、DB のカラム名をキーにした行の一覧と、列に関する警告を返す。"""
    try:
        wb = load_workbook(path, read_only=True, data_only=True)
    except Exception as e:  # 壊れたファイル・Excel 以外
        raise ImportRejected([f"Excel として開けない: {e}"]) from e
    try:
        if SHEET_NAME not in wb.sheetnames:
            raise ImportRejected([f"シート「{SHEET_NAME}」がない（あるのは {wb.sheetnames}）"])
        rows = wb[SHEET_NAME].iter_rows(values_only=True)
        header = [str(_cell(h)) for h in next(rows, ())]

        missing = [c for c in REQUIRED_COLUMNS if c not in header]
        if missing:
            raise ImportRejected([f"必須の列がない: {', '.join(missing)}"])
        warnings = []
        unknown = [h for h in header if h and h not in FIELD_MAP]
        if unknown:
            warnings.append(f"知らない列は無視した: {', '.join(unknown)}")
        absent = [c for c in FIELD_MAP if c not in header]
        if absent:
            warnings.append(f"任意の列がないので空として扱う: {', '.join(absent)}")

        records = []
        for values in rows:
            cells = dict(zip(header, (_cell(v) for v in values)))
            if all(v == "" for v in cells.values()):
                continue  # 空行
            records.append({db: cells.get(col, "") for col, db in FIELD_MAP.items()})
        return records, warnings
    finally:
        wb.close()


def validate(records: list[dict]) -> tuple[list[str], list[tuple[str | None, str]]]:
    """行の中身を確かめる。エラーがあれば取り込まない。"""
    errors: list[str] = []
    warnings: list[tuple[str | None, str]] = []
    seen: dict[str, int] = {}
    for line, r in enumerate(records, start=2):  # 1行目は見出し
        rid = str(r["id"])
        if not rid:
            errors.append(f"{line}行目: ID が空")
            continue
        if rid in seen:
            errors.append(f"{line}行目: ID {rid} が {seen[rid]}行目と重複")
        seen[rid] = line
        if r["kind"] not in KIND_LAYER:
            errors.append(f"{line}行目 {rid}: 知らない種別「{r['kind']}」")
        if r["state"] not in STATES:
            errors.append(f"{line}行目 {rid}: 知らない状態「{r['state']}」")
        if not isinstance(r["version"], int) or r["version"] < 1:
            errors.append(f"{line}行目 {rid}: 版が1以上の整数でない「{r['version']}」")
        for f in ("title", "body"):
            if r[f] == "":
                errors.append(f"{line}行目 {rid}: {COLUMN_OF[f]}が空")
    if errors:
        return errors, warnings

    by_id = {str(r["id"]): r for r in records}
    for r in records:
        layer = KIND_LAYER[r["kind"]]
        parent = str(r["parent_id"])
        if layer == "要望":
            if parent:
                warnings.append((r["id"], f"要望に親ID {parent} が付いている"))
            continue
        if not parent:
            warnings.append((r["id"], f"{layer}なのに親IDが空"))
        elif parent not in by_id:
            warnings.append((r["id"], f"親ID {parent} が正本にない"))
        elif KIND_LAYER[by_id[parent]["kind"]] != PARENT_LAYER[layer]:
            warnings.append(
                (r["id"], f"親 {parent} が{PARENT_LAYER[layer]}ではない（{KIND_LAYER[by_id[parent]['kind']]}）")
            )
    return errors, warnings


# ---------------------------------------------------------------- 差分


def _normalize(r: dict) -> dict:
    """Excel の行を DB に入れる形にそろえる。"""
    out = {f: ("" if r[f] is None else r[f]) for f in FIELD_MAP.values()}
    out["id"] = str(out["id"])
    for f in FIELD_MAP.values():
        if f != "version":
            out[f] = str(out[f])
    out["layer"] = KIND_LAYER[out["kind"]]
    return out


def _snapshot(row: sqlite3.Row | dict) -> dict:
    d = dict(row)
    keys = ["layer", *FIELD_MAP.values(), "origin", "missing_from_source"]
    return {k: d[k] for k in keys if k in d}


def _diff_fields(before: dict, after: dict) -> list[str]:
    return [col for col, f in FIELD_MAP.items() if f != "id" and before.get(f) != after.get(f)]


def plan_import(conn: sqlite3.Connection, records: list[dict], origin: str):
    """DB の現状と比べて差分を出す。DB には書かない。"""
    current = {r["id"]: r for r in conn.execute("SELECT * FROM requirements")}
    errors: list[str] = []
    changes: list[Change] = []
    warnings: list[tuple[str | None, str]] = []
    unchanged = 0
    incoming = {}

    for raw in records:
        new = _normalize(raw)
        rid = new["id"]
        incoming[rid] = new
        old = current.get(rid)
        if old is None:
            changes.append(Change(rid, "新規", [], True, None, new))
            continue
        if old["origin"] != origin:
            # 所在が違う行は上書きしない。所在の切り替えは別の手順で行う。
            errors.append(
                f"{rid} の正本は{ORIGIN_LABEL[old['origin']]}にある。"
                f"{ORIGIN_LABEL[origin]}の書き出しでは上書きできない"
            )
            continue
        before = _snapshot(old)
        fields = _diff_fields(before, new)
        reappeared = bool(old["missing_from_source"])
        if reappeared:
            warnings.append((rid, "前回の書き出しで消えていた ID が、再び現れた"))
        if not fields and not reappeared:
            unchanged += 1
            continue
        content_changed = old["content_hash"] != content_hash(new)
        if content_changed and new["version"] == old["version"]:
            warnings.append((rid, f"中身が変わったのに版が上がっていない（版 {old['version']} のまま）"))
        if new["version"] < old["version"]:
            warnings.append((rid, f"版が下がった（{old['version']} → {new['version']}）"))
        kind = "廃止" if new["state"] == RETIRED and old["state"] != RETIRED else "変更"
        changes.append(Change(rid, kind, fields, content_changed, before, new))

    # 前回まであって今回の書き出しにない行。消さずに廃止とみなす。
    for rid, old in current.items():
        if old["origin"] != origin or old["missing_from_source"] or rid in incoming:
            continue
        before = _snapshot(old)
        after = {**before, "state": RETIRED, "missing_from_source": 1}
        warnings.append((rid, "正本の書き出しから消えた。廃止とみなす"))
        changes.append(Change(rid, "消失", ["状態"], False, before, after))

    return errors, changes, warnings, unchanged


# ---------------------------------------------------------------- 反映


def _now() -> str:
    return dt.datetime.now().isoformat(timespec="seconds")


def _upsert(conn: sqlite3.Connection, rec: dict, origin: str, import_id: int, is_new: bool):
    cols = ["layer", *[f for f in FIELD_MAP.values() if f != "id"]]
    values = [rec[c] for c in cols]
    if is_new:
        conn.execute(
            f"INSERT INTO requirements (id, {', '.join(cols)}, origin, content_hash,"
            " missing_from_source, first_import_id, last_import_id)"
            f" VALUES (?, {', '.join('?' * len(cols))}, ?, ?, 0, ?, ?)",
            [rec["id"], *values, origin, content_hash(rec), import_id, import_id],
        )
    else:
        conn.execute(
            f"UPDATE requirements SET {', '.join(f'{c} = ?' for c in cols)},"
            " content_hash = ?, missing_from_source = 0, last_import_id = ? WHERE id = ?",
            [*values, content_hash(rec), import_id, rec["id"]],
        )


def import_excel(
    conn: sqlite3.Connection,
    path: str | Path,
    origin: str = ORIGIN_CHATGPT,
    dry_run: bool = False,
) -> ImportResult:
    path = Path(path)
    records, column_warnings = read_sheet(path)
    errors, row_warnings = validate(records)
    if errors:
        raise ImportRejected(errors)
    plan_errors, changes, diff_warnings, unchanged = plan_import(conn, records, origin)
    if plan_errors:
        raise ImportRejected(plan_errors)

    result = ImportResult(
        import_id=None,
        file_name=path.name,
        row_count=len(records),
        changes=changes,
        warnings=[(None, w) for w in column_warnings] + row_warnings + diff_warnings,
        unchanged=unchanged,
        dry_run=dry_run,
    )
    if dry_run:
        return result

    # 変更を入れる前に、基準のないつながりへ今の（変更前の）版を基準として付ける。
    from .suspects import refresh_baselines

    refresh_baselines(conn)

    sha = hashlib.sha256(path.read_bytes()).hexdigest()
    now = _now()
    with conn:  # 1トランザクション。途中で失敗したら何も残らない。
        cur = conn.execute(
            "INSERT INTO imports (file_name, file_sha256, imported_at, origin, row_count)"
            " VALUES (?, ?, ?, ?, ?)",
            (path.name, sha, now, origin, len(records)),
        )
        import_id = cur.lastrowid
        result.import_id = import_id

        for c in changes:
            if c.change_type == "消失":
                conn.execute(
                    "UPDATE requirements SET state = ?, missing_from_source = 1,"
                    " last_import_id = ? WHERE id = ?",
                    (RETIRED, import_id, c.req_id),
                )
            else:
                _upsert(conn, c.after, origin, import_id, is_new=c.before is None)
            conn.execute(
                "INSERT INTO changes (import_id, req_id, change_type, changed_fields,"
                " content_changed, before, after, recorded_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    import_id,
                    c.req_id,
                    c.change_type,
                    json.dumps(c.changed_fields, ensure_ascii=False),
                    int(c.content_changed),
                    json.dumps(c.before, ensure_ascii=False) if c.before else None,
                    json.dumps(c.after, ensure_ascii=False),
                    now,
                ),
            )

        # 変化のなかった行も、どの取り込みで確認したかを残す。
        changed_ids = {c.req_id for c in changes}
        for raw in records:
            rec = _normalize(raw)
            if rec["id"] not in changed_ids:
                conn.execute(
                    "UPDATE requirements SET last_import_id = ? WHERE id = ?",
                    (import_id, rec["id"]),
                )
            conn.execute(
                "INSERT INTO import_rows (import_id, req_id, content_hash, snapshot)"
                " VALUES (?, ?, ?, ?)",
                (import_id, rec["id"], content_hash(rec), json.dumps(rec, ensure_ascii=False)),
            )

        conn.executemany(
            "INSERT INTO warnings (import_id, req_id, message) VALUES (?, ?, ?)",
            [(import_id, rid, msg) for rid, msg in result.warnings],
        )
    return result


def compare_imports(conn: sqlite3.Connection, a: int, b: int) -> list[tuple[str, str, list[str]]]:
    """2つの取り込みの Excel の中身を比べる。(ID, 判定, 変わった列) の一覧を返す。"""

    def load(import_id: int) -> dict[str, dict]:
        rows = conn.execute(
            "SELECT req_id, snapshot FROM import_rows WHERE import_id = ?", (import_id,)
        ).fetchall()
        if not rows and not conn.execute("SELECT 1 FROM imports WHERE id = ?", (import_id,)).fetchone():
            raise KeyError(f"取り込み {import_id} はない")
        return {r["req_id"]: json.loads(r["snapshot"]) for r in rows}

    old, new = load(a), load(b)
    out = []
    for rid in sorted(old.keys() | new.keys()):
        if rid not in old:
            out.append((rid, "新規", []))
        elif rid not in new:
            out.append((rid, "消失", []))
        else:
            fields = _diff_fields(old[rid], new[rid])
            if fields:
                retired = new[rid]["state"] == RETIRED and old[rid]["state"] != RETIRED
                out.append((rid, "廃止" if retired else "変更", fields))
    return out


__all__ = [
    "Change",
    "ImportRejected",
    "ImportResult",
    "compare_imports",
    "import_excel",
    "read_sheet",
    "validate",
]
