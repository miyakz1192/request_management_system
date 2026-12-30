"""PR の trace チェック（提案書 4.2・4.3）。

PR が要件に紐付いているかを判定し、結果を PR のコメントと commit status（`reqdb/trace`）で返す。
提案書は GitHub App が PR を開いたときに実行する形だが、PoC は Webhook を使わず、
`reqdb check-prs` を実行したときに open の PR をまとめて判定する。

判定（4.2 の表）:
  - PR が承認済みの要件に紐付く                → 成功
  - 紐付く要件が下書き・レビュー中               → 警告（未承認の要件を実装している）
  - 紐付く要件が要再確認                         → 警告
  - 紐付けがなく、ラベル `trace:none` と理由区分がある → 成功（理由を記録）
  - 紐付けもラベルもない                         → 失敗
  - 重要度「高」の要件に紐付くコードを、その要件に紐付かない PR が変更している → 失敗
  PoC で足した判定（4.2 にはない）:
  - 紐付く要件が廃止・消失                       → 警告
  - 紐付く要件が親要件（子要件に分けたもの）     → 警告（子要件の Issue を指すように直す）

紐付け方: PR のタイトルか本文の `Closes #N`（N はそのリポジトリの要件の Issue）、
または本文の `req: <要件 ID>`（Issue を閉じない PR のため）。
警告は失敗にしない。commit status には警告の状態がないので「成功」とし、説明とコメントに警告を書く。
"""

from __future__ import annotations

import datetime as dt
import json
import re
import sqlite3
from dataclasses import dataclass, field

from .github_sync import closing_issue_numbers
from .github_sync import ensure_schema as ensure_github_schema
from .model import APPROVED, RETIRED
from .repos import default_repo, labels_of_repo, placement
from .suspects import CODE_REF_RE, suspects_by_req
from .suspects import ensure_schema as ensure_suspect_schema
from .test_results import latest_test_status

SCHEMA = """
-- PR ごとの最新の判定。trace:none の理由もここに残る（6.5 の trace:none 率の元になる）。
CREATE TABLE IF NOT EXISTS trace_checks (
    repo        TEXT NOT NULL,
    pr_number   INTEGER NOT NULL,
    head_sha    TEXT NOT NULL,
    state       TEXT NOT NULL CHECK (state IN ('success', 'failure')),
    summary     TEXT NOT NULL,
    req_ids     TEXT NOT NULL DEFAULT '',   -- 紐付いた要件（カンマ区切り）
    none_reason TEXT NOT NULL DEFAULT '',   -- trace:none の理由区分
    comment     TEXT NOT NULL DEFAULT '',
    checked_at  TEXT NOT NULL,
    PRIMARY KEY (repo, pr_number)
);
"""

LABEL_NONE = "trace:none"
NONE_REASONS = ["リファクタリング", "依存更新", "ビルド・CI", "ドキュメント"]
REASON_RE = re.compile(r"理由\s*[:：]\s*(" + "|".join(re.escape(r) for r in NONE_REASONS) + ")")
STATUS_CONTEXT = "reqdb/trace"
MARKER = "<!-- reqdb:trace -->"
HIGH = "高"
ICON = {"ok": "✅", "warn": "⚠️", "fail": "❌"}


@dataclass
class Finding:
    level: str  # ok / warn / fail
    message: str


@dataclass
class PrCheck:
    repo: str
    number: int
    title: str
    head_sha: str
    findings: list[Finding] = field(default_factory=list)
    linked: list[dict] = field(default_factory=list)
    none_reason: str = ""
    comment: str = ""

    @property
    def state(self) -> str:
        return "failure" if any(f.level == "fail" for f in self.findings) else "success"

    @property
    def summary(self) -> str:
        fails = sum(f.level == "fail" for f in self.findings)
        warns = sum(f.level == "warn" for f in self.findings)
        if fails:
            return f"失敗 {fails} 件" + (f"、警告 {warns} 件" if warns else "")
        if warns:
            return f"成功（警告 {warns} 件）"
        if self.none_reason:
            return f"成功（trace:none・{self.none_reason}）"
        return "成功（" + ", ".join(r["id"] for r in self.linked) + "）"


# 画面に出すために後から足した列（段階7の DB にはない）。
EXTRA_COLUMNS = {
    "title": "TEXT NOT NULL DEFAULT ''",
    "url": "TEXT NOT NULL DEFAULT ''",
    "pr_state": "TEXT NOT NULL DEFAULT 'open'",   # open / merged / closed
    "findings": "TEXT NOT NULL DEFAULT '[]'",     # [[level, message], ...]
}


