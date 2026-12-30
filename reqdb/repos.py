"""複数リポジトリ（段階6）。管理対象のリポジトリ、要件とリポジトリの対応、親子要件の完了。

決めたこと（提案書 付録B.7、2026-12-29）:
- 管理対象のリポジトリを登録し、登録済みのものすべてを同期する。
- 要件とリポジトリの対応は本システムが持つ。正本の項目とは別の表に置き、取り込みで消えない。
- 複数のリポジトリにまたがる要件は、親要件の下に子要件を置き、子要件にリポジトリを付ける。
  子要件は本システムで作る（ChatGPT の要件の下にぶら下げてよい）。親子の深さは制限しない。
- 子要件1つに付けるリポジトリは1つだけ。親要件にはリポジトリも Issue も付けない。
- 子要件の完了: Issue が完了として閉じている（廃止による close は含めない）、Closes で指す PR が
  1本以上ありすべてマージ済み、テストが1件以上あり最新の実行ですべて成功、要再確認が残っていない。
- 親要件の完了: すべての子要件が完了したら完了。

ここでいう「親要件」は、廃止されていない子要件を持つ要件。子要件がすべて廃止されたら、
親ではなくなり、自分でリポジトリと Issue を持つ（未決定の点が残る。README を参照）。
"""

from __future__ import annotations

import datetime as dt
import re
import sqlite3

from .model import APPROVED, RETIRED

SCHEMA = """
-- 管理対象のリポジトリ。既定のリポジトリは、割り当てのない要件の行き先になる。
CREATE TABLE IF NOT EXISTS repos (
    name       TEXT PRIMARY KEY,             -- owner/name
    is_default INTEGER NOT NULL DEFAULT 0,
    added_at   TEXT NOT NULL
);

-- 要件とリポジトリの対応。requirements（正本の項目）とは別に持ち、取り込みで消えない。
CREATE TABLE IF NOT EXISTS req_repos (
    req_id      TEXT PRIMARY KEY,
    repo        TEXT NOT NULL REFERENCES repos(name),
    assigned_at TEXT NOT NULL
);
"""

REPO_RE = re.compile(r"[\w.-]+/[\w.-]+")


class RepoError(Exception):
    pass


def _now() -> str:
    return dt.datetime.now().isoformat(timespec="seconds")


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    # 段階5までの DB: リポジトリは1つで、登録の表がない。Issue を作ったリポジトリを登録し、
    # 1つだけなら既定にする（それまでと同じ動きになる）。
    if conn.execute("SELECT COUNT(*) FROM repos").fetchone()[0] == 0:
        has_links = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'issue_links'").fetchone()
        if has_links:
            names = [r[0] for r in conn.execute("SELECT DISTINCT repo FROM issue_links ORDER BY repo")]
            with conn:
                for n in names:
                    conn.execute("INSERT INTO repos (name, is_default, added_at) VALUES (?, ?, ?)",
                                 (n, int(len(names) == 1), _now()))


# ---------------------------------------------------------------- 登録


def list_repos(conn: sqlite3.Connection) -> list[dict]:
    ensure_schema(conn)
    return [dict(r) for r in conn.execute(
        "SELECT r.*, (SELECT COUNT(*) FROM req_repos a WHERE a.repo = r.name) AS n_assigned"
        " FROM repos r ORDER BY r.is_default DESC, r.name")]


def default_repo(conn: sqlite3.Connection) -> str | None:
    ensure_schema(conn)
    row = conn.execute("SELECT name FROM repos WHERE is_default = 1").fetchone()
    return row[0] if row else None


def add_repo(conn: sqlite3.Connection, name: str, default: bool = False) -> None:
    ensure_schema(conn)
    if not REPO_RE.fullmatch(name):
        raise RepoError(f"リポジトリは owner/name の形で指定する: {name}")
    with conn:
        conn.execute("INSERT OR IGNORE INTO repos (name, is_default, added_at) VALUES (?, 0, ?)",
                     (name, _now()))
        if default:
            conn.execute("UPDATE repos SET is_default = (name = ?)", (name,))


def remove_repo(conn: sqlite3.Connection, name: str) -> None:
    ensure_schema(conn)
    if not conn.execute("SELECT 1 FROM repos WHERE name = ?", (name,)).fetchone():
        raise RepoError(f"{name} は登録されていない")
    n = conn.execute("SELECT COUNT(*) FROM req_repos WHERE repo = ?", (name,)).fetchone()[0]
    if n:
        raise RepoError(f"{name} を割り当てた要件が {n} 件ある。先に割り当てを外す（reqdb assign <ID> --none）")
    with conn:
        conn.execute("DELETE FROM repos WHERE name = ?", (name,))


# ---------------------------------------------------------------- 親子


def sys_children(conn: sqlite3.Connection) -> dict[str, list[dict]]:
    """要件 ID → その下の要件（廃止を含む）。"""
    out: dict[str, list[dict]] = {}
    for r in conn.execute("SELECT * FROM requirements WHERE layer = '要件' ORDER BY id"):
        out.setdefault(r["parent_id"], []).append(dict(r))
    return out


