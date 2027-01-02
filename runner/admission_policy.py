"""Pure admission policy shared by the review CLI and the queue service.

Importing this module reads no configuration, opens no files and runs no subprocesses.
Callers supply the trusted project configuration and fresh, head-bound source evidence.
"""
import json
import re
from datetime import datetime


SCOREBOARD_MARKER = "<!--tauceti-scoreboard-->"
# Apps cannot be members of the signers team. CI-run reviews post as tauceti-review-bot; the fleet
# posts a share of its reviews as tauceti-review-poster (TauCetiWorker review_app.py).
APP_SIGNERS = frozenset({"tauceti-review-bot[bot]", "tauceti-review-poster[bot]"})
# As a member of `signers`, counts every account's board. No login can be `*`.
ANYONE = "*"
# As a member of `signers`, `since:<epoch seconds>` counts every account's board last edited
# before that instant: the boards that stood when the signers rule began. No login has a colon.
SINCE = "since:"
META_RE = re.compile(r"<!--tauceti-meta:v1 (.*?)-->", re.S)
REBASE_MARKER_RE = re.compile(r"^<!--tauceti-rebase:v1 ([0-9a-f]{40})-->$", re.M)
STALLED_MARKER_RE = re.compile(r"^<!--tauceti-merge-stalled:v1 ([0-9a-f]{40})-->$", re.M)
TABLE_ROW_RE = re.compile(r"^\|[^|]*\|\s*\[?([a-z0-9-]+)\]?[^|]*\|\s*([^|]+?)\s*\|", re.M)
WORD_STATE = {"approved": "green", "changes requested": "blocking_request",
              "blocked": "blocking_block", "stale (re-run pending)": "stale",
              "not yet run": "absent", "error": "error"}

# Rubrics being phased in: for each repository, the number of the last PR opened before the rubric
# went live there, or None while it is not live. The rubric is run on, and required of, only PRs
# numbered above that, after the others. A PR opened earlier keeps the scoreboard it has. Were the
# rubric required of it, the missing row would hold the merge and nothing would add it: the worker
# counts a head as reviewed once every row its scoreboard has is complete. The table lives in this
# module so that the engine, the merge gate and the queue service read the same one.
#
# A repository is named as its review source names it: `owner/name` on GitHub, and the qualified
# key `forgejo:<origin>/<owner>/<name>` on Forgejo. Each forge numbers its own PRs, so a repository
# that lives on both has a cutoff on each.
#
# quality-pass checks the author's report of the checklist in the PR template, which only PRs
# opened after TauCetiProject/TauCeti#33936 carry. Set its cutoff ahead of the newest PR, so that
# the commit setting it reaches every reviewer and the queue service before a PR above it is
# reviewed.
PHASED_RUBRICS = {"quality-pass": {
    "TauCetiProject/TauCeti": 45000,
    "forgejo:https://git.taucetiproject.org/TauCetiProject/TauCeti": 300,
}}

# Clauses being phased in within a rubric that already runs on every PR: {rubric: {clause: cutoffs}},
# the cutoffs read as above. The engine tells the reviewer of a PR numbered above a clause's cutoff,
# in a runner-verified block after the rubric text, that the clause applies, and the rubric applies
# it only then, so a PR opened earlier is not asked for something its author could not have known
# of. The merge gate is unaffected: the rubric's row is required either way.
#
# roadmap-report (correctness): a PR that departs from its roadmap target because the roadmap's
# statement is wrong carries a roadmap report in its description. Tau Ceti's workers write the
# report since TauCetiProject/TauCetiWorker#1007 (merged 2026-12-04). The cutoffs are set ahead of
# the newest PR on each forge that day (GitHub #52980, Forgejo #11665), as for quality-pass.
#
# public-import (placement): an import the PR adds is `public` only when the file's public part
# (statements, signatures, `@[expose]`/`abbrev`/`instance` bodies) uses the module, since a
# plain import is not passed on and keeps downstream rebuilds small. The GitHub cutoff is set
# ahead of the newest PR on 2027-01-02 (#78543); Forgejo has none yet, so the clause does not
# apply there until one is set.
PHASED_CLAUSES = {"correctness": {"roadmap-report": {
    "TauCetiProject/TauCeti": 55000,
    "forgejo:https://git.taucetiproject.org/TauCetiProject/TauCeti": 13500,
}}, "placement": {"public-import": {
    "TauCetiProject/TauCeti": 80000,
}}}


