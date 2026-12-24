import json
from datetime import datetime, timezone

import pytest

from pr_risk.github import GitHubError
from pr_risk import main as main_module
from pr_risk.main import run
from pr_risk.report import MARKER


def scoring_run(run_id, status="completed", branch="topic", repo="o/r"):
    return {"id": run_id, "status": status, "head_branch": branch, "head_repository": {"full_name": repo}}


def commit(sha, author, committer=None, parents=("fork-point",)):
    return {"sha": sha, "parents": [{"sha": p} for p in parents], "author": {"login": author}, "committer": {"login": committer or author}}


def push(after, actor, at="2025-12-01T00:00:00Z"):   # before the PR was opened, unless a test says otherwise
    return {"after": after, "actor": {"login": actor}, "activity_type": "push", "timestamp": at}


class FakeGitHub:
    def __init__(self, config=None, files=None, reviews=None, threads=None, labels=(), auto_merge=None,
                 threads_error=False, permissions=None, recent=None, pr_files=None, login="merge-app[bot]",
                 runs=None, configs=None, review_batches=None, required_approvals=0, pulls=None,
                 commits=None, activity=None, commit_count=None, retargeted="",
                 all_commits=None, merged=False, not_shared=(), states=None):
        self.config = config
        self._files = files or [{"filename": "README.md", "additions": 3, "deletions": 0}]
        self._reviews = reviews or []
        self._threads = threads or []
        self.labels = list(labels)
        self.auto_merge = auto_merge
        self.threads_error = threads_error
        self.comments = []
        self.label_calls = []
        self.auto_merge_calls = []
        self.config_refs = []
        self.ensured_labels = []
        self._required_approvals = required_approvals
        self.configs = configs           # path -> text; overrides `config` when given
        self.review_batches = list(review_batches or [])   # successive reviews() answers
        self._permissions = permissions or {}
        self._recent = recent or []
        self._pr_files = pr_files or {}
        self.login = login
        self.runs = list(runs or [])     # successive workflow_runs() answers
        self.disable_calls = []
        self.reruns = []
        self.searches = []
        self.pulls = list(pulls or [("head", "main")])     # successive (head sha, base ref) answers
        self.retargeted = retargeted
        self.compared = []
        self._commits = commits if commits is not None else [commit("head", "alice")]
        self._activity = activity if activity is not None else [push("head", "alice")]
        self.commit_count = commit_count
        self.activity_calls = []
        self.all_commits = all_commits      # what compared_commits() lists
        self.merged = merged                # or successive answers
        self.states = list(states or [])    # successive extra fields of pull()
        self.not_shared = not_shared        # commits that aren't in the merge base's history

    def branch_sha(self, branch):
        return f"tip-of-{branch}"

    def compare(self, base_sha, head_sha):
        if base_sha == "fork-point":
            return {"status": "diverged" if head_sha in self.not_shared else "behind"}
        self.compared.append((base_sha, head_sha))
        return {"files": self._files, "commits": self._commits, "merge_base_commit": {"sha": "fork-point"},
                "total_commits": len(self._commits) if self.commit_count is None else self.commit_count}

    def compared_commits(self, base_sha, head_sha):
        return self.all_commits

    def retargeted_at(self, number):
        return self.retargeted

    def branch_activity(self, repo, branch):
        self.activity_calls.append((repo, branch))
        if isinstance(self._activity, Exception):
            raise self._activity
        return self._activity

    def pull(self, number):
        head, base = self.pulls.pop(0) if len(self.pulls) > 1 else self.pulls[0]
        merged = self.merged.pop(0) if isinstance(self.merged, list) else self.merged
        return {"number": number, "node_id": "PR_1", "merged": merged, "user": {"login": "alice"}, "draft": False,
                "head": {"sha": head, "ref": "topic", "repo": {"full_name": "o/r"}},
                "base": {"sha": "base", "ref": base},
                "created_at": "2025-12-15T00:00:00Z", "auto_merge": self.auto_merge,
                "labels": [{"name": l} for l in self.labels],
                **((self.states.pop(0) if len(self.states) > 1 else self.states[0]) if self.states else {})}

    def file_text(self, path, ref):
        self.config_refs.append((path, ref))
        if self.configs is not None:
            return self.configs.get(path)
        return self.config

    def files(self, number):
        assert number != 7, "this PR's files must come from its fixed commits"
        return self._pr_files.get(number, self._files)

    def reviews(self, number):
        if self.review_batches:
            return self.review_batches.pop(0) if len(self.review_batches) > 1 else self.review_batches[0]
        return self._reviews

    def review_threads(self, number):
        if self.threads_error:
            raise GitHubError(403, "no")
        return self._threads

    def upsert_comment(self, number, marker, body):
        self.comments.append(body)

    def required_approvals(self, branch):
        if isinstance(self._required_approvals, Exception):
            raise self._required_approvals
        return self._required_approvals

    def ensure_label(self, name, color, description):
        self.ensured_labels.append((name, color))

    def set_risk_label(self, number, current, wanted, all_labels):
        self.label_calls.append((current, wanted))

    def enable_auto_merge(self, node_id, method, head_sha):
        self.auto_merge_calls.append((node_id, method, head_sha))

    def disable_auto_merge(self, node_id):
        self.disable_calls.append(node_id)

    def viewer_login(self):
        return self.login

    def permission(self, login):
        value = self._permissions.get(login, "none")
        if isinstance(value, Exception):
            raise value
        return value

    def recent_merged_prs(self, author, since):
        self.searches.append((author, since))
        if isinstance(self._recent, Exception):
            raise self._recent
        return self._recent

    def workflow_runs(self, workflow_file, head_sha, event):
        self.searches.append((workflow_file, head_sha, event))
        return self.runs.pop(0) if len(self.runs) > 1 else (self.runs[0] if self.runs else [])

    def rerun(self, run_id):
        self.reruns.append(run_id)