def active_children(children: dict[str, list[dict]], rid: str) -> list[dict]:
    return [c for c in children.get(rid, []) if c["state"] != RETIRED]


def is_parent(children: dict[str, list[dict]], rid: str) -> bool:
    return bool(active_children(children, rid))


def assignments(conn: sqlite3.Connection) -> dict[str, str]:
    ensure_schema(conn)
    return {r["req_id"]: r["repo"] for r in conn.execute("SELECT req_id, repo FROM req_repos")}


def placement(conn: sqlite3.Connection) -> dict[str, dict]:
    """要件ごとに、親かどうかと、Issue を置くリポジトリを決める。

    repo: 割り当て、なければ既定のリポジトリ。親要件と、行き先が決まらない要件は None。
    assigned: 割り当ての表にあるか（False なら既定のリポジトリを使っている）。
    children: 廃止されていない子要件の ID。
    """
    children = sys_children(conn)
    assigned = assignments(conn)
    default = default_repo(conn)
    out = {}
    for r in conn.execute("SELECT id FROM requirements WHERE layer = '要件'"):
        rid = r["id"]
        parent = is_parent(children, rid)
        repo = None if parent else assigned.get(rid, default)
        out[rid] = {"parent": parent, "repo": repo, "assigned": rid in assigned,
                    "children": [c["id"] for c in active_children(children, rid)]}
    return out


def assign(conn: sqlite3.Connection, rid: str, repo: str | None) -> None:
    """要件にリポジトリを割り当てる。repo が None なら割り当てを外す（既定のリポジトリに戻る）。"""
    ensure_schema(conn)
    r = conn.execute("SELECT layer FROM requirements WHERE id = ?", (rid,)).fetchone()
    if r is None:
        raise RepoError(f"{rid} はない")
    if r["layer"] != "要件":
        raise RepoError(f"{rid} は{r['layer']}。リポジトリを付けられるのは要件だけ")
    if repo is None:
        with conn:
            conn.execute("DELETE FROM req_repos WHERE req_id = ?", (rid,))
        return
    if not conn.execute("SELECT 1 FROM repos WHERE name = ?", (repo,)).fetchone():
        raise RepoError(f"{repo} は登録されていない。先に reqdb repo add {repo}")
    if is_parent(sys_children(conn), rid):
        raise RepoError(f"{rid} は子要件を持つ親要件。親要件にはリポジトリを付けない（子要件に付ける）")
    with conn:
        conn.execute(
            "INSERT INTO req_repos (req_id, repo, assigned_at) VALUES (?, ?, ?)"
            " ON CONFLICT (req_id) DO UPDATE SET repo = excluded.repo, assigned_at = excluded.assigned_at",
            (rid, repo, _now()))


# ---------------------------------------------------------------- 完了


def leaf_unfinished(r, issue, prs, test, suspects) -> list[str]:
    """子要件（親でない要件）が完了していない理由。空なら完了。

    PR は「open のものがなく、マージ済みが1本以上」を「すべてマージ済み」とみなす。
    マージせずに閉じた PR（取りやめたもの）は数えない。
    """
    why = []
    if r["state"] != APPROVED or r["missing_from_source"]:
        why.append(f"状態が{r['state']}")
    if not issue:
        why.append("Issue がない")
    elif issue["state"] == "open":
        why.append("Issue が開いている")
    elif issue.get("state_reason") == "not_planned":
        why.append("Issue が実装せずに閉じられた")
    if not any(p["merged"] for p in prs):
        why.append("マージ済みの PR がない")
    elif any(p["state"] == "open" and not p["merged"] for p in prs):
        why.append("マージされていない PR が残る")
    if not test or not test["total"]:
        why.append("テスト結果がない")
    elif test["passed"] != test["total"]:
        why.append("テストがすべて成功していない")
    if suspects:
        why.append("要再確認が残る")
    return why


def rollup(children: dict[str, list[dict]], leaf_done: dict[str, bool], rid: str,
           _seen: frozenset = frozenset()) -> dict:
    """親要件の完了。廃止されていない子要件（孫以下も）がすべて完了なら完了。

    返す done_children / total_children は直下の子の数。leaves は葉の数。
    """
    kids = [c for c in active_children(children, rid) if c["id"] not in _seen]  # 親子の輪を切る
    if not kids:
        done = leaf_done.get(rid, False)
        return {"done": done, "leaves": 1, "leaves_done": int(done), "done_children": 0,
                "total_children": 0}
    sub = [rollup(children, leaf_done, c["id"], _seen | {rid}) for c in kids]
    return {"done": all(s["done"] for s in sub),
            "leaves": sum(s["leaves"] for s in sub),
            "leaves_done": sum(s["leaves_done"] for s in sub),
            "done_children": sum(s["done"] for s in sub),
            "total_children": len(sub)}


def labels_of_repo(label: str, repo: str, is_default: bool) -> bool:
    """code-scan のラベルがそのリポジトリのものか。`--repo` 付きは「名前:ブランチ」、なしは既定のリポジトリとみなす。

    git のブランチ名には `:` を使えないので、`:` の有無で見分けられる。
    """
    if ":" in label:
        return label.split(":", 1)[0] == repo.split("/")[-1]
    return is_default