def repository_key(repo):
    """One spelling for each repository: a bare `owner/name` is on GitHub, and case is ignored."""
    name = str(repo).strip().lower()
    return name if "://" in name else "github:https://github.com/" + name


def _after_cutoff(cutoffs, repo, pr):
    """Whether PR number `pr` of `repo` is above its cutoff in `cutoffs`; False while there is none
    for `repo`, or `pr` is not a number."""
    try:
        number = int(pr)
    except (TypeError, ValueError):
        return False
    repo = repository_key(repo)
    cutoff = {repository_key(name): after for name, after in cutoffs.items()}.get(repo)
    return cutoff is not None and number > cutoff


def with_phased_rubrics(rubrics, repo, pr):
    """`rubrics`, then each rubric being phased in that PR number `pr` of `repo` is judged against."""
    rubrics = list(rubrics)
    for rubric, cutoffs in PHASED_RUBRICS.items():
        if _after_cutoff(cutoffs, repo, pr) and rubric not in rubrics:
            rubrics.append(rubric)
    return rubrics


def phased_clauses(rubric, repo, pr):
    """The clauses of `rubric` being phased in that apply to PR number `pr` of `repo`, sorted."""
    return sorted(clause for clause, cutoffs in PHASED_CLAUSES.get(rubric, {}).items()
                  if _after_cutoff(cutoffs, repo, pr))


def rebase_request_heads(comments, *, stalled=False):
    """Existing trusted, head-bound recovery holds, shared by sweep and service intake.

    These are recovery instructions with their own fixed authors, independent of the scoreboard
    signers. Accept the sweep's compact comment shape or raw REST issue comments.
    """
    marker = STALLED_MARKER_RE if stalled else REBASE_MARKER_RE
    return {head for c in comments
            if (c.get("author") or (c.get("user") or {}).get("login"))
               in {"tauceti-review-bot[bot]", "tau-ceti-bors[bot]"}
            and (c.get("body") or "").startswith("Merge-queue recovery for head `")
            for head in marker.findall(c.get("body") or "")}

def default_allow_files(lean_root):
    # The bibliography is read only by the pages build. TauCeti's trusted scope guard
    # allows it too; both gates must agree. Lakefiles are deliberately excluded.
    return [lean_root.replace(".", "/") + ".lean", "lake-manifest.json", "lean-toolchain",
            "docbuild/docs/references.bib"]


def decide_merge(states, candidates, all_green, paths, head, prefix, allow, bump_guard, ci_build,
                 scope="", self_tested=False):
    """The single auto-merge rule, shared by the post-review path and the no-dispatch merge mode.

    Require a head commit and either green CI or trusted local tests. Trusted local tests replace
    the build only for paths under `prefix` plus the two Lake pins, and a pin change also needs a
    green bump-guard; lakefiles and other root files always need the build. The merge path is
    self-sufficient on comment events. Every
    blocking rubric is green on it (fresh, not stale), and every changed path is under `prefix` or an
    allowed root file (`allow`), and ordinary CI's trusted scope status is green unless inline local-test eligibility established the scope. A PR touching either Lake
    pin additionally requires the bump-guard check to be green (a CI-validated forward-only bump).
    Returns (merge_ok, reason)."""
    allow = set(allow or [])
    # Lake pins may auto-merge only as a CI-validated forward bump. Lakefiles are never allowed.
    pin_files = {"lake-manifest.json", "lean-toolchain"}
    touches_pin = bool(paths & pin_files)
    code_only = bool(paths) and all(
        p.startswith(prefix) or p in allow for p in paths)
    if not head:
        return False, "no head_sha; refusing to merge"
    # A self-tested Mathlib bump is admitted only with the trusted bump-guard validation.
    trusted_local = (self_tested and bool(paths)
                     and all(p.startswith(prefix) or p in pin_files for p in paths)
                     and (not touches_pin or (bump_guard or "").upper() == "SUCCESS"))
    if (ci_build or "").lower() != "success" and not trusted_local:
        return False, f"build is not green on HEAD (={ci_build or 'missing'}); refusing to merge"
    if not all_green:
        return False, f"not all rubrics green on HEAD: {[r for r in candidates if states[r] != 'green']}"
    if not trusted_local and (scope or "").upper() != "SUCCESS":
        return False, (f"trusted CI scope status is not green on HEAD (={scope or 'missing'}); "
                       f"refusing to merge")
    if not code_only:
        return False, (f"PR touches paths outside {prefix} "
                       f"(allowed extras: {sorted(allow)}); needs human merge")
    if touches_pin and (bump_guard or "").upper() != "SUCCESS":
        return False, (f"PR changes a Lake pin but bump-guard is not green "
                       f"(={bump_guard or 'missing'}); needs human merge")
    return True, f"all rubrics green on {head[:7]}; {prefix}+root only"

