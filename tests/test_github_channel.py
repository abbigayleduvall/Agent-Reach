# -*- coding: utf-8 -*-
"""Dedicated tests for reading GitHub issues and PRs (#1140)."""

import json
from urllib.parse import parse_qs, urlsplit

import pytest

from agent_reach.channels.github import GitHubChannel
from agent_reach.runtime.result import TIMEOUT, ReachError


def _comment(i):
    return {
        "user": {"login": f"user{i}"},
        "body": f"comment {i}",
        "created_at": f"2026-12-{1 + i % 28:02d}T00:00:00Z",
        "author_association": "MEMBER" if i % 2 else "CONTRIBUTOR",
    }


def _fake_get(issue, comments):
    calls = []

    def get(path, timeout, accept="application/vnd.github+json"):
        calls.append(path)
        parts = urlsplit(path)
        if parts.path.endswith("/comments"):
            query = parse_qs(parts.query)
            per_page = int(query["per_page"][0])
            page = int(query.get("page", ["1"])[0])
            return json.dumps(comments[(page - 1) * per_page : page * per_page]).encode()
        return json.dumps(issue).encode()

    return get, calls


def _issue(n_comments, **extra):
    return {
        "title": "t",
        "html_url": "https://github.com/o/r/issues/1",
        "user": {"login": "author"},
        "body": "body",
        "state": "open",
        "labels": [],
        "comments": n_comments,
        **extra,
    }


def test_read_returns_every_comment_past_fifty():
    comments = [_comment(i) for i in range(74)]
    get, _ = _fake_get(_issue(74), comments)

    item = GitHubChannel._read(get, "o/r/issues/1", 10)[0]

    assert "comment 73" in item["text"]
    assert item["raw"]["comments_shown"] == 74
    assert item["raw"]["comments_truncated"] is False


def test_read_pages_through_comments_and_keeps_the_latest_when_capped():
    comments = [_comment(i) for i in range(1250)]
    get, calls = _fake_get(_issue(1250), comments)

    item = GitHubChannel._read(get, "https://github.com/o/r/issues/1", 10)[0]

    comment_calls = [c for c in calls if "/comments" in c]
    assert len(comment_calls) == 10
    assert "page=13" in comment_calls[-1]
    assert "comment 1249" in item["text"]
    assert "comment 299\n" not in item["text"]
    assert item["raw"]["comments_shown"] == 950
    assert item["raw"]["comments_truncated"] is True
    assert "300 earlier comments omitted" in item["text"]


def test_read_fetches_a_page_beyond_a_stale_comment_count():
    comments = [_comment(i) for i in range(130)]
    get, _ = _fake_get(_issue(100), comments)

    item = GitHubChannel._read(get, "https://github.com/o/r/issues/1", 10)[0]

    assert "comment 129" in item["text"]
    assert item["raw"]["comments_shown"] == 130


def test_read_returns_a_thread_of_a_thousand_comments_in_order():
    comments = [_comment(i) for i in range(1000)]
    get, _ = _fake_get(_issue(1000), comments)

    item = GitHubChannel._read(get, "o/r/issues/1", 10)[0]

    shown = [line.rsplit(" ", 1)[1] for line in item["text"].splitlines() if line.startswith("@user")]
    assert shown == [str(i) for i in range(1000)]
    assert item["raw"]["comments_truncated"] is False


def test_read_keeps_a_comment_that_arrives_on_a_full_last_page():
    comments = [_comment(i) for i in range(1001)]
    get, _ = _fake_get(_issue(1000), comments)

    item = GitHubChannel._read(get, "o/r/issues/1", 10)[0]

    assert "comment 1000" in item["text"]
    assert item["raw"]["comments_shown"] == 1001


def test_comment_pages_share_one_time_budget(monkeypatch):
    """A slow page may use the time that fast pages left, but the total stays bounded."""
    now = [0.0]
    monkeypatch.setattr("agent_reach.channels.github.time.monotonic", lambda: now[0])
    fake, _ = _fake_get(_issue(300), [_comment(i) for i in range(300)])
    budgets = []

    def get(path, timeout):
        if "/comments" in path:
            budgets.append(timeout)
        now[0] += 2
        return fake(path, timeout)

    GitHubChannel._read(get, "o/r/issues/1", 30)

    assert budgets == [28, 26, 24, 22]


def test_read_times_out_when_the_budget_is_spent(monkeypatch):
    now = [0.0]
    monkeypatch.setattr("agent_reach.channels.github.time.monotonic", lambda: now[0])
    fake, calls = _fake_get(_issue(900), [_comment(i) for i in range(900)])

    def get(path, timeout):
        now[0] += 4
        return fake(path, timeout)

    with pytest.raises(ReachError) as err:
        GitHubChannel._read(get, "o/r/issues/1", 10)

    assert err.value.code == TIMEOUT
    assert len(calls) == 3


def test_read_marks_each_comment_with_its_role_and_time():
    get, _ = _fake_get(_issue(1), [_comment(1)])

    item = GitHubChannel._read(get, "https://github.com/o/r/issues/1", 10)[0]

    assert "@user1 (MEMBER, 2026-12-02T00:00:00Z): comment 1" in item["text"]


def test_read_tells_a_merged_pr_from_a_closed_one():
    merged = _issue(
        0,
        state="closed",
        closed_at="2026-12-20T00:00:00Z",
        pull_request={"merged_at": "2026-12-20T00:00:00Z"},
    )
    closed = _issue(0, state="closed", state_reason=None, pull_request={"merged_at": None})
    issue = _issue(0, state="closed", state_reason="completed")

    merged_raw = GitHubChannel._read(_fake_get(merged, [])[0], "https://github.com/o/r/pull/1", 10)[0]["raw"]
    closed_raw = GitHubChannel._read(_fake_get(closed, [])[0], "https://github.com/o/r/pull/1", 10)[0]["raw"]
    issue_raw = GitHubChannel._read(_fake_get(issue, [])[0], "https://github.com/o/r/issues/1", 10)[0]["raw"]

    assert merged_raw["merged"] is True
    assert merged_raw["merged_at"] == "2026-12-20T00:00:00Z"
    assert merged_raw["closed_at"] == "2026-12-20T00:00:00Z"
    assert closed_raw["merged"] is False
    assert "merged" not in issue_raw
    assert issue_raw["state_reason"] == "completed"
