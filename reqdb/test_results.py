"""テスト結果（JUnit XML）を取り込み、テストと要件をつなぐ（段階3）。

テストと要件のつなぎ方（どちらか、または両方）:
  1. JUnit XML の testcase に property name="req" を付ける（値は要件 ID。カンマ区切りで複数可）。
     pytest なら @pytest.mark.req("S-002") を conftest.py で property に変える。
  2. テストの名前に要件 ID を入れる（S-002 または S_002）。DB にある ID だけを拾う。

JUnit XML はどの言語のテストでも出せるので、テストの書き方に縛られない。
"""

from __future__ import annotations

import datetime as dt
import hashlib
import re
import sqlite3
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path

from .model import APPROVED, RETIRED

SCHEMA = """
-- テストの実行1回 = JUnit XML 1つ。どのコミットで走らせたかを残す。
CREATE TABLE IF NOT EXISTS test_runs (
    id          INTEGER PRIMARY KEY,
    file_name   TEXT NOT NULL,
    file_sha256 TEXT NOT NULL,
    commit_sha  TEXT NOT NULL DEFAULT '',
    label       TEXT NOT NULL DEFAULT '',
    imported_at TEXT NOT NULL,
    total       INTEGER NOT NULL,
    passed      INTEGER NOT NULL,
    failed      INTEGER NOT NULL,
    skipped     INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS test_cases (
    run_id   INTEGER NOT NULL REFERENCES test_runs(id),
    test_id  TEXT NOT NULL,
    outcome  TEXT NOT NULL CHECK (outcome IN ('成功', '失敗', 'エラー', 'スキップ')),
    duration REAL NOT NULL DEFAULT 0,
    message  TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (run_id, test_id)
);

CREATE TABLE IF NOT EXISTS test_links (
    run_id  INTEGER NOT NULL REFERENCES test_runs(id),
    test_id TEXT NOT NULL,
    req_id  TEXT NOT NULL,
    PRIMARY KEY (run_id, test_id, req_id)
);
"""

REQ_PROPERTY = "req"
NAME_ID_RE = re.compile(r"(?<![A-Za-z0-9])([A-Z]{1,4})[-_](\d{2,5})(?![0-9])")


class TestImportRejected(Exception):
    __test__ = False  # pytest にテストと間違えさせない


@dataclass
class TestCase:
    __test__ = False  # pytest にテストと間違えさせない
    test_id: str
    outcome: str
    duration: float
    message: str
    req_ids: list[str] = field(default_factory=list)


@dataclass
class TestImportResult:
    __test__ = False  # pytest にテストと間違えさせない
    run_id: int | None
    file_name: str
    cases: list[TestCase]
    warnings: list[str] = field(default_factory=list)

    def by_requirement(self) -> dict[str, list[TestCase]]:
        out: dict[str, list[TestCase]] = {}
        for c in self.cases:
            for rid in c.req_ids:
                out.setdefault(rid, []).append(c)
        return dict(sorted(out.items()))

    @property
    def untagged(self) -> list[TestCase]:
        return [c for c in self.cases if not c.req_ids]


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)


def _outcome(tc: ET.Element) -> tuple[str, str]:
    for tag, label in (("failure", "失敗"), ("error", "エラー"), ("skipped", "スキップ")):
        el = tc.find(tag)
        if el is not None:
            return label, (el.get("message") or (el.text or "")).strip()[:500]
    return "成功", ""


def parse_junit(path: Path, known_ids: set[str]) -> list[TestCase]:
    try:
        root = ET.parse(path).getroot()
    except (ET.ParseError, OSError) as e:
        raise TestImportRejected(f"JUnit XML として読めない: {e}") from e
    if root.tag not in ("testsuites", "testsuite"):
        raise TestImportRejected(f"JUnit XML ではない（ルートが <{root.tag}>）")
    cases = []
    for tc in root.iter("testcase"):
        classname, name = tc.get("classname", ""), tc.get("name", "")
        test_id = f"{classname}::{name}" if classname else name
        outcome, message = _outcome(tc)
        ids: list[str] = []
        for prop in tc.iter("property"):
            if prop.get("name") == REQ_PROPERTY:
                ids += [v.strip() for v in (prop.get("value") or "").split(",") if v.strip()]
        for prefix, num in NAME_ID_RE.findall(name):
            rid = f"{prefix}-{num}"
            if rid in known_ids:
                ids.append(rid)
        cases.append(TestCase(test_id, outcome, float(tc.get("time") or 0), message,
                              list(dict.fromkeys(ids))))
    return cases


