"""Entry point run by the GitHub Action.

Reads the PR from the event, loads the config from the PR's *base* branch (so a PR
can't loosen the controls it is judged by), scores it, then comments, labels,
switches auto-merge on or off and sets the exit code.

With PR_RISK_RESCORE=true (the `rescore` input, for `pull_request_review` events) it
scores nothing itself: it re-runs the latest `pull_request_target` run of the scoring
workflow, so the required check always comes from the base branch's workflow.

GitHub holds runs that Copilot's own review triggers for approval, so with
`ai_review.wait_minutes` the scoring run waits for the AI review instead.
"""

from __future__ import annotations

import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone

from .config import ConfigError, load_config
from .github import GitHub, GitHubError
from .report import MARKER, render, tier_style, to_json
from .scoring import (Recent, Result, ai_reviews_of_head, evaluate, human_reviewers, human_reviews,
                      mark_reviews_before)

RESCORE_POLL_SECONDS = 10
RESCORE_POLLS = 30
AI_WAIT_POLL_SECONDS = 15
STALE_POLL_SECONDS = 5
STALE_POLLS = 6
MAX_RECENT_PRS = 20       # each takes a request to read its files
MAX_COMPARE_FILES = 300   # the most files GitHub lists when comparing two commits
# Without a config-path input, the first of these that exists on the base branch is the config.
DEFAULT_CONFIG_PATHS = (".github/pr-risk-instructions.yml", ".github/pr-risk.yml")


def log(msg: str) -> None:
    print(msg, flush=True)


