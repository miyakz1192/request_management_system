"""画面に出すデータを DB から組み立てる（段階4）。画面からは読むだけで、DB は変えない。"""

from __future__ import annotations

import json
import sqlite3

from .github_sync import current_issues
from .github_sync import ensure_schema as ensure_github_schema
from .model import APPROVED, CONTENT_FIELDS, COLUMN_OF, FIELD_MAP, ORIGIN_LABEL, RETIRED
from .test_results import ensure_schema as ensure_test_schema
from .test_results import latest_test_status
from .suspects import ensure_schema as ensure_suspect_schema
from .suspects import review_log, suspects_by_req, test_refs_by_req
from .repos import leaf_unfinished, placement, rollup, sys_children

# 抜けの種類。画面の絞り込みと凡例に使う。
GAPS = {
    "suspect": "要再確認",
    "no-sys": "有効な要件がない要求",
    "no-repo": "リポジトリが決まっていない",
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
    from .collect import ensure_schema as ensure_collect_schema
    from .trace_check import ensure_schema as ensure_trace_schema

    ensure_github_schema(conn)
    ensure_test_schema(conn)
    ensure_suspect_schema(conn)
    ensure_trace_schema(conn)
    ensure_collect_schema(conn)


def _prs_by_issue(conn):
    """Issue → それを閉じる PR。PR には trace チェックの判定（trace）を付ける。"""
    checks = {(r["repo"], r["pr_number"]): dict(r) for r in conn.execute(
        "SELECT repo, pr_number, state, summary FROM trace_checks")}
    out: dict[tuple[str, int], list[dict]] = {}
    for r in conn.execute("SELECT * FROM pr_links ORDER BY pr_number"):
        out.setdefault((r["repo"], r["issue_number"]), []).append(
            {**dict(r), "trace": checks.get((r["repo"], r["pr_number"]))})
    return out


def _sys_gaps(r, issue, prs, test, written=(), place=None) -> list[str]:
    """written はコードに書かれたテスト（test_refs）。結果がなくても、書いてあれば「未実行」にする。

    place は repos.placement() の1件。親要件は Issue・PR・テストを持たないので、それらの抜けは出さない
    （完了は子要件から決まる）。
    """
    gaps = []
    approved = r["state"] == APPROVED and not r["missing_from_source"]
    if r["missing_from_source"]:
        gaps.append("missing")
    if place and place["parent"]:
        return gaps
    if approved and place is not None and not place["repo"] and not issue:
        gaps.append("no-repo")
    if approved and not issue and "no-repo" not in gaps:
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


def _progress(conn) -> dict:
    """要件ごとの、担当リポジトリ・Issue・PR・テスト・要再確認と、完了の判定。matrix と detail で共用する。"""
    place = placement(conn)
    issues = current_issues(conn, place)
    prs = _prs_by_issue(conn)
    tests = latest_test_status(conn)
    sus = suspects_by_req(conn)
    children = sys_children(conn)
    reqs = {r["id"]: dict(r) for r in conn.execute("SELECT * FROM requirements WHERE layer = '要件'")}
    out: dict[str, dict] = {}
    for rid, r in reqs.items():
        issue = issues.get(rid)
        pr_list = prs.get((issue["repo"], issue["number"]), []) if issue else []
        p = place[rid]
        out[rid] = {"place": p, "issue": issue, "prs": pr_list, "test": tests.get(rid),
                    "suspects": sus.get(rid, []),
                    "unfinished": None if p["parent"] else leaf_unfinished(
                        r, issue, pr_list, tests.get(rid), sus.get(rid, []))}
    leaf_done = {rid: x["unfinished"] == [] for rid, x in out.items()}
    for rid, x in out.items():
        x["rollup"] = rollup(children, leaf_done, rid) if x["place"]["parent"] else None
        x["done"] = x["rollup"]["done"] if x["rollup"] else leaf_done[rid]
    return out


def matrix(conn: sqlite3.Connection) -> dict:
    """要望 → 要求 → 要件（→ 子要件）→ リポジトリ → Issue → PR → テスト を1行ずつ並べる。

    要件のない要求、要求のない要望も1行として出し、抜けとして目立たせる。
    子要件は親要件のすぐ下に、depth を1つずつ深くして並べる。
    """
    reqs = {r["id"]: dict(r) for r in conn.execute("SELECT * FROM requirements ORDER BY id")}
    children: dict[str, list[dict]] = {}
    for r in reqs.values():
        children.setdefault(r["parent_id"], []).append(r)
    prog = _progress(conn)
    written = test_refs_by_req(conn)

    rows: list[dict] = []
    placed: set[str] = set()

    def sys_rows(need, req, s, depth=0):
        if s["id"] in placed:  # 親子の輪
            return
        placed.add(s["id"])
        x = prog[s["id"]]
        issue, pr_list, test, row_sus = x["issue"], x["prs"], x["test"], x["suspects"]
        w = written.get(s["id"], [])
        gaps = (["suspect"] if row_sus else []) + _sys_gaps(s, issue, pr_list, test, w, x["place"])
        rows.append({"need": need, "req": req, "sys": s, "depth": depth, "issue": issue, "prs": pr_list,
                     "test": test, "gaps": gaps, "written_tests": len({t["test_name"] for t in w}),
                     "repo": x["place"]["repo"], "assigned": x["place"]["assigned"],
                     "parent": x["place"]["parent"], "rollup": x["rollup"], "done": x["done"],
                     "unfinished": x["unfinished"],
                     "suspect_prs": {t["ref"].rsplit("#", 1)[-1] for t in row_sus if t["kind"] == "pr"},
                     "suspect_test": any(t["kind"] == "test" for t in row_sus),
                     "suspect_code": any(t["kind"] == "code" for t in row_sus)})
        for c in children.get(s["id"], []):
            if c["layer"] == "要件":
                sys_rows(need, req, c, depth + 1)

    def empty_row(need, req, gaps):
        rows.append({"need": need, "req": req, "sys": None, "issue": None, "prs": [],
                     "test": None, "gaps": gaps})

    for need in [r for r in reqs.values() if r["layer"] == "要望"]:
        placed.add(need["id"])
        req_children = [c for c in children.get(need["id"], []) if c["layer"] == "要求"]
        if not req_children:
            empty_row(need, None, [])
        for req in req_children:
            placed.add(req["id"])
            sys_children_ = [c for c in children.get(req["id"], []) if c["layer"] == "要件"]
            active = [c for c in sys_children_ if c["state"] != RETIRED]
            for s in sys_children_:
                sys_rows(need, req, s)
            if not active and req["state"] != RETIRED:
                empty_row(need, req, ["no-sys"])
    # 親をたどれない行（親 ID の誤りなど）も落とさずに出す。
    for r in list(reqs.values()):
        if r["id"] in placed:
            continue
        if r["layer"] == "要件":
            parent = reqs.get(r["parent_id"])
            sys_rows(None, parent if parent and parent["layer"] == "要求" else None, r)
        else:
            empty_row(r if r["layer"] == "要望" else None, r if r["layer"] == "要求" else None, [])

    systems = [r for r in reqs.values() if r["layer"] == "要件"]
    gap_counts = {k: sum(k in row["gaps"] for row in rows) for k in GAPS}
    leaves = [r for r in systems if not prog[r["id"]]["place"]["parent"] and r["state"] != RETIRED]
    summary = {
        "needs": sum(r["layer"] == "要望" for r in reqs.values()),
        "reqs": sum(r["layer"] == "要求" for r in reqs.values()),
        "systems": len(systems),
        "approved": sum(r["state"] == APPROVED and not r["missing_from_source"] for r in systems),
        "with_issue": sum(prog[r["id"]]["issue"] is not None for r in systems),
        "with_test": sum(prog[r["id"]]["test"] is not None for r in systems),
        "leaves": len(leaves),
        "done": sum(prog[r["id"]]["done"] for r in leaves),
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


def detail(conn: sqlite3.Connection, rid: str) -> dict | None:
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

    prog = _progress(conn)
    x = prog.get(rid)
    issue = x["issue"] if x else None
    prs = x["prs"] if x else []
    # 子要件に分ける前の Issue（親要件の Issue）も、どこにあったか分かるように出す。
    old_issues = [dict(i) for i in conn.execute(
        "SELECT * FROM issue_links WHERE req_id = ? ORDER BY repo", (rid,))
        if not issue or (i["repo"], i["number"]) != (issue["repo"], issue["number"])]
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
            r, issue, prs, kids, latest_test_status(conn).get(rid), written, x["place"] if x else None),
        "progress": x, "old_issues": old_issues,
        "child_progress": {c["id"]: prog[c["id"]] for c in kids if c["id"] in prog},
        "suspects": suspects, "code_refs": code_refs, "written_tests": written, "reviews": review_log(conn, rid),
        "column_of": COLUMN_OF,
    }


def _detail_gaps(r, issue, prs, kids, test, written=(), place=None) -> list[str]:
    if r["layer"] == "要件":
        return _sys_gaps(r, issue, prs, test, written, place)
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