@pytest.fixture
def env(tmp_path):
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"pull_request": {"number": 7, "head": {"sha": "head"}, "base": {"ref": "main"}},
                                 "repository": {"default_branch": "main"}}))
    return {"GITHUB_EVENT_PATH": str(event), "GITHUB_STEP_SUMMARY": str(tmp_path / "summary.md"),
            "GITHUB_OUTPUT": str(tmp_path / "out.txt")}


def test_reads_config_from_base_and_comments(env, tmp_path):
    gh = FakeGitHub()
    assert run(env, gh, None) == 0
    assert gh.config_refs == [(".github/pr-risk-instructions.yml", "tip-of-main"), (".github/pr-risk.yml", "tip-of-main")]
    assert MARKER in gh.comments[0]
    assert "defaults (no config" in gh.comments[0]
    assert gh.label_calls == [([], "risk:none")]
    assert "score=0.0" in (tmp_path / "out.txt").read_text()
    assert "PR Risk Index" in (tmp_path / "summary.md").read_text()


def test_advisory_never_fails_or_merges(env):
    gh = FakeGitHub(files=[{"filename": "src/a.py", "additions": 900, "deletions": 0}])
    merge = FakeGitHub()
    assert run(env, gh, merge) == 0
    assert merge.auto_merge_calls == []


def test_enforce_fails_until_requirements_met(env):
    gh = FakeGitHub(config="version: 1\nmode: enforce\n",
                    files=[{"filename": "src/a.py", "additions": 900, "deletions": 0}])
    assert run(env, gh, None) == 1


def test_enforce_auto_merges_with_merge_token_only(env, capsys):
    gh = FakeGitHub(config="version: 1\nmode: enforce\n")
    assert run(env, gh, None) == 0
    assert "no merge-token" in capsys.readouterr().out
    merge = FakeGitHub()
    assert run(env, gh, merge) == 0
    assert merge.auto_merge_calls == [("PR_1", "squash", "head")]


def test_does_not_re_enable_auto_merge(env):
    gh = FakeGitHub(config="version: 1\nmode: enforce\n", auto_merge={"merge_method": "SQUASH"})
    merge = FakeGitHub()
    run(env, gh, merge)
    assert merge.auto_merge_calls == []


def test_mode_input_can_only_tighten(env, capsys):
    big = [{"filename": "src/a.py", "additions": 900, "deletions": 0}]
    assert run({**env, "PR_RISK_MODE": "enforce"}, FakeGitHub(files=big), None) == 1
    assert run({**env, "PR_RISK_MODE": "nope"}, FakeGitHub(files=big), None) == 1
    enforced = FakeGitHub(config="version: 1\nmode: enforce\n", files=big)
    assert run({**env, "PR_RISK_MODE": "advisory"}, enforced, None) == 1
    assert "can only make the check stricter" in capsys.readouterr().out


def test_invalid_config_fails(env, capsys):
    assert run(env, FakeGitHub(config="version: 9\n"), None) == 1
    assert "Invalid PR Risk Index config" in capsys.readouterr().out


def test_thread_errors_are_a_warning(env, capsys):
    assert run(env, FakeGitHub(threads_error=True), None) == 0
    assert "Could not read review threads, so the AI review isn't counted" in capsys.readouterr().out


def test_non_pr_event_is_ignored(tmp_path):
    event = tmp_path / "e.json"
    event.write_text("{}")
    assert run({"GITHUB_EVENT_PATH": str(event)}, FakeGitHub(), None) == 0


def test_comment_can_be_turned_off(env):
    gh = FakeGitHub()
    run({**env, "PR_RISK_COMMENT": "false"}, gh, None)
    assert gh.comments == []


def test_workflow_change_is_critical(env):
    gh = FakeGitHub(files=[{"filename": ".github/workflows/pr-risk.yml", "additions": 2, "deletions": 0}])
    run({**env, "PR_RISK_WORKFLOW_PATH": ".github/workflows/pr-risk.yml"}, gh, None)
    assert "changes the PR Risk Index config or workflow" in gh.comments[0]


def test_tier_table_shows_capped_approvals(env):
    gh = FakeGitHub(config="version: 1\napprovals: {max_required: 1}\n")
    run(env, gh, None)
    assert "| 100 | 🔴 high | 1 approval | no |" in gh.comments[0]


def test_comment_lists_tips(env):
    gh = FakeGitHub(files=[{"filename": "src/a.py", "additions": 300, "deletions": 0}])
    run(env, gh, None)
    assert "How to lower this score" in gh.comments[0]
    assert "Add or update tests for `src/a.py`" in gh.comments[0]