def run(env: dict, client: GitHub, merge_client: GitHub | None,
        now: datetime | None = None, sleep=time.sleep) -> int:
    with open(env["GITHUB_EVENT_PATH"]) as fh:
        event = json.load(fh)
    pr_event = event.get("pull_request")
    if not pr_event:
        log("::notice::Not a pull request event; nothing to score.")
        return 0
    number = pr_event["number"]
    if env.get("PR_RISK_RESCORE") == "true":
        # A dismissed review still has the time it was submitted, which says nothing about the dismissal.
        submitted_at = (event.get("review") or {}).get("submitted_at") if event.get("action") == "submitted" else ""
        return rescore(env, client, pr_event, submitted_at or "", sleep)
    # The result is stored on the commit, which can be in PRs to several branches. Only the default
    # branch's rules may decide it, or a PR to a branch with looser rules could pass the same commit.
    target = pr_event["base"]["ref"]
    if target != (event.get("repository") or {}).get("default_branch"):
        log("::error::This check only scores PRs to the default branch, and this one targets another. "
            "Limit the scoring workflow to the default branch with `branches:`.")
        return 1
    configured = env.get("PR_RISK_CONFIG")
    candidates = [configured] if configured else list(DEFAULT_CONFIG_PATHS)
    workflow_path = env.get("PR_RISK_WORKFLOW_PATH", "")

    pr = up_to_date_pull(client, pr_event, sleep)
    if pr is None:
        return 1
    # The config, files and commits all come from two fixed commits, so changing the PR while this
    # runs can't change what is scored. The base is the branch's tip, not the PR's recorded base
    # commit: that stays where the branch was when the PR was opened or last pushed, so an older PR
    # would be judged by an older (or no) config.
    head = pr_event["head"]["sha"]
    base = client.branch_sha(target)
    config_path, text = candidates[0], None
    for path in candidates:
        text = client.file_text(path, base)
        if text is not None:
            config_path = path
            break
    source = f"`{config_path}` on the base branch" if text is not None else "defaults (no config on the base branch)"
    try:
        cfg = load_config(text)
    except ConfigError as exc:
        log(f"::error file={config_path}::Invalid PR Risk Index config: {exc}")
        return 1
    mode = env.get("PR_RISK_MODE")
    if mode:
        if mode not in ("advisory", "enforce"):
            log("::error::mode input must be 'advisory' or 'enforce'")
            return 1
        if mode == "advisory" and cfg["mode"] == "enforce":
            log("::notice::The mode input can only make the check stricter; the config says enforce.")
        else:
            cfg["mode"] = mode

    change = client.compare(base, head)
    files, commits = change["files"], change["commits"]
    if len(commits) < change["total_commits"]:
        commits = client.compared_commits(base, head)
    if diff_may_be_incomplete(client, change["merge_base_commit"]["sha"], commits):
        log(f"::error::This PR's history meets {target}'s in more than one place, so GitHub's list of changes "
            f"can be incomplete. Merge {target} into the PR's branch and push.")
        return 1
    reviews = current_reviews(client, cfg, number)
    try:
        threads = client.review_threads(number)
    except GitHubError as exc:
        log(f"::warning::Could not read review threads, so the AI review isn't counted: {exc}")
        threads = None

    permissions: dict[str, str] = {}
    look_up_permissions(client, cfg, pr, reviews, permissions)
    uncounted = approvals_from_pushers(client, cfg, pr, commits, reviews, permissions, sleep)
    unlisted = len(files) >= MAX_COMPARE_FILES
    if unlisted:
        log(f"::warning::GitHub lists at most {MAX_COMPARE_FILES} changed files, so this PR gets the top tier.")
    recent = recent_auto_merged(client, cfg, pr, now or datetime.now(timezone.utc))
    try:
        github_required = client.required_approvals(pr["base"]["ref"])
    except (GitHubError, KeyError) as exc:
        log(f"::notice::Could not read the base branch's rulesets, so GitHub's own approval rule isn't shown: {exc}")
        github_required = 0

    # Every default config name is protected: adding pr-risk-instructions.yml would replace pr-risk.yml.
    protected = [p for p in (*candidates, workflow_path) if p]

    def score() -> Result:   # from the latest of each
        return evaluate(cfg, pr, files, reviews, threads, protected, permissions, recent, github_required,
                        unlisted, uncounted)

    result = score()
    wait = cfg["ai_review"].get("wait_minutes") or 0
    if (wait and threads is not None and not result.ai_reviewed and not result.approvers
            and not pr.get("draft") and not unlisted
            and not result.ai_outdated   # it reviews pushes, so it won't look again until it's asked
            and (result.ai_requirement
                 or ai_review_would_decide(cfg, pr, files, reviews, threads, protected, permissions, recent))):
        reviews, threads = wait_for_ai_review(client, cfg, pr, number, wait, sleep)
        look_up_permissions(client, cfg, pr, reviews, permissions)
        uncounted = approvals_from_pushers(client, cfg, pr, commits, reviews, permissions, sleep)

    # Don't comment, label or merge on the strength of a commit or target that is no longer the PR's.
    pr = up_to_date_pull(client, pr_event, sleep)
    if pr is None:
        return 1
    result = score()   # its labels or draft state may have changed since the start
    body = render(result, cfg, source)
    summary = to_json(result)
    log(json.dumps(summary, indent=2))

    if env.get("GITHUB_STEP_SUMMARY"):
        with open(env["GITHUB_STEP_SUMMARY"], "a") as fh:
            fh.write(body.replace(MARKER, ""))
    if env.get("GITHUB_OUTPUT"):
        with open(env["GITHUB_OUTPUT"], "a") as fh:
            fh.write(f"score={result.score}\n")
            fh.write(f"tier={result.tier['name']}\n")
            fh.write(f"satisfied={str(result.satisfied).lower()}\n")
            fh.write(f"json={json.dumps(summary)}\n")

    if env.get("PR_RISK_COMMENT", "true") == "true":
        client.upsert_comment(number, MARKER, body)
    try:
        client.ensure_label(result.tier["label"], tier_style(cfg, result.tier)[1],
                            f"PR Risk Index: {result.tier['name']} risk")
    except GitHubError as exc:
        log(f"::warning::Could not set the colour of the {result.tier['label']} label: {exc}")
    current = [l["name"] for l in pr.get("labels") or []]
    client.set_risk_label(number, current, result.tier["label"], [t["label"] for t in cfg["tiers"]])

    if result.auto_merge_eligible and not pr.get("auto_merge"):
        if merge_client is None:
            log("::warning::Eligible for auto-merge, but no merge-token was given. A merge made with "
                "GITHUB_TOKEN would not start push workflows (e.g. deploys), so auto-merge was not switched on.")
        else:
            try:
                merge_client.enable_auto_merge(pr["node_id"], cfg["auto_merge"]["method"], head)
                log("Auto-merge switched on.")
            except GitHubError as exc:
                log(f"::warning::Could not switch on auto-merge (is 'Allow auto-merge' on for the repo?): {exc}")
    elif not result.auto_merge_eligible and pr.get("auto_merge") and merge_client is not None:
        switch_off_own_auto_merge(pr, merge_client, result.auto_merge_reason)

    if cfg["mode"] == "enforce" and not result.satisfied:
        log("::error::PR Risk Index: " + "; ".join(result.blockers))
        return 1
    return 0


