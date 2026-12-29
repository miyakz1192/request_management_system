"""閲覧専用の画面（段階4）。トレースマトリクスと要件詳細。

起動は portreg 経由で行う（ポート番号はここに書かない）:
  portreg exec request_management_system -- uv run python -m reqdb serve
"""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path

from flask import Flask, abort, g, render_template, request

from .db import connect, resolve_path
from .model import ORIGIN_LABEL
from .views import GAPS, detail, ensure_schemas, imports_list, matrix


def create_app(db_path: str | os.PathLike | None = None, repo: str | None = None) -> Flask:
    path = resolve_path(db_path).resolve()
    # 表を作っておくのはここだけ。画面からは読み取り専用でしか開かない。
    conn = connect(path)
    ensure_schemas(conn)
    conn.close()

    app = Flask(__name__)
    app.config.update(DB_PATH=path, REPO=repo or os.environ.get("REQDB_GITHUB_REPO"))

    def db() -> sqlite3.Connection:
        if "db" not in g:
            g.db = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)
            g.db.row_factory = sqlite3.Row
        return g.db

    @app.teardown_appcontext
    def close_db(_exc):
        c = g.pop("db", None)
        if c is not None:
            c.close()

    @app.context_processor
    def common():
        return {"GAPS": GAPS, "ORIGIN_LABEL": ORIGIN_LABEL, "repo": app.config["REPO"],
                "db_name": Path(app.config["DB_PATH"]).name}

    @app.get("/")
    def trace_matrix():
        data = matrix(db(), app.config["REPO"])
        gap = request.args.get("gap", "")
        hide_retired = request.args.get("hide_retired") == "1"
        rows = data["rows"]
        if gap in GAPS:
            rows = [r for r in rows if gap in r["gaps"]]
        if hide_retired:
            rows = [r for r in rows if not (r["sys"] and r["sys"]["state"] == "廃止")]
        return render_template("matrix.html", rows=rows, summary=data["summary"],
                               last_import=data["last_import"], gap=gap, hide_retired=hide_retired)

    @app.get("/req/<rid>")
    def requirement(rid: str):
        data = detail(db(), rid, app.config["REPO"])
        if data is None:
            abort(404)
        return render_template("detail.html", **data)

    @app.get("/imports")
    def imports():
        return render_template("imports.html", imports=imports_list(db()))

    @app.errorhandler(404)
    def not_found(_e):
        return render_template("404.html"), 404

    return app


def serve(db_path=None, repo=None) -> int:
    port = os.environ.get("PORT")
    bind = os.environ.get("BIND")
    if not port or not bind:
        print("PORT と BIND がない。portreg 経由で起動する:\n"
              "  portreg exec request_management_system -- uv run python -m reqdb serve")
        return 2
    app = create_app(db_path, repo)
    app.run(host=bind, port=int(port), debug=False)
    return 0
