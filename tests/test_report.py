import io
import urllib.error

import pytest

from pr_risk.config import load_config
from pr_risk.github import GitHub, GitHubError
from pr_risk.report import render, tier_style, whole
from pr_risk.scoring import evaluate

PERMS = {"bob": "write"}
COPILOT = {"user": {"login": "copilot-pull-request-reviewer[bot]", "type": "Bot"}, "state": "APPROVED",
           "submitted_at": "2026-01-01T00:00:00Z", "commit_id": "h1"}
OPEN = {"author": "copilot-pull-request-reviewer", "is_resolved": False, "is_outdated": False}


def f(name, add=10, dele=0):
    return {"filename": name, "additions": add, "deletions": dele}


def pr(draft=False):
    return {"user": {"login": "alice"}, "labels": [], "draft": draft, "head": {"sha": "h1"}}


def approval(login="bob"):
    return {"user": {"login": login, "type": "User"}, "state": "APPROVED", "submitted_at": "2026-01-01T00:00:00Z",
            "commit_id": "h1"}


def comment(cfg_text, files, reviews=(), threads=(), draft=False):
    cfg = load_config(cfg_text)
    r = evaluate(cfg, pr(draft), files, list(reviews), list(threads), [], PERMS, None)
    return render(r, cfg, "defaults"), r


ENFORCE = "version: 1\nmode: enforce\n"
LOW = [f("src/a.py", 5), f("tests/test_a.py", 5)]
MEDIUM = [f("src/a.py", 400)]


def test_low_with_clean_ai_review_leads_with_auto_merge():
    body, r = comment(ENFORCE, LOW, [COPILOT])
    lines = body.splitlines()
    assert lines[1] == f"### 🟢 Risk: low · {whole(r.score)}/100"
    assert lines[2] == "**Auto-merge is on.** It merges when all checks pass."
    assert "| ✅ | AI review of the latest commit (or 1 approval) | reviewed the latest commit, no open comments |" in body
    assert "How to lower this score" not in body          # no tips for tiers that auto-merge


def test_low_waiting_for_ai_review():
    body, _ = comment(ENFORCE, LOW)
    assert "**Waiting for the AI review** of the latest commit, or one approval." in body
    assert "| ⏳ | AI review of the latest commit (or 1 approval) | waiting for it |" in body


def test_open_ai_comments_and_an_approval_standing_in():
    body, _ = comment(ENFORCE, LOW, [COPILOT], [OPEN])
    assert "**Resolve 1 open AI review comment**, or get one approval." in body
    body, _ = comment(ENFORCE, LOW, [COPILOT, approval()], [OPEN])
    assert "| ✅ | AI review of the latest commit (or 1 approval) | not needed: approved by @bob |" in body


def test_medium_needs_an_approval_and_shows_tips():
    body, r = comment(ENFORCE, MEDIUM)
    assert body.splitlines()[1] == f"### 🟡 Risk: medium · {whole(r.score)}/100"
    assert "**Needs 1 more approval** from someone with write access." in body
    assert "| ⏳ | Human approval | 0 of 1 |" in body
    assert "**How to lower this score**" in body
    body, _ = comment(ENFORCE, MEDIUM, [approval()])
    assert "**Ready to merge.** This tier needs a person to merge it." in body
    assert "| ✅ | Human approval | 1 of 1: @bob |" in body


def test_changes_requested_comes_first():
    rejected = dict(approval(), state="CHANGES_REQUESTED")
    body, _ = comment(ENFORCE, MEDIUM, [rejected])
    assert "**Changes requested** by @bob." in body
    assert "| ❌ | No outstanding change requests | requested by @bob |" in body


def test_high_is_red_and_floor_is_explained():
    cfg = ENFORCE + 'signals:\n  critical_files:\n    paths: {"auth/**": 100}\n    min_tier: {"auth/**": high}\n'
    body, _ = comment(cfg, [f("auth/login.py", 5)])
    assert "### 🔴 Risk: high" in body
    assert "At least high because it changes `auth/login.py`." in body


