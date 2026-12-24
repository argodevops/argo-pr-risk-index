# Changelog

Versions follow [semantic versioning](https://semver.org). Repos pin `@v2` and get every 2.x
release. See [Releasing](README.md#releasing) for what counts as major, minor and patch.

## 2.0.1

- **Fix:** the author's recently auto-merged PRs are always counted towards size, and the run fails
  if they can't be read. They were left out when GitHub refused the search, so a change split into
  small PRs could auto-merge. GitHub always refused it for some authors, such as Copilot's coding
  agent.
- **Fix:** a request for changes from the AI reviewer, or a dismissed review, never counts as a
  clean review. It did unless `ai_review.require_approval` was on.
- **Fix:** labels and draft state are read again at the end of the run, so a `force_review_label`
  added while it waits for Copilot counts.
- **Fix:** reviews that arrive close together no longer make the re-score workflow fail with "This
  workflow is already running". It also stops early when a newer run will read the review.

## 2.0.0

**To upgrade:** limit the scoring workflow to the default branch with `branches:`, add `edited` to
its `types`, add `pull-requests: read` to the re-score workflow's permissions, and change `@v1` to
`@v2` in both workflows. The [examples](examples) show all of this.
Pull requests to other branches now fail the check. Expect some approvals that used to count not
to, as below.

- **A result only counts for what was scored.** The config, files and commits are read from two
  fixed commits: the one the run was started for, and the tip of the default branch. A run fails,
  in advisory mode too, if the PR's latest commit or target branch has changed since it was
  started. Use the newest run of the check. If the target branch changed and there is no newer
  run, push a commit or change a label.
- **Only PRs to the default branch can pass.** The result is stored on the commit, which can be in
  PRs to several branches. Set `branches:` in the scoring workflow, as the example does, so that
  it doesn't run on the others.
- **Approvals from people who pushed to the PR, or wrote a commit in it, don't count**, because
  they would be approving their own change. This includes pushing with **Update branch**. The
  comment says why. The token needs `contents: read`, which reading the config already needs. If
  the pushes can't be read, approvals don't count: re-run the check, unless the PR's fork has
  been deleted.
- **Approvals and Copilot reviews from before the target branch changed don't count**, so ask for
  them again. In a stack, this happens when the PR below is merged and its branch deleted. Change
  requests still count.
- **A run fails if the PR's history meets the default branch's in more than one place**, as
  GitHub's list of changes can then be incomplete. Merge the default branch into the PR.
- **A merged PR isn't scored again**, so its comment and label stay as they were.
- **Very large PRs:** a PR that changes 300 files or more gets the top tier, as GitHub doesn't
  list them all.
- **Auto-merge** is only switched on for the commit that was scored.
- **Fix:** a review that arrives just before a push no longer cancels the new commit's run.
- **Fix:** reads that fail on GitHub's side or the network are tried again. If a reviewer's permission still
  can't be read, the run fails.
- **Fix:** a review re-runs the check for its own PR, even if another PR has the same commit.
- **Fix:** only a bot can be the AI reviewer.
- **Fix:** path patterns match file names that contain a line break, and such a name can't change
  the layout of the comment.

## 1.3.1

- **Fix:** the config is read from the tip of the PR's base branch, not the PR's recorded base
  commit. That commit stays where the base branch was when the PR was opened or last pushed, so
  an older PR was judged by an older config, or none (defaults, advisory). A PR opened
  before the config existed passed in advisory mode with decision records scoring 0. This
  failed open, so it is a fix for anyone enforcing.

## 1.3.0

- **GitHub's own approval rule in the comment:** the action reads the base branch's rulesets
  and, when they require more approvals than the tier does, adds a checklist row for them.
  Copilot's Approve counts towards that rule. The verdict no longer says only "Auto-merge is
  on" while GitHub is still waiting for an approval: e.g. "Auto-merge is on, but Copilot
  reviewed without approving, so GitHub needs 1 approval from a person" This is reported only; it doesn't change whether the check
  passes.
- **`ai_review.require_approval`** (default `false`): for tiers that need an AI review, the AI
  reviewer must approve the latest commit. A comment-only review then means a person must
  approve. Waiting for the AI review (`wait_minutes`) ends on any review, approve or comment.
- **Wording:** the checklist is headed "Needed to merge" (it read "To merge at none risk"), and signal reasons read naturally ("1 line changed", no "in 0 areas").

## 1.2.0

- A clearer PR comment:
  - **Verdict first:** the tier in colour (🟢/🟡/🔴), the score as a whole number (rounded up,
    so it never looks like a lower tier), and one line saying what happens next.
  - **Checklist:** what this tier needs (AI review, approvals), each ✅ or ⏳.
  - **Breakdown:** sorted by points, with plain names (Deploys, Size, Spread, Tests & review,
    Critical files) and one plain-English reason each.
  - **Tips:** "How to lower this score" only appears for tiers that need a person.
  - **Small print:** the tiers table and config source are folded away.
- `risk:*` labels are created green (tiers that auto-merge), amber, or red (the top tier). Labels
  still in GitHub's default grey are recoloured; a colour someone chose is left alone.
- The JSON output gains `why` for each signal.

## 1.1.2

- Fixes a syntax error in `pr_risk/main.py` that 1.1.1 was tagged with. It contains the 1.1.1
  change below. (The `v1.1.1` tag exists but was never released: the release workflow's tests
  caught the error, so `v1` never pointed at it.)

## 1.1.1

- `ai_review.wait_minutes` now waits when a clean AI review would put the PR in a tier that
  needs one, not only when it is already in that tier. A small PR usually scores just above the
  low tier until the AI review's credit counts, so 1.1.0 rarely waited.

## 1.1.0

- `ai_review.wait_minutes`: when a PR is in a tier that needs an AI review and Copilot hasn't
  reviewed its latest commit, the run started by the push waits for the review (polling every
  15 seconds) and scores with it. GitHub holds runs that Copilot's review triggers for approval,
  so before this a low-risk PR wasn't re-scored after Copilot reviewed it. Off by default.
- The config file is now `.github/pr-risk-instructions.yml`. `.github/pr-risk.yml` still works
  when the new file doesn't exist; a PR adding or changing either counts as critical.
- README: Copilot can leave an "Approve" review; it still never counts as an approval.

## 1.0.2

- The action is now named `pr-risk-index` (its name on the Marketplace).
- The "move these files into their own PR" tip is only suggested when the rest of the PR still
  changes code. It used to suggest splitting a PR's only code file away from its own tests.

## 1.0.1

- Marketplace branding in `action.yml` (shield icon, orange).
- The release workflow leaves a release that already exists alone, so a release drafted in the
  web UI (to publish it to the Marketplace) doesn't fail the workflow.
- README: the repo is public, so the "grant access" setup step is gone.

## 1.0.0

First release.

- Scores every PR 0–100 from five signals (size, surface area, critical files, deploy blast
  radius, validation), comments the breakdown with ways to lower it, and labels it `risk:*`.
- Tiers decide the human approvals, AI review and auto-merge a PR needs; `enforce` mode makes
  the `pr-risk` check fail until they are met.
- Low-risk PRs auto-merge once Copilot has reviewed the latest commit and left no open threads
  (or one person approves instead). A later push switches auto-merge off until Copilot has
  reviewed again.
- The required check runs on `pull_request_target`, so a PR can't edit the workflow that judges
  it; a second workflow re-runs it when someone reviews.
- Approvals count only from people with write access to the repo, checked through the API.
- `critical_files.min_tier` sets the lowest tier for a PR touching a path, whatever its score.
- Tests count only for the code they are named after, and only when they change something.
- Deleted lines count at 25%, and lines from the author's PRs auto-merged in the last 24 hours
  count towards size, so splitting a change doesn't skip review.
- Config is read from the PR's base branch and validated; a PR changing it or the workflow
  counts as critical.
