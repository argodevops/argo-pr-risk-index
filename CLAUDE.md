# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

A composite GitHub Action (`action.yml`) that scores a PR 0–100 for risk from five weighted signals, posts a breakdown comment, sets a `risk:*` label, and in `enforce` mode fails the check until the tier's approval/AI-review requirements are met and switches on auto-merge for low tiers. Each consuming repo configures it with `.github/pr-risk-instructions.yml` (falling back to `.github/pr-risk.yml`); README.md is the user-facing spec and should be kept in step with behaviour changes.

## Commands

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt pytest
.venv/bin/python -m pytest -q                                   # all tests
.venv/bin/python -m pytest -q tests/test_scoring.py::test_glob  # one test
.venv/bin/python -m pytest -q -k approvals                      # by name
# CI also checks the example config still loads:
.venv/bin/python -c "from pr_risk.config import load_config; load_config(open('examples/pr-risk-instructions.yml').read())"
```

The only runtime dependency is PyYAML; there is no linter or build step.

## Architecture

Flow (`pr_risk/main.py: run`): read the event, and stop unless it targets the default branch (the result is stored on the commit, which can be in PRs to several branches) → fetch the PR, and stop if its head or target branch isn't the event's (`up_to_date_pull`, checked again before anything is written: a re-run keeps its old event) → load config from the tip of the default branch, as a fixed commit (so a PR can't loosen its own rules; not the PR's recorded `base.sha`, which goes stale) → read files and commits by comparing that commit with the event's (`GitHub.compare`; never read this PR's files or commits by PR number, as they can change during the run) → stop if the two have more than one merge base, as the comparison only uses one (`diff_may_be_incomplete`) → fetch reviews, review threads, each reviewer's repo permission, and the author's recently auto-merged PRs → `scoring.evaluate` → `report.render` → write step summary / `GITHUB_OUTPUT` → upsert comment (found by `report.MARKER`) → swap risk label → switch auto-merge on, or off if this action switched it on and the PR no longer qualifies → exit 1 if `enforce` and not satisfied.

Two workflows in a consuming repo (`examples/`): the scoring one runs on `pull_request_target` so the required `pr-risk` check always comes from the base branch's workflow file; the re-score one runs on `pull_request_review` with `rescore: true`, which makes `run` skip scoring and instead re-run the latest `pull_request_target` run (`main.rescore`). Never add a checkout of PR code, and never let a review-triggered job produce the `pr-risk` check (nor put both triggers in one workflow file: a skipped `pr-risk` job reports a "skipped" check, which counts as passing). GitHub holds runs that Copilot's review triggers for approval, so `ai_review.wait_minutes` makes the scoring run poll for Copilot's review instead (`main.wait_for_ai_review`).

- `scoring.py` is pure (no network); all logic worth testing lives here. Anything that needs the API (permissions, recent PRs) is fetched in `main.py` and passed in. `score_signals` computes the five signals and the weighted score; `evaluate` adds tier selection (score tier raised to `critical_files.min_tier` via `tier_for`), the `force_review_label` override, approval counting, blockers and auto-merge eligibility. The "how to lower this score" tips (`lower_score_tips`) work by **re-running `score_signals` on a modified file list / AI state**, so any new signal or option must behave correctly when re-scored on a subset of files.
- `config.py` merges the repo YAML over `default-config.yml`. Merge is shallow per section: `signals.<name>` and `ai_review`/`approvals`/`auto_merge`/`overrides` are `dict.update`d, everything else (including `tiers`) is replaced wholesale. So a repo's `paths` map **replaces** the default map rather than adding to it. New options need a default in `default-config.yml` (which doubles as the documented reference) and validation in `validate`.
- Path maps (`critical_files.paths`, `deploy_blast_radius.paths`): per file the **first matching glob wins**, and the signal takes the riskiest file. Renamed files match on both old and new names (`file_names`). Globs use the custom `glob_regex` (`**/`, `**`, `*`, `?`), not fnmatch.
- `protect_config`: changing the config file or the calling workflow forces critical_files to 100%.
- `evaluate(..., github_approvals_required)` comes from the base branch's rulesets (`GitHub.required_approvals`); it is only reported (checklist row, verdict), never part of `satisfied`. Copilot's Approve counts towards it (`Result.github_approvals`). With `ai_review.require_approval`, a comment-only AI review of the head is `ai_held_back`, not reviewed.
- Approvals count by repo permission (`approvals.required_permission`, looked up per reviewer), not `author_association`. An approval from someone who pushed to the PR, or wrote a commit in it, goes in `Result.uncounted` with the reason (`main.approvals_from_pushers`); commit authors can be set by anyone, so the branch's activity is what says who pushed. `threads=None` means the threads couldn't be read, and then the AI review never counts as clean: failures must not lower the score. Likewise a permission that can't be read fails the run, as that person may have asked for changes, and so do the author's recent PRs.
- Validation credits tests only for code files they're named after (`subject_of_test` / `code_keys`), scaled by the share covered, and only for substantive changes (`substantive` reads the file's `patch`).
- AI review (Copilot) never counts as an approval; it only moves the `validation` signal and satisfies `require_ai_review` tiers. AI reviewers are matched by login with `[bot]` stripped, case-insensitively.
- `github.py` is a stdlib-only (`urllib`) REST/GraphQL client; review threads come from GraphQL. Failure to read threads is a warning, not an error.
- Auto-merge uses a separate `merge-token` client because merges made with `GITHUB_TOKEN` don't trigger `push` workflows (deploys).

## Testing conventions

- `tests/test_scoring.py` builds plain dicts with small helpers (`f`, `pr`, `review`, `enforce`) and calls `evaluate`/`load_config` directly. Its `evaluate` wrapper supplies reviewer permissions from `PERMS` unless a test passes its own.
- pytest collects any imported function named `test*`, so don't give helpers in `pr_risk/` names starting with `test`.
- `tests/test_main.py` drives `main.run` with a `FakeGitHub` that records comments, label calls, auto-merge calls and config refs; add methods there if `run` starts calling new client methods.
- `tests/test_github.py` covers the API client, with its transport replaced.
- `tests/test_report.py` covers the PR comment (`report.render`): verdict line first, the tier's checklist, the breakdown sorted by points using each `Signal.why`, tips only for tiers that don't auto-merge. Scores show rounded *up* (`report.whole`) so a score never appears inside a lower tier's range.

## Constraints

- No third-party actions anywhere (the org only allows argodevops actions): `action.yml` and `.github/workflows/tests.yml` use plain `run` steps with the runner's `python3` and a venv, and the test workflow checks out with raw `git`. Keep it that way.
- Releases are semver: add a `## X.Y.Z` section to `CHANGELOG.md`, then push tag `vX.Y.Z` on main; `.github/workflows/release.yml` tests it, moves the `vX` major tag and publishes the release. Consumers pin `@v2`. A change that makes repos edit their workflow, inputs or config is a major version (see README "Releasing").
