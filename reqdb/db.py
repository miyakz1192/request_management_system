"""要求管理DB（SQLite）の接続とスキーマ。"""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path

# DB の置き場所。環境変数 REQDB_PATH か --db で変えられる。
DEFAULT_DB_PATH = Path("data") / "requirements.db"

SCHEMA = """
-- 取り込み1回 = 1つの版。どのファイルをいつ入れたかを残す。
CREATE TABLE IF NOT EXISTS imports (
    id          INTEGER PRIMARY KEY,
    file_name   TEXT NOT NULL,
    file_sha256 TEXT NOT NULL,
    imported_at TEXT NOT NULL,
    origin      TEXT NOT NULL,
    row_count   INTEGER NOT NULL
);

-- 要望・要求・要件の現在の姿。全件をここに持ち、行ごとに正本の所在を持つ。
CREATE TABLE IF NOT EXISTS requirements (
    id              TEXT PRIMARY KEY,
    layer           TEXT NOT NULL CHECK (layer IN ('要望', '要求', '要件')),
    kind            TEXT NOT NULL,
    title           TEXT NOT NULL,
    body            TEXT NOT NULL,
    parent_id       TEXT NOT NULL DEFAULT '',
    state           TEXT NOT NULL,
    version         INTEGER NOT NULL,
    updated_on      TEXT NOT NULL DEFAULT '',
    importance      TEXT NOT NULL DEFAULT '',
    rule            TEXT NOT NULL DEFAULT '',
    approved_on     TEXT NOT NULL DEFAULT '',
    approver        TEXT NOT NULL DEFAULT '',
    origin          TEXT NOT NULL CHECK (origin IN ('chatgpt', 'internal')),
    content_hash    TEXT NOT NULL,
    -- 正本の書き出しから消えた行。DB からは消さずに印を付ける。
    missing_from_source INTEGER NOT NULL DEFAULT 0,
    first_import_id INTEGER REFERENCES imports(id),
    last_import_id  INTEGER REFERENCES imports(id)
);

-- 取り込んだ Excel の行をそのまま残す。取り込み同士を後から比べるため。
CREATE TABLE IF NOT EXISTS import_rows (
    import_id    INTEGER NOT NULL REFERENCES imports(id),
    req_id       TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    snapshot     TEXT NOT NULL,
    PRIMARY KEY (import_id, req_id)
);

-- 取り込みで見つけた差分。変化のなかった行は記録しない。
CREATE TABLE IF NOT EXISTS changes (
    id              INTEGER PRIMARY KEY,
    import_id       INTEGER REFERENCES imports(id),
    req_id          TEXT NOT NULL,
    change_type     TEXT NOT NULL CHECK (change_type IN ('新規', '変更', '廃止', '消失', '追加', '編集')),
    changed_fields  TEXT NOT NULL,
    content_changed INTEGER NOT NULL,
    before          TEXT,
    after           TEXT,
    recorded_at     TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS warnings (
    id        INTEGER PRIMARY KEY,
    import_id INTEGER NOT NULL REFERENCES imports(id),
    req_id    TEXT,
    message   TEXT NOT NULL
);
"""


def resolve_path(path: str | os.PathLike | None) -> Path:
    if path:
        return Path(path)
    env = os.environ.get("REQDB_PATH")
    return Path(env) if env else DEFAULT_DB_PATH


def connect(path: str | os.PathLike | None = None) -> sqlite3.Connection:
    db_path = resolve_path(path)
    if str(db_path) != ":memory:":
        db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(SCHEMA)
    return conn
