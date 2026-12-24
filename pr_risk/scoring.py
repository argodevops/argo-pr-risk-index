"""Pure scoring: turn a PR's files, reviews and review threads into a risk result.

Nothing here calls GitHub, so it can be tested with plain data.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass, field
from functools import lru_cache


# ---------------------------------------------------------------- globs

@lru_cache(maxsize=512)
def glob_regex(pattern: str) -> re.Pattern:
    """`**/` = any folders (or none), `**` = anything, `*` = within one folder, `?` = one char."""
    out, i = "", 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out += "(?:.*/)?"
            i += 3
        elif pattern.startswith("**", i):
            out += ".*"
            i += 2
        elif pattern[i] == "*":
            out += "[^/]*"
            i += 1
        elif pattern[i] == "?":
            out += "[^/]"
            i += 1
        else:
            out += re.escape(pattern[i])
            i += 1
    return re.compile(out + r"\Z", re.DOTALL)   # a file name can contain any character, even a newline


def matches(path: str, patterns) -> bool:
    return any(glob_regex(p).match(path) for p in patterns or ())


def file_names(f: dict) -> list[str]:
    names = [f["filename"]]
    if f.get("previous_filename"):
        names.append(f["previous_filename"])
    return names


def first_match(mapping: dict | None, name: str):
    """Value of the first pattern (in config order) matching this path, or None."""
    for pattern, value in (mapping or {}).items():
        if glob_regex(pattern).match(name):
            return value
    return None


def code(name: str) -> str:
    """A file name as inline code. Anyone can name a file, so it must not be able to end the code or the line."""
    return "`" + re.sub(r"[\x00-\x1f\x7f-\x9f\u2028\u2029`|]", "?", name) + "`"


def _list_files(names: list[str]) -> str:
    return ", ".join(code(n) for n in names[:3]) + (f" +{len(names) - 3} more" if len(names) > 3 else "")


# ---------------------------------------------------------------- results

@dataclass
class Signal:
    name: str
    label: str
    weight: float
    risk: float          # 0..1
    measured: str
    notes: list[str] = field(default_factory=list)
    points: float = 0.0  # filled in once weights are normalised
    why: str = ""        # one plain-English line for the PR comment


@dataclass
class Recent:
    """The author's PRs auto-merged within the size signal's recent window."""
    prs: int = 0
    files: list[dict] = field(default_factory=list)


@dataclass
class Result:
    score: float
    tier: dict
    signals: list[Signal]
    approvals_needed: int
    approvers: list[str]
    changes_requested_by: list[str]
    ai_reviewed: bool
    ai_reviewer: str | None
    ai_open_threads: int
    ai_requirement: bool
    blockers: list[str]
    satisfied: bool
    auto_merge_eligible: bool
    auto_merge_reason: str
    mode: str
    forced_review: bool
    raised_by: list[str] = field(default_factory=list)   # files whose min_tier raised the tier
    unlisted_files: bool = False         # GitHub may not have listed every changed file
    uncounted: dict[str, str] = field(default_factory=dict)   # approver -> why the approval does not count
    ai_threads_unknown: bool = False
    ai_outdated: bool = False         # the AI reviewed the latest commit, but before the target branch changed
    ai_held_back: bool = False        # the AI reviewed the latest commit but didn't approve (require_approval)
    github_approvals_required: int = 0   # approvals the branch's rulesets require, Copilot's counting
    github_approvals: int = 0            # approvals GitHub would count now
    ai_approved: bool = False            # the AI reviewer's latest review is an approval
    tips: list = field(default_factory=list)


# ---------------------------------------------------------------- signals

def _clamp(x: float) -> float:
    return max(0.0, min(1.0, x))


def _weighted_lines(s: dict, files: list[dict]) -> tuple[float, int, int]:
    counted = [f for f in files if not matches(f["filename"], s.get("ignore"))]
    adds = sum(f.get("additions", 0) for f in counted)
    dels = sum(f.get("deletions", 0) for f in counted)
    return adds + s.get("deletion_weight", 1) * dels, adds, dels


def size_signal(cfg: dict, files: list[dict], recent: Recent | None = None) -> Signal:
    s = cfg["signals"]["size"]
    lines, adds, dels = _weighted_lines(s, files)
    recent_lines = _weighted_lines(s, recent.files)[0] if recent and recent.prs else 0.0
    total = lines + recent_lines
    low, high = s["low_lines"], s["high_lines"]
    if total <= low:
        risk = 0.0
    elif s["scale"] == "log":
        risk = (math.log(total) - math.log(low)) / (math.log(high) - math.log(low))
    else:
        risk = (total - low) / (high - low)
    notes = []
    ignored = sum(1 for f in files if matches(f["filename"], s.get("ignore")))
    if ignored:
        notes.append(f"{ignored} ignored file(s) not counted")
    dw = s.get("deletion_weight", 1)
    if dels and dw != 1:
        notes.append(f"+{adds} −{dels}, deletions count {dw:.0%}")
    measured = f"{round(lines)} lines"
    why = f"{round(lines)} line{'' if round(lines) == 1 else 's'} changed"
    if dels and dw != 1:
        why += f" (+{adds} −{dels}; deleted lines count {dw:.0%})"
    if ignored:
        why += f", {ignored} lockfile/generated file(s) not counted"
    if recent_lines:
        measured += f" + {round(recent_lines)} recent"
        notes.append(f"{recent.prs} PR(s) by the same author auto-merged in the last "
                     f"{s.get('recent_window_hours')}h count too")
        why += (f", plus {round(recent_lines)} from {recent.prs} low-risk PR(s) by the same author "
                f"merged in the last {s.get('recent_window_hours')}h")
    return Signal("size", "Size", s["weight"], _clamp(risk), measured, notes, why=why)


def surface_signal(cfg: dict, files: list[dict]) -> Signal:
    s = cfg["signals"]["surface_area"]
    counted = [f for f in files if not matches(f["filename"], cfg["signals"]["size"].get("ignore"))]
    n = len(counted)
    file_risk = (n - 1) / (s["high_files"] - 1) if n > 1 else 0.0
    areas = s.get("areas") or []
    touched = sorted({a for f in counted for a in areas
                      if f["filename"] == a or f["filename"].startswith(a.rstrip("/") + "/")})
    area_risk = max(0, len(touched) - 1) * s.get("area_each", 0) / 100
    measured = f"{n} files"
    if areas:
        measured += f", {len(touched)} area(s)"
    notes = [f"areas: {', '.join(touched)}"] if len(touched) > 1 else []
    why = f"{n} file{'s' if n != 1 else ''}"
    if touched:
        why += f" in {len(touched)} area{'s' if len(touched) != 1 else ''}"
        if len(touched) > 1:
            why += f" ({', '.join(touched)})"
    return Signal("surface_area", "Surface area", s["weight"], _clamp(max(file_risk, area_risk)), measured, notes,
                  why=why)


def path_pct(settings: dict, name: str) -> float | None:
    """% of the first pattern (in config order) matching this path, or None."""
    return first_match(settings.get("paths"), name)


def _path_score(settings: dict, files: list[dict]) -> tuple[float, list[str]]:
    """Highest per-file % across the PR; returns (risk 0..1, top files).

    Per file the FIRST matching pattern wins, so list specific paths (tests, docs)
    before broad ones. A renamed file takes the higher of its old and new names.
    """
    default = settings.get("default", 0)
    best, top = 0.0, []
    for f in files:
        found = [p for p in (path_pct(settings, n) for n in file_names(f)) if p is not None]
        pct = max(found) if found else default
        if pct > best:
            best, top = pct, [f["filename"]]
        elif pct == best and pct > 0:
            top.append(f["filename"])
    return best / 100, top


def critical_signal(cfg: dict, files: list[dict], protected_paths: list[str]) -> Signal:
    s = cfg["signals"]["critical_files"]
    risk, top = _path_score(s, files)
    notes = []
    protected = False
    if cfg["overrides"].get("protect_config"):
        touched = [f["filename"] for f in files if any(n in protected_paths for n in file_names(f))]
        if touched:
            risk, top, protected = 1.0, touched, True
            notes.append("changes the PR Risk Index config or workflow")
    if top and risk > 0:
        notes.append(_list_files(top))
    measured = f"{round(risk * 100)}% file" if risk > 0 else "none"
    if protected:
        why = f"changes the PR Risk Index config or workflow: {_list_files(top)}"
    elif risk > 0:
        why = f"{_list_files(top)} ({round(risk * 100)}%)"
    else:
        why = "none"
    return Signal("critical_files", "Critical files", s["weight"], risk, measured, notes, why=why)


def blast_signal(cfg: dict, files: list[dict]) -> Signal:
    s = cfg["signals"]["deploy_blast_radius"]
    risk, top = _path_score(s, files)
    notes = [", ".join(f"`{t}`" for t in top[:3])] if top and risk > 0 else []
    why = f"{_list_files(top)} ({round(risk * 100)}%)" if top and risk > 0 else "nothing that deploys"
    return Signal("deploy_blast_radius", "Deploy blast radius", s["weight"], risk, f"{round(risk * 100)}%", notes,
                  why=why)


# ------------------------------------------------ which tests count

TEST_DIRS = {"test", "tests", "__tests__", "spec", "specs"}
_TEST_PREFIX = re.compile(r"^tests?[_-](?=.)", re.IGNORECASE)
_TEST_SUFFIX = re.compile(r"(?<=.)(?:[_-](?:tests?|spec)|Tests?|Spec)$")   # foo_test, foo-spec, FooTest


def _base(path: str, lower: bool = True) -> str:
    """File name up to its first dot: `src/Foo.test.ts` -> `foo`."""
    base = path.rsplit("/", 1)[-1].split(".", 1)[0]
    return base.lower() if lower else base


def subject_of_test(path: str) -> str:
    """What a test file is named after: `test_foo.py`, `foo_test.go`, `FooTest.java`, `foo.spec.ts` -> `foo`."""
    base = _base(path, lower=False)
    stripped = _TEST_PREFIX.sub("", base)
    if stripped == base:
        stripped = _TEST_SUFFIX.sub("", base)
    return stripped.lower()


def code_keys(path: str) -> set[str]:
    """Names a test can be named after to count for this file: its own name, or any folder it is in."""
    parts = path.lower().split("/")
    return {_base(path)} | {p for p in parts[:-1] if p not in TEST_DIRS}


def substantive(f: dict) -> bool:
    """False when every added line is blank or only re-indents/moves an existing line."""
    patch = f.get("patch")
    if patch is None:   # binary, too large, or not given: trust the counts
        return f.get("additions", 0) > 0
    added = Counter(l[1:].strip() for l in patch.splitlines() if l.startswith("+"))
    removed = Counter(l[1:].strip() for l in patch.splitlines() if l.startswith("-"))
    added.pop("", None)
    return bool(added - removed)


def code_with_tests(cfg: dict, files: list[dict]) -> tuple[list[dict], list[dict], list[dict]]:
    """(code files, those with a matching substantive test change, the substantive test files)."""
    v = cfg["signals"]["validation"]
    tests = [f for f in files if matches(f["filename"], v.get("test_paths")) and substantive(f)]
    code = [f for f in files if not matches(f["filename"], v.get("test_paths"))
            and not matches(f["filename"], v.get("non_code_paths"))]
    if not tests:
        return code, [], tests
    if not v.get("match_tests", True):
        return code, code, tests
    subjects = {subject_of_test(t["filename"]) for t in tests}
    covered = [f for f in code if any(subjects & code_keys(n) for n in file_names(f))]
    return code, covered, tests


def validation_signal(cfg: dict, files: list[dict], ai_reviewed: bool, ai_open: int,
                      assume_tests: bool = False) -> Signal:
    s = cfg["signals"]["validation"]
    code, covered, tests = code_with_tests(cfg, files)
    notes = []
    if not code:
        return Signal("validation", "Validation", s["weight"], 0.0, "no code changed", ["docs/tests only"],
                      why="no code changed")
    pct = s.get("baseline", 50)
    share = 1.0 if assume_tests else len(covered) / len(code)
    pct += s.get("tests_changed_with_code", 0) * share
    if assume_tests or len(covered) == len(code):
        notes.append("tests changed with the code")
    elif covered:
        notes.append(f"tests changed for {len(covered)} of {len(code)} code file(s)")
    elif tests:
        notes.append("tests changed, but none named after the changed code")
    else:
        notes.append("no tests changed")
    if ai_reviewed and ai_open == 0:
        pct += s.get("ai_review_clean", 0)
        notes.append("AI review clean")
    elif ai_open:
        pct += min(ai_open * s.get("ai_comment_each", 0), s.get("ai_comment_cap", 100))
        notes.append(f"{ai_open} open AI review thread(s)")
    else:
        notes.append("no AI review yet")
    measured = f"{len(tests)} test file(s)"
    why = ", ".join(notes).replace("AI review thread(s)", "AI review comment(s)")
    return Signal("validation", "Validation", s["weight"], _clamp(pct / 100), measured, notes, why=why)


# ---------------------------------------------------------------- reviews

PERMISSION_RANK = {"none": 0, "read": 1, "write": 2, "admin": 3}


def normalise_login(login: str | None) -> str:
    return (login or "").lower().removesuffix("[bot]")


def _ai_names(cfg: dict) -> set[str]:
    return {normalise_login(r) for r in cfg["ai_review"].get("reviewers") or []}


def _ai_reviews(cfg: dict, reviews: list[dict]) -> list[dict]:
    names = _ai_names(cfg)
    return sorted((r for r in reviews if normalise_login((r.get("user") or {}).get("login")) in names
                   and (r.get("user") or {}).get("type") == "Bot"),
                  key=lambda r: r.get("submitted_at") or "")


def ai_reviews_of_head(cfg: dict, pr: dict, reviews: list[dict]) -> list[dict]:
    """The AI reviewer's reviews of the PR's latest commit, oldest first."""
    head = (pr.get("head") or {}).get("sha")
    return [r for r in _ai_reviews(cfg, reviews) if r.get("commit_id") == head and not r.get("before_retarget")]


def ai_approved(cfg: dict, reviews: list[dict]) -> bool:
    """Whether the AI reviewer's latest review is an approval (GitHub counts it as one)."""
    ai = _ai_reviews(cfg, reviews)
    return bool(ai) and ai[-1].get("state") == "APPROVED"