# ---------------------------------------------------------------- approvals by permission

MEDIUM = [{"filename": "src/a.py", "additions": 400, "deletions": 0}]


def approval(login):
    return {"user": {"login": login, "type": "User"}, "state": "APPROVED", "author_association": "MEMBER",
            "submitted_at": "2026-01-01T00:00:00Z", "commit_id": "head"}


def test_approvals_need_write_permission(env):
    cfg = "version: 1\nmode: enforce\n"
    reviews = [approval("bob")]
    assert run(env, FakeGitHub(config=cfg, files=MEDIUM, reviews=reviews, permissions={"bob": "read"}), None) == 1
    assert run(env, FakeGitHub(config=cfg, files=MEDIUM, reviews=reviews, permissions={"bob": "write"}), None) == 0
    broken = FakeGitHub(config=cfg, files=MEDIUM, reviews=reviews,
                        permissions={"bob": GitHubError(500, "boom")})
    with pytest.raises(GitHubError):   # they may have asked for changes, so don't just leave them out
        run(env, broken, None)
    assert broken.comments == []


# ---------------------------------------------------------------- auto-merge switched off

def test_switches_off_its_own_auto_merge_when_no_longer_eligible(env, capsys):
    mine = {"enabled_by": {"login": "merge-app[bot]"}, "merge_method": "squash"}
    gh = FakeGitHub(config="version: 1\nmode: enforce\n", files=MEDIUM, reviews=[approval("bob")],
                    permissions={"bob": "write"}, auto_merge=mine)
    merge = FakeGitHub()
    assert run(env, gh, merge) == 0          # medium tier, approved: passes...
    assert merge.disable_calls == ["PR_1"]   # ...but a person has to merge it
    assert "Auto-merge switched off" in capsys.readouterr().out


def test_leaves_auto_merge_a_person_switched_on(env):
    theirs = {"enabled_by": {"login": "bob"}, "merge_method": "squash"}
    gh = FakeGitHub(config="version: 1\nmode: enforce\n", files=MEDIUM, auto_merge=theirs)
    merge = FakeGitHub()
    run(env, gh, merge)
    assert merge.disable_calls == []


def test_keeps_auto_merge_while_eligible(env):
    mine = {"enabled_by": {"login": "merge-app[bot]"}, "merge_method": "squash"}
    merge = FakeGitHub()
    run(env, FakeGitHub(config="version: 1\nmode: enforce\n", auto_merge=mine), merge)
    assert merge.disable_calls == [] and merge.auto_merge_calls == []


# ---------------------------------------------------------------- recent auto-merged PRs

def test_recent_auto_merged_prs_by_the_author_count(env):
    recent = [{"number": 1, "labels": [{"name": "risk:low"}]},
              {"number": 2, "labels": [{"name": "risk:medium"}]},   # a person reviewed it: not counted
              {"number": 7, "labels": [{"name": "risk:low"}]}]      # this PR
    gh = FakeGitHub(files=[{"filename": "src/a.py", "additions": 40, "deletions": 0}], recent=recent,
                    pr_files={1: [{"filename": "src/b.py", "additions": 200, "deletions": 0}],
                              2: [{"filename": "src/c.py", "additions": 900, "deletions": 0}]})
    run(env, gh, None, now=datetime(2026, 12, 12, 12, 0, tzinfo=timezone.utc))
    assert gh.searches == [("alice", "2026-12-11T12:00:00Z")]
    assert "plus 200 from 1 low-risk PR(s) by the same author merged in the last 24h" in gh.comments[0]


def test_recent_window_can_be_switched_off(env):
    gh = FakeGitHub(config="version: 1\nsignals:\n  size: {recent_window_hours: 0}\n")
    run(env, gh, None)
    assert gh.searches == []


# ---------------------------------------------------------------- rescore on review

@pytest.fixture
def review_env(env, tmp_path):
    event = tmp_path / "review.json"
    event.write_text(json.dumps({"pull_request": {"number": 7, "head": {"sha": "abc1234def", "ref": "topic",
                                                                         "repo": {"full_name": "o/r"}}}}))
    return {**env, "GITHUB_EVENT_PATH": str(event), "PR_RISK_RESCORE": "true",
            "PR_RISK_WORKFLOW_PATH": ".github/workflows/pr-risk.yml"}


def test_rescore_reruns_the_trusted_run(review_env):
    gh = FakeGitHub(runs=[[scoring_run(42, "completed"), scoring_run(41, "completed")]],
                    pulls=[("abc1234def", "main")])
    assert run(review_env, gh, None) == 0
    assert gh.searches == [("pr-risk.yml", "abc1234def", "pull_request_target")]
    assert gh.reruns == [42]
    assert gh.comments == []                      # scores nothing itself


def test_rescore_waits_for_a_running_run(review_env):
    gh = FakeGitHub(runs=[[scoring_run(42, "in_progress")], [scoring_run(42, "completed")]],
                    pulls=[("abc1234def", "main")])
    waits = []
    assert run(review_env, gh, None, sleep=waits.append) == 0
    assert gh.reruns == [42] and len(waits) == 1