def ensure_schema(conn: sqlite3.Connection) -> None:
    ensure_github_schema(conn)
    ensure_suspect_schema(conn)
    conn.executescript(SCHEMA)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(trace_checks)")}
    missing = [(c, d) for c, d in EXTRA_COLUMNS.items() if c not in cols]
    if missing:
        with conn:
            for c, d in missing:
                conn.execute(f"ALTER TABLE trace_checks ADD COLUMN {c} {d}")


def _now() -> str:
    return dt.datetime.now().isoformat(timespec="seconds")


def _refs(conn, table: str, repo: str) -> list[dict]:
    is_default = default_repo(conn) == repo
    cols = "path, req_id, label" + (", test_name" if table == "test_refs" else "")
    return [dict(r) for r in conn.execute(f"SELECT DISTINCT {cols} FROM {table}")
            if labels_of_repo(r["label"], repo, is_default)]


def linked_requirements(conn, repo: str, pr: dict) -> list[dict]:
    """PR が紐付く要件。`Closes #N`（このリポジトリの要件の Issue）と、本文の `req: <ID>`。"""
    text = f"{pr.get('title') or ''}\n{pr.get('body') or ''}"
    ids: list[str] = []
    for n in closing_issue_numbers(text):
        row = conn.execute("SELECT req_id FROM issue_links WHERE repo = ? AND number = ?",
                           (repo, n)).fetchone()
        if row:
            ids.append(row["req_id"])
    ids += CODE_REF_RE.findall(pr.get("body") or "")
    out = []
    for rid in dict.fromkeys(ids):
        r = conn.execute("SELECT * FROM requirements WHERE id = ?", (rid,)).fetchone()
        if r is not None:
            out.append(dict(r))
    return out


def evaluate(conn: sqlite3.Connection, repo: str, pr: dict, files: list[str]) -> PrCheck:
    """PR 1つを判定する。DB にも GitHub にも書かない。"""
    ensure_schema(conn)
    check = PrCheck(repo, pr["number"], pr.get("title") or "", pr["head"]["sha"])
    check.linked = linked_requirements(conn, repo, pr)
    place = placement(conn)
    sus = suspects_by_req(conn)
    labels = {lb["name"] if isinstance(lb, dict) else lb for lb in pr.get("labels") or []}
    linked_ids = {r["id"] for r in check.linked}

    for r in check.linked:
        name = f"{r['id']} {r['title']}"
        if r["layer"] != "要件":
            check.findings.append(Finding("warn", f"{name} は{r['layer']}。要件の Issue を指す"))
        elif r["state"] == RETIRED or r["missing_from_source"]:
            check.findings.append(Finding("warn", f"{name} は廃止された要件"))
        elif r["state"] != APPROVED:
            check.findings.append(Finding("warn", f"{name} はまだ承認されていない（{r['state']}）。未承認の要件を実装している"))
        elif place.get(r["id"], {}).get("parent"):
            kids = ", ".join(place[r["id"]]["children"])
            check.findings.append(Finding("warn", f"{name} は子要件（{kids}）に分けた親要件。子要件の Issue を指す"))
        else:
            check.findings.append(Finding("ok", f"{name}（承認済み・版 {r['version']}）"))
        if r["id"] in sus:
            refs = ", ".join(f"{s['kind_label']} {s['ref']}" for s in sus[r["id"]])
            check.findings.append(Finding("warn", f"{r['id']} は要再確認（{refs}）。要件の中身が変わった"))

    if not check.linked:
        if LABEL_NONE in labels:
            m = REASON_RE.search(pr.get("body") or "")
            if m:
                check.none_reason = m.group(1)
                check.findings.append(Finding("ok", f"要件に関係しない変更（trace:none・{m.group(1)}）"))
            else:
                check.findings.append(Finding(
                    "fail", f"ラベル trace:none はあるが、本文に理由区分がない（理由: {'／'.join(NONE_REASONS)}）"))
        else:
            check.findings.append(Finding(
                "fail", "要件に紐付いていない。本文に Closes #<要件の Issue> か req: <要件 ID> を書く"
                        "（要件に関係しない変更ならラベル trace:none と理由）"))

    # 重要度「高」の要件に紐付くコードを、その要件に紐付かない PR が変更している。
    changed = set(files)
    reqs = {r["id"]: r for r in conn.execute("SELECT id, title, importance FROM requirements")}
    touched: dict[str, set[str]] = {}
    for ref in _refs(conn, "code_refs", repo):
        if ref["path"] in changed and ref["req_id"] not in linked_ids:
            touched.setdefault(ref["req_id"], set()).add(ref["path"])
    for rid, paths in sorted(touched.items()):
        r = reqs.get(rid)
        if r is not None and r["importance"] == HIGH:
            check.findings.append(Finding(
                "fail", f"重要度「高」の {rid} {r['title']} に紐付くコード（{', '.join(sorted(paths))}）を変更している。"
                        "要件オーナーのレビューを受ける"))
    check.comment = _comment(check, touched, reqs, _affected_tests(conn, repo, linked_ids | set(touched), changed))
    return check