def parse_meta(body):
    m = META_RE.findall(body or "")
    if not m:
        return None
    try:
        d = json.loads(m[-1].strip())
        return d if isinstance(d, dict) else None
    except json.JSONDecodeError:
        return None

def states_from_table(body, rubrics):
    """Fallback for comments whose meta predates `states`: derive per-rubric state from the table."""
    out = {}
    for rubric, word in TABLE_ROW_RE.findall(body or ""):
        w = word.strip().lower()
        if rubric in rubrics and w in WORD_STATE:
            out[rubric] = WORD_STATE[w]
    return out

def comment_author(comment):
    """The posting login, lowercased, from the sweep's compact shape or a raw REST comment."""
    login = comment.get("author") or (comment.get("user") or {}).get("login") or ""
    return login.lower() if isinstance(login, str) else ""


def signer_set(signers):
    """`signers` as lowercased logins; None when it names nobody, which every gate refuses."""
    if signers is None or isinstance(signers, str):
        return None
    out = frozenset(s.lower() for s in signers if isinstance(s, str) and s)
    return out or None


def instant(text):
    """Epoch seconds of an ISO-8601 timestamp that names its offset; None for anything else."""
    try:
        at = datetime.fromisoformat(text.strip().replace("Z", "+00:00").replace("z", "+00:00"))
    except (AttributeError, ValueError):
        return None
    return at.timestamp() if at.tzinfo is not None else None


def signed(comment, signers):
    """Does `signers`, a signer_set, count this comment's board?

    A signer's board counts. Under a `since:` entry so does any board whose `updated_at` is
    before that instant: the forge moves that clock on every edit, so such a board reads as it
    did before the rule began, and it still binds only the head and merge base it names. A
    comment without a readable `updated_at` is not one of them."""
    if ANYONE in signers or comment_author(comment) in signers:
        return True
    starts = [int(s[len(SINCE):]) for s in signers if s.startswith(SINCE) and s[len(SINCE):].isdigit()]
    if not starts:
        return False
    edited = instant(comment.get("updated_at"))
    return edited is not None and edited < max(starts)


def current_scoreboards(comments, head_sha, signers):
    """Valid scoreboard comments for this exact head that `signers` counts (see signers.py).
    A board from anyone else is ignored, so it can neither approve nor supersede a signed one."""
    signers = signer_set(signers)
    if signers is None:
        return []
    out = []
    for comment in comments:
        body = comment.get("body") or ""
        if SCOREBOARD_MARKER not in body:
            continue
        if not signed(comment, signers):
            continue
        meta = parse_meta(body)
        if meta and meta.get("head_sha") == head_sha:
            out.append((comment, meta))
    return out

def comment_id(comment):
    """A comment's numeric id, or -1 when it has none; booleans and padded strings are not ids."""
    value = comment.get("id")
    text = str(value) if isinstance(value, (int, str)) and not isinstance(value, bool) else ""
    return int(text) if re.fullmatch(r"[0-9]+", text) else -1

def latest_current_scoreboard(comments, head_sha, signers):
    """The newest completed scoreboard for this exact head.

    Review init posts an in-progress scoreboard before running models. Ignore those while any
    completed scoreboard exists: starting a second review must not temporarily replace a green
    completed verdict with an empty in-progress one. If init is the only current-head scoreboard,
    retain it and fail closed from its states. Order by update timestamp, then by the larger comment
    id, as the worker's reader (TauCetiTools `survey_facts.scoreboard_order`) does, so that two
    scoreboards edited in the same second resolve the same way whatever order a source returns
    them in. Input position is the last tie-break, for comments without a numeric id.
    """
    boards = current_scoreboards(comments, head_sha, signers)
    if not boards:
        return None
    completed = [b for b in boards if b[1].get("mode") != "init"]
    candidates = completed or boards

    def order(item):
        index, (comment, meta) = item
        timestamp = (comment.get("updated_at") or comment.get("created_at")
                     or meta.get("ts") or "")
        return timestamp, comment_id(comment), index

    return max(enumerate(candidates), key=order)[1]

