"""Render a scoring Result as the PR comment and step summary.

Layout, most useful first: the verdict (tier colour, score, what happens next), a checklist of
what this tier needs, the score breakdown sorted by points, ways to lower it (only for tiers that
need a person), then the tiers and config folded away.
"""

from __future__ import annotations

import math

from .scoring import Result, Signal, code

MARKER = "<!-- pr-risk-index -->"
DOCS = "https://github.com/argodevops/argo-pr-risk-index#how-it-works"

SIGNALS = {   # name -> (emoji, what a reader calls it)
    "size": ("📏", "Size"),
    "surface_area": ("🗂️", "Spread"),
    "critical_files": ("🔒", "Critical files"),
    "deploy_blast_radius": ("🚀", "Deploys"),
    "validation": ("🧪", "Tests & review"),
}
GREEN, AMBER, RED = ("🟢", "2da44e"), ("🟡", "fbca04"), ("🔴", "d73a4a")


def tier_style(cfg: dict, tier: dict) -> tuple[str, str]:
    """(emoji, label colour) for a tier: green if it auto-merges, red for the top tier, amber between."""
    tiers = cfg["tiers"]
    if tier.get("auto_merge"):
        return GREEN
    if len(tiers) > 1 and tier["name"] == tiers[-1]["name"]:
        return RED
    return AMBER


def whole(score: float) -> int:
    """The score as a whole number, rounded up: tier limits are whole numbers, so this never shows
    a score inside a lower tier's range (15.2 is medium, and shows as 16, not 15)."""
    return math.ceil(round(score, 2))


def _plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


def _names(logins: list[str]) -> str:
    return ", ".join(f"@{l}" for l in logins)


def _ai_detail(r: Result) -> str:
    if r.ai_threads_unknown and r.ai_reviewer:
        return "couldn't read its comments, so the review doesn't count"
    if r.ai_held_back:
        return "reviewed the latest commit but didn't approve it"
    if r.ai_reviewed and r.ai_open_threads:
        return f"reviewed the latest commit, {_plural(r.ai_open_threads, 'open comment')} to resolve"
    if r.ai_reviewed:
        return "reviewed the latest commit, no open comments"
    if r.ai_outdated:
        return "reviewed before the target branch changed: request its review again, then re-run this check"
    if r.ai_reviewer:
        return "reviewed an earlier commit; waiting for it to review the latest"
    return "waiting for it"


def checklist(r: Result) -> list[tuple[str, str, str]]:
    """(status, requirement, detail) rows for what this tier needs before it can merge."""
    rows = []
    needed, have = r.approvals_needed, len(r.approvers)
    uncounted = "".join(f". @{a}'s approval doesn't count: {why}" for a, why in r.uncounted.items())
    if r.ai_requirement:
        clean = r.ai_reviewed and not r.ai_open_threads
        detail = _ai_detail(r)
        if r.approvers and not clean:
            detail = f"not needed: approved by {_names(r.approvers)}"
        elif not clean and not needed:   # otherwise the approvals row says it
            detail += uncounted
        rows.append(("✅" if clean or r.approvers else "⏳", "AI review of the latest commit (or 1 approval)", detail))
    if needed:
        detail = f"{have} of {needed}" + (f": {_names(r.approvers)}" if r.approvers else "")
        detail += uncounted
        rows.append(("✅" if have >= needed else "⏳",
                     "Human approval" if needed == 1 else f"{needed} human approvals", detail))
    elif not r.ai_requirement:
        rows.append(("✅", "Human approval", "not needed"))
    github_missing = _github_missing(r)
    if r.github_approvals_required > needed:
        n = r.github_approvals_required
        if not github_missing:
            detail = "Copilot approved" if r.ai_approved and not r.approvers else f"{r.github_approvals} of {n}"
        elif r.ai_reviewer and not r.ai_approved and (r.ai_reviewed or r.ai_held_back):
            detail = "Copilot reviewed without approving, so a person must approve"
        else:
            detail = f"{r.github_approvals} of {n}: Copilot's Approve or a person's"
        rows.append(("✅" if not github_missing else "⏳",
                     "GitHub's required approval" if n == 1 else f"GitHub's {n} required approvals", detail))
    if r.changes_requested_by:
        rows.append(("❌", "No outstanding change requests", f"requested by {_names(r.changes_requested_by)}"))
    return rows


def _github_missing(r: Result) -> int:
    """Approvals the branch's own rules still need, beyond what this tier asks for."""
    if r.github_approvals_required <= r.approvals_needed:
        return 0
    return max(0, r.github_approvals_required - r.github_approvals)


