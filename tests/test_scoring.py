import pytest

from pr_risk.config import ConfigError, load_config
from pr_risk.scoring import Recent, glob_regex, pick_tier, substantive, subject_of_test
from pr_risk.scoring import evaluate as _evaluate

# Repo permission of each reviewer, as main.py would look it up.
PERMS = {"alice": "write", "bob": "write", "carol": "write", "eve": "read"}


def evaluate(*args, permissions=None, **kwargs):
    return _evaluate(*args, permissions=PERMS if permissions is None else permissions, **kwargs)


def f(name, add=10, dele=0, prev=None, patch=None):
    d = {"filename": name, "additions": add, "deletions": dele}
    if prev:
        d["previous_filename"] = prev
    if patch is not None:
        d["patch"] = patch
    return d


def pr(author="alice", labels=(), draft=False, head="h1"):
    return {"user": {"login": author}, "labels": [{"name": l} for l in labels], "draft": draft,
            "head": {"sha": head}}


def review(login, state, assoc="MEMBER", at="2026-01-01T00:00:00Z", commit="h1", type_="User"):
    return {"user": {"login": login, "type": type_}, "state": state, "author_association": assoc,
            "submitted_at": at, "commit_id": commit}


COPILOT = review("copilot-pull-request-reviewer[bot]", "COMMENTED", assoc="NONE", type_="Bot")


def enforce(extra=""):
    return load_config("version: 1\nmode: enforce\n" + extra)


# ---------------------------------------------------------------- globs

@pytest.mark.parametrize("pattern,path,ok", [
    ("tf/**", "tf/modules/x/main.tf", True),
    ("tf/**", "tfx/main.tf", False),
    ("**/*.md", "README.md", True),
    ("**/*.md", "docs/a/b.md", True),
    ("*.md", "docs/b.md", False),
    (".github/**", ".github/workflows/x.yml", True),
    ("**/Dockerfile", "python_app/Dockerfile", True),
    ("**/test_*.py", "python_app/tests/test_x.py", True),
    ("a?.txt", "ab.txt", True),
    ("a?.txt", "a/.txt", False),
    ("**", "src/a\nb.py", True),
    ("src/**/*.py", "src/a\nb.py", True),
    ("*.md", "a.md\n", False),
])
def test_glob(pattern, path, ok):
    assert bool(glob_regex(pattern).match(path)) is ok


# ---------------------------------------------------------------- signals

def test_docs_only_change_scores_zero_and_auto_merges():
    r = evaluate(enforce(), pr(), [f("README.md", 5), f("docs/a.md", 5)], [], [])
    assert r.score < 1          # only a trace of surface area
    assert r.tier["name"] == "none"
    assert r.satisfied and r.auto_merge_eligible


def test_size_log_scale():
    cfg = load_config(None)
    small = evaluate(cfg, pr(), [f("src/a.py", 50)], [], [])
    mid = evaluate(cfg, pr(), [f("src/a.py", 224)], [], [])
    big = evaluate(cfg, pr(), [f("src/a.py", 5000)], [], [])
    risk = lambda r: r.signals[0].risk
    assert risk(small) == 0
    assert abs(risk(mid) - 0.5) < 0.01   # 224 is the log midpoint of 50..1000
    assert risk(big) == 1


def test_size_ignores_lockfiles():
    r = evaluate(load_config(None), pr(), [f("package-lock.json", 9000), f("src/a.py", 10)], [], [])
    assert r.signals[0].measured == "10 lines"
    assert r.signals[1].measured == "1 files"


def test_critical_file_first_match_wins_and_lists_files():
    cfg = load_config('version: 1\nsignals:\n  critical_files:\n    paths: {"tf/modules/proxy/**": 100, "tf/**": 70}\n')
    r = evaluate(cfg, pr(), [f("tf/modules/proxy/main.tf"), f("tf/main.tf")], [], [])
    crit = r.signals[2]
    assert crit.risk == 1.0
    assert "tf/modules/proxy/main.tf" in crit.notes[0]


