"""GitHub REST API の薄い窓口。

PoC では GitHub App や Webhook を使わず、個人のトークンでこちらから読みに行く（ポーリング）。
トークンは環境変数 GITHUB_TOKEN、なければ `gh auth token` から取る。
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import urllib.error
import urllib.parse
import urllib.request

API = "https://api.github.com"


class GitHubError(Exception):
    pass


def token_from_env() -> str:
    token = os.environ.get("GITHUB_TOKEN")
    if token:
        return token
    try:
        out = subprocess.run(["gh", "auth", "token"], capture_output=True, text=True, check=True)
    except (OSError, subprocess.CalledProcessError) as e:
        raise GitHubError("トークンがない。GITHUB_TOKEN を設定するか、gh auth login する") from e
    return out.stdout.strip()


class GitHubClient:
    """1つのリポジトリを相手にする。"""

    def __init__(self, repo: str, token: str | None = None, api: str = API):
        if not re.fullmatch(r"[\w.-]+/[\w.-]+", repo):
            raise GitHubError(f"リポジトリは owner/name の形で指定する: {repo}")
        self.repo = repo
        self.api = api
        self._token = token or token_from_env()

    # ------------------------------------------------------------ 通信

    def _request(self, method: str, path: str, body: dict | None = None,
                 params: dict | None = None, url: str | None = None):
        if url is None:
            url = f"{self.api}{path}"
            if params:
                url += "?" + urllib.parse.urlencode(params)
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method, headers={
            "Authorization": f"Bearer {self._token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "reqdb-poc",
            **({"Content-Type": "application/json"} if data else {}),
        })
        try:
            with urllib.request.urlopen(req, timeout=30) as res:
                raw = res.read()
                return (json.loads(raw) if raw else None), res.headers
        except urllib.error.HTTPError as e:
            detail = e.read().decode(errors="replace")[:300]
            raise GitHubError(f"{method} {path or url}: {e.code} {detail}") from e

    def _paged(self, path: str, params: dict | None = None):
        params = {"per_page": 100, **(params or {})}
        data, headers = self._request("GET", path, params=params)
        yield from data
        while True:
            m = re.search(r'<([^>]+)>;\s*rel="next"', headers.get("Link", "") or "")
            if not m:
                return
            data, headers = self._request("GET", "", url=m.group(1))
            yield from data

    # ------------------------------------------------------------ ラベル

    def label_names(self) -> set[str]:
        return {lb["name"] for lb in self._paged(f"/repos/{self.repo}/labels")}

    def create_label(self, name: str, color: str, description: str = "") -> None:
        self._request("POST", f"/repos/{self.repo}/labels",
                      {"name": name, "color": color, "description": description})

    # ------------------------------------------------------------ Issue

    def issues_with_label(self, label: str) -> list[dict]:
        items = self._paged(f"/repos/{self.repo}/issues", {"labels": label, "state": "all"})
        return [i for i in items if "pull_request" not in i]

    def create_issue(self, title: str, body: str, labels: list[str]) -> dict:
        data, _ = self._request("POST", f"/repos/{self.repo}/issues",
                                {"title": title, "body": body, "labels": labels})
        return data

    def update_issue(self, number: int, **fields) -> dict:
        data, _ = self._request("PATCH", f"/repos/{self.repo}/issues/{number}", fields)
        return data

    def add_labels(self, number: int, labels: list[str]) -> None:
        self._request("POST", f"/repos/{self.repo}/issues/{number}/labels", {"labels": labels})

    def remove_label(self, number: int, label: str) -> None:
        try:
            self._request("DELETE", f"/repos/{self.repo}/issues/{number}/labels/"
                          + urllib.parse.quote(label, safe=""))
        except GitHubError as e:
            if ": 404 " not in str(e):  # 付いていないなら何もしない
                raise

    def add_comment(self, number: int, body: str) -> None:
        self._request("POST", f"/repos/{self.repo}/issues/{number}/comments", {"body": body})

    # ------------------------------------------------------------ PR

    def pulls(self) -> list[dict]:
        return list(self._paged(f"/repos/{self.repo}/pulls",
                                {"state": "all", "sort": "updated", "direction": "desc"}))

    def pull_files(self, number: int) -> list[str]:
        """PR で変わったファイルのパス（名前を変えたものは新しいパス）。"""
        return [f["filename"] for f in self._paged(f"/repos/{self.repo}/pulls/{number}/files")]

    # ------------------------------------------------------------ trace チェックの結果

    def issue_comments(self, number: int) -> list[dict]:
        return list(self._paged(f"/repos/{self.repo}/issues/{number}/comments"))

    def update_comment(self, comment_id: int, body: str) -> None:
        self._request("PATCH", f"/repos/{self.repo}/issues/comments/{comment_id}", {"body": body})

    def create_status(self, sha: str, state: str, description: str, context: str) -> None:
        """コミットに結果の印（commit status）を付ける。PR のチェック欄に出る。

        提案書では GitHub App の Checks API を使うが、PoC は個人のトークンなので commit status で代える。
        """
        self._request("POST", f"/repos/{self.repo}/statuses/{sha}",
                      {"state": state, "description": description[:140], "context": context})

    # ------------------------------------------------------------ CI（GitHub Actions）の結果

    def repo_info(self) -> dict:
        data, _ = self._request("GET", f"/repos/{self.repo}")
        return data

    def workflow_runs(self, head_sha: str) -> list[dict]:
        data, _ = self._request("GET", f"/repos/{self.repo}/actions/runs",
                                params={"head_sha": head_sha, "per_page": 20})
        return data.get("workflow_runs", [])

    def run_artifacts(self, run_id: int) -> list[dict]:
        data, _ = self._request("GET", f"/repos/{self.repo}/actions/runs/{run_id}/artifacts")
        return data.get("artifacts", [])

    def download_artifact(self, artifact_id: int) -> bytes:
        """成果物の zip を取る。GitHub は署名付きの URL へリダイレクトするので、その先にはトークンを送らない。"""

        class _NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *args, **kwargs):
                return None

        req = urllib.request.Request(
            f"{self.api}/repos/{self.repo}/actions/artifacts/{artifact_id}/zip",
            headers={"Authorization": f"Bearer {self._token}", "Accept": "application/vnd.github+json",
                     "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "reqdb-poc"})
        opener = urllib.request.build_opener(_NoRedirect)
        try:
            with opener.open(req, timeout=60) as res:
                return res.read()
        except urllib.error.HTTPError as e:
            if e.code not in (301, 302, 303, 307, 308):
                detail = e.read().decode(errors="replace")[:300]
                raise GitHubError(f"GET artifacts/{artifact_id}/zip: {e.code} {detail}") from e
            location = e.headers["Location"]
        plain = urllib.request.Request(location, headers={"User-Agent": "reqdb-poc"})
        with urllib.request.urlopen(plain, timeout=120) as res:
            return res.read()

    def token(self) -> str:
        """git で取ってくるときに使う。"""
        return self._token