def test_rescore_without_a_trusted_run_warns(review_env, capsys):
    assert run(review_env, FakeGitHub(runs=[]), None) == 0
    assert "No pull_request_target run" in capsys.readouterr().out


def test_rescore_error_fails(review_env, capsys):
    gh = FakeGitHub(runs=[[scoring_run(42, "completed")]], pulls=[("abc1234def", "main")])
    def boom(run_id):
        raise GitHubError(403, "Resource not accessible by integration")
    gh.rerun = boom
    assert run(review_env, gh, None) == 1
    assert "actions: write" in capsys.readouterr().out


# ---------------------------------------------------------------- config file name

ENFORCE = "version: 1\nmode: enforce\n"


def test_prefers_pr_risk_instructions(env):
    gh = FakeGitHub(configs={".github/pr-risk-instructions.yml": ENFORCE, ".github/pr-risk.yml": "version: 1\n"},
                    files=MEDIUM)
    assert run(env, gh, None) == 1                       # enforce, from the instructions file
    assert gh.config_refs == [(".github/pr-risk-instructions.yml", "tip-of-main")]
    assert "`.github/pr-risk-instructions.yml` on the base branch" in gh.comments[0]


def test_falls_back_to_pr_risk_yml(env):
    gh = FakeGitHub(configs={".github/pr-risk.yml": ENFORCE}, files=MEDIUM)
    assert run(env, gh, None) == 1
    assert "`.github/pr-risk.yml` on the base branch" in gh.comments[0]


def test_config_path_input_reads_only_that_file(env):
    gh = FakeGitHub(configs={"ci/risk.yml": ENFORCE, ".github/pr-risk-instructions.yml": "version: 1\n"},
                    files=MEDIUM)
    assert run({**env, "PR_RISK_CONFIG": "ci/risk.yml"}, gh, None) == 1
    assert gh.config_refs == [("ci/risk.yml", "tip-of-main")]


def test_adding_the_instructions_file_is_critical(env):
    gh = FakeGitHub(configs={".github/pr-risk.yml": "version: 1\n"},
                    files=[{"filename": ".github/pr-risk-instructions.yml", "additions": 3, "deletions": 0}])
    run(env, gh, None)
    assert "changes the PR Risk Index config or workflow" in gh.comments[0]


# ---------------------------------------------------------------- waiting for the AI review

LOW = [{"filename": "src/a.py", "additions": 5, "deletions": 0},
       {"filename": "tests/test_a.py", "additions": 5, "deletions": 0}]
COPILOT_HEAD = {"user": {"login": "copilot-pull-request-reviewer[bot]", "type": "Bot"}, "state": "APPROVED",
                "author_association": "NONE", "submitted_at": "2026-01-01T00:00:00Z", "commit_id": "head"}


def test_waits_for_the_ai_review_then_passes(env, capsys):
    gh = FakeGitHub(config=ENFORCE + "ai_review: {wait_minutes: 2}\n", files=LOW,
                    review_batches=[[], [], [], [COPILOT_HEAD]])
    waits = []
    assert run(env, gh, None, sleep=waits.append) == 0
    assert waits == [15, 15, 15]
    out = capsys.readouterr().out
    assert "Waiting up to 2 min for the AI review of head" in out and "AI review arrived" in out
    assert "reviewed the latest commit" in gh.comments[0]
    assert gh.label_calls == [([], "risk:low")]


def test_gives_up_after_wait_minutes(env, capsys):
    gh = FakeGitHub(config=ENFORCE + "ai_review: {wait_minutes: 1}\n", files=LOW, review_batches=[[]])
    waits = []
    assert run(env, gh, None, sleep=waits.append) == 1    # enforce: still waiting for the AI review
    assert len(waits) == 4                                 # 60s / 15s
    assert "No AI review of head after 1 min" in capsys.readouterr().out


@pytest.mark.parametrize("config,files,reviews", [
    (ENFORCE, LOW, []),                                                       # wait_minutes 0 (default)
    (ENFORCE + "ai_review: {wait_minutes: 5}\n", MEDIUM, []),                 # medium: needs a person anyway
    (ENFORCE + "ai_review: {wait_minutes: 5}\n", LOW, [COPILOT_HEAD]),        # already reviewed
    (ENFORCE + "ai_review: {wait_minutes: 5}\n", LOW, [approval("bob")]),     # an approval stands in
])
def test_does_not_wait_when_not_needed(env, config, files, reviews):
    gh = FakeGitHub(config=config, files=files, reviews=reviews, permissions={"bob": "write"})
    waits = []
    run(env, gh, None, sleep=waits.append)
    assert waits == []


def test_waits_when_a_clean_review_would_bring_it_into_the_low_tier(env):
    # Deploying this code costs 10.5 points: medium (15+) before Copilot's credit, low after it.
    cfg = ENFORCE + "ai_review: {wait_minutes: 1}\nsignals:\n  deploy_blast_radius: {default: 70}\n"
    before = FakeGitHub(config=cfg.replace("wait_minutes: 1", "wait_minutes: 0"), files=LOW)
    run(env, before, None)
    assert "Risk: medium" in before.comments[0]
    gh = FakeGitHub(config=cfg, files=LOW, review_batches=[[], [COPILOT_HEAD]])
    waits = []
    assert run(env, gh, None, sleep=waits.append) == 0
    assert waits == [15] and "Risk: low" in gh.comments[0]


