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
from .scoring import Recent, ai_reviews_of_head, evaluate, human_reviewers, human_reviews

RESCORE_POLL_SECONDS = 10
RESCORE_POLLS = 30
AI_WAIT_POLL_SECONDS = 15
STALE_POLL_SECONDS = 5
STALE_POLLS = 6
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
        return rescore(env, client, pr_event, sleep)
    configured = env.get("PR_RISK_CONFIG")
    candidates = [configured] if configured else list(DEFAULT_CONFIG_PATHS)
    workflow_path = env.get("PR_RISK_WORKFLOW_PATH", "")

    pr = client.pull(number)
    for _ in range(STALE_POLLS):   # GitHub can take a moment to show a push
        if not out_of_date(pr_event, pr):
            break
        sleep(STALE_POLL_SECONDS)
        pr = client.pull(number)
    if stop_if_out_of_date(pr_event, pr):
        return 1
    # The tip of the base branch, not the PR's recorded base commit: that stays where the branch
    # was when the PR was opened or last pushed, so an older PR would be judged by an older (or
    # no) config. The base branch is just as safe: a PR can't change it.
    base = pr["base"].get("ref") or pr["base"]["sha"]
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

    files = client.files(number)
    reviews = client.reviews(number)
    try:
        threads = client.review_threads(number)
    except GitHubError as exc:
        log(f"::warning::Could not read review threads, so the AI review isn't counted: {exc}")
        threads = None

    permissions: dict[str, str] = {}
    look_up_permissions(client, cfg, pr, reviews, permissions)
    uncounted = approvals_from_pushers(client, cfg, pr, reviews, permissions)
    unlisted = max(0, (pr.get("changed_files") or 0) - len(files))
    if unlisted:
        log(f"::warning::GitHub listed {len(files)} of this PR's {pr['changed_files']} files, so it gets the top tier.")
    recent = recent_auto_merged(client, cfg, pr, now or datetime.now(timezone.utc))
    try:
        github_required = client.required_approvals(pr["base"]["ref"])
    except (GitHubError, KeyError) as exc:
        log(f"::notice::Could not read the base branch's rulesets, so GitHub's own approval rule isn't shown: {exc}")
        github_required = 0

    # Every default config name is protected: adding pr-risk-instructions.yml would replace pr-risk.yml.
    protected = [p for p in (*candidates, workflow_path) if p]
    result = evaluate(cfg, pr, files, reviews, threads, protected, permissions, recent, github_required,
                      unlisted, uncounted)

    wait = cfg["ai_review"].get("wait_minutes") or 0
    if (wait and threads is not None and not result.ai_reviewed and not result.approvers
            and not pr.get("draft") and not unlisted
            and (result.ai_requirement
                 or ai_review_would_decide(cfg, pr, files, reviews, threads, protected, permissions, recent))):
        reviews, threads = wait_for_ai_review(client, cfg, pr, number, wait, sleep)
        look_up_permissions(client, cfg, pr, reviews, permissions)
        uncounted = approvals_from_pushers(client, cfg, pr, reviews, permissions)
        result = evaluate(cfg, pr, files, reviews, threads, protected, permissions, recent, github_required,
                          unlisted, uncounted)

    # Everything above was read over time, so check that it still describes this run's commit and target.
    if stop_if_out_of_date(pr_event, client.pull(number)):
        return 1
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
                merge_client.enable_auto_merge(pr["node_id"], cfg["auto_merge"]["method"])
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


def stop_if_out_of_date(pr_event: dict, pr: dict) -> bool:
    changed = out_of_date(pr_event, pr)
    if changed:
        log(f"::error::The PR's {' and '.join(changed)} changed after this run was started, so it can't score it. "
            "Use the newest run of this check. If there isn't one, push a commit or change a label to start it.")
    return bool(changed)


def approvals_from_pushers(client: GitHub, cfg: dict, pr: dict, reviews: list[dict],
                           permissions: dict) -> dict[str, str]:
    """Approvers whose approval doesn't count because they pushed to the PR, or wrote a commit in it.

    Commits name their author, which anyone can set, so the branch's activity says who really pushed.
    """
    approvers, _ = human_reviews(cfg, pr, reviews, permissions)
    if not approvers:
        return {}
    try:
        commits = client.commits(pr["number"])
        activity = client.branch_activity(pr["head"]["repo"]["full_name"], pr["head"]["ref"])
    except (GitHubError, KeyError, TypeError) as exc:   # TypeError: the fork was deleted, so repo is null
        log(f"::warning::Could not read who pushed to this PR, so approvals aren't counted: {exc}")
        return {a: "couldn't check who pushed to this PR" for a in approvers}
    shas = {c["sha"] for c in commits}
    all_listed = (pr.get("commits") or 0) <= len(commits)
    # Only pushes that brought in the PR's own commits: a branch name can be used again.
    people = [a.get("actor") for a in activity if a.get("after") in shas or not all_listed]
    people += [c.get(role) for c in commits for role in ("author", "committer")]
    pushed = {(p or {}).get("login") for p in people}
    return {a: "they pushed to this PR" for a in approvers if a in pushed}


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
        if login in permissions:
            continue
        try:
            permissions[login] = client.permission(login)
        except GitHubError as exc:
            log(f"::warning::Could not read {login}'s permission, so their review isn't counted: {exc}")
            permissions[login] = "none"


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
        reviews = client.reviews(number)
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
    try:
        picked = [i for i in client.recent_merged_prs(author, since)
                  if i.get("number") != pr.get("number")
                  and labels & {l.get("name") for l in i.get("labels") or []}]
        files = [f for i in picked for f in client.files(i["number"])]
    except GitHubError as exc:
        log(f"::warning::Could not read the author's recently merged PRs, so they aren't counted: {exc}")
        return None
    return Recent(prs=len(picked), files=files)


def rescore(env: dict, client: GitHub, pr_event: dict, sleep) -> int:
    """Re-run the latest pull_request_target run of the scoring workflow for this PR's head commit."""
    workflow = os.path.basename(env.get("PR_RISK_WORKFLOW_PATH") or ".github/workflows/pr-risk.yml")
    head = pr_event["head"]["sha"]
    try:
        for _ in range(RESCORE_POLLS):
            runs = client.workflow_runs(workflow, head, "pull_request_target")
            if not runs:
                log(f"::warning::No pull_request_target run of {workflow} for {head[:7]} to re-run. "
                    "Is that workflow triggered by pull_request_target?")
                return 0
            latest = runs[0]
            if latest.get("status") == "completed":
                client.rerun(latest["id"])
                log(f"Re-running {workflow} run {latest['id']} to re-score the PR.")
                return 0
            sleep(RESCORE_POLL_SECONDS)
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
    return run(env, client, merge_client)


if __name__ == "__main__":
    sys.exit(main())
