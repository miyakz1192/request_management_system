"""要求管理DB のコマンド。

使い方:
  uv run python -m reqdb import samples/chatgpt_export_v1.xlsx
  uv run python -m reqdb import samples/chatgpt_export_v2.xlsx --dry-run
  uv run python -m reqdb list --layer 要件
  uv run python -m reqdb show S-006
  uv run python -m reqdb imports
  uv run python -m reqdb diff 1 2
  uv run python -m reqdb add FR-0001 --kind 機能要件 --title ... --body ... --parent R-001
  uv run python -m reqdb edit FR-0001 --state 承認済み
  uv run python -m reqdb repo add owner/name [--default]
  uv run python -m reqdb repo list
  uv run python -m reqdb assign S-003-A owner/name      （--none で外す）
  uv run python -m reqdb issues [--repo owner/name] [--dry-run]   （--repo なしは登録済みすべて）
  uv run python -m reqdb prs [--repo owner/name]
  uv run python -m reqdb trace
  uv run python -m reqdb check-prs [--repo owner/name] [--pr N] [--dry-run]   （PR の trace チェック）
  uv run python -m reqdb collect [--repo owner/name] [--force]   （コードの読み取りと CI のテスト結果の取り込み）
  uv run python -m reqdb tests junit.xml --commit <SHA> --label <ブランチ> [--repo owner/name]
  uv run python -m reqdb code-scan <dir> --label <ブランチ> --commit <SHA> [--repo owner/name]
  uv run python -m reqdb suspects
  uv run python -m reqdb review S-006 [--kind pr|test|code] [--ref <参照>] --note "..."
  portreg exec request_management_system -- uv run python -m reqdb serve
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import unicodedata

from .db import connect
from .edit import ReadOnlyRecord, add_requirement, edit_requirement
from .github_client import GitHubClient, GitHubError
from .github_sync import link_existing_issues, sync_issues, sync_pulls, trace_rows
from .trace_check import check_pulls
from .collect import collect
from .repos import RepoError, add_repo, assign, default_repo, list_repos, remove_repo
from .suspects import find_suspects, review, scan_code, suspects_by_req, test_refs_by_req
from .test_results import TestImportRejected, import_junit, latest_test_status, status_text
from .excel_import import ImportRejected, ImportResult, compare_imports, import_excel
from .model import FIELD_MAP, ORIGIN_CHATGPT, ORIGIN_INTERNAL, ORIGIN_LABEL


# ---------------------------------------------------------------- 表示の道具


def _width(s: str) -> int:
    return sum(2 if unicodedata.east_asian_width(ch) in "WF" else 1 for ch in s)


def _pad(s: str, w: int) -> str:
    return s + " " * max(0, w - _width(s))


def _table(headers: list[str], rows: list[list]) -> str:
    rows = [[str(c) for c in r] for r in rows]
    widths = [max([_width(h)] + [_width(r[i]) for r in rows]) for i, h in enumerate(headers)]
    lines = ["  ".join(_pad(h, w) for h, w in zip(headers, widths)).rstrip()]
    lines.append("  ".join("-" * w for w in widths))
    lines += ["  ".join(_pad(c, w) for c, w in zip(r, widths)).rstrip() for r in rows]
    return "\n".join(lines)


# ---------------------------------------------------------------- コマンド


def print_import_result(res: ImportResult) -> None:
    head = "取り込み（試し・DB には書いていない）" if res.dry_run else f"取り込み #{res.import_id}"
    print(f"{head}: {res.file_name}  {res.row_count} 行")
    counts = {t: len(res.of_type(t)) for t in ("新規", "変更", "廃止", "消失")}
    print("  " + "  ".join(f"{t} {n}" for t, n in counts.items()) + f"  変化なし {res.unchanged}")

    shown = [c for c in res.changes if c.change_type != "新規" or len(res.of_type("新規")) <= 10]
    if shown:
        print()
        print(
            _table(
                ["ID", "判定", "中身の変更", "変わった列"],
                [
                    [c.req_id, c.change_type, "あり" if c.content_changed else "-",
                     ", ".join(c.changed_fields) or "-"]
                    for c in shown
                ],
            )
        )
    if res.warnings:
        print("\n警告:")
        for rid, msg in res.warnings:
            print(f"  - {rid + ': ' if rid else ''}{msg}")
    if res.issue_targets:
        print("\nIssue を作る対象（新しく承認済みになった要件）:")
        print("  " + ", ".join(c.req_id for c in res.issue_targets))
    if res.suspect_targets:
        print("\n下流を要再確認にする対象（承認済みだったものの中身の変更・廃止）:")
        print("  " + ", ".join(c.req_id for c in res.suspect_targets))


def cmd_import(conn, args) -> int:
    try:
        res = import_excel(conn, args.file, origin=args.origin, dry_run=args.dry_run)
    except ImportRejected as e:
        print("取り込みを中止した（DB は変えていない）:", file=sys.stderr)
        for err in e.errors:
            print(f"  - {err}", file=sys.stderr)
        return 2
    print_import_result(res)
    if not res.dry_run:
        changed = {c.req_id for c in res.changes}
        sus = [s for s in find_suspects(conn) if s["req_id"] in changed]
        if sus:
            print(f"\n要再確認になったつながり（{len(sus)} 件）:")
            for s in sus:
                print(f"  - {s['req_id']} → {s['kind_label']} {s['ref']}"
                      f"（{'・'.join(s['reasons'])}、版 {s['baseline_version']} → {s['current_version']}）")
    return 0


def cmd_list(conn, args) -> int:
    sql = "SELECT * FROM requirements WHERE 1 = 1"
    params = []
    if args.layer:
        sql += " AND layer = ?"
        params.append(args.layer)
    if args.origin:
        sql += " AND origin = ?"
        params.append(args.origin)
    if args.state:
        sql += " AND state = ?"
        params.append(args.state)
    rows = conn.execute(sql + " ORDER BY layer DESC, id", params).fetchall()
    print(
        _table(
            ["ID", "層", "種別", "状態", "版", "所在", "親", "タイトル"],
            [
                [r["id"], r["layer"], r["kind"],
                 r["state"] + ("（消失）" if r["missing_from_source"] else ""),
                 r["version"], ORIGIN_LABEL[r["origin"]], r["parent_id"] or "-", r["title"]]
                for r in rows
            ],
        )
    )
    print(f"\n{len(rows)} 件")
    return 0


def cmd_show(conn, args) -> int:
    r = conn.execute("SELECT * FROM requirements WHERE id = ?", (args.id,)).fetchone()
    if r is None:
        print(f"{args.id} はない", file=sys.stderr)
        return 1
    editable = "編集できる" if r["origin"] == ORIGIN_INTERNAL else "取り込み専用（編集・承認は正本側で行う）"
    print(f"{r['id']}  {r['title']}")
    print(f"  正本の所在: {ORIGIN_LABEL[r['origin']]}（{editable}）")
    if r["missing_from_source"]:
        print("  ※ 最新の書き出しにない（廃止とみなしている）")
    for col, f in FIELD_MAP.items():
        if f not in ("id", "title"):
            print(f"  {col}: {r[f] if r[f] != '' else '-'}")
    children = conn.execute(
        "SELECT id, state, title FROM requirements WHERE parent_id = ? ORDER BY id", (r["id"],)
    ).fetchall()
    if children:
        print("  子:")
        for c in children:
            print(f"    {c['id']}  [{c['state']}]  {c['title']}")

    history = conn.execute(
        "SELECT c.*, i.file_name FROM changes c LEFT JOIN imports i ON i.id = c.import_id"
        " WHERE c.req_id = ? ORDER BY c.id",
        (r["id"],),
    ).fetchall()
    print("\n履歴:")
    for h in history:
        where = f"取り込み #{h['import_id']} {h['file_name']}" if h["import_id"] else "本システムで編集"
        fields = json.loads(h["changed_fields"])
        print(f"  {h['recorded_at']}  {h['change_type']}  （{where}）")
        if h["before"] and fields:
            before, after = json.loads(h["before"]), json.loads(h["after"])
            for col in fields:
                f = FIELD_MAP[col]
                print(f"      {col}: {before.get(f) or '-'} → {after.get(f) or '-'}")
    warns = conn.execute(
        "SELECT w.message, w.import_id FROM warnings w WHERE w.req_id = ? ORDER BY w.id", (r["id"],)
    ).fetchall()
    if warns:
        print("\n警告:")
        for w in warns:
            print(f"  取り込み #{w['import_id']}: {w['message']}")
    return 0


def cmd_imports(conn, args) -> int:
    rows = conn.execute(
        "SELECT i.*,"
        " (SELECT COUNT(*) FROM changes c WHERE c.import_id = i.id) AS n_changes,"
        " (SELECT COUNT(*) FROM warnings w WHERE w.import_id = i.id) AS n_warnings"
        " FROM imports i ORDER BY i.id"
    ).fetchall()
    print(
        _table(
            ["#", "日時", "ファイル", "所在", "行数", "差分", "警告", "SHA-256"],
            [
                [r["id"], r["imported_at"], r["file_name"], ORIGIN_LABEL[r["origin"]],
                 r["row_count"], r["n_changes"], r["n_warnings"], r["file_sha256"][:12]]
                for r in rows
            ],
        )
    )
    return 0


def cmd_diff(conn, args) -> int:
    try:
        diff = compare_imports(conn, args.a, args.b)
    except KeyError as e:
        print(e.args[0], file=sys.stderr)
        return 1
    if not diff:
        print("違いはない")
        return 0
    print(_table(["ID", "判定", "変わった列"], [[i, t, ", ".join(f) or "-"] for i, t, f in diff]))
    return 0


def _edit_values(args) -> dict:
    return {f: getattr(args, f, None) for f in ("kind", "title", "body", "parent_id", "state",
                                                  "importance", "rule", "approver")}


def cmd_add(conn, args) -> int:
    try:
        add_requirement(conn, id=args.id, **_edit_values(args))
    except ValueError as e:
        print(e, file=sys.stderr)
        return 1
    print(f"{args.id} を追加した（正本の所在: 本システム）")
    return 0


def cmd_edit(conn, args) -> int:
    try:
        fields = edit_requirement(conn, args.id, **_edit_values(args))
    except ReadOnlyRecord as e:
        print(f"編集できない: {e}", file=sys.stderr)
        return 3
    except (KeyError, ValueError) as e:
        print(e.args[0], file=sys.stderr)
        return 1
    print(f"{args.id}: {', '.join(fields)} を変えた" if fields else f"{args.id}: 変化なし")
    return 0


# ---------------------------------------------------------------- GitHub


def _clients(conn, args) -> list[GitHubClient]:
    """--repo（なければ REQDB_GITHUB_REPO）があればそれだけ、なければ登録済みのリポジトリすべて。"""
    repo = args.repo or os.environ.get("REQDB_GITHUB_REPO")
    if repo:
        return [GitHubClient(repo)]
    names = [r["name"] for r in list_repos(conn)]
    if not names:
        raise GitHubError("リポジトリが登録されていない。reqdb repo add owner/name --default で登録する")
    return [GitHubClient(n) for n in names]


def cmd_issues(conn, args) -> int:
    head = "Issue の同期（試し・GitHub は変えていない）" if args.dry_run else "Issue の同期"
    try:
        for client in _clients(conn, args):
            if args.link_only:
                actions = link_existing_issues(conn, client)
            else:
                actions = sync_issues(conn, client, dry_run=args.dry_run)
            print(f"{head}: {client.repo}")
            if not actions:
                print("  変化なし")
                continue
            print(_table(["ID", "操作", "Issue", "メモ"],
                         [[a.req_id, a.action, f"#{a.number}" if a.number else "-", a.note] for a in actions]))
    except GitHubError as e:
        print(f"GitHub との同期に失敗した: {e}", file=sys.stderr)
        return 4
    return 0


def cmd_prs(conn, args) -> int:
    try:
        for client in _clients(conn, args):
            rows = sync_pulls(conn, client)
            print(f"PR の読み取り: {client.repo}  Closes #N のつながり {len(rows)} 件")
            if rows:
                print(_table(["PR", "状態", "Issue", "要件", "タイトル"],
                             [[f"#{r['pr_number']}", "マージ済み" if r["merged"] else r["state"],
                               f"#{r['issue_number']}", r["req_id"] or "（要件の Issue ではない）", r["title"]]
                              for r in rows]))
    except GitHubError as e:
        print(f"PR の読み取りに失敗した: {e}", file=sys.stderr)
        return 4
    return 0


def cmd_check_prs(conn, args) -> int:
    head = "trace チェック（試し・GitHub には書いていない）" if args.dry_run else "trace チェック"
    failed = False
    try:
        for client in _clients(conn, args):
            results = check_pulls(conn, client, numbers=args.pr, dry_run=args.dry_run, force=args.force)
            print(f"{head}: {client.repo}  open の PR {len(results)} 件")
            for res in results:
                c = res.check
                failed |= c.state == "failure"
                note = "" if args.dry_run else ("（書いた）" if res.posted else "（前回と同じなので書いていない）")
                print(f"\n#{c.number} {c.title}\n  {c.summary}{note}")
                for f in c.findings:
                    print(f"    {dict(ok='成功', warn='警告', fail='失敗')[f.level]}: {f.message}")
                if res.status_error:
                    print(f"  commit status は書けなかった（コメントは書いた）: {res.status_error}")
                if args.show_comment:
                    print("\n" + "\n".join("    " + line for line in c.comment.splitlines()))
    except GitHubError as e:
        print(f"trace チェックに失敗した: {e}", file=sys.stderr)
        return 4
    return 5 if failed and args.strict else 0


def cmd_collect(conn, args) -> int:
    try:
        for client in _clients(conn, args):
            res = collect(conn, client, force=args.force)
            print(f"コードと CI の結果の取り込み: {client.repo}")
            for label, sha, codes, tests in res.scanned:
                print(f"  読んだ: {label} @{sha[:7]}  req: コメント {codes} 件、要件 ID の付いたテスト {tests} 件")
            if res.skipped:
                print(f"  前回と同じコミットなので読まなかった: {', '.join(res.skipped)}")
            for label in res.removed:
                print(f"  消した（今は対象でないブランチ）: {label}")
            for label, sha, n, failed in res.imported:
                print(f"  テスト結果を取り込んだ: {label} @{sha[:7]}  {n} 件（失敗 {failed}）")
            if res.empty:
                print(f"  テストが0件だった（取り込むものがない）: {', '.join(res.empty)}")
            for note in res.notes:
                print(f"  注意: {note}")
    except GitHubError as e:
        print(f"取り込みに失敗した: {e}", file=sys.stderr)
        return 4
    except subprocess.CalledProcessError as e:
        print(f"git に失敗した: {' '.join(map(str, e.cmd[:3]))} … {(e.stderr or b'').decode(errors='replace')[:300]}",
              file=sys.stderr)
        return 4
    return 0


def cmd_repo(conn, args) -> int:
    if args.action != "list" and not args.name:
        print(f"reqdb repo {args.action} owner/name のようにリポジトリを指定する", file=sys.stderr)
        return 1
    try:
        if args.action == "add":
            add_repo(conn, args.name, default=args.default)
            print(f"{args.name} を登録した" + ("（既定のリポジトリ）" if args.default else ""))
        elif args.action == "default":
            add_repo(conn, args.name, default=True)
            print(f"{args.name} を既定のリポジトリにした")
        elif args.action == "remove":
            remove_repo(conn, args.name)
            print(f"{args.name} の登録を外した（GitHub の Issue はそのまま）")
    except RepoError as e:
        print(e, file=sys.stderr)
        return 1
    rows = list_repos(conn)
    if not rows:
        print("登録されたリポジトリはない")
        return 0
    print(_table(["リポジトリ", "既定", "割り当てた要件", "登録日時"],
                 [[r["name"], "既定" if r["is_default"] else "", r["n_assigned"], r["added_at"]] for r in rows]))
    print("\n割り当てのない要件は既定のリポジトリに Issue を置く。親要件（子要件を持つ要件）には置かない。")
    return 0


def cmd_assign(conn, args) -> int:
    if bool(args.repo) == bool(args.none):
        print("リポジトリ（owner/name）か --none のどちらかを指定する", file=sys.stderr)
        return 1
    try:
        assign(conn, args.id, None if args.none else args.repo)
    except RepoError as e:
        print(e, file=sys.stderr)
        return 1
    if args.none:
        d = default_repo(conn)
        print(f"{args.id}: 割り当てを外した（既定のリポジトリ {d or '（なし）'} に置く）")
    else:
        print(f"{args.id} → {args.repo}")
    old = conn.execute("SELECT repo, number, state FROM issue_links WHERE req_id = ? AND repo != ?",
                       (args.id, args.repo or default_repo(conn) or "")).fetchall()
    for o in old:
        if o["state"] == "open":
            print(f"  注意: {o['repo']} に開いた Issue #{o['number']} がある。次の同期で新しいリポジトリに"
                  " Issue を作るので、古いほうは手で閉じる")
    return 0


def cmd_trace(conn, args) -> int:
    rows = trace_rows(conn)
    tests = latest_test_status(conn)
    sus = suspects_by_req(conn)
    written = test_refs_by_req(conn)
    table = []
    gaps = {"承認済みなのに Issue がない": [], "Issue があるのに PR がない": [],
            "Issue が閉じているのにマージ済みの PR がない": [],
            "承認済みなのにテストがない": [], "テストを書いたが結果がない（未実行）": [],
            "テストが失敗している": [],
            "廃止されたのにテストが残っている": [], "要再確認": []}
    gaps["リポジトリが決まっていない"] = []
    for t in rows:
        r, issue, prs = t["req"], t["issue"], t["prs"]
        state = r["state"] + ("（消失）" if r["missing_from_source"] else "")
        if t["parent"]:  # 親要件は Issue・PR・テストを持たない（子要件の行を見る）
            table.append([t["need_id"] or "-", r["parent_id"] or "-", r["id"], state,
                          "（子要件: " + ", ".join(t["children"]) + "）", "-", "-", "-"])
            continue
        if r["state"] == "承認済み" and not r["missing_from_source"] and not t["repo"] and not issue:
            gaps["リポジトリが決まっていない"].append(r["id"])
        pr_text = ", ".join(f"#{p['pr_number']}" + ("✓" if p["merged"] else "") for p in prs) or "-"
        table.append([t["need_id"] or "-", r["parent_id"] or "-", r["id"], state,
                      (t["repo"] or "未定").split("/")[-1],
                      f"#{issue['number']} {issue['state']}" if issue else "-", pr_text,
                      status_text(tests.get(r["id"]))])
        t_status = tests.get(r["id"])
        if r["state"] == "承認済み" and not t_status:
            key = "テストを書いたが結果がない（未実行）" if r["id"] in written else "承認済みなのにテストがない"
            gaps[key].append(r["id"])
        if t_status and t_status["failed"]:
            gaps["テストが失敗している"].append(r["id"])
        if r["state"] == "廃止" and t_status:
            gaps["廃止されたのにテストが残っている"].append(r["id"])
        if r["id"] in sus:
            gaps["要再確認"].append(f"{r['id']}（" + ", ".join(
                f"{s['kind_label']} {s['ref']}" for s in sus[r["id"]]) + "）")
        if r["state"] == "承認済み" and not issue and t["repo"]:
            gaps["承認済みなのに Issue がない"].append(r["id"])
        if issue and issue["state"] == "open" and not prs:
            gaps["Issue があるのに PR がない"].append(r["id"])
        if (r["state"] == "承認済み" and not r["missing_from_source"] and issue
                and issue["state"] != "open" and not any(p["merged"] for p in prs)):
            gaps["Issue が閉じているのにマージ済みの PR がない"].append(r["id"])
    print(_table(["要望", "要求/親", "要件", "状態", "リポジトリ", "Issue", "PR（✓=マージ済み）", "テスト（成功/数）"],
                 table))
    for name, ids in gaps.items():
        if ids:
            print(f"\n{name}: {', '.join(ids)}")
    return 0


def _label(repo: str | None, label: str) -> str:
    """リポジトリが複数あると、ブランチ名（main など）が重なる。--repo があれば名前を前に付ける。"""
    return f"{repo.split('/')[-1]}:{label}" if repo else label


def cmd_tests(conn, args) -> int:
    try:
        res = import_junit(conn, args.file, commit_sha=args.commit or "",
                           label=_label(args.repo, args.label or ""))
    except TestImportRejected as e:
        print(f"取り込みを中止した: {e}", file=sys.stderr)
        return 2
    total = len(res.cases)
    failed = sum(c.outcome in ("失敗", "エラー") for c in res.cases)
    print(f"テスト結果 #{res.run_id}: {res.file_name}  {total} 件（失敗 {failed}）"
          f"  要件に紐づかないテスト {len(res.untagged)} 件")
    by_req = res.by_requirement()
    if by_req:
        print()
        print(_table(["要件", "成功/数", "テスト"],
                     [[rid, f"{sum(c.outcome == '成功' for c in cs)}/{len(cs)}",
                       ", ".join(f"{c.test_id.split('::')[-1]}({c.outcome})" for c in cs)]
                      for rid, cs in by_req.items()]))
    if res.warnings:
        print("\n警告:")
        for w in res.warnings:
            print(f"  - {w}")
    return 0


def cmd_code_scan(conn, args) -> int:
    try:
        found = scan_code(conn, args.dir, label=_label(args.repo, args.label), commit_sha=args.commit or "")
    except FileNotFoundError as e:
        print(e, file=sys.stderr)
        return 1
    codes = [f for f in found if f["kind"] == "code"]
    tests = [f for f in found if f["kind"] == "test"]
    print(f"コード中の `req:` コメント: {len(codes)} 件、要件 ID の付いたテスト: {len(tests)} 件"
          f"（{_label(args.repo, args.label)}）")
    if codes:
        print(_table(["要件", "場所", "行"], [[f["req_id"], f"{f['path']}:{f['line']}", f["text"]] for f in codes]))
    if tests:
        print(_table(["要件", "場所", "テスト"], [[f["req_id"], f"{f['path']}:{f['line']}", f["test_name"]]
                                               for f in tests]))
    return 0


def cmd_suspects(conn, args) -> int:
    sus = find_suspects(conn)
    if not sus:
        print("要再確認のつながりはない")
        return 0
    print(_table(["要件", "種類", "参照", "理由", "基準の版→今"],
                 [[s["req_id"], s["kind_label"], s["ref"], "・".join(s["reasons"]),
                   f"{s['baseline_version']} → {s['current_version']}"] for s in sus]))
    for rid in dict.fromkeys(s["req_id"] for s in sus):
        diff = next(s["diff"] for s in sus if s["req_id"] == rid)
        if diff:
            print(f"\n{rid} の変わった中身:")
            for d in diff:
                print(f"  {d['column']}: {d['before'] or '-'} → {d['after'] or '-'}")
    print("\n見直したら: uv run python -m reqdb review <要件> [--kind pr|test|code] [--ref <参照>] --note \"...\"")
    return 0


def cmd_review(conn, args) -> int:
    try:
        done = review(conn, args.id, kind=args.kind, ref=args.ref, note=args.note or "")
    except KeyError as e:
        print(e.args[0], file=sys.stderr)
        return 1
    if not done:
        print(f"{args.id}: 確認済みにする要再確認のつながりはない")
        return 1
    for s in done:
        print(f"確認済み: {s['req_id']} → {s['kind_label']} {s['ref']}（基準を版 {s['current_version']} に進めた）")
    return 0


def cmd_serve(conn, args) -> int:
    from .web import serve  # Flask は画面を出すときだけ読み込む

    conn.close()
    return serve(args.db)


# ---------------------------------------------------------------- 引数


def _add_field_options(p: argparse.ArgumentParser, required: bool) -> None:
    p.add_argument("--kind", required=required, help="要望 / 要求 / 機能要件 / 非機能要件 / データ要件")
    p.add_argument("--title", required=required)
    p.add_argument("--body", required=required)
    p.add_argument("--parent", dest="parent_id")
    p.add_argument("--state", help="下書き / レビュー中 / 承認済み / 廃止")
    p.add_argument("--importance", help="高 / 中 / 低")
    p.add_argument("--rule", help="根拠ルール")
    p.add_argument("--approver")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="reqdb", description="要望・要求・要件の要求管理DB")
    p.add_argument("--db", help="DB ファイル（既定は環境変数 REQDB_PATH か data/requirements.db）")
    sub = p.add_subparsers(dest="command", required=True)

    s = sub.add_parser("import", help="正本の Excel を取り込む")
    s.add_argument("file")
    s.add_argument("--origin", default=ORIGIN_CHATGPT, choices=[ORIGIN_CHATGPT],
                   help="正本の所在（今は chatgpt だけ）")
    s.add_argument("--dry-run", action="store_true", help="差分を見るだけで DB に書かない")
    s.set_defaults(func=cmd_import)

    s = sub.add_parser("list", help="一覧")
    s.add_argument("--layer", choices=["要望", "要求", "要件"])
    s.add_argument("--origin", choices=[ORIGIN_CHATGPT, ORIGIN_INTERNAL])
    s.add_argument("--state")
    s.set_defaults(func=cmd_list)

    s = sub.add_parser("show", help="1件の詳細と履歴")
    s.add_argument("id")
    s.set_defaults(func=cmd_show)

    s = sub.add_parser("imports", help="取り込みの履歴")
    s.set_defaults(func=cmd_imports)

    s = sub.add_parser("diff", help="2つの取り込みを比べる")
    s.add_argument("a", type=int)
    s.add_argument("b", type=int)
    s.set_defaults(func=cmd_diff)

    s = sub.add_parser("add", help="本システムが正本の行を追加する")
    s.add_argument("id")
    _add_field_options(s, required=True)
    s.set_defaults(func=cmd_add)

    s = sub.add_parser("edit", help="本システムが正本の行を編集する（ChatGPT が正本の行は不可）")
    s.add_argument("id")
    _add_field_options(s, required=False)
    s.set_defaults(func=cmd_edit)

    repo_help = "GitHub のリポジトリ owner/name（既定は環境変数 REQDB_GITHUB_REPO）"
    s = sub.add_parser("issues", help="承認済みの要件を GitHub Issue に同期する")
    s.add_argument("--repo", help=repo_help)
    s.add_argument("--dry-run", action="store_true", help="何をするかだけ見る")
    s.add_argument("--link-only", action="store_true",
                   help="GitHub を変えずに、既存の Issue を対応付けるだけ（DB を作り直したとき）")
    s.set_defaults(func=cmd_issues)

    s = sub.add_parser("prs", help="PR の Closes #N を読んで要件とつなぐ")
    s.add_argument("--repo", help=repo_help)
    s.set_defaults(func=cmd_prs)

    s = sub.add_parser("trace", help="要望→要求→要件→リポジトリ→Issue→PR のつながり")
    s.set_defaults(func=cmd_trace)

    s = sub.add_parser("check-prs", help="open の PR の trace チェック（要件への紐付け）。結果を PR に書く")
    s.add_argument("--repo", help=repo_help)
    s.add_argument("--pr", type=int, action="append", help="この PR だけ（何度でも指定できる）")
    s.add_argument("--dry-run", action="store_true", help="判定だけ見る（GitHub に書かない）")
    s.add_argument("--force", action="store_true", help="前回と同じ結果でも書き直す")
    s.add_argument("--show-comment", action="store_true", help="PR に書くコメントも出す")
    s.add_argument("--strict", action="store_true", help="失敗の PR があれば終了コード 5 にする")
    s.set_defaults(func=cmd_check_prs)

    s = sub.add_parser("collect", help="main と open の PR のコードを読み、CI のテスト結果を取り込む")
    s.add_argument("--repo", help=repo_help)
    s.add_argument("--force", action="store_true", help="前回と同じコミットでも読み直す")
    s.set_defaults(func=cmd_collect)

    s = sub.add_parser("repo", help="管理対象のリポジトリを登録する・一覧する")
    s.add_argument("action", nargs="?", default="list", choices=["list", "add", "default", "remove"])
    s.add_argument("name", nargs="?", help="owner/name")
    s.add_argument("--default", action="store_true", help="既定のリポジトリにする（割り当てのない要件の行き先）")
    s.set_defaults(func=cmd_repo)

    s = sub.add_parser("assign", help="要件にリポジトリを割り当てる（親要件には付けない）")
    s.add_argument("id")
    s.add_argument("repo", nargs="?", help="owner/name（登録済みのもの）")
    s.add_argument("--none", action="store_true", help="割り当てを外し、既定のリポジトリに戻す")
    s.set_defaults(func=cmd_assign)

    s = sub.add_parser("tests", help="テスト結果（JUnit XML）を取り込んで要件とつなぐ")
    s.add_argument("file")
    s.add_argument("--commit", help="テストを走らせたコミット")
    s.add_argument("--label", help="ブランチ名など、実行の見分けに使う名前")
    s.add_argument("--repo", help="テストを走らせたリポジトリ（ラベルの前に名前を付ける）")
    s.set_defaults(func=cmd_tests)

    s = sub.add_parser("code-scan", help="コード中の `req: <ID>` コメントと、要件 ID の付いたテストを探して記録する")
    s.add_argument("dir")
    s.add_argument("--label", required=True, help="ブランチ名など。同じラベルの前回分は置き換える")
    s.add_argument("--commit")
    s.add_argument("--repo", help="読んだリポジトリ（ラベルの前に名前を付ける）")
    s.set_defaults(func=cmd_code_scan)

    s = sub.add_parser("suspects", help="要再確認のつながりを出す")
    s.set_defaults(func=cmd_suspects)

    s = sub.add_parser("review", help="要再確認のつながりを見直して確認済みにする")
    s.add_argument("id")
    s.add_argument("--kind", choices=["pr", "test", "code"])
    s.add_argument("--ref", help="参照（例 inquiry-triage-poc#15、テスト ID、ラベル:パス）。末尾一致でよい")
    s.add_argument("--note", help="何を見直したか")
    s.set_defaults(func=cmd_review)

    s = sub.add_parser("serve", help="閲覧専用の画面を出す（portreg exec 経由で起動する）")
    s.set_defaults(func=cmd_serve)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    conn = connect(args.db)
    try:
        return args.func(conn, args)
    finally:
        conn.close()


