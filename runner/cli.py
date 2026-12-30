#!/usr/bin/env python3
"""`tauceti-review` — run the Tau Ceti AI review on a PR with your own subscription.

This is the user-facing front end to the same review engine CI runs (`runner/review.py` +
`runner/post.py`). Where CI bills the Anthropic / OpenAI APIs, this drives the locally
logged-in `claude` and `codex` CLIs, so the inference runs on *your* subscription at no
metered cost. You stay the trusted party: it reviews read-only, posts under your own GitHub
identity, and defaults to a dry run that prints the verdicts without touching the PR.

    tauceti-review 42                 # review PR #42, print the verdicts (no posting)
    tauceti-review 42 --post          # also post the scoreboard + threads as you
    tauceti-review 42 --rubrics scope,correctness,reuse --no-mathlib

It assembles the same reviewer workspace CI does — the PR source at its head, the roadmap, and
(unless --no-mathlib) the pinned Mathlib source for grep — then invokes the engine in
`--auth subscription` mode. The rubrics and engine come from a checkout of THIS repo
(TauCetiReview): the one you ran from if it is a checkout, else a cached shallow clone, so the
rubrics always match the engine.

Prerequisites on PATH and logged in: `git`, `gh` (`gh auth login`), `claude` (Claude
subscription) and/or `codex` (ChatGPT subscription). Each rubric is judged by whichever of the
two you have available.
"""
import argparse
import atexit
import contextlib
import datetime
import errno
import hashlib
import ipaddress
import json
import os
import pathlib
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import urllib.parse
import uuid

from tauceti_tools.forge import GITHUB, ForgeError, RepositoryRef
from tauceti_tools.review_source import GitHubReviewSource, source_for

try:
    from . import pr_diff as repository_diff
    from . import quality_pass_comments, source_cache, source_tree, publication, target_coverage
    from . import signers as scoreboard_signers
    from .admission_policy import ANYONE, comment_id, signed, with_phased_rubrics
except ImportError:
    import pr_diff as repository_diff
    import quality_pass_comments, source_cache, source_tree, publication, target_coverage
    import signers as scoreboard_signers
    from admission_policy import ANYONE, comment_id, signed, with_phased_rubrics

# review.py's abort status when the provider itself is unusable. Duplicated rather than imported:
# this CLI drives the engine as a subprocess and never imports it (the engine's modules use flat
# sibling imports and only resolve with runner/ on sys.path, which an installed `runner.cli` has no
# reason to arrange). tests/test_provider_down.py pins the two definitions together.
if os.environ.get("TAUCETI_CONF") or any(arg == "--conf" or arg.startswith("--conf=") for arg in sys.argv[1:]):
    from tauceti_tools.review_project import bootstrap
    bootstrap()

PROVIDER_DOWN_EXIT = 3
# review.py's status for a round it withheld because the reviewer crashed on rubrics whose verdicts
# would have decided the scoreboard. Same duplication, pinned by tests/test_crash_withhold.py.
REVIEWER_CRASHED_EXIT = 4
COORDINATED_ELSEWHERE_EXIT = 81
HEAD_CHANGED_EXIT = 82
CI_NOT_READY_EXIT = 88
PREPARATION_WAIT_EXIT = repository_diff.PREPARATION_WAIT_EXIT

REVIEW_REPO = os.environ.get("TAUCETI_REVIEW_REPO", "TauCetiProject/TauCetiReview")
DEFAULT_CODE_REPO = os.environ.get("TAUCETI_REPO", "TauCetiProject/TauCeti")
DEFAULT_ROADMAP_REPO = os.environ.get("TAUCETI_ROADMAP_REPO", "TauCetiProject/TauCetiRoadmap")
CACHE_DIR = pathlib.Path(
    os.environ.get("XDG_CACHE_HOME", os.path.expanduser("~/.cache"))) / "tauceti-review"

# Git leases coordinate one review per repository/PR/head, regardless of model.
COORD_TTL = int(os.environ.get("TAUCETI_REVIEW_CLAIM_TTL", "1800"))


def die(msg):
    print(f"tauceti-review: {msg}", file=sys.stderr)
    sys.exit(1)


def run(cmd, capture=False, quiet=False, allow_fail=False, preparation=False, **kw):
    """Run a command; die on failure unless allow_fail. capture=True returns stdout/stderr."""
    if not quiet:
        print(f"$ {' '.join(cmd)}", file=sys.stderr)
    if preparation and cmd[0] == 'git':
        # Shared GitHub context repositories are independent of the PR's forge.
        # Use the same bounded transport/descendant cleanup as the PR inputs.
        from tauceti_tools.forge import GITHUB
        from tauceti_tools.git_credentials import scoped_git_environment

        token = os.environ.get('GH_TOKEN') or os.environ.get('GITHUB_TOKEN')
        env = scoped_git_environment(GITHUB, token) if token else repository_diff._git_env()
        output = repository_diff._git(os.getcwd(), cmd[1:], env, repository_diff.FETCH_TIMEOUT)
        return subprocess.CompletedProcess(cmd, 0, stdout=output.decode('utf-8', 'replace'), stderr='')
    r = subprocess.run(cmd, text=True, capture_output=capture, **kw)
    if r.returncode != 0 and not allow_fail:
        if capture:
            sys.stderr.write(r.stderr or "")
        die(f"command failed ({r.returncode}): {' '.join(cmd)}")
    return r


def need(tool, hint):
    if not shutil.which(tool):
        die(f"`{tool}` not found on PATH. {hint}")


def stage_tree(src, dst, *, ignore_extra=()):
    """Stage a pre-staged input tree (roadmap / Mathlib) into the workspace: read-only files (the host's
    immutable snapshots) are hard-linked, others copied (runner/source_tree.py). symlinks=True so a symlink
    in the staged tree is copied AS a symlink, never dereferenced — a malicious/stray link can't pull
    host files into the reviewer workspace (and transcripts). Skip .git and heavy non-source dirs so a
    plain dev checkout doesn't blow disk/time. Fail loudly instead of tracebacking."""
    src_p, dst_p = pathlib.Path(src).resolve(), pathlib.Path(dst).resolve()
    if not src_p.is_dir():
        die(f"--*-dir source is not a directory: {src}")
    if src_p == dst_p or dst_p.is_relative_to(src_p) or src_p.is_relative_to(dst_p):
        die(f"staged source/dest overlap: {src_p} vs {dst_p}")
    try:
        source_tree.copy_tree(src_p, dst_p, ignore_extra=ignore_extra)
    except (OSError, shutil.Error) as e:
        die(f"failed to stage {src_p} -> {dst_p}: {e}")


def prepare_mathlib_source(manifest, destination, cache_dir):
    # Local review uses the fetched exact PR head; CI separately pins from the base
    # repository rather than trusting an attacker-controlled PR manifest.
    # Keep the existing standard Mathlib URL.
    # Explicit --mathlib-dir and --no-mathlib are handled before this helper.
    rev = ""
    if manifest.is_file():
        for pkg in json.loads(manifest.read_text()).get("packages", []):
            if pkg.get("name") == "mathlib":
                rev = pkg.get("rev", "")
    if not rev:
        print("note: no mathlib rev in lake-manifest.json; skipping Mathlib source.", file=sys.stderr)
        return False
    existed = destination.exists()
    borrowing = (contextlib.nullcontext(None) if existed
                 else source_cache.borrowed(cache_dir, rev))
    with borrowing as cached:
        if cached is not None:
            try:
                source_tree.copy_tree(cached, destination)
            except OSError as error:
                print(f"tauceti-review: cached source copy unavailable: {error}; fetching privately", file=sys.stderr)
                try:
                    if destination.exists():
                        shutil.rmtree(destination)
                except OSError as cleanup_error:
                    raise repository_diff.PreparationUnavailable(
                        f"could not remove incomplete Mathlib input: {cleanup_error}") from cleanup_error
                cached = None
    if cached is None:
        run(["git", "init", "-q", str(destination)], quiet=True, preparation=True)
        run(["git", "-C", str(destination), "remote", "add", "origin", source_cache.URL], quiet=True, preparation=True)
        print(f"fetching Mathlib source @ {rev[:12]} (for reuse/grep)…", file=sys.stderr)
        run(["git", "-C", str(destination), "fetch", "-q", "--depth", "1", "origin", rev], quiet=True, preparation=True)
        run(["git", "-C", str(destination), "checkout", "-q", "FETCH_HEAD"], quiet=True, preparation=True)
    if cached is None and not existed:
        source_cache.publish(cache_dir, rev, destination)
    return True


def resolve_repo_dir(explicit):
    """Locate a TauCetiReview checkout providing rubrics/ and runner/ — engine and rubrics
    together, so they never drift. Order: --repo-dir, $TAUCETI_REVIEW_DIR, this source tree if it
    is a checkout, else a cached shallow clone refreshed each run."""
    def ok(p):
        p = pathlib.Path(p)
        return (p / "rubrics").is_dir() and (p / "runner" / "review.py").is_file()

    for cand in (explicit, os.environ.get("TAUCETI_REVIEW_DIR"),
                 pathlib.Path(__file__).resolve().parent.parent):
        if cand and ok(cand):
            return pathlib.Path(cand).resolve()

    clone = CACHE_DIR / "TauCetiReview"
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    if (clone / ".git").is_dir():
        run(["git", "-C", str(clone), "fetch", "-q", "--depth", "1", "origin", "main"], quiet=True)
        run(["git", "-C", str(clone), "reset", "-q", "--hard", "origin/main"], quiet=True)
    else:
        run(["git", "clone", "-q", "--depth", "1",
             f"https://github.com/{REVIEW_REPO}", str(clone)])
    if not ok(clone):
        die(f"cached clone at {clone} is missing rubrics/ or runner/review.py")
    return clone


def engine_at(sha):
    """A cached checkout of TauCetiReview pinned at `sha` — rubrics AND engine together, so a
    shadow arm reruns exactly the code+rubrics of that commit, not main's engine on old rubrics."""
    dst = CACHE_DIR / "engines" / sha[:12]
    if not (dst / "rubrics").is_dir():
        dst.mkdir(parents=True, exist_ok=True)
        run(["git", "init", "-q", str(dst)], quiet=True)
        run(["git", "-C", str(dst), "remote", "add", "origin",
             f"https://github.com/{REVIEW_REPO}"], quiet=True, allow_fail=True)
        run(["git", "-C", str(dst), "fetch", "-q", "--depth", "1", "origin", sha])
        run(["git", "-C", str(dst), "checkout", "-q", sha])
    if not ((dst / "rubrics").is_dir() and (dst / "runner" / "review.py").is_file()):
        die(f"checkout of {REVIEW_REPO}@{sha[:12]} is missing rubrics/ or runner/review.py")
    return dst


_sources = {}


def review_source(repo):
    # A CLI invocation owns one source binding; standalone tests/embedders can
    # change bindings without borrowing the previous credential's cached client.
    key = (repo, os.environ.get("TAUCETI_SOURCE_BINDING"), os.environ.get("TAUCETI_FORGEJO_TOKEN_FILE"),
           os.environ.get("TAUCETI_FORGEJO_USER_ID"))
    if key not in _sources:
        _sources[key] = source_for(repo)
    return _sources[key]


def gh_json(repo, pr, fields):
    try:
        return review_source(repo).projection(int(pr), fields.split(","))
    except (ForgeError, OSError, subprocess.TimeoutExpired) as error:
        raise repository_diff.PreparationUnavailable(f"PR metadata unavailable ({type(error).__name__})") from error


