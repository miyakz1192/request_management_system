"""画面に出すデータを DB から組み立てる（段階4）。画面からは読むだけで、DB は変えない。"""

from __future__ import annotations

import json
import sqlite3

from .github_sync import ensure_schema as ensure_github_schema
from .model import APPROVED, CONTENT_FIELDS, COLUMN_OF, FIELD_MAP, ORIGIN_LABEL, RETIRED
from .test_results import ensure_schema as ensure_test_schema
from .test_results import latest_test_status
from .suspects import ensure_schema as ensure_suspect_schema
from .suspects import review_log, suspects_by_req, test_refs_by_req

# 抜けの種類。画面の絞り込みと凡例に使う。
GAPS = {
    "suspect": "要再確認",
    "no-sys": "有効な要件がない要求",
    "no-issue": "Issue がない",
    "no-pr": "PR がない",
    "closed-no-pr": "Issue が閉じているのにマージ済みの PR がない",
    "no-test": "テストがない",
    "test-not-run": "テスト未実行",
    "test-fail": "テスト失敗",
    "retired-test": "廃止なのにテストが残る",
    "missing": "正本から消えた",
}


def ensure_schemas(conn: sqlite3.Connection) -> None:
    ensure_github_schema(conn)
    ensure_test_schema(conn)
    ensure_suspect_schema(conn)


def _issue_links(conn, repo):
    q = "SELECT * FROM issue_links" + (" WHERE repo = ?" if repo else "")
    return {r["req_id"]: dict(r) for r in conn.execute(q, (repo,) if repo else ())}


def _prs_by_issue(conn):
    out: dict[tuple[str, int], list[dict]] = {}
    for r in conn.execute("SELECT * FROM pr_links ORDER BY pr_number"):
        out.setdefault((r["repo"], r["issue_number"]), []).append(dict(r))
    return out


def _sys_gaps(r, issue, prs, test, written=()) -> list[str]:
    """written はコードに書かれたテスト（test_refs）。結果がなくても、書いてあれば「未実行」にする。"""
    gaps = []
    approved = r["state"] == APPROVED and not r["missing_from_source"]
    if r["missing_from_source"]:
        gaps.append("missing")
    if approved and not issue:
        gaps.append("no-issue")
    if approved and issue and issue["state"] == "open" and not prs:
        gaps.append("no-pr")
    # 誤って閉じた、やらないと判断して閉じた、などに気づくため。閉じた Issue は開き直さないので、ここで知らせる。
    if approved and issue and issue["state"] != "open" and not any(p["merged"] for p in prs):
        gaps.append("closed-no-pr")
    if approved and not test:
        gaps.append("test-not-run" if written else "no-test")
    if test and test["failed"]:
        gaps.append("test-fail")
    if r["state"] == RETIRED and test:
        gaps.append("retired-test")
    return gaps


def matrix(conn: sqlite3.Connection, repo: str | None = None) -> dict:
    """要望 → 要求 → 要件 → Issue → PR → テスト を1行ずつ並べる。

    要件のない要求、要求のない要望も1行として出し、抜けとして目立たせる。
    """
    reqs = {r["id"]: dict(r) for r in conn.execute("SELECT * FROM requirements ORDER BY id")}
    children: dict[str, list[dict]] = {}
    for r in reqs.values():
        children.setdefault(r["parent_id"], []).append(r)
    issues = _issue_links(conn, repo)
    prs = _prs_by_issue(conn)
    tests = latest_test_status(conn)
    written = test_refs_by_req(conn)
    sus = suspects_by_req(conn)

    rows: list[dict] = []
    placed: set[str] = set()

    def sys_row(need, req, s):
        issue = issues.get(s["id"])
        pr_list = prs.get((issue["repo"], issue["number"]), []) if issue else []
        test = tests.get(s["id"])
        placed.add(s["id"])
        row_sus = sus.get(s["id"], [])
        w = written.get(s["id"], [])
        gaps = (["suspect"] if row_sus else []) + _sys_gaps(s, issue, pr_list, test, w)
        return {"need": need, "req": req, "sys": s, "issue": issue, "prs": pr_list,
                "test": test, "gaps": gaps, "written_tests": len({x["test_name"] for x in w}),
                "suspect_prs": {x["ref"].rsplit("#", 1)[-1] for x in row_sus if x["kind"] == "pr"},
                "suspect_test": any(x["kind"] == "test" for x in row_sus),
                "suspect_code": any(x["kind"] == "code" for x in row_sus)}

    for need in [r for r in reqs.values() if r["layer"] == "要望"]:
        placed.add(need["id"])
        req_children = [c for c in children.get(need["id"], []) if c["layer"] == "要求"]
        if not req_children:
            rows.append({"need": need, "req": None, "sys": None, "issue": None, "prs": [],
                         "test": None, "gaps": []})
        for req in req_children:
            placed.add(req["id"])
            sys_children = [c for c in children.get(req["id"], []) if c["layer"] == "要件"]
            active = [c for c in sys_children if c["state"] != RETIRED]
            for s in sys_children:
                rows.append(sys_row(need, req, s))
            if not active and req["state"] != RETIRED:
                rows.append({"need": need, "req": req, "sys": None, "issue": None, "prs": [],
                             "test": None, "gaps": ["no-sys"]})
    # 親をたどれない行（親 ID の誤りなど）も落とさずに出す。
    for r in reqs.values():
        if r["id"] in placed:
            continue
        if r["layer"] == "要件":
            parent = reqs.get(r["parent_id"])
            rows.append(sys_row(None, parent if parent and parent["layer"] == "要求" else None, r))
        else:
            rows.append({"need": r if r["layer"] == "要望" else None,
                         "req": r if r["layer"] == "要求" else None, "sys": None, "issue": None,
                         "prs": [], "test": None, "gaps": []})

    systems = [r for r in reqs.values() if r["layer"] == "要件"]
    gap_counts = {k: sum(k in row["gaps"] for row in rows) for k in GAPS}
    summary = {
        "needs": sum(r["layer"] == "要望" for r in reqs.values()),
        "reqs": sum(r["layer"] == "要求" for r in reqs.values()),
        "systems": len(systems),
        "approved": sum(r["state"] == APPROVED and not r["missing_from_source"] for r in systems),
        "with_issue": sum(r["id"] in issues for r in systems),
        "with_test": sum(r["id"] in tests for r in systems),
        "gaps": gap_counts,
    }
    last_import = conn.execute("SELECT * FROM imports ORDER BY id DESC LIMIT 1").fetchone()
    return {"rows": rows, "summary": summary, "last_import": dict(last_import) if last_import else None}


