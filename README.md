# Argo PR Risk Index

A GitHub Action that scores each pull request **0–100** for risk, comments the breakdown, and
labels it `risk:none|low|medium|high` (green, amber or red). In `enforce` mode it also decides how many approvals the PR
needs and whether it auto-merges. Each repo configures it in `.github/pr-risk-instructions.yml`.

## How it works

The score is a weighted average of five signals, each measured from the diff:

| Signal | Weight | Measures |
| --- | ---: | --- |
| `size` | 0.20 | Lines changed (deleted lines count 25%), plus the author's auto-merged PRs merged in the last 24h |
| `surface_area` | 0.15 | Files and top-level areas touched |
| `critical_files` | 0.30 | The riskiest changed file, from your `paths` map (auth, money, infra, CI) |
| `deploy_blast_radius` | 0.15 | What merging deploys, from your `paths` map |
| `validation` | 0.20 | Starts at 50%: tests changed with the code −30, a clean Copilot review −30, each open Copilot thread +10 up to the configured cap |

The score picks a tier:

| Score up to | Tier | Needs | Auto-merge |
| ---: | --- | --- | --- |
| 5 | none | nothing | yes |
| 15 | low | a clean Copilot review of the latest commit (or 1 approval) | yes |
| 60 | medium | 1 approval | no |
| 100 | high | 2 approvals | no |

- **Minimum tiers:** `critical_files.min_tier` keeps chosen paths in a tier whatever their score,
  e.g. `"src/auth/**": high`.
- **Approvals:** only people with write access count. The author, bots, Copilot and anyone who
  pushed to the PR (including with **Update branch**) or wrote a commit in it never do, and an
  outstanding "Request changes" blocks. The action can't tell who is behind a push made by a
  workflow, or by merging someone else's branch.
- **Changed target branch:** earlier approvals and Copilot reviews stop counting, so ask for them
  again. This includes when GitHub changes it because the PR below in a stack was merged and its
  branch deleted.
- **Complete diffs only:** a run fails if the PR's history meets the default branch's in more than
  one place, as GitHub's list of changes can then be incomplete. Merge the default branch into it.
- **One run, one commit:** a run fails if the PR's latest commit or target branch has changed
  since it was started. Use the newest run of the check, and re-run it if it was cancelled.
  A merged PR isn't scored again.
- **Default branch only:** a PR to any other branch fails the check, so limit the workflow to the
  default branch.
- **Very large PRs:** a PR that changes 300 files or more gets the top tier, as GitHub doesn't list
  them all.
- **The PR can't loosen its own rules:** the config is read from the base branch, and a PR
  changing the config or the workflow scores as critical.
- **Copilot only affects `validation`.** It never sets the score, so its approval can't make a
  risky change look safe.
- **Lowering the score:** the comment lists up to three changes that would lower it, each worked
  out by re-scoring the PR.

### Copilot and auto-merge

```text
push ──► Copilot reviews the latest commit ──► open comments? ──yes──► fix, push again
                                                     │
                                                     no
                                                     ▼
                         low tier: check passes ──► auto-merge (enforce mode)
```

- **Waiting for Copilot:** GitHub holds workflow runs that Copilot's own review triggers until a
  person approves them. So with `ai_review.wait_minutes` set (e.g. 10), the run started by the
  push waits for Copilot's review. It only waits when a clean review would put the PR in the low
  tier, and Copilot usually takes 1–3 minutes.
