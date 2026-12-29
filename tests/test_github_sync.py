"""段階2: Issue の同期と PR の読み取り。GitHub の代わりに手元の偽物を使う。"""

from __future__ import annotations

from pathlib import Path

import pytest

from reqdb.db import connect
from reqdb.edit import add_requirement, edit_requirement
from reqdb.excel_import import import_excel
from reqdb.github_sync import (closing_issue_numbers, link_existing_issues, sync_issues, sync_pulls,
                               trace_rows)
from reqdb.views import ensure_schemas, matrix

SAMPLES = Path(__file__).resolve().parent.parent / "samples"
V1 = SAMPLES / "chatgpt_export_v1.xlsx"
V2 = SAMPLES / "chatgpt_export_v2.xlsx"


class FakeGitHub:
    def __init__(self, repo="owner/app"):
        self.repo = repo
        self.labels: set[str] = set()
        self.issues: dict[int, dict] = {}
        self.comments: dict[int, list[str]] = {}
        self.prs: list[dict] = []
        self._next = 1

    def _new_number(self):
        n = self._next
        self._next += 1
        return n

    def label_names(self):
        return set(self.labels)

    def create_label(self, name, color, description=""):
        assert name not in self.labels
        self.labels.add(name)

    def issues_with_label(self, label):
        return [dict(i) for i in self.issues.values() if label in i["labels"]]

    def create_issue(self, title, body, labels):
        n = self._new_number()
        self.issues[n] = {"number": n, "title": title, "body": body, "labels": list(labels),
                          "state": "open", "html_url": f"https://example/{n}"}
        return dict(self.issues[n])

    def update_issue(self, number, **fields):
        if fields.get("state") == "open":
            fields["state_reason"] = "reopened"
        self.issues[number].update(fields)
        return dict(self.issues[number])

    def add_labels(self, number, labels):
        self.issues[number]["labels"] += labels

    def remove_label(self, number, label):
        if label in self.issues[number]["labels"]:
            self.issues[number]["labels"].remove(label)

    def add_comment(self, number, body):
        self.comments.setdefault(number, []).append(body)

    def add_pr(self, title, body, merged=False):
        n = self._new_number()
        self.prs.append({"number": n, "title": title, "body": body,
                         "state": "closed" if merged else "open",
                         "merged_at": "2026-12-28T00:00:00Z" if merged else None,
                         "head": {"sha": "abc"}, "html_url": f"https://example/pull/{n}",
                         "updated_at": "2026-12-28T00:00:00Z"})
        return n

    def pulls(self):
        return list(self.prs)

    def close_by_merge(self, number):
        """PR のマージで GitHub が Issue を閉じたときと同じ状態にする（reqdb を通さない）。"""
        self.issues[number].update(state="closed", state_reason="completed")

    def issue_of(self, req_id):
        return next(i for i in self.issues.values() if f"req:{req_id}" in i["labels"])


@pytest.fixture
def conn(tmp_path):
    c = connect(tmp_path / "t.db")
    yield c
    c.close()


def _actions(actions):
    return {a.req_id: a.action for a in actions}


def test_v1_では承認済みの要件13件だけが_Issue_になる(conn):
    gh = FakeGitHub()
    import_excel(conn, V1)
    actions = sync_issues(conn, gh)
    assert set(_actions(actions).values()) == {"作成"}
    assert len(gh.issues) == 13
    assert "req:S-013" not in gh.labels and "req:S-015" not in gh.labels
    s006 = gh.issue_of("S-006")
    assert s006["title"] == "[S-006] 個人情報は1年で削除する"
    assert "要件" in s006["labels"]
    assert "個人情報保護規程 第12条" in s006["body"]
    # もう一度同期しても何も起きない。
    assert sync_issues(conn, gh) == []