def test_renamed_file_matches_old_name():
    cfg = load_config('version: 1\nsignals:\n  critical_files:\n    paths: {"secure/**": 100}\n')
    r = evaluate(cfg, pr(), [f("other/x.py", prev="secure/x.py")], [], [])
    assert r.signals[2].risk == 1.0


def test_changing_the_config_is_critical():
    r = evaluate(load_config(None), pr(), [f(".github/pr-risk.yml", 1)], [], [], [".github/pr-risk.yml"])
    assert r.signals[2].risk == 1.0
    assert "config" in r.signals[2].notes[0]


def test_surface_area_counts_areas():
    cfg = load_config("version: 1\nsignals:\n  surface_area:\n    areas: [api, web, infra]\n    area_each: 25\n")
    r = evaluate(cfg, pr(), [f("api/a.py"), f("web/b.js"), f("infra/c.tf")], [], [])
    assert r.signals[1].risk == 0.5


def test_tests_lower_validation_risk():
    cfg = load_config(None)
    without = evaluate(cfg, pr(), [f("src/a.py")], [], [])
    with_tests = evaluate(cfg, pr(), [f("src/a.py"), f("tests/test_a.py")], [], [])
    assert without.signals[4].risk == 0.5
    assert with_tests.signals[4].risk == 0.2


def test_ai_review_clean_and_open_threads():
    cfg = load_config(None)
    clean = evaluate(cfg, pr(), [f("src/a.py")], [COPILOT], [])
    threads = [{"author": "copilot-pull-request-reviewer", "is_resolved": False, "is_outdated": False}] * 3
    threads += [{"author": "copilot-pull-request-reviewer", "is_resolved": True, "is_outdated": False},
                {"author": "Copilot", "is_resolved": False, "is_outdated": True},
                {"author": "bob", "is_resolved": False, "is_outdated": False}]
    noisy = evaluate(cfg, pr(), [f("src/a.py")], [COPILOT], threads)
    assert clean.ai_reviewed and clean.signals[4].risk == 0.2
    assert noisy.ai_open_threads == 3
    assert noisy.signals[4].risk == 0.8


def test_weights_normalise_and_points_add_up():
    cfg = load_config("version: 1\nsignals:\n  size: {weight: 2}\n")
    r = evaluate(cfg, pr(), [f("src/a.py", 400), f("Dockerfile", 5)], [], [])
    assert abs(sum(s.points for s in r.signals) - r.score) < 0.05


# ---------------------------------------------------------------- tiers & approvals

def test_pick_tier_boundaries():
    cfg = load_config(None)
    assert pick_tier(cfg, 5)["name"] == "none"
    assert pick_tier(cfg, 5.01)["name"] == "low"
    assert pick_tier(cfg, 60)["name"] == "medium"
    assert pick_tier(cfg, 99)["name"] == "high"


def low_risk_files():
    return [f("src/a.py", 40), f("tests/test_a.py", 20)]


def test_low_tier_waits_for_ai_review():
    r = evaluate(enforce(), pr(), low_risk_files(), [], [])
    assert r.tier["name"] == "low"
    assert not r.satisfied
    assert "AI review" in r.blockers[0]


def test_low_tier_met_by_ai_review_or_one_approval():
    assert evaluate(enforce(), pr(), low_risk_files(), [COPILOT], []).satisfied
    assert evaluate(enforce(), pr(), low_risk_files(), [review("bob", "APPROVED")], []).satisfied


def test_medium_needs_one_eligible_approval():
    files = [f("src/a.py", 400), f("src/b.py", 100)]
    r = evaluate(enforce(), pr(), files, [], [])
    assert r.tier["name"] == "medium" and not r.satisfied
    ok = evaluate(enforce(), pr(), files, [review("bob", "APPROVED")], [])
    assert ok.satisfied and not ok.auto_merge_eligible
    # the author, people without write access, bots and the AI don't count
    ignored = [review("alice", "APPROVED"), review("eve", "APPROVED"), review("mallory", "APPROVED"),
               review("dependabot[bot]", "APPROVED", type_="Bot"), COPILOT]
    assert not evaluate(enforce(), pr(), files, ignored, []).satisfied


