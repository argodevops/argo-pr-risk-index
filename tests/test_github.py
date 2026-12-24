"""The API client, with its transport replaced."""

import base64
import re

import pytest

from pr_risk import github
from pr_risk.github import GitHub, GitHubError


class Stub(GitHub):
    """Answers `rest` from a function of (method, path)."""

    def __init__(self, answer):
        super().__init__("token", "o/r")
        self.answer, self.asked = answer, []

    def rest(self, method, path, body=None):
        self.asked.append(path)
        return self.answer(path)


def refuse(status):
    def answer(path):
        raise GitHubError(status, "no")
    return answer


def page_of(path):
    return int(re.search(r"[?&]page=(\d+)", path).group(1))


def closed(number, login="alice", merged="2026-01-02T00:00:00Z", updated="2026-01-02T00:00:00Z"):
    return {"number": number, "user": {"login": login}, "merged_at": merged, "updated_at": updated}


SINCE = "2026-01-01T00:00:00Z"


def test_recent_merged_prs_are_the_authors_and_in_the_window():
    prs = [closed(1), closed(2, "bob"), closed(3, merged=None), closed(4, merged="2025-12-31T23:59:59Z"),
           closed(5, "Copilot")]
    gh = Stub(lambda path: prs)
    assert [p["number"] for p in gh.recent_merged_prs("alice", SINCE)] == [1]
    assert [p["number"] for p in gh.recent_merged_prs("Copilot", SINCE)] == [5]
    assert "state=closed&sort=updated&direction=desc" in gh.asked[0]


def test_recent_merged_prs_reads_pages_until_the_window_ends():
    old = "2025-12-01T00:00:00Z"
    pages = {1: [closed(n) for n in range(100)],
             2: [closed(99)] + [closed(n) for n in range(100, 198)] + [closed(198, merged=old, updated=old)]}
    gh = Stub(lambda path: pages[page_of(path)])
    assert [p["number"] for p in gh.recent_merged_prs("alice", SINCE)] == list(range(198))   # 99 moved page
    assert len(gh.asked) == 2


def test_recent_merged_prs_fails_when_there_are_too_many_to_list(monkeypatch):
    monkeypatch.setattr(github, "MAX_PR_PAGES", 2)
    gh = Stub(lambda path: [closed(n) for n in range(100)] if page_of(path) < 9 else pytest.fail("no limit"))
    with pytest.raises(GitHubError):
        gh.recent_merged_prs("alice", SINCE)
    assert len(gh.asked) == 2


def test_retargeted_at_is_the_latest_change():
    events = [{"event": "base_ref_changed", "created_at": "2026-01-01T00:00:00Z"},
              {"event": "automatic_base_change_succeeded", "created_at": "2026-01-03T00:00:00Z"},
              {"event": "base_ref_changed", "created_at": "2026-01-02T00:00:00Z"},
              {"event": "labeled", "created_at": "2026-01-09T00:00:00Z"}]
    gh = Stub(lambda path: events)
    assert gh.retargeted_at(7) == "2026-01-03T00:00:00Z"
    assert gh.asked[0].startswith("repos/o/r/issues/7/events")
    assert Stub(lambda path: []).retargeted_at(7) == ""


def test_compared_commits_reads_every_page():
    pages = {1: ["a", "b"], 2: ["c"]}
    gh = Stub(lambda path: {"commits": pages[page_of(path)], "total_commits": 3})
    assert gh.compared_commits("x", "y") == ["a", "b", "c"]


def test_compared_commits_stops_at_the_page_limit(monkeypatch):
    monkeypatch.setattr(github, "MAX_COMMIT_PAGES", 2)
    gh = Stub(lambda path: {"commits": ["a"], "total_commits": 99} if page_of(path) < 9 else pytest.fail("no limit"))
    with pytest.raises(GitHubError):
        gh.compared_commits("x", "y")
    assert len(gh.asked) == 2


@pytest.mark.parametrize("read,missing", [(lambda gh: gh.permission("bob"), "none"),
                                          (lambda gh: gh.file_text("a.yml", "main"), None)])
def test_only_not_found_means_there_is_none(read, missing):
    assert read(Stub(refuse(404))) == missing
    for status in (403, 500, 0):
        with pytest.raises(GitHubError):
            read(Stub(refuse(status)))


def test_file_text_is_decoded():
    assert Stub(lambda path: {"content": base64.b64encode(b"mode: enforce").decode()}).file_text("a", "b") == "mode: enforce"


def test_auto_merge_is_only_for_the_scored_commit():
    gh, sent = GitHub("token", "o/r"), []
    gh.graphql = lambda query, variables: sent.append((query, variables))
    gh.enable_auto_merge("PR_1", "squash", "abc")
    query, variables = sent[0]
    assert "expectedHeadOid: $head" in query and variables["head"] == "abc"