def _history(conn, rid: str) -> list[dict]:
    out = []
    for h in conn.execute(
        "SELECT c.*, i.file_name FROM changes c LEFT JOIN imports i ON i.id = c.import_id"
        " WHERE c.req_id = ? ORDER BY c.id DESC", (rid,)):
        before = json.loads(h["before"]) if h["before"] else {}
        after = json.loads(h["after"]) if h["after"] else {}
        diffs = []
        for col in json.loads(h["changed_fields"]):
            f = FIELD_MAP[col]
            diffs.append({"column": col, "before": before.get(f, ""), "after": after.get(f, ""),
                          "content": f in CONTENT_FIELDS})
        out.append({"at": h["recorded_at"], "type": h["change_type"], "import_id": h["import_id"],
                    "file_name": h["file_name"], "content_changed": bool(h["content_changed"]),
                    "diffs": diffs})
    return out


def detail(conn: sqlite3.Connection, rid: str, repo: str | None = None) -> dict | None:
    r = conn.execute("SELECT * FROM requirements WHERE id = ?", (rid,)).fetchone()
    if r is None:
        return None
    r = dict(r)
    ancestors = []
    seen = {rid}
    parent_id = r["parent_id"]
    while parent_id and parent_id not in seen:
        seen.add(parent_id)
        p = conn.execute("SELECT * FROM requirements WHERE id = ?", (parent_id,)).fetchone()
        if p is None:
            ancestors.insert(0, {"id": parent_id, "title": "（正本にない ID）", "missing": True})
            break
        ancestors.insert(0, dict(p))
        parent_id = p["parent_id"]
    kids = [dict(c) for c in conn.execute(
        "SELECT * FROM requirements WHERE parent_id = ? ORDER BY id", (rid,))]

    issue = _issue_links(conn, repo).get(rid)
    prs = _prs_by_issue(conn).get((issue["repo"], issue["number"]), []) if issue else []
    test_runs = []
    for run in conn.execute(
        "SELECT DISTINCT r.* FROM test_runs r JOIN test_links l ON l.run_id = r.id"
        " WHERE l.req_id = ? ORDER BY r.id DESC", (rid,)):
        cases = [dict(c) for c in conn.execute(
            "SELECT c.* FROM test_cases c JOIN test_links l"
            " ON l.run_id = c.run_id AND l.test_id = c.test_id"
            " WHERE l.run_id = ? AND l.req_id = ? ORDER BY c.test_id", (run["id"], rid))]
        test_runs.append({"run": dict(run), "cases": cases})
    warnings = [dict(w) for w in conn.execute(
        "SELECT * FROM warnings WHERE req_id = ? ORDER BY id DESC", (rid,))]

    fields = [(col, r[f]) for col, f in FIELD_MAP.items() if f not in ("id", "title", "body")]
    suspects = suspects_by_req(conn).get(rid, [])
    code_refs = [dict(c) for c in conn.execute(
        "SELECT * FROM code_refs WHERE req_id = ? ORDER BY label, path, line", (rid,))]
    written = test_refs_by_req(conn).get(rid, [])
    return {
        "r": r, "origin_label": ORIGIN_LABEL[r["origin"]], "fields": fields,
        "ancestors": ancestors, "children": kids, "issue": issue, "prs": prs,
        "test_runs": test_runs, "history": _history(conn, rid), "warnings": warnings,
        "gaps": (["suspect"] if suspects else []) + _detail_gaps(
            r, issue, prs, kids, latest_test_status(conn).get(rid), written),
        "suspects": suspects, "code_refs": code_refs, "written_tests": written, "reviews": review_log(conn, rid),
        "column_of": COLUMN_OF,
    }


def _detail_gaps(r, issue, prs, kids, test, written=()) -> list[str]:
    if r["layer"] == "要件":
        return _sys_gaps(r, issue, prs, test, written)
    if r["layer"] == "要求" and r["state"] != RETIRED and not any(
            c["layer"] == "要件" and c["state"] != RETIRED for c in kids):
        return ["no-sys"]
    return []


def imports_list(conn: sqlite3.Connection) -> list[dict]:
    return [dict(r) for r in conn.execute(
        "SELECT i.*,"
        " (SELECT COUNT(*) FROM changes c WHERE c.import_id = i.id) AS n_changes,"
        " (SELECT COUNT(*) FROM warnings w WHERE w.import_id = i.id) AS n_warnings"
        " FROM imports i ORDER BY i.id DESC")]
