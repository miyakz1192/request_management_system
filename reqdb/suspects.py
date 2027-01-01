"""要再確認（suspect link）を見つける（段階5）。

PR・テスト・コード（`# req: <ID>` コメント）と要件のつながりを初めて見たとき、
その時点の要件の版を「基準」として記録する。要件の中身が基準から変わったか、要件が
廃止されたら、そのつながりは要再確認になる。

テストを走らせ直しても印は消えない。テストが緑でも、確かめている中身が古いかもしれない。
人が見直して `reqdb review` で確認済みにしたときだけ、基準を今の版に進める。
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import sqlite3
from pathlib import Path

from .github_sync import ensure_schema as ensure_github_schema
from .model import COLUMN_OF, CONTENT_FIELDS, RETIRED
from .test_results import ensure_schema as ensure_test_schema

SCHEMA = """
-- コード中の `req: <ID>` コメント。安全・法令に関わる要件だけに付ける運用（提案書の折衷案）。
CREATE TABLE IF NOT EXISTS code_refs (
    label      TEXT NOT NULL,
    path       TEXT NOT NULL,
    line       INTEGER NOT NULL,
    req_id     TEXT NOT NULL,
    text       TEXT NOT NULL,
    commit_sha TEXT NOT NULL DEFAULT '',
    scanned_at TEXT NOT NULL,
    PRIMARY KEY (label, path, line, req_id)
);

-- テストのコードに書かれた要件 ID（pytest の `@pytest.mark.req("S-001")` など）。
-- テスト結果（JUnit XML）が取り込まれていなくても、テストを書いたかどうかが分かる（段階6）。
CREATE TABLE IF NOT EXISTS test_refs (
    label      TEXT NOT NULL,
    path       TEXT NOT NULL,
    line       INTEGER NOT NULL,
    req_id     TEXT NOT NULL,
    test_name  TEXT NOT NULL,
    commit_sha TEXT NOT NULL DEFAULT '',
    scanned_at TEXT NOT NULL,
    PRIMARY KEY (label, path, line, req_id)
);

-- つながりごとの基準。どの版の要件に対して作られた（確認された）ものか。
CREATE TABLE IF NOT EXISTS link_baselines (
    req_id             TEXT NOT NULL,
    kind               TEXT NOT NULL CHECK (kind IN ('pr', 'test', 'code')),
    ref                TEXT NOT NULL,
    baseline_hash      TEXT NOT NULL,
    baseline_version   INTEGER NOT NULL,
    baseline_state     TEXT NOT NULL,
    baseline_change_id INTEGER NOT NULL,
    first_seen_at      TEXT NOT NULL,
    reviewed_at        TEXT,
    PRIMARY KEY (req_id, kind, ref)
);