def out_of_date(pr_event: dict, pr: dict) -> list[str]:
    """What has changed on the PR since the event that started this run.

    The result is recorded against the event's commit, and a re-run keeps its original event. So a
    run may only judge the PR while its commit and target branch are the ones in the event.
    """
    changed = []
    if (pr_event.get("head") or {}).get("sha") != pr["head"]["sha"]:
        changed.append("latest commit")
    if (pr_event.get("base") or {}).get("ref") != pr["base"]["ref"]:
        changed.append("target branch")
    return changed


def up_to_date_pull(client: GitHub, pr_event: dict, sleep) -> dict | None:
    """The PR, or None (saying why) if this run is out of date."""
    pr = client.pull(pr_event["number"])
    for _ in range(STALE_POLLS):   # GitHub can take a moment to show a push
        if pr.get("merged") or not out_of_date(pr_event, pr):
            break
        sleep(STALE_POLL_SECONDS)
        pr = client.pull(pr_event["number"])
    if pr.get("merged"):   # the default branch has the change now, so it would compare as empty and score 0
        log("::error::The PR has been merged, so it isn't scored again. Its comment and label are left as they were.")
        return None
    changed = out_of_date(pr_event, pr)
    if not changed:
        return pr
    log(f"::error::The PR's {' and '.join(changed)} changed after this run was started, so it can't score it. "
        "Use the newest run of this check, and re-run it if it was cancelled. If there isn't one, push a "
        "commit or change a label to start it.")
    return None


def current_reviews(client: GitHub, cfg: dict, number: int) -> list[dict]:
    """The PR's reviews, with those from before its target branch last changed marked."""
    reviews = client.reviews(number)
    return mark_reviews_before(reviews, client.retargeted_at(number)) if reviews else reviews


def diff_may_be_incomplete(client: GitHub, merge_base: str, commits: list[dict]) -> bool:
    """Whether the PR and the default branch have more than one latest common commit.

    GitHub lists the changes since one of them, so it can leave out changes since another.
    """
    shas = {c["sha"] for c in commits}
    shared = {p["sha"] for c in commits for p in c["parents"]} - shas - {merge_base}
    return any(client.compare(merge_base, sha)["status"] not in ("behind", "identical") for sha in sorted(shared))


