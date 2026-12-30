"""閲覧専用の画面（段階4）。トレースマトリクスと要件詳細。

起動は portreg 経由で行う（ポート番号はここに書かない）:
  portreg exec request_management_system -- uv run python -m reqdb serve
"""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path
from urllib.parse import urlencode

from flask import Flask, abort, g, render_template, request

from .db import connect, resolve_path
from .model import ORIGIN_LABEL
from .repos import list_repos
from .trace_check import NONE_REASONS, checks_list, none_rate
from .views import GAPS, detail, ensure_schemas, imports_list, matrix


def create_app(db_path: str | os.PathLike | None = None) -> Flask:
    path = resolve_path(db_path).resolve()
    # 表を作っておくのはここだけ。画面からは読み取り専用でしか開かない。
    conn = connect(path)
    ensure_schemas(conn)
    conn.close()

    app = Flask(__name__)
    app.config.update(DB_PATH=path)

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
        def qs(**over) -> str:
            """今の絞り込みの一部だけを変えたマトリクスの URL。"""
            args = {**request.args.to_dict(), **over}
            args = {k: v for k, v in args.items() if v not in ("", None, "0")}
            return "/" + ("?" + urlencode(args) if args else "")

        return {"GAPS": GAPS, "ORIGIN_LABEL": ORIGIN_LABEL, "repos": list_repos(db()), "qs": qs,
                "db_name": Path(app.config["DB_PATH"]).name}

    @app.get("/")
    def trace_matrix():
        data = matrix(db())
        gap = request.args.get("gap", "")
        repo = request.args.get("repo", "")
        hide_retired = request.args.get("hide_retired") == "1"
        rows = data["rows"]
        if gap in GAPS:
            rows = [r for r in rows if gap in r["gaps"]]
        if repo:  # そのリポジトリの要件と、それを子に持つ親要件
            keep = {r["sys"]["id"] for r in rows if r["sys"] and r.get("repo") == repo}
            parents = {r["sys"]["parent_id"] for r in rows if r["sys"] and r["sys"]["id"] in keep}
            while parents - keep:
                keep |= parents
                parents = {r["sys"]["parent_id"] for r in rows if r["sys"] and r["sys"]["id"] in keep}
            rows = [r for r in rows if r["sys"] and r["sys"]["id"] in keep]
        if hide_retired:
            rows = [r for r in rows if not (r["sys"] and r["sys"]["state"] == "廃止")]
        return render_template("matrix.html", rows=rows, summary=data["summary"],
                               last_import=data["last_import"], gap=gap, hide_retired=hide_retired,
                               repo=repo)

    @app.get("/req/<rid>")
    def requirement(rid: str):
        data = detail(db(), rid)
        if data is None:
            abort(404)
        return render_template("detail.html", **data)

    @app.get("/prs")
    def pr_checks():
        checks = checks_list(db())
        state = request.args.get("state", "")
        shown = [c for c in checks if not state or c["pr_state"] == state]
        return render_template("prs.html", checks=shown, all_checks=checks, rate=none_rate(checks),
                               reasons=NONE_REASONS, state=state)

    @app.get("/imports")
    def imports():
        return render_template("imports.html", imports=imports_list(db()))

    @app.errorhandler(404)
    def not_found(_e):
        return render_template("404.html"), 404

    return app


def serve(db_path=None) -> int:
    port = os.environ.get("PORT")
    bind = os.environ.get("BIND")
    if not port or not bind:
        print("PORT と BIND がない。portreg 経由で起動する:\n"
              "  portreg exec request_management_system -- uv run python -m reqdb serve")
        return 2
    app = create_app(db_path)
    app.run(host=bind, port=int(port), debug=False)
    return 0
