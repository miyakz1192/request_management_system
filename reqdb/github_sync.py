"""要求管理DB と GitHub をつなぐ（段階2）。

- Issue の同期: 承認済みの要件1件につき Issue を1つ作り、ラベル `req:<ID>` を付ける。
  要件の中身が変われば Issue を書き直して変更点をコメントし、廃止されたら閉じる。
  Issue のタイトルと本文は DB から作るので、GitHub 側で直しても次の同期で戻る。
- PR の読み取り: PR のタイトルと本文の `Closes #N` から、PR → Issue → 要件 をたどる。

複数リポジトリ（段階6）: 同期はリポジトリごとに行う。Issue を置くのは、その要件に割り当てた
リポジトリ（なければ既定のリポジトリ）だけ。子要件を持つ親要件には Issue を置かない。
"""

from __future__ import annotations

import datetime as dt
import json
import re
import sqlite3
from dataclasses import dataclass

from .model import APPROVED, CONTENT_FIELDS, COLUMN_OF, ORIGIN_LABEL, RETIRED
from .repos import placement

REQ_LABEL_PREFIX = "req:"
LABEL_REQ = "要件"
LABEL_RETIRED = "要件廃止"
LABEL_COLOR = {LABEL_REQ: "1d76db", LABEL_RETIRED: "b60205"}
REQ_ID_LABEL_COLOR = "c5def5"

SCHEMA = """
-- 要件と Issue の対応。同期したときの版とハッシュを持ち、次の同期で変化を見つける。
CREATE TABLE IF NOT EXISTS issue_links (
    repo             TEXT NOT NULL,
    req_id           TEXT NOT NULL REFERENCES requirements(id),
    number           INTEGER NOT NULL,
    url              TEXT NOT NULL,
    state            TEXT NOT NULL,
    state_reason     TEXT NOT NULL DEFAULT '',  -- GitHub の閉じた理由（completed / not_planned など）
    synced_version   INTEGER NOT NULL,
    synced_hash      TEXT NOT NULL,
    synced_change_id INTEGER NOT NULL DEFAULT 0,
    synced_at        TEXT NOT NULL,
    PRIMARY KEY (repo, req_id)
);

-- PR が閉じる Issue。PR 1つが複数の Issue を閉じることもある。
CREATE TABLE IF NOT EXISTS pr_links (
    repo         TEXT NOT NULL,
    pr_number    INTEGER NOT NULL,
    issue_number INTEGER NOT NULL,
    req_id       TEXT,
    title        TEXT NOT NULL,
    state        TEXT NOT NULL,
    merged       INTEGER NOT NULL,
    head_sha     TEXT NOT NULL,
    url          TEXT NOT NULL,
    updated_at   TEXT NOT NULL,
    synced_at    TEXT NOT NULL,
    PRIMARY KEY (repo, pr_number, issue_number)
);
"""

# GitHub が Issue を自動で閉じるキーワードと同じもの。
CLOSES_RE = re.compile(r"\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\s*:?\s+#(\d+)\b", re.I)


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    from .repos import ensure_schema as ensure_repo_schema

    ensure_repo_schema(conn)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(issue_links)")}
    if "state_reason" not in cols:  # 段階5までに作った DB には列がない
        conn.execute("ALTER TABLE issue_links ADD COLUMN state_reason TEXT NOT NULL DEFAULT ''")
        conn.commit()


def _now() -> str:
    return dt.datetime.now().isoformat(timespec="seconds")


def req_label(req_id: str) -> str:
    return f"{REQ_LABEL_PREFIX}{req_id}"


# ---------------------------------------------------------------- Issue の中身


def issue_title(r) -> str:
    return f"[{r['id']}] {r['title']}"


def issue_body(conn: sqlite3.Connection, r) -> str:
    parent = conn.execute("SELECT id, title FROM requirements WHERE id = ?",  # 要求か、親要件
                          (r["parent_id"],)).fetchone()
    lines = [
        r["body"],
        "",
        "| 項目 | 値 |",
        "|---|---|",
        f"| 要件 ID | `{r['id']}` |",
        f"| 種別 | {r['kind']} |",
        f"| 親 | {f'`{parent[0]}` {parent[1]}' if parent else '-'} |",
        f"| 重要度 | {r['importance'] or '-'} |",
        f"| 根拠ルール | {r['rule'] or '-'} |",
        f"| 状態 | {r['state']} |",
        f"| 版 | {r['version']} |",
        f"| 承認 | {r['approved_on'] or '-'} {r['approver']} |",
        f"| 正本の所在 | {ORIGIN_LABEL[r['origin']]} |",
        "",
        "---",
        "この Issue は要求管理DB（reqdb）が作っています。タイトルと本文は次の同期で上書きされます。"
        "要件を直すときは正本を直してください。議論はコメントにどうぞ。",
        "実装する PR には `Closes #<この Issue の番号>` と書いてください。",
    ]
    return "\n".join(lines)