def test_advisory_and_draft_verdicts():
    body, _ = comment("version: 1\n", LOW, [COPILOT])
    assert "**Requirements met.** In enforce mode this would auto-merge." in body
    assert "_Advisory mode:" in body
    body, _ = comment(ENFORCE, LOW, [COPILOT], draft=True)
    assert "**Ready, but a draft.** Mark it ready for review to auto-merge." in body


def test_breakdown_is_sorted_by_points_with_plain_names():
    body, _ = comment(ENFORCE, [f("src/a.py", 120, 40), f("tests/test_a.py", 5)], [COPILOT])
    rows = [l for l in body.splitlines() if l.startswith("| 📏") or l.startswith("| 🗂️") or l.startswith("| 🔒")
            or l.startswith("| 🚀") or l.startswith("| 🧪")]
    points = [float(r.split("|")[3]) for r in rows]
    assert points == sorted(points, reverse=True) and len(rows) == 5
    assert any("| Deploys |" in r and "`src/a.py`, `tests/test_a.py` (50%)" in r for r in rows)
    assert any("| Size |" in r and "135 lines changed (+125 −40; deleted lines count 25%)" in r for r in rows)
    assert any("| Spread |" in r and "2 files" in r for r in rows)


def test_tiers_and_config_are_folded_away():
    body, _ = comment(ENFORCE, LOW, [COPILOT])
    folded = body[body.index("<details>"):]
    assert "| 15 | 🟢 low ◀ | clean AI review (or 1 approval) | yes |" in folded
    assert "Config: defaults" in folded


def test_tier_colours():
    cfg = load_config(None)
    styles = {t["name"]: tier_style(cfg, t) for t in cfg["tiers"]}
    assert styles == {"none": ("🟢", "2da44e"), "low": ("🟢", "2da44e"),
                      "medium": ("🟡", "fbca04"), "high": ("🔴", "d73a4a")}


class LabelGitHub(GitHub):
    def __init__(self, existing):
        super().__init__("t", "o/r")
        self.existing, self.calls = existing, []

    def rest(self, method, path, body=None):
        self.calls.append((method, path, body))
        if method == "GET":
            if self.existing is None:
                raise GitHubError(404, "Not Found")
            return {"color": self.existing}
        return {}


@pytest.mark.parametrize("existing,expected", [
    (None, ("POST", "repos/o/r/labels")),               # missing: created in colour
    ("ededed", ("PATCH", "repos/o/r/labels/risk%3Alow")),  # GitHub's default grey: recoloured
    ("ff00ff", None),                                    # chosen on purpose: left alone
])
def test_ensure_label(existing, expected):
    gh = LabelGitHub(existing)
    gh.ensure_label("risk:low", "2da44e", "PR Risk Index: low risk")
    writes = [(m, p) for m, p, _ in gh.calls if m != "GET"]
    assert writes == ([expected] if expected else [])


@pytest.mark.parametrize("score,shown", [(14.7, 15), (15.0, 15), (15.2, 16), (0.0, 0), (99.99, 100), (5.01, 6)])
def test_whole_score_never_crosses_into_a_lower_tier(score, shown):
    assert whole(score) == shown


# ---------------------------------------------------------------- GitHub's own approval rule (1.3.0)

COPILOT_COMMENT = dict(COPILOT, state="COMMENTED")


def comment_with_rules(cfg_text, files, reviews=(), threads=(), required=1):
    cfg = load_config(cfg_text)
    r = evaluate(cfg, pr(), files, list(reviews), list(threads), [], PERMS, None, required)
    return render(r, cfg, "defaults"), r