def approvals_from_pushers(client: GitHub, cfg: dict, pr: dict, commits: list[dict], reviews: list[dict],
                           permissions: dict, sleep) -> dict[str, str]:
    """Approvers whose approval doesn't count because they pushed to the PR, or wrote a commit in it.

    Commits name their author, which anyone can set, so the branch's activity says who really pushed.
    It can't tell who is behind a push made by a workflow or by merging someone else's branch.
    """
    approvers, _ = human_reviews(cfg, pr, reviews, permissions)
    if not approvers:
        return {}
    try:
        for _ in range(STALE_POLLS):   # GitHub can take a moment to show a push
            activity = client.branch_activity(pr["head"]["repo"]["full_name"], pr["head"]["ref"])
            if any(a.get("after") == pr["head"]["sha"] for a in activity):
                break
            sleep(STALE_POLL_SECONDS)
        else:
            raise GitHubError(0, "the push of the latest commit isn't in the branch's activity")
    except (GitHubError, KeyError, TypeError) as exc:   # TypeError: the fork was deleted, so repo is null
        log(f"::warning::Could not read who pushed to this PR, so approvals aren't counted: {exc}")
        temporary = isinstance(exc, GitHubError) and exc.temporary
        return {a: "couldn't check who pushed to this PR" + (", so re-run this check" if temporary else "")
                for a in approvers}
    shas = {c["sha"] for c in commits}
    # Every push since the PR was opened, as a later rebase can hide whose work it was. Of the pushes
    # before that, only those that brought in the PR's own commits: a branch can be used again.
    people = [a.get("actor") for a in activity
              if a.get("after") in shas or a["timestamp"] >= pr["created_at"]]
    pushed = {(p or {}).get("login") for p in people}
    wrote = {(c.get(role) or {}).get("login") for c in commits for role in ("author", "committer")}
    return {a: "they pushed to this PR" if a in pushed else "they wrote a commit in this PR"
            for a in approvers if a in pushed | wrote}


def ai_review_would_decide(cfg: dict, pr: dict, files: list[dict], reviews: list[dict],
                           threads: list[dict], protected: list[str], permissions: dict,
                           recent: Recent | None) -> bool:
    """Whether a clean AI review of the latest commit would put the PR in a tier that needs one.

    Before the AI review, a small PR often sits just above the AI-review tier (no clean-review
    credit yet), so this asks the best case rather than the current tier.
    """
    head = (pr.get("head") or {}).get("sha")
    reviewer = (cfg["ai_review"].get("reviewers") or ["copilot-pull-request-reviewer"])[0]
    clean = {"user": {"login": reviewer, "type": "Bot"}, "state": "APPROVED", "commit_id": head,
             "submitted_at": "9999-12-31T00:00:00Z"}
    best = evaluate(cfg, pr, files, reviews + [clean], threads, protected, permissions, recent)  # tier only
    return best.ai_requirement


def look_up_permissions(client: GitHub, cfg: dict, pr: dict, reviews: list[dict], permissions: dict) -> None:
    """Add the repo permission of each reviewer not already in `permissions`."""
    for login in human_reviewers(cfg, pr, reviews):
        if login not in permissions:   # if it can't be read, the run fails: they may have asked for changes
            permissions[login] = client.permission(login)


def wait_for_ai_review(client: GitHub, cfg: dict, pr: dict, number: int, minutes: float,
                       sleep) -> tuple[list[dict], list[dict] | None]:
    """Poll until the AI reviewer has reviewed the PR's latest commit, for up to `minutes`.

    Runs that Copilot's review triggers are held for approval, so instead the run started
    by the push waits for the review. Returns the latest reviews and review threads.
    """
    head = (pr.get("head") or {}).get("sha", "")[:7]
    log(f"Waiting up to {minutes:g} min for the AI review of {head} (ai_review.wait_minutes).")
    reviews: list[dict] = []
    for _ in range(max(1, round(minutes * 60 / AI_WAIT_POLL_SECONDS))):
        sleep(AI_WAIT_POLL_SECONDS)
        reviews = current_reviews(client, cfg, number)
        if ai_reviews_of_head(cfg, pr, reviews):   # approve or comment: either way it has looked
            log("AI review arrived.")
            break
    else:
        log(f"::notice::No AI review of {head} after {minutes:g} min; scoring without it. "
            "Re-run this check once it has reviewed.")
    try:
        threads = client.review_threads(number)
    except GitHubError as exc:
        log(f"::warning::Could not read review threads, so the AI review isn't counted: {exc}")
        threads = None
    return reviews, threads


def switch_off_own_auto_merge(pr: dict, merge_client: GitHub, reason: str) -> None:
    """Switch auto-merge off if this action (the merge token) switched it on and the PR no longer qualifies.

    Auto-merge a person switched on is left alone: that person chose to merge.
    """
    enabled_by = ((pr.get("auto_merge") or {}).get("enabled_by") or {}).get("login")
    try:
        if not enabled_by or enabled_by != merge_client.viewer_login():
            return
        merge_client.disable_auto_merge(pr["node_id"])
        log(f"Auto-merge switched off: {reason}.")
    except GitHubError as exc:
        log(f"::warning::Could not switch off auto-merge ({reason}): {exc}")