def test_v2_を取り込んで同期すると作成_更新_閉じるが起きる(conn):
    gh = FakeGitHub()
    import_excel(conn, V1)
    sync_issues(conn, gh)
    import_excel(conn, V2)
    actions = sync_issues(conn, gh)
    assert _actions(actions) == {
        "S-001": "更新",  # 版は1のままでも、中身のハッシュで気づく
        "S-006": "更新",
        "S-010": "閉じる",
        "S-013": "作成",
        "S-016": "作成",
    }
    s006 = gh.issue_of("S-006")
    assert s006["title"] == "[S-006] 個人情報は3年で削除する"
    comment = gh.comments[s006["number"]][0]
    assert "受付から1年を過ぎたら" in comment and "受付から3年を過ぎたら" in comment
    s010 = gh.issue_of("S-010")
    assert s010["state"] == "closed" and "要件廃止" in s010["labels"]
    assert sync_issues(conn, gh) == []


def test_DB_を失っても既存の_Issue_を引き継ぎ二重に作らない(conn, tmp_path):
    gh = FakeGitHub()
    import_excel(conn, V1)
    sync_issues(conn, gh)
    other = connect(tmp_path / "other.db")
    import_excel(other, V1)
    actions = sync_issues(other, gh)
    assert set(_actions(actions).values()) == {"取り込み"}
    assert len(gh.issues) == 13
    assert sync_issues(other, gh) == []
    other.close()


def test_dry_run_は_GitHub_を変えない(conn):
    gh = FakeGitHub()
    import_excel(conn, V1)
    actions = sync_issues(conn, gh, dry_run=True)
    assert len(actions) == 13 and gh.issues == {} and gh.labels == set()


def test_本システムが正本の要件はレビュー中の間は_Issue_を直さない(conn):
    gh = FakeGitHub()
    import_excel(conn, V1)
    add_requirement(conn, id="FR-0001", kind="機能要件", title="要約する",
                    body="本文の要約を作ること。", parent_id="R-001", state="承認済み")
    sync_issues(conn, gh)
    number = gh.issue_of("FR-0001")["number"]
    edit_requirement(conn, "FR-0001", body="本文を200字以内で要約すること。")
    assert _actions(sync_issues(conn, gh)) == {"FR-0001": "注意"}
    assert "200字" not in gh.issues[number]["body"]
    edit_requirement(conn, "FR-0001", state="承認済み")
    assert _actions(sync_issues(conn, gh)) == {"FR-0001": "更新"}
    assert "200字" in gh.issues[number]["body"]


def test_Closes_の書き方を読み取る():
    text = "S-002 を実装\n\nCloses #3, fixes #5\nresolved: #7\nRefs #9\n#11 closes"
    assert closing_issue_numbers(text) == [3, 5, 7]
    assert closing_issue_numbers(None) == []


def test_PR_から要件をたどれる(conn):
    gh = FakeGitHub()
    import_excel(conn, V1)
    sync_issues(conn, gh)
    s002 = gh.issue_of("S-002")["number"]
    s012 = gh.issue_of("S-012")["number"]
    pr1 = gh.add_pr("分類を実装", f"Closes #{s002}", merged=True)
    pr2 = gh.add_pr("手動変更", f"Fixes #{s012}\nCloses #999")
    gh.add_pr("README", "関係なし")
    rows = sync_pulls(conn, gh)
    assert {(r["pr_number"], r["req_id"]) for r in rows} == {(pr1, "S-002"), (pr2, "S-012"), (pr2, None)}

    trace = {t["req"]["id"]: t for t in trace_rows(conn, gh.repo)}
    assert trace["S-002"]["need_id"] == "N-001"
    assert [p["pr_number"] for p in trace["S-002"]["prs"]] == [pr1]
    assert trace["S-002"]["prs"][0]["merged"] == 1
    assert trace["S-003"]["prs"] == []
    # PR を読み直すと前回の結果は置き換わる。
    gh.prs = gh.prs[:1]
    assert len(sync_pulls(conn, gh)) == 1


# ---------------------------------------------------------------- 閉じた Issue の扱い


def _closed_after_merge(conn, gh, req_id="S-002"):
    """v1 を同期し、要件の Issue を PR のマージで閉じる。"""
    import_excel(conn, V1)
    sync_issues(conn, gh)
    number = gh.issue_of(req_id)["number"]
    gh.add_pr("実装", f"Closes #{number}", merged=True)
    gh.close_by_merge(number)
    return number