def import_junit(conn: sqlite3.Connection, path: str | Path, commit_sha: str = "",
                 label: str = "") -> TestImportResult:
    ensure_schema(conn)
    path = Path(path)
    reqs = {r["id"]: r for r in conn.execute("SELECT id, layer, state FROM requirements")}
    cases = parse_junit(path, set(reqs))
    if not cases:
        raise TestImportRejected("testcase が1つもない")

    warnings = []
    seen = set()
    for c in cases:
        for rid in c.req_ids:
            if (rid, "w") in seen:
                continue
            r = reqs.get(rid)
            if r is None:
                warnings.append(f"{rid}: 要求管理DB にない ID を指すテストがある（{c.test_id}）")
            elif r["layer"] != "要件":
                warnings.append(f"{rid}: 要件ではなく{r['layer']}を指すテストがある（{c.test_id}）")
            elif r["state"] == RETIRED:
                warnings.append(f"{rid}: 廃止された要件のテストが残っている（{c.test_id}）")
            elif r["state"] != APPROVED:
                warnings.append(f"{rid}: まだ承認されていない要件（{r['state']}）のテストがある")
            seen.add((rid, "w"))

    counts = {k: sum(c.outcome == k for c in cases) for k in ("成功", "失敗", "エラー", "スキップ")}
    result = TestImportResult(None, path.name, cases, warnings)
    with conn:
        cur = conn.execute(
            "INSERT INTO test_runs (file_name, file_sha256, commit_sha, label, imported_at, total,"
            " passed, failed, skipped) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (path.name, hashlib.sha256(path.read_bytes()).hexdigest(), commit_sha, label,
             dt.datetime.now().isoformat(timespec="seconds"), len(cases), counts["成功"],
             counts["失敗"] + counts["エラー"], counts["スキップ"]),
        )
        result.run_id = run_id = cur.lastrowid
        for c in cases:
            conn.execute(
                "INSERT OR REPLACE INTO test_cases (run_id, test_id, outcome, duration, message)"
                " VALUES (?, ?, ?, ?, ?)", (run_id, c.test_id, c.outcome, c.duration, c.message))
            conn.executemany(
                "INSERT OR IGNORE INTO test_links (run_id, test_id, req_id) VALUES (?, ?, ?)",
                [(run_id, c.test_id, rid) for rid in c.req_ids])
    from .suspects import refresh_baselines

    refresh_baselines(conn)
    return result


def latest_test_status(conn: sqlite3.Connection) -> dict[str, dict]:
    """要件ごとに、その要件のテストを含む最新の実行の結果をまとめる。

    ブランチごとに別の実行を取り込んでも、要件ごとに一番新しい結果が見える。
    """
    ensure_schema(conn)
    rows = conn.execute(
        """
        SELECT l.req_id, r.id AS run_id, r.commit_sha, r.label, c.test_id, c.outcome
        FROM test_links l
        JOIN test_runs r ON r.id = l.run_id
        JOIN test_cases c ON c.run_id = l.run_id AND c.test_id = l.test_id
        WHERE l.run_id = (SELECT MAX(l2.run_id) FROM test_links l2 WHERE l2.req_id = l.req_id)
        ORDER BY l.req_id, c.test_id
        """
    ).fetchall()
    out: dict[str, dict] = {}
    for row in rows:
        s = out.setdefault(row["req_id"], {"run_id": row["run_id"], "commit_sha": row["commit_sha"],
                                           "label": row["label"], "tests": []})
        s["tests"].append((row["test_id"], row["outcome"]))
    for s in out.values():
        s["passed"] = sum(o == "成功" for _, o in s["tests"])
        s["failed"] = sum(o in ("失敗", "エラー") for _, o in s["tests"])
        s["total"] = len(s["tests"])
    return out


def status_text(s: dict | None) -> str:
    if not s:
        return "-"
    mark = "✗" if s["failed"] else "✓"
    return f"{mark} {s['passed']}/{s['total']}"