def verdict(r: Result) -> str:
    """One bold line: what happens next."""
    if not r.satisfied:
        missing = r.approvals_needed - len(r.approvers)
        if r.changes_requested_by:
            return f"**Changes requested** by {_names(r.changes_requested_by)}."
        if missing > 0:
            return f"**Needs {_plural(missing, 'more approval')}** from someone with write access."
        if r.ai_reviewed and r.ai_open_threads:
            return f"**Resolve {_plural(r.ai_open_threads, 'open AI review comment')}**, or get one approval."
        if r.ai_held_back:
            return "**Copilot didn't approve** the latest commit, so it needs one approval from a person."
        return "**Waiting for the AI review** of the latest commit, or one approval."
    github_missing = _github_missing(r)
    if r.auto_merge_eligible:
        if github_missing and r.ai_reviewer and not r.ai_approved:
            return ("**Auto-merge is on**, but Copilot reviewed without approving, so GitHub needs "
                    f"{_plural(github_missing, 'approval')} from a person before it merges.")
        if github_missing:
            return (f"**Auto-merge is on**, but GitHub still needs {_plural(github_missing, 'approval')} "
                    "(Copilot's Approve or a person's) before it merges.")
        return "**Auto-merge is on.** It merges when all checks pass."
    reason = r.auto_merge_reason
    if reason == "draft PR":
        return "**Ready, but a draft.** Mark it ready for review to auto-merge."
    if reason.startswith("advisory mode"):
        if r.tier.get("auto_merge"):
            return "**Requirements met.** In enforce mode this would auto-merge."
        return "**Requirements met.**"
    if reason.endswith("is never auto-merged"):
        return f"**Ready to merge.** {reason[0].upper()}{reason[1:]}."
    return "**Ready to merge.** This tier needs a person to merge it."


def _signal_row(s: Signal) -> str:
    emoji, name = SIGNALS.get(s.name, ("", s.label))
    return f"| {emoji} | {name} | {s.points:.1f} | {s.why or '; '.join(s.notes) or s.measured} |"


def render(r: Result, cfg: dict, config_source: str) -> str:
    emoji, _ = tier_style(cfg, r.tier)
    tier = r.tier["name"]
    lines = [MARKER, f"### {emoji} Risk: {tier} · {whole(r.score)}/100"]
    if r.forced_review:
        lines.append(f"Raised to {tier} by the `{cfg['overrides'].get('force_review_label')}` label.")
    elif r.unlisted_files:
        lines.append(f"Raised to {tier} because it changes too many files for GitHub to list them all, "
                     "so the score is incomplete. Split this PR to score all of it.")
    elif r.raised_by:
        shown = ", ".join(code(n) for n in r.raised_by[:3]) + (f" +{len(r.raised_by) - 3} more"
                                                                if len(r.raised_by) > 3 else "")
        lines.append(f"At least {tier} because it changes {shown}.")
    lines += [verdict(r), "", "| | Needed to merge | |", "| :---: | --- | --- |"]
    lines += [f"| {status} | {need} | {detail} |" for status, need, detail in checklist(r)]

    lines += ["", "**What makes up the score**", "",
              "| | Signal | Points | Why |", "| :---: | --- | ---: | --- |"]
    for s in sorted(r.signals, key=lambda s: s.points, reverse=True):
        lines.append(_signal_row(s))

    if r.tips and not r.tier.get("auto_merge"):
        lines += ["", "**How to lower this score**", ""]
        for t in r.tips:
            new_tier = f"**{t.new_tier}**" if t.new_tier != tier else t.new_tier
            lines.append(f"- {t.text}: −{t.saving:.1f} → {whole(t.new_score)} ({new_tier})")

    if r.mode == "advisory":
        lines += ["", "_Advisory mode: this check always passes and nothing is merged automatically._"]

    cap = cfg["approvals"].get("max_required")
    lines += ["", "<details><summary>PR Risk Index: tiers and config</summary>", "",
              "| Score up to | Tier | Needs | Auto-merge |", "| ---: | --- | --- | :---: |"]
    for t in cfg["tiers"]:
        needed = t["approvals"] if cap is None else min(t["approvals"], cap)
        needs = []
        if t.get("require_ai_review"):
            needs.append("clean AI review (or 1 approval)")
        if needed:
            needs.append(_plural(needed, "approval"))
        here = " ◀" if t["name"] == tier else ""
        lines.append(f"| {t['max']} | {tier_style(cfg, t)[0]} {t['name']}{here} | {', '.join(needs) or 'nothing'} "
                     f"| {'yes' if t.get('auto_merge') else 'no'} |")
    lines += ["", f"Config: {config_source} · [How the score works]({DOCS})", "</details>"]
    return "\n".join(lines) + "\n"


def to_json(r: Result) -> dict:
    return {
        "score": r.score,
        "tier": r.tier["name"],
        "satisfied": r.satisfied,
        "auto_merge_eligible": r.auto_merge_eligible,
        "mode": r.mode,
        "approvers": r.approvers,
        "approvals_needed": r.approvals_needed,
        "ai_reviewed": r.ai_reviewed,
        "ai_open_threads": r.ai_open_threads,
        "blockers": r.blockers,
        "raised_by": r.raised_by,
        "unlisted_files": r.unlisted_files,
        "uncounted": r.uncounted,
        "ai_held_back": r.ai_held_back,
        "github_approvals_required": r.github_approvals_required,
        "github_approvals": r.github_approvals,
        "tips": [{"text": t.text, "saving": t.saving, "new_score": t.new_score, "new_tier": t.new_tier}
                 for t in r.tips],
        "signals": {s.name: {"risk": round(s.risk, 4), "points": s.points, "measured": s.measured, "why": s.why}
                    for s in r.signals},
    }