def test_要件が変わっていなければ_マージで閉じた_Issue_を開き直さない(conn):
    gh = FakeGitHub()
    number = _closed_after_merge(conn, gh)
    assert sync_issues(conn, gh) == []
    assert gh.issues[number]["state"] == "closed"
    # DB にも閉じた状態が写る。
    row = conn.execute("SELECT state, state_reason FROM issue_links WHERE req_id = 'S-002'").fetchone()
    assert tuple(row) == ("closed", "completed")


def test_閉じたあとに要件が変わったら開き直して前後をコメントする(conn):
    gh = FakeGitHub()
    number = _closed_after_merge(conn, gh, "S-006")
    import_excel(conn, V2)
    actions = {a.req_id: a for a in sync_issues(conn, gh)}
    assert actions["S-006"].action == "開き直す"
    assert "閉じたあとに要件が変わった" in actions["S-006"].note
    assert gh.issues[number]["state"] == "open"
    assert "受付から3年を過ぎたら" in gh.comments[number][-1]


def test_廃止が取り消されたら開き直す(conn, tmp_path):
    gh = FakeGitHub()
    import_excel(conn, V1)
    add_requirement(conn, id="FR-0001", kind="機能要件", title="要約する",
                    body="本文の要約を作ること。", parent_id="R-001", state="承認済み")
    sync_issues(conn, gh)
    number = gh.issue_of("FR-0001")["number"]
    edit_requirement(conn, "FR-0001", state="廃止")
    assert _actions(sync_issues(conn, gh)) == {"FR-0001": "閉じる"}
    edit_requirement(conn, "FR-0001", state="承認済み")
    actions = {a.req_id: a for a in sync_issues(conn, gh)}
    assert actions["FR-0001"].action == "開き直す" and "廃止の取り消し" in actions["FR-0001"].note
    assert gh.issues[number]["state"] == "open" and "要件廃止" not in gh.issues[number]["labels"]


def test_DB_を作り直しても版が同じなら閉じた_Issue_に触らない(conn, tmp_path):
    gh = FakeGitHub()
    number = _closed_after_merge(conn, gh)
    for adopt in ("同期で引き継ぐ", "link-only で引き継ぐ"):
        other = connect(tmp_path / f"{adopt}.db")
        import_excel(other, V1)
        if adopt == "link-only で引き継ぐ":
            link_existing_issues(other, gh)
        actions = sync_issues(other, gh)
        assert all(a.action == "取り込み" for a in actions)
        assert gh.issues[number]["state"] == "closed" and number not in gh.comments
        assert sync_issues(other, gh) == []
        other.close()


def test_DB_を作り直したあと版が上がっていたら書き直して版をコメントする(conn, tmp_path):
    gh = FakeGitHub()
    number = _closed_after_merge(conn, gh, "S-006")
    other = connect(tmp_path / "other.db")
    import_excel(other, V1)
    import_excel(other, V2)
    link_existing_issues(other, gh)
    actions = {a.req_id: a.action for a in sync_issues(other, gh)}
    assert actions["S-006"] == "開き直す"
    assert gh.issues[number]["state"] == "open"
    assert "版 1 から版 2" in gh.comments[number][-1]
    other.close()


def test_実装せずに閉じた_Issue_は抜けとして出す(conn):
    gh = FakeGitHub()
    import_excel(conn, V1)
    sync_issues(conn, gh)
    s003 = gh.issue_of("S-003")["number"]
    gh.issues[s003].update(state="closed", state_reason="not_planned")  # 手で閉じた
    s002 = _closed_after_merge_existing(gh, "S-002")
    assert sync_issues(conn, gh) == []  # どちらも開き直さない
    sync_pulls(conn, gh)
    ensure_schemas(conn)
    rows = {row["sys"]["id"]: row["gaps"] for row in matrix(conn, gh.repo)["rows"] if row.get("sys")}
    assert "closed-no-pr" in rows["S-003"]
    assert "closed-no-pr" not in rows["S-002"] and gh.issues[s002]["state"] == "closed"


def _closed_after_merge_existing(gh, req_id):
    number = gh.issue_of(req_id)["number"]
    gh.add_pr("実装", f"Closes #{number}", merged=True)
    gh.close_by_merge(number)
    return number