def test_approvals_count_by_repo_permission_not_association():
    files = [f("src/a.py", 400)]
    # an org MEMBER with read access doesn't count; an outside collaborator with write does
    member_read = review("eve", "APPROVED", assoc="MEMBER")
    outside_write = review("olga", "APPROVED", assoc="COLLABORATOR")
    assert not evaluate(enforce(), pr(), files, [member_read], []).satisfied
    assert evaluate(enforce(), pr(), files, [outside_write], [], permissions={"olga": "write"}).satisfied
    admins_only = enforce("approvals: {required_permission: admin}\n")
    assert not evaluate(admins_only, pr(), files, [outside_write], [], permissions={"olga": "write"}).satisfied
    assert evaluate(admins_only, pr(), files, [outside_write], [], permissions={"olga": "admin"}).satisfied


def test_latest_review_per_person_wins_and_changes_requested_blocks():
    files = [f("src/a.py", 400)]
    reviews = [review("bob", "APPROVED", at="2026-01-01T00:00:00Z"),
               review("bob", "CHANGES_REQUESTED", at="2026-01-02T00:00:00Z"),
               review("carol", "APPROVED")]
    r = evaluate(enforce(), pr(), files, reviews, [])
    assert r.approvers == ["carol"]
    assert any("changes requested by bob" in b for b in r.blockers)
    later = reviews + [review("bob", "COMMENTED", at="2026-01-03T00:00:00Z"),
                       review("bob", "APPROVED", at="2026-01-04T00:00:00Z")]
    assert evaluate(enforce(), pr(), files, later, []).satisfied


def test_stale_approvals_can_be_ignored():
    cfg = enforce("approvals: {count_stale: false}\n")
    files = [f("src/a.py", 400)]
    assert not evaluate(cfg, pr(head="h2"), files, [review("bob", "APPROVED", commit="h1")], []).satisfied
    assert evaluate(cfg, pr(head="h2"), files, [review("bob", "APPROVED", commit="h2")], []).satisfied


def test_high_tier_needs_two_unless_capped():
    cfg = enforce('signals:\n  critical_files:\n    paths: {"**": 100}\n  deploy_blast_radius:\n    default: 100\n')
    files = [f("src/a.py", 3000)] + [f(f"src/{i}.py") for i in range(30)]
    r = evaluate(cfg, pr(), files, [review("bob", "APPROVED")], [])
    assert r.tier["name"] == "high" and r.approvals_needed == 2 and not r.satisfied
    capped = load_config("version: 1\nmode: enforce\napprovals: {max_required: 1}\n"
                         'signals:\n  critical_files:\n    paths: {"**": 100}\n  deploy_blast_radius:\n    default: 100\n')
    assert evaluate(capped, pr(), files, [review("bob", "APPROVED")], []).satisfied


def test_force_review_label_raises_tier():
    r = evaluate(enforce(), pr(labels=["needs-review"]), [f("README.md")], [], [])
    assert r.forced_review and r.tier["name"] == "medium" and not r.auto_merge_eligible


def test_auto_merge_reasons():
    docs = [f("README.md")]
    assert not evaluate(load_config(None), pr(), docs, [], []).auto_merge_eligible  # advisory
    assert evaluate(enforce(), pr(draft=True), docs, [], []).auto_merge_reason == "draft PR"
    blocked = enforce("overrides: {never_auto_merge_authors: [alice]}\n")
    assert "never auto-merged" in evaluate(blocked, pr(), docs, [], []).auto_merge_reason


# ---------------------------------------------------------------- config

def test_repo_paths_replace_default_paths():
    cfg = load_config('version: 1\nsignals:\n  critical_files:\n    paths: {"app/**": 50}\n')
    assert cfg["signals"]["critical_files"]["paths"] == {"app/**": 50}
    assert cfg["signals"]["critical_files"]["weight"] == 0.30