def test_does_not_wait_when_open_ai_threads_keep_it_out_of_the_low_tier(env):
    open_threads = [{"author": "copilot-pull-request-reviewer", "is_resolved": False, "is_outdated": False}] * 5
    gh = FakeGitHub(config=ENFORCE + "ai_review: {wait_minutes: 5}\n", files=LOW, threads=open_threads)
    waits = []
    run(env, gh, None, sleep=waits.append)
    assert waits == []


# ---------------------------------------------------------------- 1.3.0: GitHub's rule and require_approval

def test_reads_githubs_required_approvals_for_the_base_branch(env):
    gh = FakeGitHub(config=ENFORCE, required_approvals=1)
    run(env, gh, None)
    assert "GitHub's required approval" in gh.comments[0]


def test_unreadable_rulesets_are_a_notice(env, capsys):
    gh = FakeGitHub(config=ENFORCE, required_approvals=GitHubError(403, "no"))
    assert run(env, gh, None) == 0
    assert "Could not read the base branch's rulesets" in capsys.readouterr().out
    assert "GitHub's required approval" not in gh.comments[0]


def test_wait_ends_on_a_comment_only_review(env):
    commented = dict(COPILOT_HEAD, state="COMMENTED")
    cfg = ENFORCE + "ai_review: {wait_minutes: 5, require_approval: true}\n"
    gh = FakeGitHub(config=cfg, files=LOW, review_batches=[[], [commented]])
    waits = []
    assert run(env, gh, None, sleep=waits.append) == 1     # held back: needs a person
    assert waits == [15]                                   # stopped waiting as soon as it reviewed
    assert "Copilot didn't approve" in gh.comments[0]


def test_config_is_read_from_the_tip_of_the_base_branch(env):
    # The PR's recorded base commit predates the config; the branch tip has it.
    gh = FakeGitHub(configs={".github/pr-risk-instructions.yml": ENFORCE}, files=MEDIUM)
    assert run(env, gh, None) == 1                      # enforce, from main's current config
    assert all(ref == "tip-of-main" for _, ref in gh.config_refs)


# ---------------------------------------------------------------- 2.0.0: a result only counts for what was scored

@pytest.mark.parametrize("live,what", [
    (("newer", "main"), "latest commit"),
    (("head", "loose"), "target branch"),
    (("newer", "loose"), "latest commit and target branch"),
])
@pytest.mark.parametrize("config", [None, ENFORCE])
def test_fails_when_the_pr_changed_since_the_event(env, capsys, live, what, config):
    gh, merge = FakeGitHub(config=config, pulls=[live]), FakeGitHub()
    waits = []
    assert run(env, gh, merge, sleep=waits.append) == 1    # in advisory mode too: the config may be the wrong one
    assert f"The PR's {what} changed" in capsys.readouterr().out
    assert waits == [5] * 6
    assert gh.config_refs == gh.comments == gh.label_calls == merge.auto_merge_calls == []


def test_waits_for_github_to_show_a_push(env):
    gh = FakeGitHub(pulls=[("older", "main"), ("older", "main"), ("head", "main")])
    waits = []
    assert run(env, gh, None, sleep=waits.append) == 0
    assert waits == [5, 5]


@pytest.mark.parametrize("live", [("newer", "main"), ("head", "loose")])
def test_fails_when_the_pr_changes_during_the_run(env, live):
    gh, merge = FakeGitHub(config=ENFORCE, pulls=[("head", "main"), live]), FakeGitHub()
    assert run(env, gh, merge, sleep=lambda s: None) == 1
    assert gh.comments == gh.label_calls == merge.auto_merge_calls == []


def approved(**kwargs):
    return FakeGitHub(config=ENFORCE, files=MEDIUM, reviews=[approval("bob")], permissions={"bob": "write"}, **kwargs)


@pytest.mark.parametrize("kwargs", [
    {"activity": [push("head", "bob")]},                                       # pushed, naming someone else as author
    {"activity": [push("head", "alice"), push("c1", "bob")],
     "commits": [commit("c1", "alice"), commit("head", "alice")]},             # pushed an earlier commit
    {"activity": [push("head", "alice"), push("c1", "bob")], "commit_count": 2,
     "all_commits": [commit("c1", "alice"), commit("head", "alice")]},         # more commits than compare lists
    {"activity": [push("head", "alice"), push("rebased-away", "bob", at="2025-12-20T00:00:00Z")]},
])
def test_an_approval_from_someone_who_pushed_does_not_count(env, kwargs):
    gh = approved(**kwargs)
    assert run(env, gh, None) == 1
    assert "@bob's approval doesn't count: they pushed to this PR" in gh.comments[0]
    assert gh.activity_calls == [("o/r", "topic")]


@pytest.mark.parametrize("kwargs", [
    {"commits": [commit("head", "bob")]},
    {"commits": [commit("head", "alice", "bob")]},
    {"commit_count": 2, "all_commits": [commit("c1", "bob"), commit("head", "alice")]},
])
def test_an_approval_from_someone_who_wrote_a_commit_does_not_count(env, kwargs):
    gh = approved(**kwargs)
    assert run(env, gh, None) == 1
    assert "@bob's approval doesn't count: they wrote a commit in this PR" in gh.comments[0]


