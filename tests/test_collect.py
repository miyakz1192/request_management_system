"""段階8: コードの読み取りと CI のテスト結果の取り込みを自動で行う。GitHub の代わりに手元の偽物を使う。"""

from __future__ import annotations

import io
import subprocess
import zipfile
from pathlib import Path

import pytest

from reqdb.collect import ARTIFACT_NAME, Mirror, collect
from reqdb.db import connect
from reqdb.excel_import import import_excel
from reqdb.repos import add_repo
from reqdb.test_results import latest_test_status
from reqdb.views import ensure_schemas, matrix

SAMPLES = Path(__file__).resolve().parent.parent / "samples"
REPO = "owner/app"


def _git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def origin(tmp_path):
    """GitHub の代わりの手元のリポジトリ。main と PR #5 の先頭（refs/pull/5/head）を持つ。"""
    o = tmp_path / "origin"
    o.mkdir()
    _git(o, "init", "-q", "-b", "main")
    _git(o, "config", "user.email", "t@example.com")
    _git(o, "config", "user.name", "t")
    (o / "README.md").write_text("app\n")
    _git(o, "add", ".")
    _git(o, "commit", "-qm", "init")
    _git(o, "checkout", "-q", "-b", "feat/s-001")
    (o / "tests").mkdir()
    (o / "tests" / "test_intake.py").write_text(
        'import pytest\n\n@pytest.mark.req("S-001")\ndef test_登録できる():\n    pass\n')
    (o / "app.py").write_text("# req: S-006\nDAYS = 365\n")
    _git(o, "add", ".")
    _git(o, "commit", "-qm", "S-001")
    _git(o, "update-ref", "refs/pull/5/head", "HEAD")
    _git(o, "checkout", "-q", "main")
    return o


def _junit(ok=True) -> bytes:
    xml = ('<testsuite><testcase classname="tests.test_intake" name="test_登録できる"><properties>'
           '<property name="req" value="S-001"/></properties>'
           + ("" if ok else '<failure message="x"/>') + "</testcase></testsuite>")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("junit.xml", xml)
    return buf.getvalue()


class FakeGitHub:
    def __init__(self, origin):
        self.repo = REPO
        self.origin = origin
        self.open_prs = [5]
        self.runs: dict[str, list[dict]] = {}
        self.artifacts: dict[int, list[dict]] = {}
        self.blobs: dict[int, bytes] = {}
        self.downloads = 0

    def repo_info(self):
        return {"default_branch": "main"}

    def pulls(self):
        sha = _git(self.origin, "rev-parse", "refs/pull/5/head")
        return [{"number": 5, "state": "open" if 5 in self.open_prs else "closed",
                 "head": {"ref": "feat/s-001", "sha": sha}}]

    def workflow_runs(self, head_sha):
        return self.runs.get(head_sha, [])

    def run_artifacts(self, run_id):
        return self.artifacts.get(run_id, [])

    def download_artifact(self, artifact_id):
        self.downloads += 1
        return self.blobs[artifact_id]

    def add_run(self, sha, run_id, ok=True, artifact=True):
        self.runs.setdefault(sha, []).append({"id": run_id, "status": "completed"})
        if artifact:
            self.artifacts[run_id] = [{"id": run_id * 10, "name": ARTIFACT_NAME, "expired": False}]
            self.blobs[run_id * 10] = _junit(ok)

    def token(self):
        return None


@pytest.fixture
def env(tmp_path, origin):
    conn = connect(tmp_path / "t.db")
    ensure_schemas(conn)
    import_excel(conn, SAMPLES / "chatgpt_export_v1.xlsx")
    add_repo(conn, REPO, default=True)
    gh = FakeGitHub(origin)
    mirror = Mirror(tmp_path / "mirrors", REPO, url=str(origin))
    yield conn, gh, mirror
    conn.close()


def _row(conn, rid):
    return next(r for r in matrix(conn)["rows"] if r.get("sys") and r["sys"]["id"] == rid)


def test_main_と_open_の_PR_を読み_同じコミットは読み直さない(env):
    conn, gh, mirror = env
    res = collect(conn, gh, mirror=mirror)
    assert [(lb, c, t) for lb, _, c, t in res.scanned] == [("main", 0, 0), ("feat/s-001", 1, 1)]
    assert "test-not-run" in _row(conn, "S-001")["gaps"]  # テストを書いたが結果がない
    refs = conn.execute("SELECT label, path, req_id FROM code_refs").fetchall()
    assert [tuple(r) for r in refs] == [("feat/s-001", "app.py", "S-006")]

    res = collect(conn, gh, mirror=mirror)
    assert res.scanned == [] and res.skipped == ["main", "feat/s-001"]


def test_閉じた_PR_のブランチの記録は消す(env):
    conn, gh, mirror = env
    collect(conn, gh, mirror=mirror)
    gh.open_prs = []
    res = collect(conn, gh, mirror=mirror)
    assert res.removed == ["feat/s-001"]
    assert conn.execute("SELECT COUNT(*) FROM test_refs").fetchone()[0] == 0
    assert "no-test" in _row(conn, "S-001")["gaps"]


def test_CI_の成果物を取り込み_二度は取り込まない(env):
    conn, gh, mirror = env
    sha = gh.pulls()[0]["head"]["sha"]
    gh.add_run(sha, 1, ok=False)
    gh.add_run(sha, 2, ok=True)  # 新しい実行のほうを取り込む
    res = collect(conn, gh, mirror=mirror)
    assert [(lb, n, f) for lb, _, n, f in res.imported] == [("feat/s-001", 1, 0)]
    st = latest_test_status(conn)["S-001"]
    assert st["passed"] == 1 and st["commit_sha"] == sha and st["label"] == "feat/s-001"
    assert "test-not-run" not in _row(conn, "S-001")["gaps"]

    collect(conn, gh, mirror=mirror)
    assert gh.downloads == 1  # 取り込み済みの成果物は取りに行かない
    assert conn.execute("SELECT COUNT(*) FROM test_runs").fetchone()[0] == 1


def test_成果物のない実行や壊れた成果物は飛ばす(env):
    conn, gh, mirror = env
    sha = gh.pulls()[0]["head"]["sha"]
    gh.add_run(sha, 1, artifact=False)
    res = collect(conn, gh, mirror=mirror)
    assert res.imported == [] and res.notes == []
    gh.add_run(sha, 3)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("junit.xml", "<testsuite tests='0'></testsuite>")
    gh.blobs[30] = buf.getvalue()
    res = collect(conn, gh, mirror=mirror)
    assert res.empty == ["feat/s-001"] and res.notes == []  # テストが0件は注意にしない
    gh.add_run(sha, 4)
    gh.blobs[40] = b"not a zip"
    res = collect(conn, gh, mirror=mirror)
    assert res.imported == [] and "取り込めなかった" in res.notes[0]


def test_既定でないリポジトリはラベルに名前を付ける(env, tmp_path):
    conn, gh, mirror = env
    add_repo(conn, "owner/other", default=True)  # owner/app は既定でなくなる
    res = collect(conn, gh, mirror=mirror)
    assert [lb for lb, *_ in res.scanned] == ["app:main", "app:feat/s-001"]