@pytest.mark.parametrize("text,msg", [
    ("version: 2", "version"),
    ("version: 1\nmode: yolo", "mode"),
    ("version: 1\nsignals:\n  vibes: {weight: 1}", "unknown signal"),
    ("version: 1\nsignals:\n  size: {weight: -1}", "weight"),
    ("version: 1\nsignals:\n  size: {low_lines: 500, high_lines: 100}", "low_lines"),
    ('version: 1\nsignals:\n  critical_files:\n    paths: {"a/**": 150}', "between 0 and 100"),
    ("version: 1\ntiers: [{name: a, max: 50, approvals: 0}]", "last tier"),
    ("version: 1\ntiers: [{name: a, max: 50, approvals: 0}, {name: b, max: 40, approvals: 1}]", "ascending"),
    ("version: 1\nauto_merge: {method: yolo}", "auto_merge.method"),
    ("version: 1\nai_review: {wait_minutes: 45}", "wait_minutes"),
    ("version: 1\nai_review: {require_approval: maybe}", "require_approval"),
    ("- a\n- b", "mapping"),
    ("version: [1", "YAML"),
])
def test_invalid_configs(text, msg):
    with pytest.raises(ConfigError, match=msg):
        load_config(text)


def test_first_matching_pattern_wins_so_tests_can_be_exempt():
    cfg = load_config('version: 1\nsignals:\n  deploy_blast_radius:\n    default: 30\n'
                      '    paths: {"app/tests/**": 0, "app/**": 70}\n')
    assert evaluate(cfg, pr(), [f("app/tests/test_x.py")], [], []).signals[3].risk == 0
    assert evaluate(cfg, pr(), [f("app/main.py")], [], []).signals[3].risk == 0.7
    assert evaluate(cfg, pr(), [f("other.txt")], [], []).signals[3].risk == 0.3
    # broad pattern listed first shadows the specific one
    shadowed = load_config('version: 1\nsignals:\n  deploy_blast_radius:\n    paths: {"app/**": 70, "app/tests/**": 0}\n')
    assert evaluate(shadowed, pr(), [f("app/tests/test_x.py")], [], []).signals[3].risk == 0.7


# ---------------------------------------------------------------- tips

def tip_texts(r):
    return [t.text for t in r.tips]


def test_tips_suggest_splitting_out_the_critical_file():
    cfg = load_config('version: 1\nsignals:\n  critical_files:\n    paths: {"auth/**": 100}\n')
    r = evaluate(cfg, pr(), [f("auth/login.py", 30), f("ui/page.py", 30), f("tests/test_ui.py", 10)], [COPILOT], [])
    split = next(t for t in r.tips if t.text.startswith("Move `auth/login.py`"))
    assert split.new_score < r.score and "their own PR" in split.text
    assert r.tips == sorted(r.tips, key=lambda t: t.saving, reverse=True)


def test_tips_for_missing_tests_and_ai_review():
    r = evaluate(load_config(None), pr(), [f("src/a.py", 200)], [], [])
    texts = tip_texts(r)
    assert "Add or update tests for `src/a.py`" in texts
    assert any(t.startswith("Get a clean AI review") for t in texts)
    for t in r.tips:
        assert abs(r.score - t.saving - t.new_score) < 0.02


def test_tips_for_open_ai_threads():
    threads = [{"author": "copilot-pull-request-reviewer", "is_resolved": False, "is_outdated": False}] * 2
    r = evaluate(load_config(None), pr(), [f("src/a.py", 200), f("tests/test_a.py")], [COPILOT], threads)
    assert any(t.startswith("Resolve the 2 open AI review thread") for t in tip_texts(r))


def test_tips_suggest_splitting_out_docs():
    r = evaluate(load_config(None), pr(), [f("src/a.py", 20), f("README.md", 400), f("docs/x.md", 400)], [COPILOT], [])
    assert any("docs/non-code" in t for t in tip_texts(r))


def test_no_tips_for_a_trivial_pr():
    assert evaluate(load_config(None), pr(), [f("README.md", 3)], [], []).tips == []


# ---------------------------------------------------------------- min_tier (critical files set a floor)

AUTH_FLOOR = 'version: 1\nmode: enforce\nsignals:\n  critical_files:\n    paths: {"src/auth/**": 100}\n' \
             '    min_tier: {"src/auth/tests/**": none, "src/auth/**": high}\n'