def test_an_approval_from_a_pusher_during_the_wait_does_not_count(env):
    gh = FakeGitHub(config=ENFORCE + "ai_review: {wait_minutes: 1}\n", files=LOW, permissions={"bob": "write"},
                    review_batches=[[], [approval("bob")]], activity=[push("head", "bob")])
    assert run(env, gh, None, sleep=lambda s: None) == 1
    assert "they pushed to this PR" in gh.comments[0]


def test_approvals_do_not_count_when_the_fork_was_deleted(env):
    gh = approved()
    real = gh.pull
    gh.pull = lambda n: {**real(n), "head": {"sha": "head", "ref": "topic", "repo": None}}
    assert run(env, gh, None) == 1
    assert "couldn't check who pushed" in gh.comments[0]


def test_an_uncounted_approval_still_meets_githubs_own_rule(env):
    gh = approved(activity=[push("head", "bob")], required_approvals=2)
    run(env, gh, None)
    assert "1 of 2" in gh.comments[0]


def test_a_late_answer_at_the_end_does_not_fail_the_run(env):
    gh = FakeGitHub(pulls=[("head", "main"), ("older", "main"), ("head", "main")])
    assert run(env, gh, None, sleep=lambda s: None) == 0


def test_rescore_leaves_the_new_commits_run_alone(review_env, capsys):
    gh = FakeGitHub(runs=[[scoring_run(42, "completed")]], pulls=[("newer", "main")])
    assert run(review_env, gh, None) == 0
    assert gh.reruns == []
    assert "moved on from abc1234" in capsys.readouterr().out


def test_a_push_from_before_the_pr_does_not_matter(env):
    assert run(env, approved(activity=[push("head", "alice"), push("old", "bob")]), None) == 0


def test_approvals_do_not_count_when_pushes_cannot_be_read(env, capsys):
    gh = approved(activity=GitHubError(404, "no"))
    assert run(env, gh, None) == 1
    assert "Could not read who pushed" in capsys.readouterr().out
    assert "couldn't check who pushed" in gh.comments[0]


def test_an_approval_from_a_pusher_does_not_stand_in_for_the_ai_review(env):
    gh = FakeGitHub(config=ENFORCE, files=LOW, reviews=[approval("bob")], permissions={"bob": "write"},
                    activity=[push("head", "bob")])
    merge = FakeGitHub()
    assert run(env, gh, merge) == 1
    assert merge.auto_merge_calls == []
    assert gh.comments[0].count("@bob's approval doesn't count: they pushed to this PR") == 1


def test_a_change_request_from_someone_who_pushed_still_blocks(env):
    reviews = [approval("bob"), dict(approval("carol"), state="CHANGES_REQUESTED")]
    gh = FakeGitHub(config=ENFORCE, files=MEDIUM, reviews=reviews, permissions={"bob": "write", "carol": "write"},
                    activity=[push("head", "carol")])
    assert run(env, gh, None) == 1
    assert "Changes requested" in gh.comments[0]


def test_approvals_do_not_count_until_the_latest_push_is_listed(env, capsys):
    gh, waits = approved(activity=[push("older", "alice")]), []
    assert run(env, gh, None, sleep=waits.append) == 1
    assert waits == [5] * 6
    assert "isn't in the branch's activity" in capsys.readouterr().out


def test_scores_fixed_commits(env):
    gh = FakeGitHub()
    run(env, gh, None)
    assert gh.compared == [("tip-of-main", "head")]


@pytest.mark.parametrize("event", [
    {"base": "loose", "default": "main"},
    {"base": "main", "default": None},
])
def test_only_prs_to_the_default_branch_can_pass(env, tmp_path, capsys, event):
    path = tmp_path / "event.json"
    path.write_text(json.dumps({"pull_request": {"number": 7, "head": {"sha": "head"}, "base": {"ref": event["base"]}},
                                "repository": {"default_branch": event["default"]}}))
    gh = FakeGitHub(pulls=[("head", event["base"])])
    assert run(env, gh, None) == 1
    assert "only scores PRs to the default branch" in capsys.readouterr().out
    assert gh.config_refs == gh.comments == []


@pytest.mark.parametrize("retargeted,passes", [("", True), ("2025-12-31T00:00:00Z", True), ("2026-01-02T00:00:00Z", False)])
@pytest.mark.parametrize("files,who", [(MEDIUM, "bob"), (LOW, "copilot")])
def test_approvals_from_before_a_change_of_target_do_not_count(env, retargeted, passes, files, who):
    gh = FakeGitHub(config=ENFORCE, files=files, reviews=[approval("bob") if who == "bob" else COPILOT_HEAD],
                    permissions={"bob": "write"}, retargeted=retargeted)
    assert run(env, gh, None) == (0 if passes else 1)


def test_change_requests_from_before_a_change_of_target_still_block(env):
    gh = FakeGitHub(config=ENFORCE, files=LOW, reviews=[dict(approval("bob"), state="CHANGES_REQUESTED")],
                    permissions={"bob": "write"}, retargeted="2026-01-02T00:00:00Z")
    assert run(env, gh, None) == 1
    assert "Changes requested" in gh.comments[0]