def _affected_tests(conn, repo: str, req_ids: set[str], changed: set[str]) -> list[dict]:
    """影響を受ける可能性があるテスト: 紐付いた要件と、変更したコードの要件のテスト、変更したテストのファイル。"""
    out = {}
    for t in _refs(conn, "test_refs", repo):
        if t["req_id"] in req_ids or t["path"] in changed:
            out[(t["path"], t["test_name"], t["req_id"])] = {"name": f"{t['path']}::{t['test_name']}", **t}
    # 取り込んだテスト結果（JUnit XML）にあるテスト。コードを読んでいない要件のテストもここで拾う。
    for rid, st in latest_test_status(conn).items():
        if rid in req_ids:
            for test_id, outcome in st["tests"]:
                out.setdefault(("~", test_id, rid), {"name": test_id, "req_id": rid, "note": f"（最新の結果: {outcome}）"})
    return [out[k] for k in sorted(out)]


def _comment(check: PrCheck, touched: dict[str, set[str]], reqs: dict, tests: list[dict]) -> str:
    head = {"success": "✅ 成功", "failure": "❌ 失敗"}[check.state]
    lines = [MARKER, f"### trace チェック: {head}", ""]
    lines += [f"- {ICON[f.level]} {f.message}" for f in check.findings]
    if check.linked:
        lines += ["", "#### 紐付いた要件", "", "| 要件 | 表題 | 版 | 状態 | 重要度 |", "|---|---|---|---|---|"]
        for r in check.linked:
            lines.append(f"| `{r['id']}` | {r['title']} | {r['version']} | {r['state']} | {r['importance'] or '-'} |")
        for r in check.linked:
            body = (r["body"] or "").replace("\n", " ")
            lines.append(f"\n> **{r['id']}**: {body}")
    if touched:
        lines += ["", "#### 別の要件に紐付くファイルの変更", ""]
        for rid, paths in sorted(touched.items()):
            r = reqs.get(rid)
            mark = "（重要度 高）" if r is not None and r["importance"] == HIGH else ""
            lines += [f"- `{p}` → `{rid}` {r['title'] if r is not None else ''}{mark}" for p in sorted(paths)]
    if tests:
        lines += ["", "#### 影響を受ける可能性があるテスト", ""]
        lines += [f"- `{t['name']}` → `{t['req_id']}`{t.get('note', '')}" for t in tests]
    lines += ["", "---",
              "要求管理DB（reqdb）の `check-prs` が書いています。PR を直したら、次の実行で書き直します。",
              f"紐付け方: 本文に `Closes #<要件の Issue>`。Issue を閉じない PR は `req: <要件 ID>`。"
              f"要件に関係しない変更は、ラベル `{LABEL_NONE}` と本文に `理由: {NONE_REASONS[0]}`"
              f"（{'／'.join(NONE_REASONS[1:])}）。"]
    return "\n".join(lines)


# ---------------------------------------------------------------- 実行


@dataclass
class CheckResult:
    check: PrCheck
    posted: bool  # GitHub に書いたか（変化がなければ書かない）
    status_error: str = ""