def test_min_tier_raises_a_small_critical_change():
    cfg = load_config(AUTH_FLOOR)
    files = [f("src/auth/login.py", 5), f("tests/test_login.py", 5)]
    r = evaluate(cfg, pr(), files, [COPILOT], [])
    assert r.score <= 60                       # the score alone would say medium
    assert r.tier["name"] == "high" and r.approvals_needed == 2
    assert r.raised_by == ["src/auth/login.py"]


def test_min_tier_first_match_wins_and_never_lowers():
    cfg = load_config(AUTH_FLOOR)
    exempt = evaluate(cfg, pr(), [f("src/auth/tests/test_x.py")], [], [])
    assert exempt.raised_by == [] and exempt.tier == pick_tier(cfg, exempt.score)
    big = evaluate(load_config(AUTH_FLOOR.replace("high", "low")), pr(),
                   [f("src/auth/a.py", 3000)] + [f(f"src/{i}.py") for i in range(30)], [], [])
    assert big.tier["name"] == "high" and big.raised_by == []


def test_min_tier_must_name_a_tier():
    with pytest.raises(ConfigError, match="unknown tier 'urgent'"):
        load_config('version: 1\nsignals:\n  critical_files:\n    min_tier: {"a/**": urgent}\n')


def test_split_tip_reports_the_floor():
    cfg = load_config(AUTH_FLOOR)
    r = evaluate(cfg, pr(), [f("src/auth/login.py", 30), f("src/ui/page.py", 300)], [], [])
    split = next(t for t in r.tips if t.text.startswith("Move `src/auth/login.py`"))
    assert "high)" in split.text and split.new_tier != "high"
    assert all(t.new_tier == "high" for t in r.tips if t is not split)


# ---------------------------------------------------------------- which tests count

@pytest.mark.parametrize("path,subject", [
    ("tests/test_scoring.py", "scoring"), ("pkg/foo_test.go", "foo"), ("src/FooTest.java", "foo"),
    ("src/FooTests.cs", "foo"), ("web/Button.test.tsx", "button"), ("spec/foo_spec.rb", "foo"),
    ("tests/test_contest.py", "contest"), ("src/contest.test.js", "contest"),
])
def test_subject_of_test(path, subject):
    assert subject_of_test(path) == subject


def test_only_tests_named_after_the_code_count():
    cfg = load_config(None)
    unrelated = evaluate(cfg, pr(), [f("src/billing.py"), f("tests/test_search.py")], [], [])
    assert unrelated.signals[4].risk == 0.5
    assert "none named after" in unrelated.signals[4].notes[0]
    half = evaluate(cfg, pr(), [f("src/billing.py"), f("src/search.py"), f("tests/test_search.py")], [], [])
    assert half.signals[4].risk == 0.35          # 50 - 30 * 1/2
    by_folder = evaluate(cfg, pr(), [f("src/auth/login.py"), f("tests/test_auth.py")], [], [])
    assert by_folder.signals[4].risk == 0.2


def test_match_tests_off_counts_any_test():
    cfg = load_config("version: 1\nsignals:\n  validation: {match_tests: false}\n")
    assert evaluate(cfg, pr(), [f("src/billing.py"), f("tests/test_search.py")], [], []).signals[4].risk == 0.2


def test_whitespace_only_test_changes_dont_count():
    reindent = "@@ -1,2 +1,2 @@\n-def test_a():\n-    assert a()\n+def test_a():\n+        assert a()\n+\n"
    assert not substantive(f("tests/test_a.py", 3, 2, patch=reindent))
    real = "@@ -1,2 +1,3 @@\n def test_a():\n     assert a()\n+    assert a(2) == 4\n"
    assert substantive(f("tests/test_a.py", 1, patch=real))
    assert not substantive(f("tests/test_a.py", 0, 5, patch="@@ -1 +0,0 @@\n-def test_a(): pass\n"))
    cfg = load_config(None)
    r = evaluate(cfg, pr(), [f("src/a.py"), f("tests/test_a.py", 3, 2, patch=reindent)], [], [])
    assert r.signals[4].risk == 0.5 and r.signals[4].notes[0] == "no tests changed"


# ---------------------------------------------------------------- size: deletions and recent PRs