def _change_comment(conn: sqlite3.Connection, r, since_change_id: int) -> str:
    """前回の同期のあとに入った変更を、中身の項目について書き出す。"""
    rows = conn.execute(
        "SELECT before, after FROM changes WHERE req_id = ? AND id > ? AND before IS NOT NULL"
        " ORDER BY id", (r["id"], since_change_id)).fetchall()
    lines = [f"要件 `{r['id']}` が更新されました（版 {r['version']}）。実装とテストを見直してください。", ""]
    first = json.loads(rows[0]["before"]) if rows else {}
    last = json.loads(rows[-1]["after"]) if rows else {}
    for f in CONTENT_FIELDS:
        if first.get(f) != last.get(f):
            lines.append(f"- **{COLUMN_OF[f]}**: {first.get(f) or '-'} → {last.get(f) or '-'}")
    if len(lines) == 2:
        lines.append("- 中身の項目の差分は取れなかった（DB の履歴を確認してください）")
    return "\n".join(lines)


# ---------------------------------------------------------------- Issue の同期


@dataclass
class IssueAction:
    req_id: str
    action: str  # 作成 / 更新 / 閉じる / 開き直す / 取り込み / 注意
    number: int | None
    note: str = ""


def _version_note(old: int, new: int) -> str:
    if old == 0:
        return f"対応付けた Issue を版 {new} で書き直した"
    if old < 0:
        return f"対応付けた Issue の版が読めないので、版 {new} で書き直した"
    return f"版 {old} → {new}" if old != new else f"中身だけ変わった（版 {new} のまま）"


def _last_change_id(conn, req_id: str) -> int:
    return conn.execute("SELECT COALESCE(MAX(id), 0) FROM changes WHERE req_id = ?",
                        (req_id,)).fetchone()[0]


def _save_link(conn, repo, r, issue: dict, state: str | None = None) -> None:
    conn.execute(
        "INSERT INTO issue_links (repo, req_id, number, url, state, state_reason, synced_version,"
        " synced_hash, synced_change_id, synced_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
        " ON CONFLICT (repo, req_id) DO UPDATE SET number = excluded.number, url = excluded.url,"
        " state = excluded.state, state_reason = excluded.state_reason,"
        " synced_version = excluded.synced_version,"
        " synced_hash = excluded.synced_hash, synced_change_id = excluded.synced_change_id,"
        " synced_at = excluded.synced_at",
        (repo, r["id"], issue["number"], issue["html_url"], state or issue["state"],
         issue.get("state_reason") or "", r["version"], r["content_hash"],
         _last_change_id(conn, r["id"]), _now()),
    )


VERSION_RE = re.compile(r"^\| 版 \| (\d+) \|$", re.M)


def _written_version(issue: dict) -> int:
    """Issue 本文の表に書かれた版。読めなければ -1。"""
    m = VERSION_RE.search(issue.get("body") or "")
    return int(m.group(1)) if m else -1


def _adopt(conn, repo, r, issue: dict) -> None:
    """既存の Issue を要件に対応付ける（DB を作り直したとき）。

    Issue に書かれた版が今の版と同じなら「同期済み」とみなし、書き直しも開き直しもしない。
    違えば、書かれた版を同期した版として残し、次の判定で「変わった」と扱わせる。
    synced_change_id を 0 にして、引き継いだ Issue であることを示す（変更履歴からの前後コメントは出せない）。
    """
    written = _written_version(issue)
    same = written == r["version"]
    _save_link(conn, repo, {**dict(r), "version": written if not same else r["version"],
                            "content_hash": r["content_hash"] if same else ""}, issue)
    conn.execute("UPDATE issue_links SET synced_change_id = 0 WHERE repo = ? AND req_id = ?",
                 (repo, r["id"]))