def test_does_not_wait_for_the_ai_review_when_files_are_not_listed(env):
    cfg = ENFORCE + "ai_review: {wait_minutes: 1}\nsignals:\n  surface_area: {weight: 0}\n"
    files = [{"filename": f"docs/{i}.md", "additions": 1, "deletions": 0} for i in range(300)]
    waits = []
    run(env, FakeGitHub(config=cfg, files=files), None, sleep=waits.append)
    assert waits == []


@pytest.mark.parametrize("count,tier", [(299, "none"), (300, "high")])
def test_too_many_files_to_list_need_the_top_tier(env, count, tier):
    cfg = ENFORCE + "signals:\n  surface_area: {weight: 0}\n"
    files = [{"filename": f"docs/{i}.md", "additions": 0, "deletions": 0} for i in range(count)]
    gh, merge = FakeGitHub(config=cfg, files=files), FakeGitHub()
    assert run(env, gh, merge) == (1 if tier == "high" else 0)
    assert f"Risk: {tier}" in gh.comments[0]
    assert ("too many files for GitHub to list" in gh.comments[0]) is (tier == "high")
    assert "How to lower this score" not in gh.comments[0]
    assert bool(merge.auto_merge_calls) is (tier == "none")


@pytest.mark.parametrize("merged", [True, [False, True]])   # before the run, and during it
def test_a_merged_pr_is_not_scored_again(env, merged, capsys):
    gh, merge = FakeGitHub(config=ENFORCE, merged=merged), FakeGitHub()
    assert run(env, gh, merge, sleep=lambda s: None) == 1
    assert gh.comments == gh.label_calls == merge.auto_merge_calls == []
    assert "has been merged" in capsys.readouterr().out


def test_rescore_leaves_a_merged_pr_alone(review_env):
    gh = FakeGitHub(runs=[[scoring_run(42)]], pulls=[("abc1234def", "main")], merged=True)
    assert run(review_env, gh, None) == 0
    assert gh.reruns == []


@pytest.mark.parametrize("other", [{"branch": "another"}, {"repo": "someone/fork"}])
def test_rescore_reruns_this_prs_run(review_env, other):
    gh = FakeGitHub(runs=[[scoring_run(99, **other), scoring_run(42)]], pulls=[("abc1234def", "main")])
    assert run(review_env, gh, None) == 0
    assert gh.reruns == [42]


@pytest.mark.parametrize("not_shared,rc", [((), 0), (("older-main",), 1)])
def test_fails_when_the_diff_may_be_incomplete(env, not_shared, rc, capsys):
    gh = FakeGitHub(not_shared=not_shared, commits=[commit("c1", "alice"),
                                                   commit("head", "alice", parents=("c1", "older-main"))])
    assert run(env, gh, None) == rc
    assert bool(gh.comments) is not bool(rc)
    assert ("Merge main into the PR's branch" in capsys.readouterr().out) is bool(rc)


def test_a_change_request_survives_a_comment_and_a_change_of_target(env):
    carol = [{**approval("carol"), "state": state, "submitted_at": f"2026-01-0{day}T00:00:00Z"}
             for day, state in ((1, "CHANGES_REQUESTED"), (2, "COMMENTED"))]
    gh = FakeGitHub(config=ENFORCE, files=MEDIUM, retargeted="2026-01-03T00:00:00Z",
                    reviews=carol + [{**approval("bob"), "submitted_at": "2026-01-04T00:00:00Z"}],
                    permissions={"bob": "write", "carol": "write"})
    assert run(env, gh, None) == 1
    assert "**Changes requested** by @carol" in gh.comments[0]


def test_says_why_reviews_stopped_counting_after_a_change_of_target(env):
    retargeted = "2026-01-02T00:00:00Z"
    gh = approved(retargeted=retargeted)
    run(env, gh, None)
    assert "@bob's approval doesn't count: it was given before the target branch changed" in gh.comments[0]
    waits = []
    gh = FakeGitHub(config=ENFORCE + "ai_review: {wait_minutes: 5}\n", files=LOW, reviews=[COPILOT_HEAD],
                    retargeted=retargeted)
    run(env, gh, None, sleep=waits.append)
    assert waits == []
    assert "request its review again" in gh.comments[0]


def test_only_a_bot_can_be_the_ai_reviewer(env):
    person = {**COPILOT_HEAD, "user": {**COPILOT_HEAD["user"], "type": "User"}}
    assert run(env, FakeGitHub(config=ENFORCE, files=LOW, reviews=[person]), None) == 1


# ---------------------------------------------------------------- 2.0.1

def test_fails_when_the_authors_recent_prs_cannot_be_read(env):
    gh, merge = FakeGitHub(config=ENFORCE, files=LOW, reviews=[COPILOT_HEAD]), FakeGitHub()
    gh._recent = GitHubError(403, "no")
    with pytest.raises(GitHubError):      # main() reports it and fails
        run(env, gh, merge)
    assert gh.comments == merge.auto_merge_calls == []