def test_deletions_count_less_than_additions():
    cfg = load_config(None)
    r = evaluate(cfg, pr(), [f("src/old.py", 0, 400)], [], [])
    assert r.signals[0].measured == "100 lines"
    assert "deletions count 25%" in r.signals[0].notes[0]
    full = load_config("version: 1\nsignals:\n  size: {deletion_weight: 1}\n")
    assert evaluate(full, pr(), [f("src/old.py", 0, 400)], [], []).signals[0].measured == "400 lines"


def test_recent_auto_merged_prs_count_towards_size():
    cfg = enforce()
    files = [f("src/a.py", 40), f("tests/test_a.py", 20)]
    alone = evaluate(cfg, pr(), files, [COPILOT], [])
    assert alone.tier["name"] == "low" and alone.auto_merge_eligible
    recent = Recent(prs=3, files=[f("src/b.py", 150), f("src/c.py", 150), f("package-lock.json", 5000)])
    split = evaluate(cfg, pr(), files, [COPILOT], [], recent=recent)
    assert split.signals[0].measured == "60 lines + 300 recent"
    assert "3 PR(s) by the same author" in split.signals[0].notes[-1]
    assert split.tier["name"] == "medium" and not split.auto_merge_eligible
    assert not any(t.text.startswith("Keep it under") for t in split.tips)   # can't fix it by shrinking


# ---------------------------------------------------------------- unreadable AI review threads

def test_unreadable_threads_never_count_as_a_clean_review():
    cfg = enforce()
    r = evaluate(cfg, pr(), [f("src/a.py", 40), f("tests/test_a.py", 20)], [COPILOT], None)
    assert not r.ai_reviewed and r.ai_threads_unknown
    assert r.signals[4].risk == 0.2                  # tests only, no AI credit
    assert "waiting for the AI review" in r.blockers[0]


# ---------------------------------------------------------------- low tier: clean AI review, then auto-merge

OPEN_THREAD = {"author": "copilot-pull-request-reviewer", "is_resolved": False, "is_outdated": False}


def test_low_tier_auto_merges_after_a_clean_ai_review():
    r = evaluate(enforce(), pr(), low_risk_files(), [COPILOT], [])
    assert r.tier["name"] == "low" and r.satisfied and r.auto_merge_eligible


def test_low_tier_waits_while_ai_threads_are_open():
    tiny = [f("src/a.py", 5), f("tests/test_a.py", 5)]   # an open thread adds points; keep it in low
    r = evaluate(enforce(), pr(), tiny, [COPILOT], [OPEN_THREAD])
    assert r.tier["name"] == "low" and not r.satisfied and not r.auto_merge_eligible
    assert r.blockers == ["1 open AI review thread(s) to resolve (or one human approval)"]
    resolved = {**OPEN_THREAD, "is_resolved": True}
    assert evaluate(enforce(), pr(), tiny, [COPILOT], [resolved]).auto_merge_eligible


def test_ai_review_of_an_earlier_commit_doesnt_count():
    r = evaluate(enforce(), pr(head="h2"), low_risk_files(), [COPILOT], [])   # Copilot reviewed h1
    assert not r.ai_reviewed and r.ai_reviewer == COPILOT["user"]["login"]
    assert "AI review of the latest commit" in r.blockers[0] and not r.auto_merge_eligible
    assert r.signals[4].risk == 0.2                  # no clean-review credit either
    again = dict(COPILOT, commit_id="h2", submitted_at="2026-01-02T00:00:00Z")
    assert evaluate(enforce(), pr(head="h2"), low_risk_files(), [COPILOT, again], []).auto_merge_eligible


def test_one_approval_can_stand_in_for_the_ai_review():
    r = evaluate(enforce(), pr(), low_risk_files(), [COPILOT, review("bob", "APPROVED")], [OPEN_THREAD])
    assert r.satisfied


def test_no_split_tip_when_only_tests_or_docs_would_be_left():
    # The deploy blast radius picks the only code file; splitting it from its test and docs is no help.
    r = evaluate(load_config(None), pr(), [f("src/a.py", 3, 3), f("tests/test_a.py", 47), f("README.md", 5)], [], [])
    assert not any(t.text.startswith("Move `src/a.py`") for t in r.tips)
    assert any(t.text.startswith("Get a clean AI review") for t in r.tips)