def _label_names(issue: dict) -> set[str]:
    return {lb["name"] if isinstance(lb, dict) else lb for lb in issue.get("labels") or []}


def refresh_issue_states(conn: sqlite3.Connection, client, write: bool = True) -> dict[int, dict]:
    """GitHub から要件の Issue を読み、開閉の状態を DB に写す。番号 → Issue を返す。

    PR のマージで GitHub が Issue を閉じても、読みに行くまで DB は知らない。
    同期の前に読み、閉じた Issue を「開いている」と思い込まないようにする。
    """
    repo = client.repo
    remote = {i["number"]: i for i in client.issues_with_label(LABEL_REQ)}
    if write:
        with conn:
            for row in conn.execute("SELECT req_id, number FROM issue_links WHERE repo = ?",
                                    (repo,)).fetchall():
                i = remote.get(row["number"])
                if i is not None:
                    conn.execute("UPDATE issue_links SET state = ?, state_reason = ?"
                                 " WHERE repo = ? AND req_id = ?",
                                 (i["state"], i.get("state_reason") or "", repo, row["req_id"]))
    return remote


def _register(conn: sqlite3.Connection, repo: str) -> None:
    """同期したリポジトリを管理対象に登録する。既定のリポジトリがまだなければ既定にする。

    段階5までと同じ使い方（--repo か REQDB_GITHUB_REPO で1つだけ指定する）でも動くようにするため。
    """
    from .repos import add_repo, default_repo

    add_repo(conn, repo, default=default_repo(conn) is None)


def link_existing_issues(conn: sqlite3.Connection, client) -> list[IssueAction]:
    """GitHub を変えずに、`req:<ID>` ラベルの既存 Issue を要件に対応付けるだけ行う。

    DB を作り直したときに使う。Issue に書かれた版が今の版と同じなら、次の同期でも触らない。
    """
    ensure_schema(conn)
    repo = client.repo
    _register(conn, repo)
    place = placement(conn)
    actions = []
    linked = {r["req_id"] for r in conn.execute("SELECT req_id FROM issue_links WHERE repo = ?", (repo,))}
    for r in conn.execute("SELECT * FROM requirements WHERE layer = '要件' ORDER BY id").fetchall():
        if r["id"] in linked or place[r["id"]]["parent"] or place[r["id"]]["repo"] != repo:
            continue
        found = client.issues_with_label(req_label(r["id"]))
        if not found:
            continue
        issue = min(found, key=lambda i: i["number"])
        with conn:
            _adopt(conn, repo, r, issue)
        actions.append(IssueAction(r["id"], "取り込み", issue["number"], "対応付けだけ（GitHub は変えていない）"))
    return actions