- **Approve vs comment:** Copilot sometimes leaves a comment-only review instead of approving
  (e.g. "needs a closer look" when a change depends on settings it can't see). Set
  `ai_review.require_approval: true` to treat that as "a person must approve" for the low tier.
  Either way, the comment shows the branch's own required approvals (from its rulesets) as a
  checklist row, and says when GitHub is still waiting for one before auto-merge can happen.
- **Reviews by people** re-run the check through the re-score workflow. For a PR from a fork, GitHub
  gives that workflow a read-only token, so it fails: re-run the check by hand after each review.
- **Resolved comments:** resolving Copilot's comments without pushing shows up when the check
  is re-run.
- **Later pushes:** if this action enabled auto-merge, it switches it off until the new commit
  satisfies the tier again (for low tier, a clean Copilot review or a human approval is needed).

## Setup

### Org setup (once)

- **Custom property:** `pr-risk-index`, type true/false (Org → Settings → Custom properties).
  `true` means "this repo runs PR Risk Index".
- **Org ruleset "PR Risk Index":** a branch ruleset for the default branch of repositories where
  `pr-risk-index` is `true`. It has one rule, **Require status checks to pass** with `pr-risk`
  (GitHub Actions). Org admins can bypass it when merging a pull request, as an escape hatch for
  changes nobody else can approve.
- **Approvals:** the org ruleset requiring 1 approving review stays as it is. Copilot's
  **Approve** review counts towards it, so low-risk PRs can auto-merge. Medium and high PRs
  still need a person, because `pr-risk` only counts human approvals.
- **Copilot review:** an org ruleset with **Automatically request Copilot code review** and
  **Review new pushes** for the repos that use it.

### Adding a repo

1. **Workflows:**
   - Copy [`examples/workflow.yml`](examples/workflow.yml) to `.github/workflows/pr-risk.yml`.
     It runs on `pull_request_target`, so a PR can't edit the workflow that judges it. Never
     add a checkout step to it. Set `branches:` to your default branch, because the config
     is read from the branch a PR targets. `edited` scores a PR again when its target changes.
   - Copy [`examples/rescore-workflow.yml`](examples/rescore-workflow.yml) to
     `.github/workflows/pr-risk-rescore.yml`. It re-runs the check when someone reviews. Its
     job must not be called `pr-risk`.
2. **Config:** copy [`examples/pr-risk-instructions.yml`](examples/pr-risk-instructions.yml)
   to `.github/pr-risk-instructions.yml` and set your paths, with `mode: advisory`. Every option
   is described in [`pr_risk/default-config.yml`](pr_risk/default-config.yml), and anything you
   leave out comes from there. Add `.github/copilot-instructions.md` saying what matters in the
   repo.
3. **Turn it on:** once the workflows are merged, set **`pr-risk-index` = true** in the repo's
   **Settings → Custom properties**. The org ruleset then requires `pr-risk`. Set it only after
   the workflow is in place: otherwise every PR waits for a check that never runs.
4. **Advisory first:** compare the scores with your own judgement for a couple of weeks. The
   check always passes in advisory mode.
5. **Enforce:**
   - Set `mode: enforce` in the config. The mode lives only there, not in the property.
   - Add a repo ruleset making the repo's own test jobs required checks. Their names differ per
     repo, which is why they aren't in the org ruleset. Tests must run on every PR (no `paths:`
     filter), or PRs they skip can never merge.
   - Turn on **Settings → General → Allow auto-merge**.
   - Pass a `merge-token`, which switches auto-merge on:
     - `${{ github.token }}`, with `contents: write` in the workflow's permissions. A merge
       made with it starts no workflows, so builds and tests on `main` don't run after an
       auto-merge.
     - A GitHub App or fine-grained token avoids that.
   - Optionally, add `.github/workflows/` to `CODEOWNERS` with **Require review from Code
     Owners**, so a PR can't add its own passing `pr-risk` job.

| Input | Default | Use |
| --- | --- | --- |
| `github-token` | `github.token` | Read the PR, write the comment and label |
| `merge-token` | empty | Switch on auto-merge |
| `config-path` | `.github/pr-risk-instructions.yml`, else `.github/pr-risk.yml` | Config file, read from the base branch |
| `workflow-path` | `.github/workflows/pr-risk.yml` | The scoring workflow (protected, and re-run by `rescore`) |
| `mode` | from config | `enforce` to enforce; it can't turn enforce off |
| `comment` | `true` | Post the PR comment |
| `rescore` | `false` | Re-run the scoring workflow instead of scoring (the re-score workflow) |

Outputs: `score`, `tier`, `satisfied`, `json`.

## Developing

```bash
pip install -r requirements.txt pytest
python -m pytest -q
```

`pr_risk/scoring.py` holds all the scoring and makes no network calls. `main.py` wires it to the
GitHub API (`github.py`), the config (`config.py`) and the comment (`report.py`).

## Releasing

Semantic versioning; repos pin `@v2`.

- **Major:** repos must change their workflows, inputs or config.
- **Minor:** new options, or a change that moves PRs between tiers.
- **Patch:** fixes.

1. Add a `## X.Y.Z` section to [`CHANGELOG.md`](CHANGELOG.md) on `main`.
2. Run `git tag vX.Y.Z && git push origin vX.Y.Z`. The
   [release workflow](.github/workflows/release.yml) runs the tests, moves `vX` and publishes
   the release.
3. For the Marketplace, edit the release and tick **Publish this Action to the GitHub
   Marketplace**.