def recent_auto_merged(client: GitHub, cfg: dict, pr: dict, now: datetime) -> Recent | None:
    """The author's other PRs merged within the window from a tier that auto-merges."""
    hours = cfg["signals"]["size"].get("recent_window_hours") or 0
    author = (pr.get("user") or {}).get("login")
    if not hours or not author:
        return None
    labels = {t["label"] for t in cfg["tiers"] if t.get("auto_merge")}
    since = (now - timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")
    # If these can't be read, the run fails: leaving them out would lower the score.
    picked = [i for i in client.recent_merged_prs(author, since)
              if i.get("number") != pr.get("number")
              and labels & {l.get("name") for l in i.get("labels") or []}][:MAX_RECENT_PRS]
    files = [f for i in picked for f in client.files(i["number"])]
    return Recent(prs=len(picked), files=files)


def rescore(env: dict, client: GitHub, pr_event: dict, submitted_at: str, sleep) -> int:
    """Re-run the latest pull_request_target run of the scoring workflow for this PR's head commit.

    submitted_at: when the review was submitted, or "" if this is for something else, like a dismissal.
    """
    workflow = os.path.basename(env.get("PR_RISK_WORKFLOW_PATH") or ".github/workflows/pr-risk.yml")
    head = pr_event["head"]["sha"]
    repo = (pr_event["head"].get("repo") or {}).get("full_name")
    try:
        for poll in range(RESCORE_POLLS):
            if poll:
                sleep(RESCORE_POLL_SECONDS)
            # Another PR can have the same commit, so only look at runs for this PR's branch.
            runs = [r for r in client.workflow_runs(workflow, head, "pull_request_target")
                    if r.get("head_branch") == pr_event["head"]["ref"]
                    and (r.get("head_repository") or {}).get("full_name") == repo]
            if not runs:
                log(f"::warning::No pull_request_target run of {workflow} for {head[:7]} to re-run. "
                    "Is that workflow triggered by pull_request_target?")
                return 0
            latest = runs[0]
            if submitted_at and (latest.get("run_started_at") or "") > submitted_at:
                log(f"{workflow} run {latest['id']} started after this review, so it reads it.")
                return 0
            if latest.get("status") == "completed":
                pr = client.pull(pr_event["number"])
                if pr.get("merged"):
                    log("::notice::The PR has been merged, so there is nothing to re-score.")
                    return 0
                if pr["head"]["sha"] != head:
                    # That run is for an old commit. It would cancel the new commit's run, then fail.
                    log(f"::notice::The PR has moved on from {head[:7]}, so its newest run will read this review.")
                    return 0
                try:
                    client.rerun(latest["id"])
                except GitHubError as exc:
                    if "already running" not in str(exc).lower():
                        raise
                    continue   # another review's job re-ran it first
                log(f"Re-running {workflow} run {latest['id']} to re-score the PR.")
                return 0
    except GitHubError as exc:
        log(f"::error::Could not re-run {workflow} (does this workflow have actions: write?): {exc}")
        return 1
    log(f"::warning::{workflow} run for {head[:7]} still hasn't finished; not re-running it.")
    return 0


def main() -> int:
    env = dict(os.environ)
    token = env.get("PR_RISK_TOKEN") or env.get("GITHUB_TOKEN")
    if not token:
        log("::error::No GitHub token")
        return 1
    api = env.get("GITHUB_API_URL", "https://api.github.com")
    client = GitHub(token, env["GITHUB_REPOSITORY"], api)
    merge_token = env.get("PR_RISK_MERGE_TOKEN")
    merge_client = GitHub(merge_token, env["GITHUB_REPOSITORY"], api) if merge_token else None
    try:
        return run(env, client, merge_client)
    except GitHubError as exc:
        advice = ", so re-run this check" if exc.temporary else ""
        log(f"::error::Could not finish{advice}: {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
