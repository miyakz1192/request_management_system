"""コードの読み取りとテスト結果の取り込みを、手作業なしで行う（段階8）。

`reqdb collect` が登録済みのリポジトリごとに次を行う。5 分おきの同期（deploy/reqdb-sync.sh）から呼ぶ。

1. コードの読み取り: main（既定のブランチ）と open の PR の先頭コミットを手元の bare リポジトリに取り、
   `code-scan` と同じ読み取り（`req:` コメントとテストの要件 ID）を行う。読んだコミットが前回と同じなら読まない。
   閉じた PR のブランチの記録は消す（今あるコードだけを残す）。
2. テスト結果の取り込み: GitHub Actions が残した成果物（名前 `reqdb-junit` の JUnit XML）を取り、
   `tests` と同じ取り込みを行う。取り込んだ成果物は覚えておき、二度は取り込まない。
   テストは GitHub Actions で走らせる（このホストで PR のコードを実行しない）。

ラベル（ブランチの見分け）は、既定のリポジトリならブランチ名、それ以外は「リポジトリ名:ブランチ名」。
手で `code-scan --repo` を使ったときと同じ形にして、記録と要再確認の基準を引き継ぐ。
"""

from __future__ import annotations

import base64
import datetime as dt
import io
import sqlite3
import subprocess
import tarfile
import tempfile
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

from .repos import default_repo, labels_of_repo
from .suspects import ensure_schema as ensure_suspect_schema
from .suspects import scan_code
from .test_results import TestImportRejected, import_junit

SCHEMA = """
-- 自動で読んだコミット。ラベルごとに最後に読んだものを持ち、同じなら読み直さない。
CREATE TABLE IF NOT EXISTS repo_scans (
    repo       TEXT NOT NULL,
    label      TEXT NOT NULL,
    commit_sha TEXT NOT NULL,
    scanned_at TEXT NOT NULL,
    PRIMARY KEY (repo, label)
);

-- 取り込んだ CI の成果物。同じものを二度取り込まない。
CREATE TABLE IF NOT EXISTS ci_imports (
    repo        TEXT NOT NULL,
    artifact_id INTEGER NOT NULL,
    run_id      INTEGER NOT NULL,
    commit_sha  TEXT NOT NULL,
    label       TEXT NOT NULL,
    test_run_id INTEGER,           -- test_runs.id。取り込めなかったら NULL
    note        TEXT NOT NULL DEFAULT '',
    imported_at TEXT NOT NULL,
    PRIMARY KEY (repo, artifact_id)
);
"""

ARTIFACT_NAME = "reqdb-junit"
EMPTY = "testcase が1つもない"  # test_results.import_junit が断るときの文言
DEFAULT_MIRRORS = Path("data") / "repos"


def ensure_schema(conn: sqlite3.Connection) -> None:
    ensure_suspect_schema(conn)
    conn.executescript(SCHEMA)


def _now() -> str:
    return dt.datetime.now().isoformat(timespec="seconds")


def label_for(conn, repo: str, branch: str) -> str:
    return branch if default_repo(conn) == repo else f"{repo.split('/')[-1]}:{branch}"


@dataclass
class Target:
    branch: str
    ref: str  # 取ってくる ref（refs/heads/main、refs/pull/N/head）
    sha: str
    label: str
    pr: int | None = None


@dataclass
class CollectResult:
    repo: str
    scanned: list[tuple[str, str, int, int]] = field(default_factory=list)  # ラベル, コミット, コメント数, テスト数
    skipped: list[str] = field(default_factory=list)  # 前回と同じで読まなかったラベル
    removed: list[str] = field(default_factory=list)  # 閉じた PR などで消したラベル
    imported: list[tuple[str, str, int, int]] = field(default_factory=list)  # ラベル, コミット, 件数, 失敗数
    empty: list[str] = field(default_factory=list)  # テストが0件だった（main にまだテストがない など）ラベル
    notes: list[str] = field(default_factory=list)


# ---------------------------------------------------------------- git


class Mirror:
    """リポジトリの bare な写し。作業ツリーは持たず、読むときに git archive で取り出す。"""

    def __init__(self, root: Path, repo: str, token: str | None = None, url: str | None = None):
        self.repo = repo
        self.path = Path(root) / (repo.replace("/", "__") + ".git")
        self._token = token
        self.url = url or f"https://github.com/{repo}.git"  # テストでは手元のリポジトリを指す

    def _git(self, *args: str, capture: bool = True) -> subprocess.CompletedProcess:
        cmd = ["git", "-C", str(self.path)]
        if self._token:  # トークンは設定ファイルに残さず、その回のコマンドにだけ渡す
            basic = base64.b64encode(f"x-access-token:{self._token}".encode()).decode()
            cmd += ["-c", f"http.https://github.com/.extraheader=AUTHORIZATION: basic {basic}"]
        return subprocess.run(cmd + list(args), check=True, capture_output=capture)

    def fetch(self, refs: list[str]) -> dict[str, str]:
        """ref を refs/reqdb/ の下に取ってきて、ref → コミットを返す。"""
        if not self.path.exists():
            self.path.parent.mkdir(parents=True, exist_ok=True)
            subprocess.run(["git", "init", "--bare", "-q", str(self.path)], check=True)
        specs = [f"+{r}:refs/reqdb/{r.removeprefix('refs/')}" for r in refs]
        self._git("fetch", "-q", "--no-tags", "--depth", "1", self.url, *specs)
        out = {}
        for r in refs:
            sha = self._git("rev-parse", f"refs/reqdb/{r.removeprefix('refs/')}").stdout.decode().strip()
            out[r] = sha
        return out

    def export(self, sha: str, dest: Path) -> None:
        data = self._git("archive", "--format=tar", sha).stdout
        with tarfile.open(fileobj=io.BytesIO(data)) as tar:
            tar.extractall(dest, filter="data")