def load_comments(text):
    """Parse a comments file that is either a single JSON array or JSONL (one comment object per line
    — what `gh api --paginate --jq '.[]|...'` emits across pages, so all comments are seen, not just
    page 1). Distinguish by the leading bracket: a single JSONL line is itself valid JSON (a dict), so
    a plain json.loads would silently drop it."""
    if text.lstrip()[:1] == "[":
        try:
            data = json.loads(text)
            return data if isinstance(data, list) else []
        except json.JSONDecodeError:
            return []
    out = []
    for line in text.splitlines():
        line = line.strip()
        if line:
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return out

def decide_from_comments(comments, head_sha, required, paths, ci_build, bump_guard, *,
                         merge_path_prefix, merge_allow_file, table_rubrics, signers, scope="",
                         now=None, merge_base_sha="", self_tested=False):
    """The gate shared by merge-only and the sweep.

    Only scoreboards posted by `signers` (lowercased logins, see signers.py) are read; with no
    signers every PR is refused.

    A verdict is bound to the diff it judged, which `head_sha` alone does not pin: retargeting the
    PR or rewriting the base branch changes the diff under the same head. The diff is fully
    determined by (merge base, head), and every scoreboard records the merge base it reviewed
    against (`merge_base_sha`, from the same compare API the merge job asks), so the newest
    completed scoreboard counts only if that equals `merge_base_sha`, the merge base now. It is
    stable while the base branch merely advances. A scoreboard without it, or an unknown current
    merge base, fails closed. `paths` are the PR's changed paths, machine-read
    (runner/pr_diff.py), never parsed from the patch text.

    `review_safe` is intentionally separate from `merge`: the reconciler should dequeue a PR when
    its review state becomes unsafe, but should leave a human-queued PR alone when only the automatic
    path/build policy refuses it. Returns {"review_safe", "merge", "reason", "head_sha"}.
    """
    allow = merge_allow_file
    if not required:
        return {"review_safe": False, "merge": False,
                "reason": "no rubric set; refusing to merge", "head_sha": head_sha}
    if signer_set(signers) is None:
        return {"review_safe": False, "merge": False,
                "reason": "no scoreboard signers configured; refusing", "head_sha": head_sha}
    latest = latest_current_scoreboard(comments, head_sha, signers)
    if latest is None:
        unsigned = len(current_scoreboards(comments, head_sha, {ANYONE}))
        return {"review_safe": False, "merge": False,
                "reason": (f"no scoreboard from a signer for the current head ({unsigned} from other "
                           "accounts ignored); refusing" if unsigned
                           else "no scoreboard comment for the current head; refusing"),
                "head_sha": head_sha}
    board, meta = latest
    if meta.get("mode") == "init":
        # Posted before any model ran this round; whatever states it renders, no verdict for this
        # head has been completed. Fail closed regardless of the states.
        return {"review_safe": False, "merge": False,
                "reason": "no completed scoreboard for the current head yet; waiting",
                "head_sha": head_sha}
    if not merge_base_sha or meta.get("merge_base_sha") != merge_base_sha:
        return {"review_safe": False, "merge": False,
                "reason": (f"the newest completed scoreboard reviewed the diff from merge base "
                           f"{(meta.get('merge_base_sha') or 'unrecorded')[:12]}, but the merge "
                           f"base is now {(merge_base_sha or 'unknown')[:12]}; refusing"),
                "head_sha": head_sha}
    raw = meta.get("states")
    if not isinstance(raw, dict) or not raw:
        # The CLI historically filters legacy tables by configured rubrics, which can
        # differ from its explicit --rubrics selection. Preserve that distinction.
        raw = states_from_table(board.get("body"), table_rubrics)
    states = {r: (raw.get(r) or "absent") for r in required}
    if not all(states[r] == "green" for r in required):
        return {"review_safe": False, "merge": False,
                "reason": "the newest completed scoreboard for the current head is not all-green; "
                          "refusing",
                "head_sha": head_sha}
    states = {r: "green" for r in required}
    candidates = sorted(required)
    merge_ok, reason = decide_merge(states, candidates, True, set(paths), head_sha,
                                    merge_path_prefix, allow, bump_guard, ci_build, scope, self_tested)
    out = {"review_safe": True, "merge": merge_ok, "reason": reason, "head_sha": head_sha}
    if self_tested and merge_ok and (ci_build or "").lower() != "success":
        out["self_tested"] = True
    return out