-- 確認済みにした記録。
CREATE TABLE IF NOT EXISTS reviews (
    id           INTEGER PRIMARY KEY,
    req_id       TEXT NOT NULL,
    kind         TEXT NOT NULL,
    ref          TEXT NOT NULL,
    from_version INTEGER NOT NULL,
    to_version   INTEGER NOT NULL,
    note         TEXT NOT NULL DEFAULT '',
    reviewed_at  TEXT NOT NULL
);
"""

KIND_LABEL = {"pr": "PR", "test": "テスト", "code": "コード"}
CODE_REF_RE = re.compile(r"\breq:\s*([A-Z]{1,4}-\d{2,5})\b")
# テストの印。今は pytest の `@pytest.mark.req(...)` だけを読む（他の言語の書き方は未決定）。
TEST_MARK_RE = re.compile(r"\bmark\.req\(([^)]*)\)")
TEST_DEF_RE = re.compile(r"^\s*(?:async\s+)?def\s+(test\w*)\s*\(")
TEST_ID_RE = re.compile(r"(?<![A-Za-z0-9])([A-Z]{1,4})[-_](\d{2,5})(?![0-9])")
SKIP_DIRS = {".git", ".venv", "venv", "node_modules", "__pycache__", ".mypy_cache", ".pytest_cache"}


def ensure_schema(conn: sqlite3.Connection) -> None:
    ensure_github_schema(conn)
    ensure_test_schema(conn)
    conn.executescript(SCHEMA)
    _migrate_code_refs(conn)


def _now() -> str:
    return dt.datetime.now().isoformat(timespec="seconds")


# ---------------------------------------------------------------- つながりの一覧


def _repo_names(conn) -> tuple[set[str], str]:
    """登録済みのリポジトリの短い名前（owner/ を除いたもの）と、既定のリポジトリの短い名前。"""
    try:
        rows = conn.execute("SELECT name, is_default FROM repos").fetchall()
    except sqlite3.OperationalError:  # 段階6より前の DB
        return set(), ""
    names = {r[0].split("/")[-1] for r in rows}
    default = next((r[0].split("/")[-1] for r in rows if r[1]), "")
    return names, default


def label_repo(label: str, names: set[str], default: str) -> str:
    """ラベル（ブランチの見分け）から、どのリポジトリのコードかを決める。
    既定でないリポジトリのラベルは「リポジトリ名:ブランチ名」、既定のリポジトリはブランチ名だけ。"""
    head = label.split(":", 1)[0]
    if ":" in label and head in names:
        return head
    return default


def code_ref(label: str, path: str, names: set[str], default: str) -> str:
    """コードのつながりの参照。ブランチを含めず「リポジトリ名:パス」にする。

    ブランチごとに分けると、PR のブランチがマージで消えたとき、main の同じファイルが新しいつながりになり、
    その時点の版が基準になって要再確認が黙って消える。ファイルの単位にすれば、どのブランチで見つけても
    最初に見つけた時点の基準を持ち続け、人が確認したときだけ外れる（提案書 4.7）。
    """
    repo = label_repo(label, names, default)
    return f"{repo}:{path}" if repo else path


def _migrate_code_refs(conn) -> None:
    """コードのつながりの参照を「ラベル:パス」から「リポジトリ名:パス」に直す（一度だけ）。

    同じファイルに基準が複数あれば、一番古い基準を残す（その版の要件に対して書かれたコードが残りうるため）。
    """
    conn.execute("CREATE TABLE IF NOT EXISTS reqdb_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    if conn.execute("SELECT 1 FROM reqdb_meta WHERE key = 'code_ref_by_repo'").fetchone():
        return
    names, default = _repo_names(conn)
    labels = {r[0] for r in conn.execute("SELECT DISTINCT label FROM code_refs")}
    rows = conn.execute("SELECT * FROM link_baselines WHERE kind = 'code'").fetchall()
    groups: dict[tuple[str, str], list] = {}
    for b in rows:
        ref = b["ref"]
        label = max((lb for lb in labels if ref.startswith(lb + ":")), key=len, default=None)
        if label is None:  # 今は読まれていないラベル。形から推す
            parts = ref.split(":")
            label = ":".join(parts[:2]) if len(parts) > 2 and parts[0] in names else parts[0]
        new = code_ref(label, ref[len(label) + 1:], names, default)
        groups.setdefault((b["req_id"], new), []).append(b)
    with conn:
        for (rid, new), bs in groups.items():
            keep = min(bs, key=lambda b: (b["baseline_change_id"], b["reviewed_at"] is None, b["first_seen_at"]))
            for b in bs:
                conn.execute("DELETE FROM link_baselines WHERE req_id = ? AND kind = 'code' AND ref = ?",
                             (rid, b["ref"]))
            conn.execute(
                "INSERT INTO link_baselines (req_id, kind, ref, baseline_hash, baseline_version, baseline_state,"
                " baseline_change_id, first_seen_at, reviewed_at) VALUES (?, 'code', ?, ?, ?, ?, ?, ?, ?)",
                (rid, new, keep["baseline_hash"], keep["baseline_version"], keep["baseline_state"],
                 keep["baseline_change_id"], keep["first_seen_at"], keep["reviewed_at"]))
        conn.execute("INSERT INTO reqdb_meta (key, value) VALUES ('code_ref_by_repo', ?)", (_now(),))


def current_links(conn: sqlite3.Connection) -> list[tuple[str, str, str]]:
    """(要件 ID, 種類, 参照) の一覧。参照は PR なら owner/repo#N、テストならテスト ID、
    コードなら リポジトリ名:パス（ブランチを含めない。code_ref を見よ）。"""
    links = set()
    names, default = _repo_names(conn)
    for r in conn.execute("SELECT DISTINCT repo, pr_number, req_id FROM pr_links WHERE req_id IS NOT NULL"):
        links.add((r["req_id"], "pr", f"{r['repo']}#{r['pr_number']}"))
    for r in conn.execute("SELECT DISTINCT req_id, test_id FROM test_links"):
        links.add((r["req_id"], "test", r["test_id"]))
    for r in conn.execute("SELECT DISTINCT req_id, label, path FROM code_refs"):
        links.add((r["req_id"], "code", code_ref(r["label"], r["path"], names, default)))
    return sorted(links)


def refresh_baselines(conn: sqlite3.Connection) -> int:
    """基準のないつながりに、今の要件の版を基準として付ける。付けた数を返す。

    要件の取り込みや編集の前にも呼ぶ。そうすると、変更の前からあったつながりは
    変更前の版を基準に持つ。
    """
    ensure_schema(conn)
    reqs = {r["id"]: r for r in conn.execute(
        "SELECT r.id, r.content_hash, r.version, r.state,"
        " (SELECT COALESCE(MAX(c.id), 0) FROM changes c WHERE c.req_id = r.id) AS last_change"
        " FROM requirements r")}
    have = {(r[0], r[1], r[2]) for r in conn.execute("SELECT req_id, kind, ref FROM link_baselines")}
    added = 0
    now = _now()
    with conn:
        for rid, kind, ref in current_links(conn):
            r = reqs.get(rid)
            if r is None or (rid, kind, ref) in have:
                continue
            conn.execute(
                "INSERT INTO link_baselines (req_id, kind, ref, baseline_hash, baseline_version,"
                " baseline_state, baseline_change_id, first_seen_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (rid, kind, ref, r["content_hash"], r["version"], r["state"], r["last_change"], now))
            added += 1
    return added


# ---------------------------------------------------------------- 要再確認


def _content_diff(conn, rid: str, since_change_id: int) -> list[dict]:
    rows = conn.execute(
        "SELECT before, after FROM changes WHERE req_id = ? AND id > ? AND before IS NOT NULL"
        " ORDER BY id", (rid, since_change_id)).fetchall()
    if not rows:
        return []
    first, last = json.loads(rows[0]["before"]), json.loads(rows[-1]["after"])
    return [{"column": COLUMN_OF[f], "before": first.get(f, ""), "after": last.get(f, "")}
            for f in CONTENT_FIELDS if first.get(f) != last.get(f)]


def find_suspects(conn: sqlite3.Connection) -> list[dict]:
    """要再確認のつながりを返す。DB には書かない（画面からも呼ぶ）。"""
    live = set(current_links(conn))
    out = []
    for b in conn.execute(
        "SELECT b.*, r.content_hash, r.version, r.state, r.title FROM link_baselines b"
        " JOIN requirements r ON r.id = b.req_id ORDER BY b.req_id, b.kind, b.ref"):
        if (b["req_id"], b["kind"], b["ref"]) not in live:
            continue  # PR が閉じられて Closes が消えた、テストが消えた など
        reasons = []
        if b["content_hash"] != b["baseline_hash"]:
            reasons.append("中身が変わった")
        if b["state"] == RETIRED and b["baseline_state"] != RETIRED:
            reasons.append("廃止された")
        if not reasons:
            continue
        out.append({
            "req_id": b["req_id"], "title": b["title"], "kind": b["kind"],
            "kind_label": KIND_LABEL[b["kind"]], "ref": b["ref"], "reasons": reasons,
            "baseline_version": b["baseline_version"], "current_version": b["version"],
            "diff": _content_diff(conn, b["req_id"], b["baseline_change_id"]),
        })
    return out


def suspects_by_req(conn: sqlite3.Connection) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    for s in find_suspects(conn):
        out.setdefault(s["req_id"], []).append(s)
    return out


def review(conn: sqlite3.Connection, req_id: str, kind: str | None = None,
           ref: str | None = None, note: str = "") -> list[dict]:
    """要再確認のつながりを確認済みにし、基準を今の版に進める。確認したものを返す。"""
    ensure_schema(conn)
    targets = [s for s in find_suspects(conn) if s["req_id"] == req_id
               and (kind is None or s["kind"] == kind)
               and (ref is None or s["ref"] == ref or s["ref"].endswith(ref))]
    r = conn.execute(
        "SELECT r.*, (SELECT COALESCE(MAX(c.id), 0) FROM changes c WHERE c.req_id = r.id) AS last_change"
        " FROM requirements r WHERE r.id = ?", (req_id,)).fetchone()
    if r is None:
        raise KeyError(f"{req_id} はない")
    now = _now()
    with conn:
        for s in targets:
            conn.execute(
                "UPDATE link_baselines SET baseline_hash = ?, baseline_version = ?, baseline_state = ?,"
                " baseline_change_id = ?, reviewed_at = ? WHERE req_id = ? AND kind = ? AND ref = ?",
                (r["content_hash"], r["version"], r["state"], r["last_change"], now,
                 req_id, s["kind"], s["ref"]))
            conn.execute(
                "INSERT INTO reviews (req_id, kind, ref, from_version, to_version, note, reviewed_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (req_id, s["kind"], s["ref"], s["baseline_version"], r["version"], note, now))
    return targets


def review_log(conn: sqlite3.Connection, req_id: str) -> list[dict]:
    return [dict(r) for r in conn.execute(
        "SELECT * FROM reviews WHERE req_id = ? ORDER BY id DESC", (req_id,))]


# ---------------------------------------------------------------- コードの走査


def _is_test_file(name: str) -> bool:
    return name.endswith(".py") and (name.startswith("test_") or name.endswith("_test.py"))


def _scan_tests(path_text: str, lines: list[str], known: set[str]) -> list[dict]:
    """テストのファイルから、要件 ID の付いたテスト関数を拾う。

    `@pytest.mark.req("S-001")` の直後の関数と、名前に要件 ID（S_001 など）を含む関数を拾う。
    JUnit XML の取り込み（test_results）と同じ2つのつなぎ方に合わせている。
    """
    found, pending = [], []
    for i, line in enumerate(lines, start=1):
        m = TEST_MARK_RE.search(line)
        if m:
            pending += [f"{a}-{b}" for a, b in TEST_ID_RE.findall(m.group(1))]
            continue
        d = TEST_DEF_RE.match(line)
        if d:
            name = d.group(1)
            ids = pending + [f"{a}-{b}" for a, b in TEST_ID_RE.findall(name)]
            for rid in dict.fromkeys(ids):
                if rid in known:
                    found.append({"path": path_text, "line": i, "req_id": rid, "test_name": name})
            pending = []
        elif line.strip() and not line.lstrip().startswith(("@", "#")):
            pending = []  # 印の直後が関数でなければ捨てる
    return found


def scan_code(conn: sqlite3.Connection, root: str | Path, label: str, commit_sha: str = "") -> list[dict]:
    """ディレクトリの中の `req: <ID>` コメントと、テストの要件 ID を探して記録する。

    同じラベルの前回分は置き換える。返す行の kind は code（コメント）か test（テスト）。
    """
    ensure_schema(conn)
    known = {r[0] for r in conn.execute("SELECT id FROM requirements")}
    root = Path(root)
    if not root.is_dir():
        raise FileNotFoundError(f"ディレクトリがない: {root}")
    found = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for name in filenames:
            path = Path(dirpath) / name
            try:
                text = path.read_text(encoding="utf-8")
            except (UnicodeDecodeError, OSError):
                continue  # バイナリなど
            rel = path.relative_to(root).as_posix()
            lines = text.splitlines()
            for i, line in enumerate(lines, start=1):
                for rid in CODE_REF_RE.findall(line):
                    found.append({"kind": "code", "path": rel, "line": i,
                                  "req_id": rid, "text": line.strip()[:200]})
            if _is_test_file(name):
                found += [{"kind": "test", **t} for t in _scan_tests(rel, lines, known)]
    now = _now()
    codes = [f for f in found if f["kind"] == "code"]
    tests = [f for f in found if f["kind"] == "test"]
    with conn:
        conn.execute("DELETE FROM code_refs WHERE label = ?", (label,))
        conn.executemany(
            "INSERT OR IGNORE INTO code_refs (label, path, line, req_id, text, commit_sha, scanned_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            [(label, f["path"], f["line"], f["req_id"], f["text"], commit_sha, now) for f in codes])
        conn.execute("DELETE FROM test_refs WHERE label = ?", (label,))
        conn.executemany(
            "INSERT OR IGNORE INTO test_refs (label, path, line, req_id, test_name, commit_sha, scanned_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            [(label, f["path"], f["line"], f["req_id"], f["test_name"], commit_sha, now) for f in tests])
    refresh_baselines(conn)
    return found


def test_refs_by_req(conn: sqlite3.Connection) -> dict[str, list[dict]]:
    """要件ごとの、コードに書かれたテスト（ラベルをまたいで重複を除く）。"""
    out: dict[str, list[dict]] = {}
    for r in conn.execute("SELECT * FROM test_refs ORDER BY req_id, label, path, line"):
        out.setdefault(r["req_id"], []).append(dict(r))
    return out


test_refs_by_req.__test__ = False  # pytest に拾わせない