def quality_pass_applies(a):
    """Whether this review may run `quality-pass` on a GitHub PR: the rubric is asked for, or the
    review policy phases it in for this PR. Only then are the author's comments read for it."""
    asked = [r.strip() for r in (a.rubrics or "").split(",") if r.strip()]
    wanted = (quality_pass_comments.RUBRIC in asked if asked
              else quality_pass_comments.RUBRIC in with_phased_rubrics(
                  json.loads(os.environ.get("TAUCETI_RUBRICS", "[]") or "[]"), a.repo, a.pr))
    return wanted and isinstance(review_source(a.repo), GitHubReviewSource) and bool(
        re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", str(a.repo)))


def write_quality_pass_comments(repo, pr, pr_desc_file):
    """Write the quality-pass reports posted in the PR's comments beside `pr_desc_file`
    (runner/quality_pass_comments.py). A failed fetch is a preparation failure, as for the PR
    metadata: without the comments, a PR whose report is in one would be judged to have none."""
    try:
        edited, found = quality_pass_comments.fetch_github(repo, int(pr))
    except (RuntimeError, ValueError, TypeError, OSError, subprocess.TimeoutExpired) as error:
        raise repository_diff.PreparationUnavailable(
            f"PR comments unavailable ({type(error).__name__})") from error
    quality_pass_comments.write(quality_pass_comments.beside(pr_desc_file), edited, found)
    if found:
        print(f"quality-pass: {len(found)} report(s) found in the PR's comments", file=sys.stderr)


def roadmap_git(directory):
    """git in a roadmap clone, through the preparation transport; stdout as text."""
    return lambda *args: run(["git", "-C", str(directory), *args], quiet=True, preparation=True).stdout


def staged_main(staged, repo):
    """The ref of the canonical roadmap's main in a staged roadmap checkout: `main` of a remote
    every URL of which names `repo` on GitHub (`RepositoryRef.matches_remote`), as last fetched;
    None when the checkout has none."""
    git = roadmap_git(staged)
    try:
        canonical = RepositoryRef(GITHUB, repo)
        names = git("remote").split()
    except (ValueError, RuntimeError, OSError):
        return None
    for name in names:
        try:
            # get-url applies `insteadOf`, so this is the URL a fetch used. An SSH host alias can
            # name any server, so it does not identify the canonical repository.
            urls = git("remote", "get-url", "--all", name).splitlines()
        except (RuntimeError, OSError):
            continue
        if not urls or not all(canonical.matches_remote(url) for url in urls):
            continue
        ref = f"refs/remotes/{name}/main"
        try:
            git("rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
            return ref
        except (RuntimeError, OSError):
            continue
    return None


def roadmap_mains(a, tmp):
    """Where target_coverage.prepare reads the roadmap's main, best first: the main a staged Git
    checkout last fetched from the canonical roadmap, then a commits-only clone of the canonical
    roadmap's default branch, cloned only when a marker's commit is not in the former."""
    staged = pathlib.Path(a.roadmap_dir).resolve() if a.roadmap_dir else None
    ref = staged_main(staged, a.roadmap_repo) if staged and (staged / ".git").exists() else None
    if ref:
        yield roadmap_git(staged), ref, False
    clone = pathlib.Path(tmp) / "roadmap"
    try:
        run(["git", "clone", "-q", "--filter=tree:0", "--no-checkout", "--single-branch",
             f"https://github.com/{a.roadmap_repo}", str(clone)], preparation=True)
    except (RuntimeError, OSError) as error:
        print(f"target coverage: roadmap history unavailable ({type(error).__name__})",
              file=sys.stderr)
    yield roadmap_git(clone), "HEAD", True


def prepare_target_sections(body, a, work, author=None):
    """For a description with a full target marker, write each marker's roadmap files at its commit
    into the workspace and their index beside the PR description (runner/target_coverage.py). A
    commit counts as on the roadmap's main only by the canonical roadmap's main (`roadmap_mains`),
    never by what a staged checkout has at HEAD. Nothing here fails the review: what cannot be read
    is recorded as not compared, with the reason."""
    if not target_coverage.full_markers(body):
        return
    with tempfile.TemporaryDirectory(prefix="tauceti-roadmap-history-") as tmp:
        index = target_coverage.prepare(body, roadmap_mains(a, tmp), work, work, author)
    for line in target_coverage.summary(index):
        print(line, file=sys.stderr)

def _ci_build_node(node):
    """(state, raw, completed_at, identity) for one `build` status/check node.

    GitHub exposes two disjoint vocabularies here: a StatusContext carries `state`, a CheckRun
    carries `status`/`conclusion`. Read each through its own fields (the same split review.yml
    and sweep.status_states use). A `gh` that omits `__typename` falls back to the field shape;
    the two node types carry disjoint keys, so that stays unambiguous. Only "success" authorizes
    a review; every other reported value keeps a named state instead of collapsing to "missing",
    so the refusal can say what it actually saw. `completed_at`/`identity` are best effort:
    CheckRuns carry `completedAt`/`detailsUrl`, StatusContexts often only a creation time.
    """
    if not isinstance(node, dict):
        return "indeterminate", "malformed status entry", None, None

    def classify(raw, mapping):
        return mapping.get(raw, "indeterminate")

    kind = node.get("__typename")
    if kind == "StatusContext":
        raw = str(node.get("state") or "").strip().lower()
        state = classify(raw, {"success": "success", "pending": "pending", "expected": "pending",
                               "failure": "failed", "error": "failed"})
        completed = (node.get("updatedAt") or node.get("completedAt")
                     or node.get("startedAt") or node.get("createdAt"))
        identity = node.get("targetUrl") or node.get("id")
    elif kind == "CheckRun":
        status = str(node.get("status") or "").strip().lower()
        conclusion = str(node.get("conclusion") or "").strip().lower()
        if not conclusion and status not in ("", "completed"):
            raw, state = status, "pending"
        else:
            raw = conclusion
            state = classify(raw, {"success": "success", "failure": "failed",
                                   "timed_out": "failed", "action_required": "failed",
                                   "startup_failure": "failed", "cancelled": "cancelled",
                                   "canceled": "cancelled", "neutral": "indeterminate",
                                   "skipped": "indeterminate", "stale": "indeterminate"})
        completed = node.get("completedAt") or node.get("updatedAt")
        identity = node.get("detailsUrl") or node.get("id")
    else:
        raw = str(node.get("conclusion") or node.get("state") or "").strip().lower()
        state = classify(raw, {"success": "success", "pending": "pending", "expected": "pending",
                               "queued": "pending", "in_progress": "pending", "waiting": "pending",
                               "requested": "pending", "failure": "failed", "error": "failed",
                               "timed_out": "failed", "action_required": "failed",
                               "startup_failure": "failed", "cancelled": "cancelled",
                               "canceled": "cancelled", "neutral": "indeterminate",
                               "skipped": "indeterminate", "stale": "indeterminate"})
        completed = (node.get("completedAt") or node.get("updatedAt")
                     or node.get("startedAt") or node.get("createdAt"))
        identity = (node.get("targetUrl") or node.get("detailsUrl") or node.get("id"))
    # Metadata/contexts are JSON; environment variables and the meta block need strings.
    return state, raw, (str(completed) if completed else None), (str(identity) if identity else None)


def ci_build_result(meta, head):
    """The authoritative `build` check's verdict on exactly `head`.

    Returns {"ok", "state", "detail", "completed_at", "identity"}. `state` is a closed
    vocabulary — success, pending, failed, cancelled, missing, indeterminate, head-mismatch —
    so callers can explain a refusal instead of treating every non-green as "missing". A head
    other than the reviewed one is never trusted, and a head with no `build` entry is missing
    rather than assumed green (a self-tested PR skips the PR-level build).
    """
    if not isinstance(meta, dict):
        return {"ok": False, "state": "indeterminate",
                "detail": "CI metadata is not an object", "completed_at": None, "identity": None}
    actual = meta.get("headRefOid")
    if actual != head:
        return {"ok": False, "state": "head-mismatch",
                "detail": (f"the CI result is for {str(actual or 'an unknown commit')[:12]}, "
                           f"not the reviewed head {head[:12]}"),
                "completed_at": None, "identity": None}
    if "statusCheckRollup" not in meta or meta.get("statusCheckRollup") is None:
        return {"ok": False, "state": "missing",
                "detail": "no status checks are attached to the reviewed head",
                "completed_at": None, "identity": None}
    rollup = meta["statusCheckRollup"]
    if not isinstance(rollup, list):
        return {"ok": False, "state": "indeterminate",
                "detail": "the status check rollup is malformed",
                "completed_at": None, "identity": None}
    nodes = []
    for node in rollup:
        if not isinstance(node, dict):
            return {"ok": False, "state": "indeterminate",
                    "detail": "the status check rollup contains a malformed entry",
                    "completed_at": None, "identity": None}
        kind = node.get("__typename")
        if kind == "StatusContext":
            if node.get("context") != "build":
                continue
        elif kind == "CheckRun":
            if node.get("name") != "build":
                continue
        elif (node.get("name") or node.get("context")) != "build":
            continue
        nodes.append(_ci_build_node(node))
    if not nodes:
        return {"ok": False, "state": "missing",
                "detail": "no authoritative `build` check is attached to the reviewed head",
                "completed_at": None, "identity": None}
    bad = [node for node in nodes if node[0] != "success"]
    if bad:
        state = next(candidate for candidate in ("failed", "cancelled", "pending", "indeterminate")
                     if any(node[0] == candidate for node in bad))
        seen = ", ".join(f"{node[1] or 'unknown'} ({node[0]})" for node in bad)
        last = bad[-1]
        return {"ok": False, "state": state,
                "detail": f"the authoritative `build` check is {seen}",
                "completed_at": last[2], "identity": last[3]}
    completed_at = next((node[2] for node in reversed(nodes) if node[2]), None)
    identity = next((node[3] for node in reversed(nodes) if node[3]), None)
    return {"ok": True, "state": "success",
            "detail": "the authoritative `build` check is green",
            "completed_at": completed_at, "identity": identity}


def ci_build_status(meta, head):
    """The old string interface: "success" only when `ci_build_result` authorizes it.

    Kept for the prompt-context lookup on dry runs and shadow arms, where a blank status means
    "say nothing" rather than "refuse". The --post gate uses `ci_build_result` directly.
    """
    return "success" if ci_build_result(meta, head)["ok"] else ""


def ci_execution_metadata(source, number):
    """The reviewed head and its status-check rollup from the review source.

    Both transports expose `projection` with these fields. The shared GitHub review source's
    `execution_metadata` delegates to that projection, but the Forgejo source currently returns
    an empty rollup from `execution_metadata`; its projection reads the commit statuses for the
    actual head. Read the projection directly so exact-head admission sees Forgejo's build.
    """
    return source.projection(int(number), ["headRefOid", "statusCheckRollup"])


class ExactHeadCINotGreen(Exception):
    """The PR's exact head has no verified green authoritative build."""

    def __init__(self, state, detail):
        super().__init__(detail)
        self.state = state
        self.detail = detail


def verify_exact_head_ci(repo, pr, head):
    """Verify the exact head's authoritative build, recording its identity and times.

    Fail closed: a transport error is not "no CI", it is a refusal. This is the --post
    precondition, so callers run it before coordination, workspace preparation, reviewer
    dispatch, or any GitHub write. The returned record rides in the review context and the
    engine's environment, so a review's start can be shown to follow the verified build.
    """
    try:
        meta = ci_execution_metadata(review_source(repo), pr)
    except Exception as error:
        raise ExactHeadCINotGreen(
            "unavailable",
            f"could not read CI status ({type(error).__name__}: {error})") from error
    result = ci_build_result(meta, head)
    if not result["ok"]:
        raise ExactHeadCINotGreen(result["state"], result["detail"])
    return {"head_sha": head, "state": "success",
            "verified_at": datetime.datetime.now(datetime.timezone.utc).strftime(
                "%Y-%m-%dT%H:%M:%SZ"),
            "completed_at": result["completed_at"], "identity": result["identity"]}


def pr_ref_oids(repo, pr):
    """Exact head/base identities from the selected source's native metadata."""
    try:
        data = review_source(repo).pull(int(pr))
        return data["head"]["sha"], data["base"]["sha"]
    except (ForgeError, OSError, subprocess.TimeoutExpired) as error:
        raise repository_diff.PreparationUnavailable(f"PR metadata unavailable ({type(error).__name__})") from error


def merge_base_sha(repo, base, head, number=None):
    if not (base and head):
        return ""
    try:
        return review_source(repo).merge_base(number, base, head)
    except (ForgeError, OSError, subprocess.TimeoutExpired) as error:
        raise repository_diff.PreparationUnavailable(f"PR comparison unavailable ({type(error).__name__})") from error


def head_repository_url(source, number, head):
    """The clone URL of a PR's head repository on the same forge, when it is not the base.

    A fork PR's head is in the base repository only through `refs/pull/N/head`, which Forgejo
    writes when the fork branch is pushed and can lack (a restored repository lost them for fork
    PRs). The fork branch still reaches the head and, as its ancestor, the merge base. None when
    the PR has moved, has no separate head repository, or names one this forge cannot hold."""
    if number is None:
        return None
    try:
        row = source.pull(int(number))
    except (ForgeError, OSError, subprocess.TimeoutExpired) as error:
        raise repository_diff.PreparationUnavailable(f"PR metadata unavailable ({type(error).__name__})") from error
    side = row.get("head") if isinstance(row, dict) else None
    if not isinstance(side, dict) or side.get("sha") != head:
        return None
    name = (side.get("repo") or {}).get("full_name") if isinstance(side.get("repo"), dict) else None
    if not isinstance(name, str):
        return None
    try:
        fork = RepositoryRef(source.repository.forge, name)
    except ValueError:
        return None
    return None if fork.key == source.repository.key else fork.clone_url


def unreachable_head(error, head):
    return head in str(error) and re.search(r"not our ref|unadvertised object", str(error), re.I) is not None


def prepare_review_source(repo, head, merge_base, work, number=None, shared_trees=None):
    """One endpoint fetch supplies the canonical patch and exact source, without history.

    The base repository is tried first. When it cannot serve the head commit of PR `number`,
    the same exact commits are fetched from the PR's head repository instead.

    `shared_trees` is the host's source cache directory: files the head shares with a published
    read-only tree snapshot there are hard-linked rather than written (runner/tree_snapshots.py).

    Returns the PR-level diff guards this exact diff fails (see `diff_guard_violations`)."""
    if not all(isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{40}", sha) for sha in (head, merge_base)):
        raise RuntimeError("invalid review comparison identity")
    source = review_source(repo)
    try:
        return _prepare_review_source(source, source.repository.clone_url, head, merge_base, work,
                                      shared_trees=shared_trees)
    except RuntimeError as error:
        if not unreachable_head(error, head):
            raise
        remote = head_repository_url(source, number, head)
        if remote is None:
            raise
        print(f"PR #{number} head {head[:12]} is not in the base repository; fetching it from {remote}",
              file=sys.stderr)
        return _prepare_review_source(source, remote, head, merge_base, work, shared_trees=shared_trees)


_BUBBLE_PRIVATE_NETS = (
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("fc00::/7"),
)


def _parse_bubble_proxy_url(raw_url, *, expected_path):
    """Return validated ``(host_str, port, netloc_key)`` for a local/private HTTP proxy URL, else None."""
    try:
        parsed = urllib.parse.urlsplit(raw_url)
    except ValueError:
        return None
    if parsed.scheme != "http" or parsed.username is not None or parsed.password is not None:
        return None
    if parsed.query or parsed.fragment or parsed.path != expected_path:
        return None
    host = parsed.hostname
    if not host:
        return None
    try:
        ip = ipaddress.ip_address(host)
        port = parsed.port
    except ValueError:
        return None
    if not (ip.is_loopback or any(ip in net for net in _BUBBLE_PRIVATE_NETS)) or port is None or not (1 <= port <= 65535):
        return None
    host_str = f"[{ip}]" if ip.version == 6 else str(ip)
    return host_str, port, f"{host_str}:{port}"


def _bubble_git_transport(remote, environment, *, gitconfig_path=None, env_map=None):
    """When inside a Bubble sandbox, route GitHub fetches through Bubble's HTTP proxy."""
    env_map = os.environ if env_map is None else env_map
    if env_map.get("GH_CONFIG_DIR") != "/etc/bubble/gh":
        return remote, environment
    if not isinstance(remote, str) or not remote.startswith("https://github.com/"):
        return remote, environment
    cfg_path = pathlib.Path(gitconfig_path) if gitconfig_path is not None else pathlib.Path.home() / ".gitconfig"
    if not cfg_path.is_file():
        return remote, environment
    cfg_env = repository_diff._git_env()
    cfg_env["GIT_CONFIG_COUNT"] = "0"
    if "HOME" in env_map:
        cfg_env["HOME"] = env_map["HOME"]
    try:
        res = subprocess.run(
            ["git", "config", "--file", str(cfg_path), "--includes", "--null",
             "--get-regexp", r"^(url|http)\."],
            capture_output=True,
            env=cfg_env,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return remote, environment
    if res.returncode != 0:
        return remote, environment

    url_endpoints = []
    tokens = {}
    for entry in res.stdout.split(b"\0"):
        if b"\n" not in entry:
            continue
        raw_key, _, raw_val = entry.partition(b"\n")
        key = raw_key.decode("utf-8", errors="replace")
        val = raw_val.decode("utf-8", errors="replace").strip()
        if key.startswith("url.") and key.endswith(".insteadof"):
            sub = key[len("url."):-len(".insteadof")]
            parsed = _parse_bubble_proxy_url(sub, expected_path="/git/")
            if parsed is not None and val == "https://github.com/" and parsed[2] not in url_endpoints:
                url_endpoints.append(parsed[2])
        elif key.startswith("http.") and key.endswith(".extraheader"):
            sub = key[len("http."):-len(".extraheader")]
            parsed = _parse_bubble_proxy_url(sub, expected_path="/")
            if parsed is None:
                continue
            hdr_name, sep, hdr_val = val.partition(":")
            if sep == ":" and hdr_name.strip().lower() == "x-bubble-token":
                tok = hdr_val.strip()
                if 0 < len(tok) <= 4096 and all(33 <= ord(c) <= 126 for c in tok):
                    tokens[parsed[2]] = tok

    selected = next((ep for ep in url_endpoints if ep in tokens), None)
    if selected is None:
        return remote, environment

    proxy_origin = f"http://{selected}/"
    proxied_remote = f"http://{selected}/git/" + remote[len("https://github.com/"):]
    git_env = repository_diff._git_env()
    git_env.update(
        GIT_NO_REPLACE_OBJECTS="1",
        GIT_ATTR_NOSYSTEM="1",
        GIT_NO_LAZY_FETCH="1",
    )
    settings = [
        ("credential.helper", ""),
        ("core.hooksPath", "/dev/null"),
        ("core.attributesFile", "/dev/null"),
        ("core.fsmonitor", "false"),
        ("http.followRedirects", "false"),
        ("fetch.fsckObjects", "true"),
        ("protocol.allow", "never"),
        ("protocol.http.allow", "always"),
        (f"http.{proxy_origin}.extraheader", f"X-Bubble-Token: {tokens[selected]}"),
    ]
    git_env["GIT_CONFIG_COUNT"] = str(len(settings))
    for index, (k, v) in enumerate(settings):
        git_env[f"GIT_CONFIG_KEY_{index}"] = k
        git_env[f"GIT_CONFIG_VALUE_{index}"] = v
    return proxied_remote, git_env


def _prepare_review_source(source, remote, head, merge_base, work, shared_trees=None):
    partial = work / "diff.txt.partial"
    cache = CACHE_DIR / 'git' / source.cache_key
    fetch_remote, fetch_env = _bubble_git_transport(remote, source.git_environment())
    try:
        with partial.open('wb') as out:
            paths = repository_diff.git_diff(fetch_remote, merge_base, head,
                                            diff_out=out, limit=None, fetch_limit=None,
                                            source_dir=work / 'code',
                                            cache_dir=cache,
                                            environment=fetch_env,
                                            shared_trees=shared_trees)
        os.replace(partial, work / 'diff.txt')
        repository_diff.write_paths(work / 'paths.z', paths)
        print(f"Prepared source and diff: {merge_base[:12]}..{head[:12]}", file=sys.stderr)
    except OSError as error:
        if error.errno in (errno.ENOSPC, errno.EDQUOT, errno.EIO, errno.EMFILE, errno.ENFILE):
            raise repository_diff.PreparationUnavailable(f"host could not stage review source: {error}") from error
        raise
    finally:
        partial.unlink(missing_ok=True)
    return diff_guard_violations(cache, merge_base, head)


# The queue's sentence for a diff it cannot measure (TauCetiWorker tauceti_queue/diff_guard.py).
DIFF_GUARD_UNMEASURABLE = "could not measure the PR's diff from local Git objects"


def diff_guard_violations(cache, merge_base, head):
    """The PR-level diff guards PR CI, queue admission and staging apply, on the fetched objects.

    This is TauCetiTools' `ci_git.pr_guards` without path scope, the measure admission uses for a
    PR that skipped PR CI, so a head it refuses is never reviewed. Unreadable line statistics
    fail closed as a violation, as they do there; a host or Git failure is a preparation retry.
    """
    try:
        from tauceti_tools.assets.scripts import ci_git
    except ImportError:
        ci_git = None
    if not (hasattr(ci_git, "pr_guards") and hasattr(ci_git, "repository_reader")):
        return ()  # A Tools release without the shared measure; admission still applies it.
    try:
        with ci_git.repository_reader(cache) as git:
            return tuple(ci_git.pr_guards(git, merge_base, head, scope=False)["violations"])
    except ValueError:
        return (DIFF_GUARD_UNMEASURABLE,)
    except (OSError, subprocess.SubprocessError) as error:
        raise repository_diff.PreparationUnavailable(
            f"could not measure the PR-level diff guards ({type(error).__name__})") from error


def rubrics_repo_sha(repo_dir):
    """The commit the rubrics+engine checkout is at, so review comments can link the rubric text
    that actually ran. Falls back to the remote main tip (approximate) when the engine runs from
    an installed package tree rather than a git checkout."""
    r = run(["git", "-C", str(repo_dir), "rev-parse", "HEAD"],
            capture=True, quiet=True, allow_fail=True)
    if r.returncode == 0 and r.stdout.strip():
        return r.stdout.strip(), False
    r = run(["gh", "api", f"/repos/{REVIEW_REPO}/git/refs/heads/main",
             "--jq", ".object.sha"], capture=True, quiet=True, allow_fail=True)
    return (r.stdout.strip() if r.returncode == 0 else ""), True


def rubric_blobs(rubrics_dir):
    """{path: git blob SHA-1} for the rubric text a review reads: the same `*.md` and
    `references/*.md` files render.rubrics_fingerprint hashes. Hashed from the files on disk rather
    than asked of git, so uncommitted edits, untracked rubrics and non-git trees all count. CRLF is
    hashed as LF, as the prompt builder reads it and as the repository stores it, so a Windows
    checkout is not drift. None for a symlinked rubric, which git would hash as a link target."""
    d = pathlib.Path(rubrics_dir)
    out = {}
    for p in sorted(d.glob("*.md")) + sorted(d.glob("references/*.md")):
        if p.is_symlink():
            return None
        data = p.read_bytes().replace(b"\r\n", b"\n")
        out[f"rubrics/{p.relative_to(d).as_posix()}"] = hashlib.sha1(
            b"blob %d\0" % len(data) + data).hexdigest()
    return out


def published_rubric_blobs():
    """The same map for TauCetiReview's published main, from one tree listing; None when it cannot
    be read (no network, a repo-scoped proxy, a truncated listing)."""
    r = run(["gh", "api", f"/repos/{REVIEW_REPO}/git/trees/main?recursive=1"],
            capture=True, quiet=True, allow_fail=True)
    try:
        tree = json.loads(r.stdout) if r.returncode == 0 else None
    except ValueError:
        tree = None
    if not tree or tree.get("truncated"):
        return None
    return {e["path"]: e["sha"] for e in tree.get("tree", [])
            if e.get("type") == "blob" and re.fullmatch(r"rubrics/(references/)?[^/]+\.md", e["path"])}


def rubrics_publication(rubrics_dir, sha):
    """(drift, published) for the rubrics a review is about to run with. `drift`: their text differs
    from TauCetiReview's published main (a stale or pinned checkout, or local edits), which a PR
    author contesting a finding cannot see from the review alone. `published`: `sha` exists on
    GitHub, so links pinned to it resolve. Each is None when it could not be checked; neither check
    ever aborts a review."""
    main_blobs = published_rubric_blobs()
    local_blobs = rubric_blobs(rubrics_dir)
    drift = None if main_blobs is None or local_blobs is None else local_blobs != main_blobs
    published = None
    if sha:
        r = run(["gh", "api", f"/repos/{REVIEW_REPO}/commits/{sha}", "--jq", ".sha"],
                capture=True, quiet=True, allow_fail=True)
        if r.returncode == 0:
            published = r.stdout.strip() == sha
        elif "No commit found" in (r.stderr or ""):  # not throttling or another 422
            published = False
    return drift, published


# Duplicated from render.DRIFT_WARNING for the same reason as PROVIDER_DOWN_EXIT; tests/test_cli.py
# pins the two together.
DRIFT_WARNING = ("⚠️ This review ran from a rubrics checkout that differs from the published "
                 "rubrics (out of date, pinned, or locally edited), so its findings may reflect "
                 "different rules.")


def ensure_drift_warning(scoreboard):
    """Put DRIFT_WARNING on a scoreboard an engine wrote without it: an engine predating the
    TAUCETI_RUBRICS_DRIFT flag (a stale --repo-dir is exactly the case being flagged) ignores it.
    Inserted above the rubric table, or after the heading if there is none."""
    path = pathlib.Path(scoreboard)
    lines = path.read_text().split("\n")
    if any(DRIFT_WARNING in line for line in lines):
        return
    at = next((i for i, line in enumerate(lines) if line.startswith("| |")), None)
    if at is None:
        at = next((i + 1 for i, line in enumerate(lines) if line.startswith("## ")), 0)
    lines[at:at] = [f"> {DRIFT_WARNING}", ""]
    path.write_text("\n".join(lines))


def tristate(flag):
    """True/False/None as the "1"/"0"/"" environment encoding the engine reads back."""
    return "" if flag is None else "1" if flag else "0"


def cli_sha():
    """(sha, dirty): the commit this CLI itself was installed from. It decides what the engine is
    told (e.g. whether to seed another reviewer's approvals), yet a `uv tool install` keeps it frozen
    while the engine tracks main, so the scoreboard records it separately from the engine's commit.
    Purely informational: anything doubtful yields "" (shown as nothing) rather than a wrong SHA.
    `dirty` marks a source checkout with uncommitted edits; a git+https install never has them."""
    here = pathlib.Path(__file__).resolve()
    try:  # an install from git+https records its commit in PEP 610 direct_url.json
        import importlib.metadata
        dist = importlib.metadata.distribution("tauceti-review")
        # Lookup is by name, so only trust metadata that actually owns this file.
        if pathlib.Path(dist.locate_file("runner/cli.py")).resolve() == here:
            direct = json.loads(dist.read_text("direct_url.json") or "{}")
            vcs = direct.get("vcs_info") or {}
            sha = vcs.get("commit_id")
            if vcs.get("vcs") == "git" and isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{40}", sha):
                return sha, False
    except Exception:
        pass
    root = here.parent.parent
    # Only this tree's own .git: an installed package can sit inside some unrelated repository.
    if (root / ".git").exists():
        r = run(["git", "-C", str(root), "rev-parse", "HEAD"],
                capture=True, quiet=True, allow_fail=True)
        sha = r.stdout.strip() if r.returncode == 0 else ""
        if re.fullmatch(r"[0-9a-f]{40}", sha):
            return sha, checkout_dirty(root)
    return "", False


def checkout_dirty(root):
    """Whether a checkout has uncommitted changes to tracked files, so its HEAD is not quite the code
    that ran. An unreadable status counts as dirty: the claim "exactly HEAD" needs positive evidence."""
    try:  # bytes: a tracked path need not be valid UTF-8, and this check must never abort a review
        r = subprocess.run(["git", "-C", str(root), "status", "--porcelain", "--untracked-files=no"],
                           capture_output=True)
    except OSError:
        return True
    return r.returncode != 0 or bool(r.stdout.strip())


def fetch_thread_replies(repo, pr):
    """Gather author replies on the per-rubric review threads from GitHub, keyed by rubric, so a
    re-review audits the author's contest rather than re-judging the diff blind. A thread root
    carries a `<!--tauceti-rubric:NAME-->` marker; a reply is any review comment whose
    `in_reply_to_id` points at such a root.

    Paginated (`--paginate --jq '.[]'` emits one compact comment per line — a bare --paginate would
    concatenate per-page arrays into invalid JSON), so a busy PR cannot hide a root or a reply past
    page one. Each reply keeps its monotonic `id` (the dedupe/watermark key), its `ts`, and the
    thread `root_id` (so a re-review can answer in-thread even with a fresh/cross-machine store that
    has not recorded the root). Our own comments are dropped by MARKER, never by author login: a
    contest answer carries `tauceti-reply:` and a thread root carries `tauceti-rubric:`; filtering by
    a poster login would wrongly drop a contest from someone who happens to share that login."""
    try:
        comments = review_source(repo).findings(int(pr))
    except (ForgeError, OSError, subprocess.TimeoutExpired, ValueError):
        return None  # An incomplete history cannot establish no new contest.
    if not all(isinstance(row, dict) and type(row.get("id")) is int and row["id"] > 0
               and isinstance(row.get("body") or "", str) for row in comments):
        return None
    root_rubric = {}
    root_bodies = {}
    for c in comments:
        if c.get("in_reply_to_id") is None:
            m = re.search(r"tauceti-rubric:([a-z][a-z-]*?)\s*-->", c.get("body") or "")
            if m:
                root_rubric[c["id"]] = m.group(1)
                root_bodies[c["id"]] = c.get("body") or ""
    replies = {}
    for c in comments:
        root = c.get("in_reply_to_id")
        rubric = root_rubric.get(root)
        if not rubric:
            continue
        body = c.get("body", "") or ""
        if "tauceti-reply:" in body or "tauceti-rubric:" in body:
            continue  # our own contest answer / a nested root — never a fresh contest
        replies.setdefault(rubric, []).append(
            {"id": c.get("id"), "ts": c.get("created_at", ""), "root_id": root,
             "by": (c.get("user") or {}).get("login", "author"), "body": body,
             "root_body": root_bodies.get(root, "")})
    return replies


SCOREBOARD_MARKER = "<!--tauceti-scoreboard-->"
META_RE = re.compile(r"<!--tauceti-meta:v1 (.*?)-->", re.S)


def write_review_result(head, changed, **outcome):
    """A trusted per-invocation outcome for the driving worker; no API requests."""
    target = os.environ.get("TAUCETI_REVIEW_RESULT_FILE")
    if target:
        path = pathlib.Path(target)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps({"head_sha": head, "changed": changed, **outcome}))
        os.replace(tmp, path)


def prior_board_signers(repo):
    """Whose boards this run may take as a prior review: the merge gate's signers, listed on the
    forge the PR lives on. None when they cannot be listed, and the run then takes no prior board:
    a board the gate ignores must not stand in for a review, or lend its states to this one."""
    try:
        source = review_source(repo)
        spec = scoreboard_signers.configured(source.repository.name)
        if getattr(source, "api", None) is not None:
            return scoreboard_signers.resolve_forgejo(source.api, spec)
        return scoreboard_signers.resolve(spec)
    except Exception as error:  # noqa: BLE001 - any failure costs only the reuse of a prior review
        print(f"tauceti-review: scoreboard signers unavailable ({error}); taking no prior scoreboard",
              file=sys.stderr)
        return None


def latest_scoreboard(comments, signers=frozenset({ANYONE})):
    """The newest completed scoreboard on the PR that `signers` counts, at any head, as
    {comment_id, by, head_sha, states}; None if there is none. In-progress (init) boards carry no
    verdicts and are skipped. Duplicates merge_from_scoreboard's parsing: this CLI never imports the
    engine's modules (see PROVIDER_DOWN_EXIT above), only admission_policy's dependency-free
    comment_id. Ordered as admission_policy's latest_current_scoreboard orders them: newest update
    timestamp, then the larger comment id, so a same-second tie resolves the same way whatever order
    the comments arrive in; input position is the last tie-break, for comments without an id."""
    best = None
    for index, c in enumerate(comments):
        body = c.get("body") or ""
        if SCOREBOARD_MARKER not in body:
            continue
        if not signed(c, signers):
            continue
        metas = META_RE.findall(body)
        try:
            meta = json.loads(metas[-1].strip()) if metas else None
        except json.JSONDecodeError:
            continue
        if not isinstance(meta, dict) or meta.get("mode") == "init":
            continue
        if (not isinstance(meta.get("states"), dict) or not isinstance(meta.get("head_sha"), str)
                or not re.fullmatch(r"[0-9a-f]{40}", meta["head_sha"])):
            continue
        key = (c.get("updated_at") or c.get("created_at") or meta.get("ts") or "", comment_id(c), index)
        if best is None or key > best[0]:
            best = (key, {"comment_id": c.get("id"), "by": (c.get("user") or {}).get("login"),
                          "head_sha": meta["head_sha"], "states": meta["states"],
                          **{k: meta[k] for k in ("replies_through", "rubrics_version", "merge_base_sha")
                             if k in meta}})
    return best[1] if best else None


def issue_comments(repo, pr):
    """All issue comments on a PR, or None on a fetch failure."""
    try:
        return review_source(repo).comments(int(pr))
    except (ForgeError, OSError, subprocess.TimeoutExpired, ValueError):
        return None


# SIGTERM/SIGINT run atexit cleanup; SIGKILL is covered by the lease TTL.
_ACTIVE_GIT_CLAIMS = []
_CLEANUP_INSTALLED = False


def _release_active_claims():
    while _ACTIVE_GIT_CLAIMS:
        _ACTIVE_GIT_CLAIMS.pop().release()


def _keep_active_claims():
    """Stop renewing this run's head leases but leave them in place, so they lapse at their TTL.

    Used when a finished review's publication is retained for retry: until the retry lands, the
    PR still shows an older scoreboard, and a released lease would let a peer review this head
    again. The lease is cooperative and expires on its own (claim.sh `expires_at`), exactly as
    when a holder dies, and `--recover-only` publishes the retained review without a lease."""
    while _ACTIVE_GIT_CLAIMS:
        claim = _ACTIVE_GIT_CLAIMS.pop()
        claim.stop.set()
        if claim.thread:
            claim.thread.join(timeout=35)
            claim.thread = None
        claim.held = False


def _install_claim_cleanup():
    global _CLEANUP_INSTALLED
    if _CLEANUP_INSTALLED:
        return
    _CLEANUP_INSTALLED = True
    atexit.register(_release_active_claims)
    for sig, code in ((signal.SIGTERM, 143), (signal.SIGINT, 130)):
        try:
            signal.signal(sig, lambda *_a, _c=code: sys.exit(_c))
        except (ValueError, OSError):
            pass  # not the main thread / unsupported — atexit + TTL still apply


def git_claim_for(repo, pr, head, nonce):
    source = review_source(repo)
    state = os.environ.get("TAUCETI_SOURCE_STATE")
    claim = source.claim(int(pr), head, f"{os.environ.get('TAUCETI_WORKER_ID', 'review')}-{nonce}",
                         COORD_TTL, pathlib.Path(state) / "claims" if state else None)
    return (claim, claim.acquire()) if claim else (None, 2)


def record_coordination(repo, pr, head, nonce, *, git_held):
    try:
        from tauceti_tools.claims import record_review_start
        record_review_start(repo, pr, head, nonce, git_held=git_held)
    except Exception:
        pass  # Local reporting must never prevent a review.


def coordinate(repo, pr, head, avail):
    """Claim this head before inference, or yield to its existing Git lease holder.

    Git outages permit a possible duplicate review rather than stopping autonomous work.
    Temporary issue comments are neither read nor written for coordination.
    """
    nonce = uuid.uuid4().hex
    claim, rc = git_claim_for(repo, pr, head, nonce)
    if rc == 1:
        print(f"PR #{pr} @ {head[:12]}: Git claim held by another reviewer — skipping.", file=sys.stderr)
        return []
    if rc == 0:
        claim.start_heartbeat()
        _ACTIVE_GIT_CLAIMS.append(claim)
        _install_claim_cleanup()
    elif review_source(repo).claim_required:
        raise repository_diff.PreparationUnavailable("review source claim unavailable before inference")
    else:
        print("note: Git review claim unavailable; proceeding without coordination "
              "(a concurrent duplicate review is possible).", file=sys.stderr)
    record_coordination(repo, pr, head, nonce, git_held=rc == 0)
    return list(avail)



def review_completed_before_preparation(repo_dir, repo, pr, head, store, board, replies, rubrics):
    """Optional read-only decision from the selected engine, never a launch gate."""
    helper = repo_dir / "runner" / "handoff.py"
    began = time.monotonic()
    unchanged, reason = False, "no-helper"
    try:
        if helper.is_file():
            cmd = [sys.executable, str(helper), "--repo", repo, "--pr", str(pr),
                   "--head-sha", head, "--store", str(store), "--board", str(board),
                   "--replies", str(replies)]
            if rubrics:
                cmd += ["--rubrics", rubrics]
            result = subprocess.run(cmd, text=True, capture_output=True, timeout=2)
            expected = {"version": 1, "repo": repo, "pr": str(pr), "head_sha": head}
            response = json.loads(result.stdout) if result.returncode == 0 else None
            valid = (isinstance(response, dict) and type(response.get("version")) is int
                     and all(response.get(k) == v for k, v in expected.items())
                     and response.get("decision") in ("unchanged", "continue"))
            unchanged = valid and response["decision"] == "unchanged"
            reason = "malformed" if result.returncode == 0 else "exit"
            if valid:
                # Never print arbitrary text from an engine subprocess.
                value = response.get("reason")
                reason = value if value in ("completed", "needs-review", "config-unavailable",
                                            "inputs-unavailable") else "engine"
    except subprocess.TimeoutExpired:
        reason = "timeout"
    except (OSError, subprocess.SubprocessError):
        reason = "unavailable"
    except (ValueError, TypeError, RecursionError):
        reason = "malformed"
    try:
        print(f"review preparation check: {'unchanged' if unchanged else 'continue'}:{reason} "
              f"({time.monotonic() - began:.3f}s)", file=sys.stderr)
    except OSError:
        pass  # Optional diagnostics cannot prevent ordinary work.
    return unchanged


def inference_environment(parent):
    public_ci = {"GITHUB_ACTIONS", "GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT", "GITHUB_REPOSITORY",
                 "GITHUB_SHA", "GITHUB_WORKFLOW", "GITHUB_EVENT_NAME"}
    return {key: value for key, value in parent.items()
            if (key in public_ci or not key.startswith(("GH_", "GITHUB_", "ACTIONS_", "TAUCETI_SOURCE_", "TAUCETI_FORGEJO_", "GIT_CONFIG_", "CLAIM_")))
            and key != "GIT_NO_LAZY_FETCH"}


@contextlib.contextmanager
def preparation_step(name):
    began = time.monotonic()
    print(f'review preparation: {name} started', file=sys.stderr, flush=True)
    try:
        yield
    finally:
        print(f'review preparation: {name} elapsed {time.monotonic() - began:.1f}s',
              file=sys.stderr, flush=True)


def main():
    _install_claim_cleanup()
    phase = {'inference': False, 'preparing': False}
    result = None
    with contextlib.ExitStack() as cleanup, contextlib.ExitStack() as leases:
        try:
            result = _main(cleanup, leases, phase)
            return result
        except repository_diff.PreparationUnavailable as error:
            print(f"tauceti-review: preparation unavailable before inference: {error}", file=sys.stderr)
            return PREPARATION_WAIT_EXIT
        except publication.PublicationPending as error:
            print(f"tauceti-review: {error}", file=sys.stderr)
            result = publication.PUBLICATION_WAIT_EXIT
            return result
        except publication.PublicationBlocked as error:
            print(f"tauceti-review: {error}", file=sys.stderr)
            return publication.PUBLICATION_BLOCKED_EXIT
        except ForgeError as error:
            print(f'tauceti-review: source unavailable ({type(error).__name__})', file=sys.stderr)
            result = publication.PUBLICATION_WAIT_EXIT if phase['inference'] else PREPARATION_WAIT_EXIT
            return result
        except ValueError as error:
            if phase['inference']:
                print(f'tauceti-review: rendered output retained ({type(error).__name__})', file=sys.stderr)
                result = publication.PUBLICATION_WAIT_EXIT
                return result
            if phase['preparing']:
                print(f'tauceti-review: invalid preparation: {error}', file=sys.stderr)
                return PREPARATION_WAIT_EXIT
            raise
        except RuntimeError as error:
            print(f"tauceti-review: {error}", file=sys.stderr)
            return PREPARATION_WAIT_EXIT if phase['preparing'] and not phase['inference'] else 1
        except SystemExit as error:
            if phase['preparing'] and not phase['inference'] and error.code not in (0, HEAD_CHANGED_EXIT):
                print('tauceti-review: preparation stopped before inference; no PR inference error', file=sys.stderr)
                return PREPARATION_WAIT_EXIT
            raise
        except (OSError, subprocess.TimeoutExpired) as error:
            if phase['preparing'] and not phase['inference']:
                print(f'tauceti-review: preparation unavailable ({type(error).__name__})', file=sys.stderr)
                return PREPARATION_WAIT_EXIT
            if phase['inference']:
                print(f'tauceti-review: rendered output retained ({type(error).__name__})', file=sys.stderr)
                result = publication.PUBLICATION_WAIT_EXIT
                return result
            raise
        finally:
            # A review rendered at this head but not yet published keeps its lease until the TTL,
            # so peers do not repeat it while the PR still shows an older scoreboard.
            if result == publication.PUBLICATION_WAIT_EXIT and phase['inference']:
                _keep_active_claims()
            else:
                _release_active_claims()


def _main(cleanup, leases, phase):
    ap = argparse.ArgumentParser(
        prog="tauceti-review",
        description="Run the Tau Ceti AI review on a PR using your own claude/codex subscription.")
    ap.add_argument("pr", nargs="?", help="PR number to review")
    ap.add_argument("--recover-only", action="store_true", help="publish retained output without inference")
    ap.add_argument("--recover-work", action="append", default=[], help=argparse.SUPPRESS)
    ap.add_argument("--repo", default=DEFAULT_CODE_REPO, help="code repo (owner/name)")
    ap.add_argument("--roadmap-repo", default=DEFAULT_ROADMAP_REPO)
    ap.add_argument("--rubrics", default="", help="comma-separated subset (default: all)")
    ap.add_argument("--codex-model", default=None, help="exact review model override")
    ap.add_argument("--mode", default="commit", choices=["commit", "manual"],
                    help="commit (default): re-run only unresolved rubrics, carry prior approvals "
                         "forward as ♻️ (stale) until the PR is otherwise clean, then sweep them; "
                         "manual: force a full re-review of every rubric")
    # TAUCETI_REVIEW_AUTH sets the default so a session launched on an API key cannot silently fall
    # back to the subscription login; the flag still takes precedence.
    env_auth = os.environ.get("TAUCETI_REVIEW_AUTH", "").strip() or "subscription"
    if env_auth not in ("subscription", "api"):
        die(f"TAUCETI_REVIEW_AUTH={env_auth!r} is neither 'subscription' nor 'api'.")
    ap.add_argument("--auth", default=env_auth, choices=["subscription", "api"],
                    help="subscription: use your logged-in claude/codex; api: use "
                         "ANTHROPIC_API_KEY / OPENAI_API_KEY / KIRO_API_KEY from the environment "
                         "(billed). Default: $TAUCETI_REVIEW_AUTH, else subscription")
    ap.add_argument("--require-claude-config-file", action="store_true",
                    help="require the configured or default Claude agent file in subscription "
                         "mode; refuse native login fallback (requires a supporting engine)")
    ap.add_argument("--post", action="store_true",
                    help="post the scoreboard + per-rubric threads to the PR as you "
                         "(default: dry run — print the review, post nothing)")
    ap.add_argument("--reviewer", default="",
                    help="restrict to these reviewers (comma-separated: claude, codex, agy, kiro, sonnet, "
                         "deepseek, minimax, grok). agy runs Antigravity CLI with an exact --agy-model "
                         "on your subscription and is explicit-only (never auto-drawn); kiro uses an exact "
                         "--kiro-model and is explicit-only; sonnet is the claude CLI pinned to Sonnet; "
                         "deepseek/minimax/grok run OpenRouter models through `pi` + OPENROUTER_API_KEY. "
                         "Default: every auto-drawn reviewer you have available (claude, codex)")
    ap.add_argument("--claude-model", default=os.environ.get("TAUCETI_CLAUDE_MODEL") or None,
                    help="exact direct-Claude model; overrides TAUCETI_CLAUDE_MODEL. "
                         "Unset: keep the selected engine's default. Model must be priced in "
                         "runner/prices.json (e.g. claude-fable-5-1)")
    ap.add_argument("--agy-model", default=os.environ.get("TAUCETI_REVIEW_AGY_MODEL") or "gemini-pro-orchestrator-neon",
                    help="exact Antigravity model (default: gemini-pro-orchestrator-neon; "
                         "overrides TAUCETI_REVIEW_AGY_MODEL)")
    ap.add_argument("--kiro-model", default="gpt-5.6-sol",
                    help="exact Kiro model (default: gpt-5.6-sol; e.g. claude-opus-5)")
    for name, who in (("claude", "direct-Claude and sonnet reviewers"), ("codex", "codex reviewer"),
                      ("kiro", "Kiro reviewer")):
        ap.add_argument(f"--{name}-effort", default=None, metavar="LEVEL",
                        help=f"reasoning effort of the {who}, e.g. high. "
                             "Unset: keep the selected engine's default")
    ap.add_argument("--no-mathlib", action="store_true",
                    help="skip fetching the pinned Mathlib source (faster; reuse checks weaker)")
    ap.add_argument("--roadmap-dir", default="",
                    help="use a pre-staged roadmap tree (read-only files hard-linked, others copied into "
                         "the workspace) instead of cloning "
                         "--roadmap-repo. For sandboxes whose network can't reach a second repo "
                         "(e.g. a repo-scoped review bubble): stage the roadmap on the host and mount it.")
    ap.add_argument("--mathlib-dir", default="",
                    help="use a pre-staged Mathlib source tree (staged like --roadmap-dir) instead of "
                         "fetching it. Same motivation as --roadmap-dir; ignored with --no-mathlib.")
    ap.add_argument("--mathlib-cache-dir", default=os.environ.get("TAUCETI_REVIEW_MATHLIB_CACHE", ""),
                    help="optional shared immutable source cache: exact Mathlib sources and snapshots of "
                         "the reviewed repository's trees, hard-linked into workspaces; private "
                         "preparation on a miss")
    ap.add_argument("--repo-dir", default="",
                    help="path to a TauCetiReview checkout (default: auto-detect / cached clone)")
    ap.add_argument("--workdir", default="", help="workspace dir (default: a fresh temp dir)")
    ap.add_argument("--keep", action="store_true", help="keep the workspace dir after finishing")
    ap.add_argument("--store", default="",
                    help="review store dir holding the ledger (scoreboard/thread comment ids + "
                         "per-rubric verdicts). Default: a persistent per-repo store under the "
                         "cache, so a re-review UPDATES the existing scoreboard and threads in "
                         "place and --mode commit re-runs only unresolved rubrics")
    ap.add_argument("--fresh", action="store_true",
                    help="ignore the persistent store and start clean (posts a new scoreboard)")
    ap.add_argument("--expect-head", default="",
                    help="abort unless the PR head matches this commit (a prefix is fine). Use it "
                         "right after a push so a propagation lag can't make the review run against "
                         "a stale head")
    ap.add_argument("--no-archive", action="store_true",
                    help="skip writing durable archive records (and the TauCetiData sync). "
                         "Default: every run is archived to <store>/outbox and synced")
    ap.add_argument("--no-sync", action="store_true",
                    help="archive records to <store>/outbox but do NOT push them to TauCetiData. "
                         "Use when a trusted caller drains the outbox afterwards with --sync-only, "
                         "e.g. a network-restricted review bubble whose host syncs for it.")
    ap.add_argument("--sync-only", action="store_true",
                    help="do not review: just drain <store>/outbox into TauCetiData and exit "
                         "(nonzero exit on push failure). Pairs with a prior --no-sync run.")
    ap.add_argument("--submitted-by", default="",
                    help="GitHub login to stamp on records as the publisher (metadata only — NOT "
                         "part of any record's content identity/hash). Default: the gh-authenticated "
                         "login, or $GITHUB_ACTOR in CI.")
    ap.add_argument("--data-dir", default="",
                    help="TauCetiData checkout the archive sync pushes through "
                         "(default: a cached clone under the cache dir)")
    ap.add_argument("--shadow", action="store_true",
                    help="run an A/B arm: same PR, same diff, but the results are only archived "
                         "to TauCetiData — nothing is posted and the production review state is "
                         "untouched (scratch store). Requires --label; combine with --reviewer "
                         "and/or --rubrics-sha to vary the arm")
    ap.add_argument("--label", default="",
                    help="shadow arm label, recorded as arm=shadow:<label> on every record")
    ap.add_argument("--rubrics-sha", default="",
                    help="run the rubrics AND engine pinned at this TauCetiReview commit "
                         "(a cached per-SHA checkout), instead of the floating main")
    ap.add_argument("--no-coordinate", action="store_true",
                    help="skip Git review coordination (possible duplicate spend); shadow runs "
                         "opt out automatically")
    # Older workers pass this flag. Accept it during rolling upgrades without limiting reviews.
    ap.add_argument("--max-rounds-per-day", type=int, help=argparse.SUPPRESS)
    ap.add_argument("--conf")
    ap.add_argument("--publication-protocol", action="store_true", help=argparse.SUPPRESS)
    a = ap.parse_args()
    if a.publication_protocol:
        print(json.dumps({"native_publisher": 2}))
        return
    if a.require_claude_config_file and a.auth != "subscription":
        ap.error("--require-claude-config-file requires --auth subscription")
    # The source adapter validates both legacy GitHub names and qualified native
    # selectors, including their repository/server identity binding.
    if not a.sync_only:
        try:
            review_source(a.repo)
        except ValueError as error:
            die(str(error))
    if a.pr is not None and not re.fullmatch(r"[1-9][0-9]*", a.pr):
        die("review requires a positive PR number")

    a.kiro_model = (a.kiro_model or "").strip()
    if not a.kiro_model or a.kiro_model.lower().startswith("auto"):
        die(f"--kiro-model needs an exact model id, not Kiro Auto: {a.kiro_model!r}")

    a.agy_model = (a.agy_model or "").strip()
    if not a.agy_model or a.agy_model.lower().startswith("auto"):
        die(f"--agy-model needs an exact model id, not Auto: {a.agy_model!r}")
    if a.agy_model.lower() in {"claude-opus-4.8", "claude-opus-4-8"}:
        die("--agy-model cannot select retired Claude Opus 4.8")

    # A whitespace-only TAUCETI_CLAUDE_MODEL is easy to produce from a CI variable and is
    # truthy, so normalise here rather than letting it reach the engine and fail as an
    # unpriced model only after workspace setup and the Mathlib fetch.
    a.claude_model = (a.claude_model or "").strip() or None

    efforts = {f"--{name}-effort": getattr(a, f"{name}_effort") for name in ("claude", "codex", "kiro")}
    for flag, level in efforts.items():
        if level is not None and not re.fullmatch(r"[a-z]{1,16}", level):
            die(f"{flag} needs one lowercase word such as 'high', not {level!r}")

    if a.recover_only:
        if not a.store or not a.workdir:
            die("--recover-only requires --store and --workdir")
        recovered = publication.recover(a.repo, a.workdir, pathlib.Path(a.store) / "ledger.json",
                                        (int(a.pr),) if a.pr else (), work_names=a.recover_work)
        return 0 if recovered else 84
    if not a.sync_only and not a.pr:
        die("a PR number is required")
    # --sync-only: no review, just drain an existing store's outbox into TauCetiData and exit. The
    # host runs this after a --no-sync review (e.g. a bubble) to publish with its own creds. Loud:
    # `run` (no allow_fail) exits nonzero if archive.py sync fails after its retries.
    if a.sync_only:
        need("git", "Install git.")
        if not a.store:
            die("--sync-only requires --store <dir>.")
        outbox = pathlib.Path(a.store) / "outbox"
        if not outbox.is_dir() or not any(p.is_file() for p in outbox.rglob("*")):
            print("tauceti-review --sync-only: outbox empty; nothing to sync")
            return
        repo_dir = engine_at(a.rubrics_sha or os.environ.get("TAUCETI_REVIEW_REF")) if (a.rubrics_sha or os.environ.get("TAUCETI_REVIEW_REF")) and not a.repo_dir else resolve_repo_dir(a.repo_dir)
        data_dir = a.data_dir or str(CACHE_DIR / "data" / os.environ.get("TAUCETI_DATA_REPO", "TauCetiProject/TauCetiData").replace("/", "__"))
        run([sys.executable, str(repo_dir / "runner" / "archive.py"), "sync",
             "--store", str(a.store), "--data-dir", data_dir])
        return

    # Who published this review (metadata only). Auto-detect unless the caller set it (incl. empty).
    # Guard on `gh` existing: run() with allow_fail catches a nonzero exit but not a missing binary.
    if not a.submitted_by and not any(
            arg == "--submitted-by" or arg.startswith("--submitted-by=") for arg in sys.argv):
        a.submitted_by = review_source(a.repo).publisher_key()


    if a.shadow and not a.label:
        die("--shadow requires --label <name> (it tags every archived record).")
    if a.shadow and a.post:
        die("--shadow and --post are mutually exclusive: shadow arms are never posted.")
    if a.shadow and a.no_archive:
        die("--shadow without archiving is pure spend; drop --no-archive.")
    if a.shadow and a.no_sync:
        die("--shadow with --no-sync archives to the cache, not <store>/outbox, so a host-side "
            "--sync-only could not drain it; a shadow arm syncs itself — drop --no-sync.")

    need("git", "Install git.")
    need("gh", "Install the GitHub CLI and run `gh auth login`.")
    want = [p.strip() for p in a.reviewer.split(",") if p.strip()] if a.reviewer else []
    if a.auth == "subscription":
        avail = [p for p in ("claude", "codex") if shutil.which(p)]
    else:  # api: draw only from providers whose key is in the environment
        avail = [p for p, k in (("claude", "ANTHROPIC_API_KEY"), ("codex", "OPENAI_API_KEY"))
                 if os.environ.get(k)]
    # sonnet is a cheaper claude-family A/B arm: same `claude` binary / ANTHROPIC_API_KEY as
    # claude, but explicit-only (never auto-drawn) so default reviews stay on Opus.
    claude_ok = shutil.which("claude") if a.auth == "subscription" else os.environ.get("ANTHROPIC_API_KEY")
    if "sonnet" in want and claude_ok and "sonnet" not in avail:
        avail.append("sonnet")
    # Kiro is subscription-credit backed and never auto-drawn. A browser login
    # works in subscription mode; --auth api requires the documented KIRO_API_KEY.
    kiro_ok = shutil.which("kiro-cli") and (
        a.auth == "subscription" or (os.environ.get("KIRO_API_KEY") or "").strip()
    )
    if "kiro" in want and kiro_ok and "kiro" not in avail:
        avail.append("kiro")
    # Antigravity (agy) is subscription-backed and explicit-only (never auto-drawn).
    agy_ok = bool(shutil.which("agy")) and a.auth == "subscription"
    if "agy" in want and agy_ok and "agy" not in avail:
        avail.append("agy")
    # OpenRouter reviewers (DeepSeek/MiniMax/Grok, driven by the `pi` agent) are pay-per-token, so
    # they are NEVER drawn by default — they join the pool ONLY when you name them in --reviewer
    # (the budget gate: no auto-dispatch), and then only if `pi` and OPENROUTER_API_KEY are present.
    if shutil.which("pi") and os.environ.get("OPENROUTER_API_KEY"):
        avail += [p for p in ("deepseek", "minimax", "grok") if p in want and p not in avail]
    if not avail:
        if a.auth == "subscription":
            die("need at least one of `claude` / `codex` on PATH (and logged in), an explicit "
                "`--reviewer agy` with `agy`, `--reviewer kiro` with `kiro-cli`, or `pi` + "
                "OPENROUTER_API_KEY and `--reviewer deepseek|minimax` for an OpenRouter review. "
                "Install the Claude Code and/or Codex CLI, or pass --auth api.")
        die("--auth api needs ANTHROPIC_API_KEY / OPENAI_API_KEY, or `pi` + OPENROUTER_API_KEY "
            "and `--reviewer deepseek|minimax`, in the environment.")
    if want:
        avail = [p for p in avail if p in want]
        if not avail:
            die(f"--reviewer {a.reviewer} matches none of the available reviewers (Antigravity needs "
                "`agy` on PATH with --auth subscription; Kiro needs "
                "`kiro-cli` and, for --auth api, KIRO_API_KEY; a DeepSeek/MiniMax reviewer needs "
                "`pi` on PATH + OPENROUTER_API_KEY).")
    providers = ",".join(avail)
    print(f"reviewers: {providers}", file=sys.stderr)

    repo_dir = engine_at(a.rubrics_sha or os.environ.get("TAUCETI_REVIEW_REF")) if (a.rubrics_sha or os.environ.get("TAUCETI_REVIEW_REF")) and not a.repo_dir else resolve_repo_dir(a.repo_dir)
    print(f"engine + rubrics: {repo_dir}"
          + (f" (pinned @ {a.rubrics_sha[:12]})" if a.rubrics_sha else ""), file=sys.stderr)

    work = pathlib.Path(a.workdir) if a.workdir else pathlib.Path(tempfile.mkdtemp(
        prefix=f"tauceti-review-{a.pr}-"))
    work.mkdir(parents=True, exist_ok=True)
    leases.enter_context(publication.workspace_lock(work, 'runner.lock'))
    cleanup.callback(publication.cleanup_inputs, work)
    if not a.keep and not a.workdir:
        cleanup.callback(shutil.rmtree, work, ignore_errors=True)
    print(f"workspace: {work}", file=sys.stderr)
    phase['preparing'] = True

    # PR head, base, diff, and description (author-provided context, no more trusted than the
    # diff). The base/merge-base SHAs are provenance: they pin exactly which diff was reviewed.
    with preparation_step("PR metadata"):
        head, base = pr_ref_oids(a.repo, a.pr)
    if not all(isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{40}", sha) for sha in (head, base)):
        die("PR metadata did not contain exact head/base commit identities")
    print(f"PR #{a.pr} head: {head[:12]}", file=sys.stderr)
    if a.expect_head and not (head.startswith(a.expect_head) or a.expect_head.startswith(head)):
        # No review or inference ran. Old workers still see a non-zero status;
        # new workers can repair shared discovery and select another candidate.
        try:
            write_review_result(head, False, outcome="head-changed", expected_head=a.expect_head)
        except OSError as error:
            print(f"tauceti-review: could not retain head-change result: {error}", file=sys.stderr)
        if not a.keep and not a.workdir:
            shutil.rmtree(work, ignore_errors=True)
        print(f"tauceti-review: PR #{a.pr} head is {head[:12]}, expected {a.expect_head[:12]}; "
              "select current work before reviewing", file=sys.stderr)
        sys.exit(HEAD_CHANGED_EXIT)

    # --post spends subscription quota and writes to the PR, so both are allowed only after the
    # exact current head has a green authoritative build. Run this before coordination (a claim can
    # make a peer skip this PR) and before workspace preparation or reviewer dispatch. A success
    # recorded on an older head cannot satisfy this: the metadata must name `head`. `--expect-head`
    # only narrows which head we accept; it never bypasses this check.
    ci_verified = None
    if a.post:
        try:
            ci_verified = verify_exact_head_ci(a.repo, a.pr, head)
        except ExactHeadCINotGreen as error:
            print(f"tauceti-review: PR #{a.pr} @ {head[:12]}: refusing --post: exact-head CI is "
                  f"not verified green ({error.state}: {error.detail}). No reviewer ran and "
                  "nothing was posted.", file=sys.stderr)
            try:
                write_review_result(head, False, outcome="ci-not-ready", ci_state=error.state)
            except OSError as failure:
                print(f"tauceti-review: could not retain CI-gate result: {failure}", file=sys.stderr)
            if not a.keep and not a.workdir:
                shutil.rmtree(work, ignore_errors=True)
            return CI_NOT_READY_EXIT
        print(f"CI: authoritative `build` verified green at {head[:12]}"
              + (f" (completed {ci_verified['completed_at']})" if ci_verified["completed_at"] else "")
              + f"; verified at {ci_verified['verified_at']}", file=sys.stderr)

    # De-contend concurrent reviewers BEFORE the expensive workspace setup + inference. Only for a
    # contributing run (one that posts or archives): a pure read-only dry run (--no-archive, no --post)
    # touches nothing, and a shadow arm deliberately re-reviews the same diff, so both opt out.
    if (a.post or not a.no_archive) and not a.shadow and not a.no_coordinate:
        avail = coordinate(a.repo, a.pr, head, avail)
        if not avail:
            if not a.keep and not a.workdir:
                shutil.rmtree(work, ignore_errors=True)
            return COORDINATED_ELSEWHERE_EXIT
        providers = ",".join(avail)
        print(f"reviewers (after de-contention): {providers}", file=sys.stderr)

    # The store (ledger of scoreboard/thread comment ids + per-rubric verdicts) is PERSISTENT and
    # lives outside the throwaway workspace, so a re-review edits the same scoreboard and threads in
    # place instead of posting duplicates, and --mode commit can re-run only unresolved rubrics.
    if a.shadow:
        # Scratch store, always: a shadow arm must never read or write production review state
        # (case files, staleness, comment ids). review.py refuses a production-looking store too.
        store = work / "store"
    elif a.store:
        store = pathlib.Path(a.store)
    elif a.fresh:
        store = work / "store"
    else:
        store = CACHE_DIR / "store" / a.repo.replace("/", "__")
    store.mkdir(parents=True, exist_ok=True)
    print(f"store: {store}{'  (scratch: shadow)' if a.shadow else '  (fresh)' if a.fresh else ''}",
          file=sys.stderr)

    try:
        from .ledger import atomic_write_json as write_context
    except ImportError:
        from ledger import atomic_write_json as write_context
    review_context = dict(source=publication.source_record(review_source(a.repo)),
                          pr=int(a.pr), head=head, store=str(store / "ledger.json"), lifecycle=2)
    if ci_verified:
        review_context["ci"] = ci_verified
    write_context(work / "review-context.json", review_context)

    # Read the author's replies on the rubric threads from GitHub and pass them to the engine, so a
    # re-review audits the contest (e.g. a push-back on a finding) instead of re-judging the diff
    # blind. This is the local equivalent of CI's reply-trigger flow.
    replies = fetch_thread_replies(a.repo, a.pr)
    replies_path = work / "replies.json"
    if replies is not None:
        replies_path.write_text(json.dumps(replies))
    else:
        replies_path.unlink(missing_ok=True)
        print("Thread reply history unavailable; cannot establish that there is no new contest.",
              file=sys.stderr)
    # Another reviewer's newest scoreboard, whose approvals the engine seeds as stale (♻️) where this
    # store has no verdict. Not for --fresh (start clean), --shadow (scratch) or manual (re-runs all).
    # Comments read from the PR are filtered to the gate's signers; an operator-supplied publication
    # backend returns only its own boards.
    prior_board = None
    if a.mode == "commit" and not (a.fresh or a.shadow):
        board_transport = publication.post.transport_for(a.repo, int(a.pr), head, {}, publication.post)
        trusted = getattr(board_transport, 'prior_board_comments', lambda: None)()
        if trusted is not None:
            prior_board = latest_scoreboard(trusted)
        else:
            signers = prior_board_signers(a.repo)
            if signers is not None:
                prior_board = latest_scoreboard(issue_comments(a.repo, a.pr) or [], signers)
    prior_board_path = work / "prior_scoreboard.json"
    prior_board_path.write_text(json.dumps(prior_board or {}))
    if replies:
        print("author replies on threads: "
              + ", ".join(f"{k}×{len(v)}" for k, v in replies.items()), file=sys.stderr)

    if (a.mode == "commit" and not (a.fresh or a.shadow)
            and review_completed_before_preparation(repo_dir, a.repo, a.pr, head, store,
                                                    prior_board_path, replies_path, a.rubrics)):
        print("Review unchanged before preparation: already published; selecting other work.",
              file=sys.stderr)
        if a.post:
            write_review_result(head, False)
        if not a.keep and not a.workdir:
            shutil.rmtree(work, ignore_errors=True)
        return 0

    # The diff of exactly `head`, built with git by the same helper the workflows run (`gh pr diff`
    # refuses PRs touching more than 300 files), as raw bytes: the engine digests this file
    # (casefile.patch_digest) to decide whether an approval carries to a new head, so every path
    # must produce it identically. The helper ships beside this file, so a --rubrics-sha pin to an
    # older engine still gets it.
    try:
        merge_base = merge_base_sha(a.repo, base, head, number=int(a.pr))
        if not merge_base:
            die(f"could not resolve the merge base of PR #{a.pr} ({base[:12]}...{head[:12]})")
        with preparation_step("exact Git source and diff"):
            guards = tuple(prepare_review_source(a.repo, head, merge_base, work, number=int(a.pr),
                                                 shared_trees=a.mathlib_cache_dir or None) or ())
    except RuntimeError as error:
        if re.search(r"HTTP (?:404|422)|not our ref|unadvertised object", str(error), re.I):
            current, current_base = pr_ref_oids(a.repo, a.pr)
            if (current, current_base) != (head, base):
                try:
                    write_review_result(current, False, outcome="head-changed", expected_head=head)
                except OSError as failure:
                    print(f"tauceti-review: could not retain comparison-change result: {failure}", file=sys.stderr)
                return HEAD_CHANGED_EXIT
            # A known current GitHub head can precede Git transport propagation.
            # Unknown/invalid comparisons keep the ordinary deterministic error.
            if unreachable_head(error, head):
                raise repository_diff.PreparationUnavailable(str(error)) from error
        raise
    # CI's build-check conclusion for this head — GitHub's own result (trusted, not author input).
    # For --post the exact-head gate above already verified it, and re-fetching best-effort could
    # blank a verified success on a transient error; dry runs and shadow arms keep the old
    # best-effort lookup for prompt context only (a fetch failure just injects nothing).
    ci_build = "success" if ci_verified else ""
    if not ci_verified:
        try:
            build_meta = ci_execution_metadata(review_source(a.repo), a.pr)
            ci_build = ci_build_status(build_meta, head)
        except Exception:
            ci_build = ""
    if guards and ci_build.lower() != "success" and not a.shadow:
        # A head without a green PR build (a self-tested PR skips PR CI) never met the PR-level
        # diff guards there, and queue admission refuses it on exactly these. Spend no review on
        # it; admission tells the author why, and a push to a new head is reviewed as usual.
        print(f"PR #{a.pr} @ {head[:12]}: not reviewed, fails the PR-level diff guards: "
              + "; ".join(guards), file=sys.stderr)
        write_review_result(head, False, outcome="diff-guard", violations=list(guards))
        if not a.keep and not a.workdir:
            shutil.rmtree(work, ignore_errors=True)
        return 0
    meta = gh_json(a.repo, a.pr, "title,body,author")
    (work / "pr_desc.txt").write_text(
        f"# {meta.get('title','')}\n\n{meta.get('body','') or ''}\n")
    if quality_pass_applies(a):
        with preparation_step("quality-pass reports in comments"):
            write_quality_pass_comments(a.repo, a.pr, work / "pr_desc.txt")

    # Reviewer workspace: PR source at head, roadmap, optional Mathlib source. No .git, no creds.
    if a.roadmap_dir:   # pre-staged (e.g. mounted into a network-restricted bubble); copy, don't clone
        stage_tree(a.roadmap_dir, work / "roadmap")
    else:
        with preparation_step("roadmap source"):
            run(["git", "clone", "-q", "--depth", "1", f"https://github.com/{a.roadmap_repo}",
                 str(work / "roadmap")], preparation=True)
        shutil.rmtree(work / "roadmap" / ".git", ignore_errors=True)
    with preparation_step("target sections"):
        prepare_target_sections(meta.get("body") or "", a, work, (meta.get("author") or {}).get("login"))

    mathlib_args = []
    if not a.no_mathlib and a.mathlib_dir:   # pre-staged Mathlib source; copy into the workspace
        stage_tree(a.mathlib_dir, work / "mathlib",
                   ignore_extra=(".lake", "build", ".cache", ".elan"))
        mathlib_args = ["--mathlib-path", "mathlib"]
    elif not a.no_mathlib:
        with preparation_step("Mathlib source"):
            if prepare_mathlib_source(work / "code/lake-manifest.json", work / "mathlib",
                                      a.mathlib_cache_dir):
                mathlib_args = ["--mathlib-path", "mathlib"]

    rubric_dir = repo_dir / "rubrics"
    rubric_repo = os.environ.get("TAUCETI_RUBRICS_REPO", REVIEW_REPO)
    if os.environ.get("TAUCETI_CONF") and rubric_repo != REVIEW_REPO:
        ref = os.environ.get("TAUCETI_RUBRICS_REF", "")
        if not re.fullmatch(r"[0-9a-f]{40}", ref):
            die("A custom rubric repository requires review.rubrics_ref as a full commit SHA")
        rubric_checkout = work / "rubric-source"
        run(["git", "clone", "-q", "--no-checkout", f"https://github.com/{rubric_repo}", str(rubric_checkout)], preparation=True)
        run(["git", "-C", str(rubric_checkout), "checkout", "--detach", ref], preparation=True)
        rubric_dir = rubric_checkout / "rubrics"
        rub_sha, rub_approx = ref, False
    else:
        rub_sha, rub_approx = rubrics_repo_sha(repo_dir)
    # By environment rather than a flag, so a --rubrics-sha pin to an engine predating it still runs.
    # Only the engine's environment: an embedding caller's os.environ must not carry it onward.
    sha, dirty = cli_sha()
    drift, published = rubrics_publication(rubric_dir, rub_sha) if rubric_repo == REVIEW_REPO else (None, None)
    if drift:
        print(f"tauceti-review: WARNING: the rubrics in {repo_dir} differ from {REVIEW_REPO}'s "
              "published main. This review applies them anyway and the scoreboard will say so; "
              "update the checkout unless you are testing a rubric change.", file=sys.stderr)
    if published is False:
        print(f"tauceti-review: WARNING: rubrics commit {rub_sha[:12]} is not on GitHub, so PR "
              "authors cannot read the rubric text this review used.", file=sys.stderr)
    engine_env = {**os.environ, "TAUCETI_CLI_SHA": sha, "TAUCETI_CLI_DIRTY": "1" if dirty else "0",
                  "TAUCETI_REVIEW_REPOSITORY_URL": review_source(a.repo).repository.url,
                  "TAUCETI_RUBRICS_DRIFT": tristate(drift),
                  "TAUCETI_RUBRICS_PUBLISHED": tristate(published)}
    engine_env.pop("TAUCETI_REVIEW_MATHLIB_CACHE", None)
    # Carry the verified CI record into the engine's provenance (scoreboard/thread meta), so the
    # review's start can be compared with the build it was admitted against. Older pinned engines
    # simply ignore these variables.
    # Always overwrite, never inherit a caller's claim: empty values are dropped by meta_block.
    for key, value in {
        "TAUCETI_CI_BUILD": ci_build,
        "TAUCETI_CI_COMPLETED_AT": (ci_verified or {}).get("completed_at") or "",
        "TAUCETI_CI_VERIFIED_AT": (ci_verified or {}).get("verified_at") or "",
        "TAUCETI_CI_IDENTITY": (ci_verified or {}).get("identity") or "",
    }.items():
        if value:
            engine_env[key] = value
        else:
            engine_env.pop(key, None)
    # Shadow outbox lives under the PERSISTENT store, not the throwaway scratch one: if the
    # sync at the end fails, the records must survive the workspace cleanup for a later sync.
    outbox_store = (CACHE_DIR / "store" / a.repo.replace("/", "__")) if a.shadow else store
    outbox = "" if a.no_archive else str(outbox_store / "outbox")
    plan = work / "post_plan.json"
    cmd = [sys.executable, str(repo_dir / "runner" / "review.py"),
           "--repo", a.repo, "--pr", str(a.pr), "--mode", "manual" if a.shadow else a.mode,
           *(["--shadow", "--arm", f"shadow:{a.label}"] if a.shadow else []),
           "--rubrics-dir", str(rubric_dir), "--rubrics-repo", rubric_repo, "--tool-cwd", str(work),
           "--code-path", "code", "--roadmap-path", "roadmap",
           *mathlib_args,
           "--diff-file", str(work / "diff.txt"), "--paths-file", str(work / "paths.z"),
           "--pr-desc-file", str(work / "pr_desc.txt"),
           "--store", str(store), "--head-sha", head, "--base-sha", base,
           "--merge-base-sha", merge_base,
           "--rubrics-sha", rub_sha, *(["--rubrics-sha-approx"] if rub_approx else []),
           *(["--archive-dir", outbox] if outbox else []),
           *(["--submitted-by", a.submitted_by] if a.submitted_by else []),
           "--ci-build", ci_build or "", "--auth", a.auth,
           *(["--require-claude-config-file"] if a.require_claude_config_file else []),
           "--providers", providers, "--daily-budget", "1000000", "--no-post",
           "--agy-model", a.agy_model,
           "--kiro-model", a.kiro_model,
           "--scoreboard-file", str(work / "scoreboard.md"),
           "--threads-dir", str(work / "threads"), "--post-plan-file", str(plan),
           "--replies-json", str(replies_path), "--prior-scoreboard-json", str(prior_board_path)]
    if a.claude_model:
        cmd += ["--claude-model", a.claude_model]
    if a.codex_model:
        cmd += ["--codex-model", a.codex_model]
    for flag, level in efforts.items():
        if level:
            cmd += [flag, level]
    if a.rubrics:
        cmd += ["--rubrics", a.rubrics]
    print("\n=== running review (this calls claude/codex per rubric; takes a few minutes) ===\n",
          file=sys.stderr)
    # Inference can create receipts in --fresh's workspace-local outbox. Keep
    # the original post/inference-failure recovery semantics from this point;
    # ordinary successful completion still removes the workspace below.
    current, current_base = pr_ref_oids(a.repo, a.pr)
    if current != head:
        write_review_result(current, False, outcome='head-changed', expected_head=head)
        return HEAD_CHANGED_EXIT
    posting_transport = publication.post.transport_for(a.repo, int(a.pr), head, {},
                                                       publication.post) if a.post else None
    publisher = posting_transport.identity() if posting_transport else None
    if posting_transport:
        publication.prepare_review(posting_transport, plan)
    context_path = work / 'review-context.json'
    write_context(context_path, dict(json.loads(context_path.read_text()), publisher=publisher, archive_dir=outbox))
    cleanup.pop_all()
    phase['inference'] = True
    r = run(cmd, allow_fail=True, env=inference_environment(engine_env))
    # The engine aborts with PROVIDER_DOWN_EXIT when consecutive rubrics failed because the provider
    # itself is unusable (expired credential, exhausted subscription window). It has already said
    # which, and it deliberately wrote no scoreboard: an outage is not a review verdict and must not
    # reach the PR. Exit on the engine's own diagnosis rather than the generic "command failed", and
    # keep the status distinct so a driving worker can tell "wait and retry" from "this round failed".
    if r.returncode == PROVIDER_DOWN_EXIT:
        sys.exit(PROVIDER_DOWN_EXIT)
    # Likewise a round withheld because the reviewer crashed: the engine's last line names the crash
    # kinds and nothing was rendered to post. Exit on that line rather than a generic "command
    # failed". A driving worker charges it as a failed review, as it did the errored scoreboard.
    if r.returncode == REVIEWER_CRASHED_EXIT:
        publication.cleanup_inputs(work)
        sys.exit(REVIEWER_CRASHED_EXIT)
    if r.returncode != 0:
        if a.post and plan.is_file() and json.loads(plan.read_text()).get('head_sha') == head:
            publication.retain(a.repo, a.pr, plan, store / 'ledger.json', actor=publisher, archive_dir=outbox)
        else:
            publication.cleanup_inputs(work)
        die(f"command failed ({r.returncode}): {' '.join(cmd)}")

    # The review step exits 0 having written a scoreboard on every path this CLI drives (commit /
    # manual / shadow). A clean exit with no scoreboard means the engine did not actually run: a
    # broken or partial engine (e.g. a missing entry point), not a review verdict. Fail at the phase
    # boundary instead of limping on to post a nonexistent plan with a cryptic downstream error.
    sb = (work / "scoreboard.md")
    if not sb.is_file():
        die(f"review step exited cleanly but produced no scoreboard ({sb}); the engine did not run.")
    review_error = not a.shadow and plan.is_file() and json.loads(plan.read_text()).get("review_error", False)
    if not a.shadow and plan.is_file() and json.loads(plan.read_text()).get("review_changed") is False:
        print("Review unchanged: already published; selecting other work.", file=sys.stderr)
        if a.post:
            write_review_result(head, False)
        publication.cleanup_inputs(work)
        context = json.loads((work / 'review-context.json').read_text())
        write_context(work / 'review-context.json', dict(context, complete='unchanged'))
        if not a.keep and not a.workdir:
            shutil.rmtree(work, ignore_errors=True)
        return 0
    if drift:
        ensure_drift_warning(sb)
    print("\n" + "=" * 72)
    print(sb.read_text())
    threads = sorted((work / "threads").glob("*.md")) if (work / "threads").is_dir() else []
    for t in threads:
        print("\n" + "-" * 72 + f"\n[thread] {t.stem}\n")
        print(t.read_text())
    print("=" * 72 + "\n")

    if a.shadow:
        print(f"shadow arm `{a.label}` complete — archived, nothing posted.", file=sys.stderr)
    elif a.post:
        if not plan.is_file():
            die(f"review step exited cleanly but wrote no post plan ({plan}); refusing to post.")
        receipt = publication.retain(a.repo, a.pr, plan, store / "ledger.json", actor=publisher, archive_dir=outbox)
        result = publication.publish(a.repo, receipt, store / "ledger.json")
        if result:
            return result
        print("posted.", file=sys.stderr)
        write_review_result(head, True)
    else:
        print("dry run — nothing posted. Re-run with --post to publish this review.",
              file=sys.stderr)

    # Drain the archive outbox into TauCetiData. Best-effort by design: a push outage keeps the
    # records in <store>/outbox, and the next run (or `archive.py sync` / `--sync-only`) lands them.
    # --no-sync skips this push: the records stay in the outbox for a trusted caller (the worker
    # host) to drain with --sync-only, which is how a network-restricted bubble publishes.
    if outbox and not a.no_sync and pathlib.Path(outbox).is_dir() and os.environ.get("TAUCETI_DATA_REPO", "TauCetiProject/TauCetiData"):
        data_dir = a.data_dir or str(CACHE_DIR / "data" / os.environ.get("TAUCETI_DATA_REPO", "TauCetiProject/TauCetiData").replace("/", "__"))
        r = run([sys.executable, str(repo_dir / "runner" / "archive.py"), "sync",
                 "--store", str(outbox_store), "--data-dir", data_dir], allow_fail=True)
        if r.returncode != 0:
            print("note: archive sync failed; records remain in the outbox and will sync "
                  "on a later run.", file=sys.stderr)

    pending_archive = bool(outbox and pathlib.Path(outbox).resolve().is_relative_to(work.resolve())
                           and any(p.is_file() for p in pathlib.Path(outbox).rglob('*')))
    if pending_archive:
        publication.cleanup_inputs(work)
        print(f'archive records retained in {outbox}; retry with --sync-only --store {outbox_store}',
              file=sys.stderr)
    elif not a.keep and not a.workdir:
        shutil.rmtree(work, ignore_errors=True)
    elif a.keep:
        print(f"workspace kept at {work}", file=sys.stderr)

    if review_error:
        die("review completed with rubric errors; see the scoreboard")


if __name__ == "__main__":
    sys.exit(main())