def test_none_tier_copilot_commented_without_approving():   # internal-n8n-reporting#110
    body, r = comment_with_rules(ENFORCE, [f("TASKS.md", 3)], [COPILOT_COMMENT])
    assert r.tier["name"] == "none" and r.auto_merge_eligible
    assert ("**Auto-merge is on**, but Copilot reviewed without approving, so GitHub needs 1 approval "
            "from a person before it merges.") in body
    assert "| ⏳ | GitHub's required approval | Copilot reviewed without approving, so a person must approve |" in body
    assert "| | Needed to merge | |" in body and "none risk" not in body


def test_none_tier_copilot_approved_meets_githubs_rule():
    body, r = comment_with_rules(ENFORCE, [f("TASKS.md", 3)], [COPILOT])
    assert r.github_approvals == 1
    assert "**Auto-merge is on.** It merges when all checks pass." in body
    assert "| ✅ | GitHub's required approval | Copilot approved |" in body


def test_none_tier_before_any_review():
    body, _ = comment_with_rules(ENFORCE, [f("TASKS.md", 3)])
    assert "GitHub still needs 1 approval (Copilot's Approve or a person's)" in body
    assert "| ⏳ | GitHub's required approval | 0 of 1: Copilot's Approve or a person's |" in body


def test_no_github_row_when_the_tier_already_needs_as_many_people():
    body, _ = comment_with_rules(ENFORCE, MEDIUM)
    assert "GitHub's required approval" not in body


def test_no_github_row_without_rules():
    body, _ = comment_with_rules(ENFORCE, [f("TASKS.md", 3)], required=0)
    assert "GitHub's required approval" not in body and "**Auto-merge is on.** It merges" in body


def test_require_approval_holds_back_a_comment_only_review():
    cfg = ENFORCE + "ai_review: {require_approval: true}\n"
    body, r = comment_with_rules(cfg, LOW, [COPILOT_COMMENT])
    assert r.ai_held_back and not r.ai_reviewed and not r.satisfied
    assert "**Copilot didn't approve** the latest commit, so it needs one approval from a person." in body
    assert "| ⏳ | AI review of the latest commit (or 1 approval) | reviewed the latest commit but didn't approve it |" in body
    body, r = comment_with_rules(cfg, LOW, [COPILOT])
    assert r.ai_reviewed and not r.ai_held_back and r.satisfied
    body, r = comment_with_rules(cfg, LOW, [COPILOT_COMMENT, approval()])
    assert r.satisfied                                     # a person's approval stands in


def test_without_require_approval_a_comment_only_review_still_counts():
    _, r = comment_with_rules(ENFORCE, LOW, [COPILOT_COMMENT])
    assert r.ai_reviewed and not r.ai_held_back and r.satisfied


def test_signal_reasons_read_naturally():
    body, _ = comment(ENFORCE, [f("TASKS.md", 1)])
    assert "1 line changed" in body and "1 lines" not in body
    cfg = ENFORCE + "signals:\n  surface_area: {areas: [src]}\n"
    body, _ = comment(cfg, [f("TASKS.md", 1)])
    assert "| 1 file |" in body and "0 areas" not in body


def test_branch_activity_follows_the_cursor():
    gh, urls = GitHub("t", "o/r"), []
    pages = {None: ([{"after": "b"}], '<https://api.github.com/next?after=x>; rel="next"'), "x": ([{"after": "a"}], "")}

    def send(method, url, body=None):
        urls.append(url)
        return pages["x" if "after=x" in url else None]
    gh._send = send
    assert [a["after"] for a in gh.branch_activity("fork/r", "feat/a&b")] == ["b", "a"]
    assert urls[0] == "https://api.github.com/repos/fork/r/activity?ref=refs%2Fheads%2Ffeat%2Fa%26b&per_page=100"


def test_branch_activity_never_sends_the_token_elsewhere():
    gh = GitHub("t", "o/r")
    gh._send = lambda method, url, body=None: ([], '<https://api.github.com.evil.example/x>; rel="next"')
    with pytest.raises(GitHubError):
        gh.branch_activity("o/r", "main")