def sync_issues(conn: sqlite3.Connection, client, dry_run: bool = False) -> list[IssueAction]:
    """要件の状態に合わせて Issue を作る・書き直す・閉じる。"""
    ensure_schema(conn)
    repo = client.repo
    _register(conn, repo)
    actions: list[IssueAction] = []
    links = {row["req_id"]: row for row in
             conn.execute("SELECT * FROM issue_links WHERE repo = ?", (repo,))}
    reqs = conn.execute("SELECT * FROM requirements WHERE layer = '要件' ORDER BY id").fetchall()
    place = placement(conn)
    remote = refresh_issue_states(conn, client, write=not dry_run)
    links = {rid: {**dict(row), **({"state": remote[row["number"]]["state"]}
                                   if row["number"] in remote else {})}
             for rid, row in links.items()}

    if not dry_run:
        have = client.label_names()
        for name, color in LABEL_COLOR.items():
            if name not in have:
                client.create_label(name, color, "要求管理DB の要件")
    else:
        have = set()

    for r in reqs:
        rid = r["id"]
        link = links.get(rid)
        adopted = False
        approved = r["state"] == APPROVED and not r["missing_from_source"]
        retired = r["state"] == RETIRED
        p = place.get(rid, {"parent": False, "repo": None})
        # このリポジトリで扱うのは、ここに Issue を置く要件と、ここに Issue が既にある要件だけ。
        if link is None and (p["parent"] or p["repo"] != repo):
            continue
        if link is not None and not retired and p["parent"]:
            # 子要件に分けた。親要件には Issue を置かないので閉じる（廃止ではないのでラベルは付けない）。
            if link["state"] == "open":
                kids = ", ".join(f"`{c}`" for c in p.get("children", [])) or "子要件"
                number = link["number"]
                actions.append(IssueAction(rid, "閉じる", number, "子要件に分けた"))
                if not dry_run:
                    client.add_comment(number, f"要件 `{rid}` は子要件（{kids}）に分けました。"
                                               "実装は子要件の Issue で進めます。この Issue は閉じます。")
                    issue = client.update_issue(number, state="closed", state_reason="not_planned")
                    with conn:
                        _save_link(conn, repo, r, issue)
            continue
        if link is not None and not retired and p["repo"] != repo:
            if link["state"] == "open":
                actions.append(IssueAction(rid, "注意", link["number"],
                                           f"担当が {p['repo'] or '（未定）'} に変わった。この Issue は手で閉じる"))
            continue

        if link is None and (approved or retired):
            # DB に対応がなくても、GitHub に同じラベルの Issue があれば引き継ぐ（作り直さない）。
            found = [] if dry_run else client.issues_with_label(req_label(rid))
            if found:
                issue = min(found, key=lambda i: i["number"])
                actions.append(IssueAction(rid, "取り込み", issue["number"], "既存の Issue を対応付けた"))
                adopted = True
                remote.setdefault(issue["number"], issue)
                if not dry_run:
                    with conn:
                        _adopt(conn, repo, r, issue)
                    link = dict(conn.execute("SELECT * FROM issue_links WHERE repo = ? AND req_id = ?",
                                             (repo, rid)).fetchone())

        if link is None:
            if approved:
                actions.append(IssueAction(rid, "作成", None, r["title"]))
                if not dry_run:
                    label = req_label(rid)
                    if label not in have:
                        client.create_label(label, REQ_ID_LABEL_COLOR, f"要件 {rid}")
                        have.add(label)
                    issue = client.create_issue(issue_title(r), issue_body(conn, r), [LABEL_REQ, label])
                    with conn:
                        _save_link(conn, repo, r, issue)
                    actions[-1].number = issue["number"]
            continue

        number = link["number"]
        if retired:
            if link["state"] == "open":
                actions.append(IssueAction(rid, "閉じる", number,
                                           "正本から消えた" if r["missing_from_source"] else "廃止"))
                if not dry_run:
                    why = ("正本の書き出しから消えたため、廃止とみなしました。"
                           if r["missing_from_source"] else "正本で廃止されました。")
                    client.add_comment(number, f"要件 `{rid}` は{why}この Issue を閉じます。"
                                               "関係する実装とテストが残っていないか確認してください。")
                    client.add_labels(number, [LABEL_RETIRED])
                    issue = client.update_issue(number, state="closed", state_reason="not_planned",
                                                body=issue_body(conn, r))
                    with conn:
                        _save_link(conn, repo, r, issue)
            continue

        if not approved:
            # 承認が外れた（本システムが正本の行を直してレビュー中に戻った など）。
            if link["state"] == "open" and link["synced_hash"] != r["content_hash"]:
                actions.append(IssueAction(rid, "注意", number, f"状態が{r['state']}。承認されるまで Issue は直さない"))
            continue

        changed = link["synced_hash"] != r["content_hash"] or link["synced_version"] != r["version"]
        closed = link["state"] != "open"
        # 閉じた Issue を開き直すのは、廃止が取り消されたときと、閉じたあとに要件が変わったときだけ。
        # PR のマージなどで閉じ、要件が変わっていなければそのままにする（実装せずに閉じたものは、
        # 画面の抜け「Issue が閉じているのにマージ済みの PR がない」で知らせる）。
        unretired = closed and LABEL_RETIRED in _label_names(remote.get(number, {}))
        reopen = closed and (unretired or changed)
        if not (changed or reopen):
            continue
        if not adopted:  # 引き継いだ Issue は、書き直しまでを「取り込み」1つとして数える
            note = _version_note(link["synced_version"], r["version"]) if changed else ""
            if reopen:
                note = ("廃止の取り消し" if unretired else "閉じたあとに要件が変わった") + (
                    f"（{note}）" if note else "")
            actions.append(IssueAction(rid, "開き直す" if reopen else "更新", number, note))
        if dry_run:
            continue
        if changed and link["synced_change_id"] > 0:
            client.add_comment(number, _change_comment(conn, r, link["synced_change_id"]))
        elif changed and link["synced_version"] > 0:  # 引き継いだ Issue。履歴がないので版だけ書く
            client.add_comment(number, f"要件 `{rid}` が版 {link['synced_version']} から版 {r['version']}"
                                       " に変わりました。実装とテストを見直してください。")
        fields = {"title": issue_title(r), "body": issue_body(conn, r)}
        if reopen:
            fields["state"] = "open"
            client.remove_label(number, LABEL_RETIRED)
        issue = client.update_issue(number, **fields)
        with conn:
            _save_link(conn, repo, r, issue)
    return actions