def ai_review_state(cfg: dict, pr: dict, reviews: list[dict],
                    threads: list[dict] | None) -> tuple[bool, str | None, int, bool]:
    """(reviewed, reviewer, open threads, held back).

    reviewed: an AI reviewer has reviewed the PR's latest commit, so code pushed after its
    review is never treated as reviewed; with `ai_review.require_approval`, its latest review
    of that commit must also be an approval. reviewer: the AI reviewer's login, if it reviewed
    any commit. held back: it reviewed the latest commit, but approval is required and it didn't
    approve, or it has asked for changes, or its review was dismissed. Unreadable threads (None)
    never count as a review.
    """
    ai = _ai_reviews(cfg, reviews)
    reviewer = (ai[-1].get("user") or {}).get("login") if ai else None
    head = ai_reviews_of_head(cfg, pr, reviews)
    reviewed = bool(head)
    clean = {"APPROVED"} if cfg["ai_review"].get("require_approval") else {"APPROVED", "COMMENTED"}
    # A request for changes stands until that reviewer approves or it is dismissed, whatever the commit.
    decisive = {normalise_login(r["user"]["login"]): r["state"] for r in ai
                if r.get("state") in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED")}
    held_back = reviewed and (head[-1].get("state") not in clean or "CHANGES_REQUESTED" in decisive.values())
    if threads is None:
        return False, reviewer, 0, False
    open_threads = sum(1 for t in threads
                       if normalise_login(t.get("author")) in _ai_names(cfg)
                       and not t.get("is_resolved") and not t.get("is_outdated"))
    return reviewed and not held_back, reviewer, open_threads, held_back


def mark_reviews_before(reviews: list[dict], retargeted_at: str) -> list[dict]:
    """Mark the reviews from before the PR's target branch last changed: they looked at a different
    change, so they can't approve this one. Requests for changes still stand."""
    return [{**r, "before_retarget": True} if (r.get("submitted_at") or "") <= retargeted_at else r
            for r in reviews]


def human_reviewers(cfg: dict, pr: dict, reviews: list[dict]) -> list[str]:
    """Logins whose reviews could count, before their repo permission is checked."""
    ai_names = {normalise_login(r) for r in cfg["ai_review"].get("reviewers") or []}
    author = (pr.get("user") or {}).get("login")
    out = []
    for r in reviews:
        user = r.get("user") or {}
        login = user.get("login")
        if (login and login != author and user.get("type") != "Bot" and normalise_login(login) not in ai_names
                and r.get("state") in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED") and login not in out):
            out.append(login)
    return out


def human_reviews(cfg: dict, pr: dict, reviews: list[dict],
                  permissions: dict[str, str]) -> tuple[list[str], list[str]]:
    """Approvers and people with an outstanding change request (latest decisive review per person).

    Only people whose repo permission (from `permissions`) is at least `approvals.required_permission`.
    """
    need = PERMISSION_RANK[cfg["approvals"].get("required_permission", "write")]
    allowed = {l for l in human_reviewers(cfg, pr, reviews)
               if PERMISSION_RANK.get(permissions.get(l, "none"), 0) >= need}
    head = (pr.get("head") or {}).get("sha")
    latest: dict[str, str] = {}
    for r in sorted(reviews, key=lambda r: r.get("submitted_at") or ""):
        login = (r.get("user") or {}).get("login")
        if login not in allowed:
            continue
        state = r.get("state")
        if state == "APPROVED" and not cfg["approvals"].get("count_stale", True) and r.get("commit_id") != head:
            continue
        if state in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED"):
            latest[login] = state
    approvers = sorted(k for k, v in latest.items() if v == "APPROVED")
    blocking = sorted(k for k, v in latest.items() if v == "CHANGES_REQUESTED")
    return approvers, blocking


# ---------------------------------------------------------------- tiers

def pick_tier(cfg: dict, score: float) -> dict:
    for tier in cfg["tiers"]:
        if score <= tier["max"]:
            return tier
    return cfg["tiers"][-1]


def tier_floor(cfg: dict, files: list[dict]) -> tuple[dict | None, list[str]]:
    """Highest `critical_files.min_tier` any file reaches (first matching pattern per file), and those files."""
    floors = cfg["signals"]["critical_files"].get("min_tier") or {}
    if not floors:
        return None, []
    index = {t["name"]: i for i, t in enumerate(cfg["tiers"])}
    best, top = -1, []
    for f in files:
        found = [index[t] for t in (first_match(floors, n) for n in file_names(f)) if t is not None]
        if not found:
            continue
        i = max(found)
        if i > best:
            best, top = i, [f["filename"]]
        elif i == best:
            top.append(f["filename"])
    return (cfg["tiers"][best], top) if best >= 0 else (None, [])


def tier_for(cfg: dict, files: list[dict], score: float) -> tuple[dict, list[str]]:
    """Tier for a score, raised to the files' min_tier; also returns the files that raised it."""
    tier = pick_tier(cfg, score)
    floor, files_ = tier_floor(cfg, files)
    if floor is not None and cfg["tiers"].index(floor) > cfg["tiers"].index(tier):
        return floor, files_
    return tier, []


# ---------------------------------------------------------------- evaluate

def score_signals(cfg: dict, files: list[dict], ai_reviewed: bool, ai_open: int,
                  protected_paths: list[str] | None = None, assume_tests: bool = False,
                  recent: Recent | None = None):
    """The five signals and the 0-100 score for a set of files and AI-review state."""
    signals = [
        size_signal(cfg, files, recent),
        surface_signal(cfg, files),
        critical_signal(cfg, files, protected_paths or []),
        blast_signal(cfg, files),
        validation_signal(cfg, files, ai_reviewed, ai_open, assume_tests),
    ]
    total_weight = sum(s.weight for s in signals)
    for s in signals:
        s.points = round(100 * s.weight * s.risk / total_weight, 2)
    score = round(min(100.0, sum(100 * s.weight * s.risk / total_weight for s in signals)), 2)
    return signals, score


def evaluate(cfg: dict, pr: dict, files: list[dict], reviews: list[dict], threads: list[dict] | None,
             protected_paths: list[str] | None = None, permissions: dict[str, str] | None = None,
             recent: Recent | None = None, github_approvals_required: int = 0,
             unlisted_files: bool = False, uncounted: dict[str, str] | None = None) -> Result:
    """Score and judge a PR.

    threads: the PR's review threads, or None when they couldn't be read.
    permissions: repo permission (admin/write/read/none) of each login in human_reviewers().
    recent: the author's recently auto-merged PRs, counted towards size.
    github_approvals_required: approvals the base branch's rulesets require. GitHub enforces
    these itself; they're reported, and don't change whether this check passes.
    unlisted_files: GitHub may not have listed every changed file, so the PR gets the top tier.
    uncounted: people whose approval doesn't count, and why. Their change requests still block.
    """
    ai_reviewed, ai_reviewer, ai_open, ai_held_back = ai_review_state(cfg, pr, reviews, threads)
    head = (pr.get("head") or {}).get("sha")
    ai_outdated = not ai_reviews_of_head(cfg, pr, reviews) and any(
        r.get("commit_id") == head for r in _ai_reviews(cfg, reviews))
    signals, score = score_signals(cfg, files, ai_reviewed, ai_open, protected_paths, recent=recent)

    tier, raised_by = tier_for(cfg, files, score)
    if unlisted_files:
        tier, raised_by = cfg["tiers"][-1], []
    labels = {l.get("name") for l in pr.get("labels") or []}
    force_label = cfg["overrides"].get("force_review_label")
    forced = bool(force_label and force_label in labels and tier["approvals"] == 0)
    if forced:
        tier = next((t for t in cfg["tiers"] if t["approvals"] > 0), cfg["tiers"][-1])

    approved, blocking = human_reviews(cfg, pr, reviews, permissions or {})
    still_approved, _ = human_reviews(cfg, pr, [r for r in reviews if not r.get("before_retarget")], permissions or {})
    uncounted = {**{a: "it was given before the target branch changed, so approve again"
                    for a in approved if a not in still_approved}, **(uncounted or {})}
    approvers = [a for a in approved if a not in uncounted]
    needed = tier["approvals"]
    cap = cfg["approvals"].get("max_required")
    if cap is not None:
        needed = min(needed, cap)

    blockers = []
    if len(approvers) < needed:
        blockers.append(f"needs {needed - len(approvers)} more approval(s) ({len(approvers)} of {needed})"
                        + "".join(f"; {a}'s doesn't count: {why}" for a, why in uncounted.items()))
    if blocking:
        blockers.append("changes requested by " + ", ".join(blocking))
    ai_requirement = bool(tier.get("require_ai_review"))
    if ai_requirement and not approvers:   # a clean AI review of the latest commit, or one approval
        if ai_held_back:
            blockers.append("the AI reviewer didn't approve the latest commit (or one human approval)")
        elif not ai_reviewed:
            blockers.append("waiting for the AI review of the latest commit (or one human approval)")
        elif ai_open:
            blockers.append(f"{ai_open} open AI review thread(s) to resolve (or one human approval)")
    satisfied = not blockers

    author = (pr.get("user") or {}).get("login")
    if not tier.get("auto_merge"):
        eligible, reason = False, f"tier '{tier['name']}' needs a person to merge"
    elif pr.get("draft"):
        eligible, reason = False, "draft PR"
    elif author in (cfg["overrides"].get("never_auto_merge_authors") or []):
        eligible, reason = False, f"{author} is never auto-merged"
    elif not satisfied:
        eligible, reason = False, "requirements not met yet"
    elif cfg["mode"] != "enforce":
        eligible, reason = False, "advisory mode (would auto-merge in enforce mode)"
    else:
        eligible, reason = True, "eligible"

    return Result(score=score, tier=tier, signals=signals, approvals_needed=needed, approvers=approvers,
                  changes_requested_by=blocking, ai_reviewed=ai_reviewed, ai_reviewer=ai_reviewer,
                  ai_open_threads=ai_open, ai_requirement=ai_requirement, blockers=blockers,
                  satisfied=satisfied, auto_merge_eligible=eligible, auto_merge_reason=reason,
                  mode=cfg["mode"], forced_review=forced, raised_by=raised_by,
                  ai_threads_unknown=threads is None, ai_held_back=ai_held_back, ai_outdated=ai_outdated,
                  github_approvals_required=github_approvals_required,
                  github_approvals=len(approved) + (1 if ai_approved(cfg, reviews) else 0),
                  ai_approved=ai_approved(cfg, reviews),
                  unlisted_files=unlisted_files, uncounted=uncounted,
                  tips=[] if unlisted_files else lower_score_tips(
                      cfg, files, ai_reviewed, ai_open, protected_paths or [], score, recent=recent))


# ---------------------------------------------------------------- tips

@dataclass
class Tip:
    text: str
    new_score: float
    saving: float
    new_tier: str


def _risky_files(cfg: dict, files: list[dict], protected_paths: list[str]) -> list[dict]:
    """Files that set the tier floor, the critical score or (if neither) the blast radius score."""
    floor, floor_files = tier_floor(cfg, files)
    if floor is not None and cfg["tiers"].index(floor) > 0:
        return [f for f in files if f["filename"] in floor_files]
    for name in ("critical_files", "deploy_blast_radius"):
        settings = cfg["signals"][name]
        risk, top = _path_score(settings, files)
        if name == "critical_files" and cfg["overrides"].get("protect_config"):
            prot = [f["filename"] for f in files if any(n in protected_paths for n in file_names(f))]
            if prot:
                risk, top = 1.0, prot
        if risk > 0 and top:
            return [f for f in files if f["filename"] in top]
    return []


def lower_score_tips(cfg: dict, files: list[dict], ai_reviewed: bool, ai_open: int,
                     protected_paths: list[str], score: float, limit: int = 3,
                     min_saving: float = 1.0, recent: Recent | None = None) -> list[Tip]:
    """What would lower this PR's score most, each worked out by re-scoring."""
    tips: list[Tip] = []

    def add(text: str, new_score: float, kept: list[dict]) -> None:
        saving = round(score - new_score, 2)
        if saving >= min_saving:
            tips.append(Tip(text, new_score, saving, tier_for(cfg, kept, new_score)[0]["name"]))

    def rescore(subset: list[dict], **kw) -> float:
        kw = {"ai_reviewed": ai_reviewed, "ai_open": ai_open, **kw}
        return score_signals(cfg, subset, kw["ai_reviewed"], kw["ai_open"], protected_paths,
                             assume_tests=kw.get("assume_tests", False), recent=recent)[1]

    v = cfg["signals"]["validation"]
    code, covered, _ = code_with_tests(cfg, files)
    untested = [f["filename"] for f in code if f not in covered]
    if untested:
        add(f"Add or update tests for {_list_files(untested)}", rescore(files, assume_tests=True), files)

    if ai_open:
        add(f"Resolve the {ai_open} open AI review thread(s)", rescore(files, ai_reviewed=True, ai_open=0), files)
    elif not ai_reviewed:
        add("Get a clean AI review (e.g. request Copilot as a reviewer)",
            rescore(files, ai_reviewed=True, ai_open=0), files)

    risky = _risky_files(cfg, files, protected_paths)
    rest = [f for f in files if f not in risky]
    # Only worth splitting if the rest still changes code: splitting the code from its own
    # tests or docs just leaves a PR with nothing to review.
    if risky and any(f in code for f in rest):
        alone = rescore(risky)
        add(f"Move {_list_files([f['filename'] for f in risky])} into their own PR (that PR would score "
            f"{math.ceil(round(alone, 2))}, {tier_for(cfg, risky, alone)[0]['name']})", rescore(rest), rest)

    docs = [f for f in files if f not in risky and f not in code
            and not matches(f["filename"], v.get("test_paths"))]
    if docs and len(docs) < len(files):
        remaining = [f for f in files if f not in docs]
        add(f"Move the {len(docs)} docs/non-code file(s) into their own PR", rescore(remaining), remaining)

    size = cfg["signals"]["size"]
    signals, _ = score_signals(cfg, files, ai_reviewed, ai_open, protected_paths, recent=recent)
    recent_lines = _weighted_lines(size, recent.files)[0] if recent and recent.prs else 0
    if signals[0].risk > 0 and recent_lines < size["low_lines"]:
        text = f"Keep it under {size['low_lines']} lines changed (now {signals[0].measured})"
        if recent_lines:
            text = (f"Keep it under {size['low_lines']} lines changed, counting the author's recently "
                    f"auto-merged PRs (now {signals[0].measured})")
        add(text, round(score - signals[0].points, 2), files)

    tips.sort(key=lambda t: t.saving, reverse=True)
    return tips[:limit]