def check_pulls(conn: sqlite3.Connection, client, numbers: list[int] | None = None,
                dry_run: bool = False, force: bool = False) -> list[CheckResult]:
    """open の PR を判定し、PR のコメントと commit status に書く。

    前回と同じコミット・同じ結果なら書かない（--force で書き直す）。コメントは1つを書き直して使う。
    commit status を書く権限がトークンにないときは、コメントだけ書いて status_error に理由を返す。
    その PR は次の実行で status をもう一度試す。
    """
    ensure_schema(conn)
    repo = client.repo
    results = []
    for pr in client.pulls():
        if numbers and pr["number"] not in numbers:
            continue
        if pr["state"] != "open":
            # 判定したことのある PR がマージ・クローズされたら、その状態だけ写す（trace:none 率の母数になる）。
            if not dry_run:
                with conn:
                    conn.execute("UPDATE trace_checks SET pr_state = ?, title = COALESCE(NULLIF(title, ''), ?),"
                                 " url = COALESCE(NULLIF(url, ''), ?) WHERE repo = ? AND pr_number = ?",
                                 ("merged" if pr.get("merged_at") else "closed", pr.get("title") or "",
                                  pr.get("html_url") or "", repo, pr["number"]))
            continue
        check = evaluate(conn, repo, pr, client.pull_files(pr["number"]))
        last = conn.execute("SELECT head_sha, comment, state FROM trace_checks WHERE repo = ? AND pr_number = ?",
                            (repo, pr["number"])).fetchone()
        same = last is not None and (last["head_sha"], last["comment"], last["state"]) == (
            check.head_sha, check.comment, check.state)
        res = CheckResult(check, posted=False)
        results.append(res)
        if dry_run:
            continue
        meta = (pr.get("title") or "", pr.get("html_url") or "",
                json.dumps([[f.level, f.message] for f in check.findings], ensure_ascii=False))
        if same and not force:
            with conn:  # GitHub には書かないが、画面に出す中身は今の判定にそろえる
                conn.execute("UPDATE trace_checks SET title = ?, url = ?, findings = ?, pr_state = 'open'"
                             " WHERE repo = ? AND pr_number = ?", (*meta, repo, pr["number"]))
            continue
        mine = [c for c in client.issue_comments(pr["number"]) if MARKER in (c.get("body") or "")]
        if mine:
            if mine[0]["body"] != check.comment:
                client.update_comment(mine[0]["id"], check.comment)
        else:
            client.add_comment(pr["number"], check.comment)
        try:
            client.create_status(check.head_sha, check.state, f"{check.summary}", STATUS_CONTEXT)
        except Exception as e:  # 権限がない（fine-grained トークンの Commit statuses）など
            res.status_error = str(e)[:200]
        res.posted = True
        with conn:
            conn.execute(
                "INSERT INTO trace_checks (repo, pr_number, head_sha, state, summary, req_ids, none_reason,"
                " comment, checked_at, title, url, findings, pr_state)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'open')"
                " ON CONFLICT (repo, pr_number) DO UPDATE SET head_sha = excluded.head_sha,"
                " state = excluded.state, summary = excluded.summary, req_ids = excluded.req_ids,"
                " none_reason = excluded.none_reason, comment = excluded.comment, checked_at = excluded.checked_at,"
                " title = excluded.title, url = excluded.url, findings = excluded.findings, pr_state = 'open'",
                # status を書けなかったときはコミットを空で残し、次の実行で status をもう一度試す
                # （コメントは中身が同じなら書き直さない）。
                (repo, pr["number"], "" if res.status_error else check.head_sha, check.state, check.summary,
                 ",".join(r["id"] for r in check.linked), check.none_reason, check.comment, _now(), *meta))
    return results


# ---------------------------------------------------------------- 画面


def checks_list(conn: sqlite3.Connection) -> list[dict]:
    """判定した PR の一覧（open を先に、新しい順）。"""
    ensure_schema(conn)
    out = []
    for r in conn.execute("SELECT * FROM trace_checks ORDER BY pr_state != 'open', checked_at DESC, pr_number DESC"):
        d = dict(r)
        d["findings"] = json.loads(d["findings"] or "[]")
        d["req_list"] = [x for x in d["req_ids"].split(",") if x]
        out.append(d)
    return out


def none_rate(checks: list[dict]) -> dict:
    """trace:none 率（提案書 6.5）: マージされた PR のうち trace:none の割合と、理由の内訳。

    まだマージされていない PR も、参考として同じ数え方で出す。
    """
    def rate(rows):
        none = [r for r in rows if r["none_reason"]]
        reasons = {k: sum(r["none_reason"] == k for r in none) for k in NONE_REASONS}
        return {"total": len(rows), "none": len(none),
                "pct": round(100 * len(none) / len(rows)) if rows else None,
                "reasons": {k: v for k, v in reasons.items() if v}}

    return {"merged": rate([r for r in checks if r["pr_state"] == "merged"]),
            "open": rate([r for r in checks if r["pr_state"] == "open"])}


def checks_by_pr(conn: sqlite3.Connection) -> dict[tuple[str, int], dict]:
    ensure_schema(conn)
    return {(r["repo"], r["pr_number"]): {"state": r["state"], "summary": r["summary"]}
            for r in conn.execute("SELECT repo, pr_number, state, summary FROM trace_checks")}