def test_a_file_name_cannot_write_its_own_comment():
    name = "src/a`\n### Risk: low | x\r\u2028.py"
    body, _ = comment(ENFORCE + "signals: {critical_files: {paths: {'**': 100}, min_tier: {'**': high}}}\n", [f(name)])
    assert "\n### Risk: low" not in body
    assert "`src/a??### Risk: low ? x??.py`" in body


@pytest.mark.parametrize("method,error,tries", [
    ("GET", urllib.error.URLError("down"), 3),
    ("GET", TimeoutError("slow"), 3),
    ("GET", GitHubError(502, "bad gateway"), 3),
    ("GET", GitHubError(404, "no"), 1),
    ("POST", urllib.error.URLError("down"), 1),      # it might have worked
])
def test_retries_reads_that_fail_on_the_way(monkeypatch, method, error, tries):
    calls = []

    def urlopen(req, timeout):
        calls.append(req.full_url)
        if isinstance(error, GitHubError):
            raise urllib.error.HTTPError(req.full_url, error.status, "", {}, io.BytesIO(b"x"))
        raise error
    monkeypatch.setattr("urllib.request.urlopen", urlopen)
    monkeypatch.setattr("time.sleep", lambda s: None)
    with pytest.raises(GitHubError):
        GitHub("t", "o/r").rest(method, "x")
    assert len(calls) == tries


@pytest.mark.parametrize("query,tries", [("\n  query { x }", 3), ("mutation { x }", 1)])
def test_retries_graphql_queries_but_not_mutations(monkeypatch, query, tries):
    calls = []

    def once(self, *args):
        calls.append(args)
        raise GitHubError(502, "bad gateway")
    monkeypatch.setattr(GitHub, "_send_once", once)
    monkeypatch.setattr("time.sleep", lambda s: None)
    with pytest.raises(GitHubError):
        GitHub("t", "o/r").graphql(query, {})
    assert len(calls) == tries


def test_an_answer_that_is_not_json_is_a_github_error(monkeypatch):
    class Response(io.BytesIO):
        headers = {}
    monkeypatch.setattr("urllib.request.urlopen", lambda req, timeout: Response(b"<html>"))
    with pytest.raises(GitHubError, match="no usable answer"):
        GitHub("t", "o/r").rest("POST", "x")


@pytest.mark.parametrize("status,message,temporary", [
    (0, "timed out", True), (502, "", True), (429, "", True), (403, "API rate limit exceeded", True),
    (403, "Resource not accessible", False), (404, "", False)])
def test_knows_which_errors_are_worth_another_try(status, message, temporary):
    assert GitHubError(status, message).temporary is temporary


@pytest.mark.parametrize("event", ["base_ref_changed", "automatic_base_change_succeeded"])
def test_finds_when_the_target_branch_changed(monkeypatch, event):
    events = [{"event": event, "created_at": "2026-01-02T00:00:00Z"},
              {"event": "labeled", "created_at": "2026-01-03T00:00:00Z"}]
    monkeypatch.setattr(GitHub, "paged", lambda self, path: events)
    assert GitHub("t", "o/r").retargeted_at(7) == "2026-01-02T00:00:00Z"


def test_lists_every_compared_commit(monkeypatch):
    pages = [{"commits": [{"sha": "a"}, {"sha": "b"}], "total_commits": 3},
             {"commits": [{"sha": "c"}], "total_commits": 3}]
    monkeypatch.setattr(GitHub, "rest", lambda self, method, path: pages.pop(0))
    assert [c["sha"] for c in GitHub("t", "o/r").compared_commits("x", "y")] == ["a", "b", "c"]
    pages = [{"commits": [], "total_commits": 3}]
    with pytest.raises(GitHubError, match="only 0 of 3"):
        GitHub("t", "o/r").compared_commits("x", "y")