# ---------------------------------------------------------------- PR の読み取り


def closing_issue_numbers(text: str | None) -> list[int]:
    return sorted({int(n) for n in CLOSES_RE.findall(text or "")})


def sync_pulls(conn: sqlite3.Connection, client) -> list[dict]:
    """PR を読み、`Closes #N` で要件とつなぐ。つないだ行の一覧を返す。"""
    ensure_schema(conn)
    repo = client.repo
    _register(conn, repo)
    by_issue = {row["number"]: row["req_id"] for row in
                conn.execute("SELECT number, req_id FROM issue_links WHERE repo = ?", (repo,))}
    refresh_issue_states(conn, client)  # PR のマージで閉じた Issue を DB に写す
    rows = []
    now = _now()
    with conn:
        conn.execute("DELETE FROM pr_links WHERE repo = ?", (repo,))
        for pr in client.pulls():
            numbers = closing_issue_numbers(f"{pr.get('title') or ''}\n{pr.get('body') or ''}")
            for n in numbers:
                row = {
                    "repo": repo,
                    "pr_number": pr["number"],
                    "issue_number": n,
                    "req_id": by_issue.get(n),
                    "title": pr["title"],
                    "state": pr["state"],
                    "merged": int(bool(pr.get("merged_at"))),
                    "head_sha": pr["head"]["sha"],
                    "url": pr["html_url"],
                    "updated_at": pr["updated_at"],
                    "synced_at": now,
                }
                conn.execute(
                    f"INSERT INTO pr_links ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})",
                    list(row.values()),
                )
                rows.append(row)
    from .suspects import refresh_baselines

    refresh_baselines(conn)
    return rows


# ---------------------------------------------------------------- つながりの一覧


def current_issues(conn: sqlite3.Connection, place: dict | None = None) -> dict[str, dict]:
    """要件 → 今の Issue。担当リポジトリの Issue を選ぶ。親要件（子要件に分けたもの）は含めない。

    担当が変わって新しいリポジトリにまだ Issue がなければ、古いリポジトリの Issue を出す。
    """
    ensure_schema(conn)
    place = place if place is not None else placement(conn)
    out: dict[str, dict] = {}
    for row in conn.execute("SELECT * FROM issue_links ORDER BY repo"):
        p = place.get(row["req_id"])
        if p is None or p["parent"]:
            continue
        if row["req_id"] not in out or row["repo"] == p["repo"]:
            out[row["req_id"]] = dict(row)
    return out


def trace_rows(conn: sqlite3.Connection) -> list[dict]:
    """要件ごとに、親の要求・要望、担当リポジトリ、Issue、PR を並べる。"""
    ensure_schema(conn)
    out = []
    place = placement(conn)
    issues = current_issues(conn, place)
    reqs = {r["id"]: r for r in conn.execute("SELECT * FROM requirements ORDER BY id")}
    for r in [r for r in reqs.values() if r["layer"] == "要件"]:
        # 親要件をたどって要求と要望を見つける。
        req, seen = reqs.get(r["parent_id"]), {r["id"]}
        while req is not None and req["layer"] == "要件" and req["id"] not in seen:
            seen.add(req["id"])
            req = reqs.get(req["parent_id"])
        need = reqs.get(req["parent_id"]) if req is not None else None
        link = issues.get(r["id"])
        prs = []
        if link:
            prs = conn.execute(
                "SELECT * FROM pr_links WHERE repo = ? AND issue_number = ? ORDER BY pr_number",
                (link["repo"], link["number"])).fetchall()
        out.append({"req": r, "need_id": need["id"] if need else "", "issue": link, "prs": prs,
                    **place.get(r["id"], {"parent": False, "repo": None, "assigned": False})})
    return out