def test_reads_the_files_of_a_limited_number_of_recent_prs(env):
    recent = [{"number": n, "labels": [{"name": "risk:low"}]} for n in range(100, 130)]
    gh, read = FakeGitHub(recent=recent), []
    gh.files = lambda number: read.append(number) or []
    run(env, gh, None)
    assert read == list(range(100, 120))


@pytest.mark.parametrize("states,config,passes", [
    (["COMMENTED"], "", True),
    (["CHANGES_REQUESTED"], "", False),
    (["DISMISSED"], "", False),
    (["CHANGES_REQUESTED", "COMMENTED"], "", False),     # a comment doesn't withdraw the request
    (["CHANGES_REQUESTED", "APPROVED"], "", True),
    (["CHANGES_REQUESTED", "APPROVED"], "ai_review: {require_approval: true}\n", True),
])
def test_an_ai_review_that_asks_for_changes_is_not_clean(env, states, config, passes):
    reviews = [{**COPILOT_HEAD, "state": s, "submitted_at": f"2026-01-0{i}T00:00:00Z"} for i, s in enumerate(states, 1)]
    gh, merge = FakeGitHub(config=ENFORCE + config, files=LOW, reviews=reviews), FakeGitHub()
    assert run(env, gh, merge) == (0 if passes else 1)
    assert bool(merge.auto_merge_calls) is passes


def test_an_ai_change_request_on_an_earlier_commit_still_stands(env):
    older = {**COPILOT_HEAD, "state": "CHANGES_REQUESTED", "commit_id": "older", "submitted_at": "2026-01-01T00:00:00Z"}
    newer = {**COPILOT_HEAD, "state": "COMMENTED", "submitted_at": "2026-01-02T00:00:00Z"}
    assert run(env, FakeGitHub(config=ENFORCE, files=LOW, reviews=[older, newer]), None) == 1


@pytest.mark.parametrize("change,rc", [({"labels": [{"name": "needs-review"}]}, 1), ({"draft": True}, 0),
                                       ({"auto_merge": {"enabled_by": {"login": "someone"}}}, 0)])
def test_labels_and_state_are_read_again_at_the_end(env, change, rc):
    cfg = ENFORCE + "overrides: {force_review_label: needs-review}\n"
    gh, merge = FakeGitHub(config=cfg, files=LOW, reviews=[COPILOT_HEAD], states=[{}, change]), FakeGitHub()
    assert run(env, gh, merge) == rc
    assert merge.auto_merge_calls == []


def submitted(env, at, action="submitted"):
    event = json.loads(open(env["GITHUB_EVENT_PATH"]).read())
    with open(env["GITHUB_EVENT_PATH"], "w") as fh:
        json.dump({**event, "action": action, "review": {"submitted_at": at}}, fh)


def test_rescore_waits_when_another_job_re_ran_it_first(review_env):
    gh = FakeGitHub(runs=[[scoring_run(42)], [scoring_run(42, "in_progress")], [scoring_run(42)]],
                    pulls=[("abc1234def", "main")])
    calls, waits = [], []
    def rerun(run_id):
        calls.append(run_id)
        if len(calls) == 1:
            raise GitHubError(403, '{"message": "This workflow is already running"}')
    gh.rerun = rerun
    assert run(review_env, gh, None, sleep=waits.append) == 0
    assert calls == [42, 42] and waits == [10, 10]


@pytest.mark.parametrize("started,action,reruns", [
    ("2026-01-01T00:00:01Z", "submitted", []),        # that run reads the review
    ("2026-01-01T00:00:00Z", "submitted", [42]),
    ("2025-12-31T00:00:00Z", "submitted", [42]),
    ("2026-01-01T00:00:01Z", "dismissed", [42]),      # the time is when it was submitted, not dismissed
])
def test_rescore_leaves_a_run_that_started_after_the_review(review_env, started, action, reruns):
    submitted(review_env, "2026-01-01T00:00:00Z", action)
    gh = FakeGitHub(runs=[[{**scoring_run(42), "run_started_at": started}]], pulls=[("abc1234def", "main")])
    assert run(review_env, gh, None) == 0
    assert gh.reruns == reruns


def test_a_review_in_the_same_second_as_a_change_of_target_does_not_count(env):
    at = approval("bob")["submitted_at"]
    assert run(env, approved(retargeted=at), None) == 1


def test_a_review_from_before_a_change_of_target_during_the_wait_does_not_count(env):
    cfg = ENFORCE + "ai_review: {wait_minutes: 0.5}\n"
    gh = FakeGitHub(config=cfg, files=LOW, review_batches=[[], [COPILOT_HEAD]], retargeted="2026-01-02T00:00:00Z")
    assert run(env, gh, None, sleep=lambda s: None) == 1


def test_does_not_wait_for_a_merged_pr_to_catch_up(env):
    waits = []
    gh = FakeGitHub(merged=True, pulls=[("newer", "main")])
    assert run(env, gh, None, sleep=waits.append) == 1
    assert waits == []


@pytest.mark.parametrize("status,advice", [(503, True), (403, False)])
def test_says_when_running_it_again_could_help(env, monkeypatch, capsys, status, advice):
    monkeypatch.setattr(main_module, "run", lambda *a: (_ for _ in ()).throw(GitHubError(status, "no")))
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    assert main_module.main() == 1
    assert ("re-run this check" in capsys.readouterr().out) is advice