# ---------------------------------------------------------------- 本体


def targets(conn, client, mirror: Mirror) -> list[Target]:
    """読む対象: 既定のブランチと、open の PR の先頭。"""
    repo = client.repo
    default_branch = client.repo_info()["default_branch"]
    prs = [p for p in client.pulls() if p["state"] == "open"]
    refs = [f"refs/heads/{default_branch}"] + [f"refs/pull/{p['number']}/head" for p in prs]
    shas = mirror.fetch(refs)
    out = [Target(default_branch, refs[0], shas[refs[0]], label_for(conn, repo, default_branch))]
    for p in prs:
        ref = f"refs/pull/{p['number']}/head"
        out.append(Target(p["head"]["ref"], ref, shas[ref], label_for(conn, repo, p["head"]["ref"]), p["number"]))
    return out


def scan_repo(conn: sqlite3.Connection, client, mirror: Mirror, tgts: list[Target],
              result: CollectResult, force: bool = False) -> None:
    repo = client.repo
    for t in tgts:
        last = conn.execute("SELECT commit_sha FROM repo_scans WHERE repo = ? AND label = ?",
                            (repo, t.label)).fetchone()
        if last and last[0] == t.sha and not force:
            result.skipped.append(t.label)
            continue
        with tempfile.TemporaryDirectory(prefix="reqdb-scan-") as tmp:
            mirror.export(t.sha, Path(tmp))
            found = scan_code(conn, tmp, label=t.label, commit_sha=t.sha)
        with conn:
            conn.execute("INSERT INTO repo_scans (repo, label, commit_sha, scanned_at) VALUES (?, ?, ?, ?)"
                         " ON CONFLICT (repo, label) DO UPDATE SET commit_sha = excluded.commit_sha,"
                         " scanned_at = excluded.scanned_at", (repo, t.label, t.sha, _now()))
        result.scanned.append((t.label, t.sha, sum(f["kind"] == "code" for f in found),
                               sum(f["kind"] == "test" for f in found)))
    # 今の対象にないラベル（閉じた PR のブランチ、手で読んだ古いブランチ）は消す。
    current = {t.label for t in tgts}
    is_default = default_repo(conn) == repo
    labels = {r[0] for t in ("code_refs", "test_refs") for r in conn.execute(f"SELECT DISTINCT label FROM {t}")}
    labels |= {r[0] for r in conn.execute("SELECT label FROM repo_scans WHERE repo = ?", (repo,))}
    stale = sorted(lb for lb in labels if lb not in current and labels_of_repo(lb, repo, is_default))
    with conn:
        for lb in stale:
            conn.execute("DELETE FROM code_refs WHERE label = ?", (lb,))
            conn.execute("DELETE FROM test_refs WHERE label = ?", (lb,))
            conn.execute("DELETE FROM repo_scans WHERE repo = ? AND label = ?", (repo, lb))
    result.removed += stale


def import_ci_results(conn: sqlite3.Connection, client, tgts: list[Target], result: CollectResult) -> None:
    """対象のコミットで走った GitHub Actions の成果物（JUnit XML）を取り込む。コミットごとに一番新しい実行だけ。"""
    repo = client.repo
    for t in tgts:
        runs = [r for r in client.workflow_runs(t.sha) if r.get("status") == "completed"]
        for run in sorted(runs, key=lambda r: r["id"], reverse=True):
            arts = [a for a in client.run_artifacts(run["id"])
                    if a["name"] == ARTIFACT_NAME and not a.get("expired")]
            if not arts:
                continue
            art = arts[0]
            if conn.execute("SELECT 1 FROM ci_imports WHERE repo = ? AND artifact_id = ?",
                            (repo, art["id"])).fetchone():
                break  # このコミットの一番新しい結果は取り込み済み
            test_run_id, note = None, ""
            try:
                data = client.download_artifact(art["id"])
                with zipfile.ZipFile(io.BytesIO(data)) as z, tempfile.TemporaryDirectory() as tmp:
                    names = [n for n in z.namelist() if n.endswith(".xml")]
                    if not names:
                        raise TestImportRejected("成果物に XML がない")
                    path = Path(tmp) / f"{repo.split('/')[-1]}-run{run['id']}.xml"
                    path.write_bytes(z.read(names[0]))
                    res = import_junit(conn, path, commit_sha=t.sha, label=t.label)
                test_run_id = res.run_id
                result.imported.append((t.label, t.sha, len(res.cases),
                                        sum(c.outcome in ("失敗", "エラー") for c in res.cases)))
            except (TestImportRejected, zipfile.BadZipFile) as e:
                note = str(e)[:200]
                if isinstance(e, TestImportRejected) and note == EMPTY:
                    result.empty.append(t.label)  # 問題ではないので注意にしない
                else:
                    result.notes.append(f"{t.label}: 実行 {run['id']} の成果物を取り込めなかった（{note}）")
            with conn:
                conn.execute("INSERT INTO ci_imports (repo, artifact_id, run_id, commit_sha, label, test_run_id,"
                             " note, imported_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                             (repo, art["id"], run["id"], t.sha, t.label, test_run_id, note, _now()))
            break


def collect(conn: sqlite3.Connection, client, mirrors: Path = DEFAULT_MIRRORS,
            force: bool = False, mirror: Mirror | None = None) -> CollectResult:
    ensure_schema(conn)
    result = CollectResult(client.repo)
    mirror = mirror or Mirror(mirrors, client.repo, client.token())
    tgts = targets(conn, client, mirror)
    scan_repo(conn, client, mirror, tgts, result, force=force)
    import_ci_results(conn, client, tgts, result)
    return result
