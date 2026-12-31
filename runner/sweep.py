#!/usr/bin/env python3
"""Merge sweep: re-drive green PRs the merge queue evicted, so an eviction is never terminal.

auto-merge.yml enqueues a green PR exactly once per triggering event (a push, a `/review` comment, or a
fresh pr-build on that PR). GitHub's merge queue then retests the PR against the CURRENT main and, if
that rebuild fails or the merge group cannot form, EVICTS it (`removed_from_merge_queue`). Nothing then
re-drives an otherwise-idle green PR: no new push/comment/build fires, so it sits enqueued-once,
evicted-once, and stranded — green on every rubric yet never merged. housekeeping.py only CLOSES PRs
(and only blocking ones), so a wedged-but-green PR is closed by nothing; without this sweep it would
strand forever. This runs on a schedule and re-drives them:

  enqueue        The default. For a green-at-head, TauCeti/-only, mergeable PR that targets main and is
                 not already in the queue, re-enqueue it. Cheap: it reuses the EXISTING head-pinned green
                 review (no re-review, no API spend), and the queue's own rebuild-against-main is the
                 real test. This rescues the common case — a transient eviction (a merge group that could
                 not form, or a PR that has fallen behind a moving main but still builds on it).

  update-branch  The escalation. If the queue has already evicted THIS head >= EVICT_ESCALATE times
                 (counted from the PR's removed_from_merge_queue timeline events after the head became
                 current), the queue has proven this commit cannot merge onto main — re-enqueuing only
                 burns another merge_group build. Instead, update the branch onto main: that re-runs the
                 build + review against current main, turning a wedged-green PR into a normal one. Only
                 when the PR is behind main (there is something to update); update-branch merges base into
                 head (the queue squash-merges, so the extra merge commit never reaches main).

  flag           Fork updates are handed to the worker tending the PR: the upstream App cannot
                 write contributor forks. If update-branch conflicts (e.g. two PRs added the same declaration), the PR is
                 left to the worker rebase, not a retry: label it `needs-rebase`, comment once, and
                 stop at this head. Workers use their existing per-PR rebase budget. A new head
                 retires the request. Also used after repeated evictions when NOT behind main.

A `keep` label (also hold/wip/human/do-not-close) opts a PR out. Drafts, non-main bases, and PRs
touching paths outside the merge policy are skipped. Every mutation is gated on DRY_RUN
and bound to the reviewed head, and a real execution failure exits nonzero; benign races (already
queued, head moved) do not. The merge decision is the SAME decide_from_comments the merge-only path
uses, so the sweep can never enqueue something the normal gate would refuse.

With MERGE_BACKEND=direct the sweep merges eligible heads directly, without
queue observations, branch updates or requiring the latest main.

Env: GH_TOKEN (contents+pull-requests+issues+workflows write), REPO (owner/name), optional DRY_RUN=1, EVICT_ESCALATE,
MERGE_PREFIX.
"""
import datetime
import json
import re
import os
import subprocess
import sys
import hashlib
import itertools
import pathlib
import time
from urllib.parse import quote

import backend
import api_budget
from merge_from_scoreboard import decide_from_comments
import signers
from admission_policy import REBASE_MARKER_RE, STALLED_MARKER_RE, rebase_request_heads
from pr_diff import pr_diff
from review import rubrics_for

REPO = os.environ.get("REPO", "")
DRY_RUN = os.environ.get("DRY_RUN") == "1"
FOCUSED = os.environ.get("FOCUSED") == "1"
_sweep_progress = {}
# How many times the queue may evict the SAME head before the sweep stops re-enqueuing and escalates to
# update-branch. 0 prior evictions => first re-enqueue; the queue rebuild is the real test. The default
# (2) gives a transient eviction one more cheap retry before paying for an update-branch + re-review.
EVICT_ESCALATE = int(os.environ.get("EVICT_ESCALATE", "2"))
MERGE_PREFIX = os.environ.get("MERGE_PREFIX", os.environ.get("TAUCETI_LEAN_ROOT", "TauCeti").replace(".", "/") + "/")
# A PR touching these gets the merge queue to itself while it is enqueued (see reservation_holder).
PIN_PATHS = {"lake-manifest.json", "lean-toolchain"}
# How long a holder may hold the queue. Its build takes 83-95 minutes, so an entry much older than
# that is stuck rather than slow, and holding every other merge behind it is the expensive failure.
MAX_HOLD = datetime.timedelta(hours=int(os.environ.get("MAX_HOLD_HOURS", "3")))
# How many times ONE PR may take the queue, across all of its heads. EVICT_ESCALATE bounds retries
# per head only: update_branch makes a NEW head, which resets eviction_cutoff and the count, so a
# chronically-failing bump would otherwise reserve, fail, update, and reserve again without limit.
MAX_RESERVATIONS = int(os.environ.get("MAX_RESERVATIONS", "3"))
# Login of the App this runner acts as; queue removals BY it are reservation cleanup, not evictions.
RESERVATION_ACTOR = os.environ.get("RESERVATION_ACTOR", "tauceti-review-bot")
LAPSED_LABEL = "queue-lapsed"
EXHAUSTED_LABEL = "queue-exhausted"
KEEP_LABELS = {"keep", "hold", "wip", "human", "do-not-close"}
NEEDS_REBASE_LABEL = "needs-rebase"
EPOCH = datetime.datetime(1970, 1, 1, tzinfo=datetime.timezone.utc)
STALLED_COMMENT = (
    "Merge-queue recovery for head `{sha}`: repeated queue evictions, but this branch already "
    "includes current `main`. Diagnose and repair the integration failure; rebasing alone will "
    "not resolve it. An author unable to resolve it should close their own PR with an explanation.\n\n"
    "<!--tauceti-merge-stalled:v1 {head}-->")
REBASE_COMMENT = (
    "Merge-queue recovery for head `{sha}`: {reason} "
    "The author or their worker should merge current `main`, reconcile overlapping declarations, "
    "and push only after the build and axiom checks pass. This request uses the worker's existing "
    "per-PR rebase-attempt budget; if repair cannot resolve the disagreement, close your own PR with an explanation. The sweep will wait on this head "
    "instead of retrying the same operation. A new head returns to normal CI and review. "
    "Workers predating this handoff support need a TauCetiWorker update and restart. "
    "The fork push credential must permit workflow changes inherited from main. "
    "Add `keep` to pause recovery.\n\n<!--tauceti-rebase:v1 {head}-->")


def gh(args):
    return api_budget.run(["gh", *args], capture_output=True, text=True)


def gh_json(args):
    r = gh(args)
    if r.returncode != 0:
        raise RuntimeError(f"gh {' '.join(args)} failed: {r.stderr.strip()}")
    try:
        return json.loads(r.stdout or "null")
    except json.JSONDecodeError as e:
        raise RuntimeError(f"gh {' '.join(args)} returned non-JSON: {e}")


def gh_jsonl(args):
    """Run a `gh api` call whose --jq emits ONE JSON object per line (JSONL) and parse it line by line.
    Paginated array endpoints must be read this way: a bare `gh api --paginate` concatenates each page's
    array (`]` then `[`) into a single invalid-JSON stream, so json.loads would fail once a PR has more
    than one page of comments or timeline events."""
    r = gh(args)
    if r.returncode != 0:
        raise RuntimeError(f"gh {' '.join(args)} failed: {r.stderr.strip()}")
    out = []
    for line in (r.stdout or "").splitlines():
        line = line.strip()
        if line:
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return out


def parse_ts(s):
    if not s:
        return EPOCH
    try:
        return datetime.datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return EPOCH


def has_keep_label(pr):
    return bool({(l.get("name") or "").lower() for l in (pr.get("labels") or [])} & KEEP_LABELS)


# ---- pure decision helpers (unit-tested in tests/test_sweep.py) ----

def eviction_cutoff(head_dt, force_push_dts):
    """Evictions of the CURRENT head are those after the head became current: the later of the head
    commit's own date and the most recent force-push of the head ref. Using force-push events too means
    a force-push back to an older-dated commit still resets the count, instead of inheriting a prior
    head's evictions."""
    return max([head_dt, *force_push_dts])


def count_evictions(events, cutoff, app_login=RESERVATION_ACTOR):
    """removed_from_merge_queue timeline events after `cutoff` — how many times the QUEUE kicked this
    head. The timeline event carries no SHA, so the cutoff is how we scope it to the current head.

    Removals made by our own App are excluded: the reservation dequeues other PRs to clear the way
    for a pin-moving one, and GitHub records that as the same `removed_from_merge_queue` event.
    Counting those would make an innocent booted PR look repeatedly rejected and escalate it to
    update_branch and eventually `needs-rebase`, for something it did not do."""
    return sum(1 for e in events
               if e.get("event") == "removed_from_merge_queue"
               and parse_ts(e.get("created_at")) > cutoff
               and not is_reservation_removal(e.get("actor"), app_login))


def classify_update(returncode, output):
    """Classify an update-branch result into updated / skip (benign race) / conflict / error. A racing
    push and a real merge conflict are BOTH HTTP 422, so check the head-moved messages BEFORE conflict;
    only an explicit conflict message means the PR needs a rebase. Unknown validation 422s are benign
    (retried next sweep); only auth/permission/server faults are real errors."""
    low = output.lower()
    if returncode == 0:
        return "updated"
    if ("expected_head_sha" in low or "head branch was modified" in low or "does not match" in low
            or "head has been modified" in low):
        return "skip"
    if "conflict" in low:
        return "conflict"
    if "422" in low or "unprocessable" in low:
        return "skip"
    return "error"


def is_pin_moving(paths):
    """True if a PR moves the Lake pins. Such a PR's merge-group build rebuilds everything (83-95
    min), so anything landing under it that the new mathlib deprecates evicts it; it gets the queue
    to itself. `merge.py:changed_paths` parses diff text, but queue entries expose files directly."""
    return bool(PIN_PATHS & set(paths or ()))


def reservation_holder(entries, now, max_hold=MAX_HOLD, exhausted=()):
    """Pure policy: which PR, if any, holds the merge queue? Returns its number or None.

    Exactly ONE holder: the pin-moving entry enqueued earliest, so two open bumps cannot dequeue each
    other in a loop — the later one is blocked like any other PR. A holder that has been queued longer
    than `max_hold` has LAPSED (the build takes 83-95 min, so a much older entry is stuck, not slow)
    and stops reserving, as does one whose PR is in `exhausted` (already spent its reservation budget;
    see MAX_RESERVATIONS). `entries` items are dicts with number/enqueued_at/paths.
    """
    pins = [e for e in entries or ()
            if is_pin_moving(e.get("paths")) and e.get("number") not in set(exhausted)]
    pins = [e for e in pins if now - parse_ts(e.get("enqueued_at")) <= max_hold]
    if not pins:
        return None
    return min(pins, key=lambda e: (parse_ts(e.get("enqueued_at")), e.get("number")))["number"]


def is_reservation_removal(actor_login, app_login=RESERVATION_ACTOR):
    """True if a queue removal was made BY US (the reservation dequeuing to clear the queue) rather
    than by the queue rejecting the PR. count_evictions must not count these: GitHub emits
    `removed_from_merge_queue` for API removals too, so an innocent PR booted to make room for a bump
    would otherwise look repeatedly evicted and be escalated to update_branch and `needs-rebase`.

    Compared with any `[bot]` suffix stripped from both sides: an App acting through the API appears
    as its slug in some payloads and as `slug[bot]` in others, and the two must not read as different
    actors here — a miss would silently start counting our own removals as evictions."""
    def bare(s):
        s = (s or "").strip().lower()
        return s[:-5] if s.endswith("[bot]") else s
    return bool(actor_login) and bare(actor_login) == bare(app_login)


# Enqueue outcomes that are NOT failures: the PR is already in the queue (a concurrent auto-merge
# enqueued it first), the head moved, or GitHub does not currently consider it mergeable — all retried
# on a later sweep. GitHub phrases "already queued" as "Pull request is already in the queue", which
# matches neither "already queued" nor "already in the merge queue", so it is listed explicitly.
ENQUEUE_BENIGN = ("already queued", "already in the merge queue", "already in the queue",
                  "expected head", "head has been modified", "not mergeable", "mergeable state",
                  "is not mergeable")


def enqueue_is_benign(output):
    """True if an enqueue's failure output is a benign race (already queued / head moved / not yet
    mergeable) rather than a real fault — those are no-ops a later sweep retries, not failures."""
    low = (output or "").lower()
    return any(b in low for b in ENQUEUE_BENIGN)


def decide_action(*, merge_ok, in_queue, evictions_at_head, behind, escalate=EVICT_ESCALATE):
    """Pure policy: given the merge gate's verdict and the PR's queue history, what should the sweep do?
    Returns (action, reason) with action in {skip, enqueue, update_branch, flag}.

      not green / not TauCeti-only ....... skip (decide_from_comments already refused it)
      already in the merge queue ......... skip (it is progressing)
      evicted < escalate times ........... enqueue (re-enqueue; the queue rebuild is the real test)
      evicted >= escalate, behind main ... update_branch (queue proved this head cannot merge; re-test
                                           + re-review against current main)
      evicted >= escalate, not behind .... flag (an eviction the sweep cannot resolve by updating)

    The merge-queue reservation is NOT decided here: main() skips a reserved-out PR before fetching
    its state, since paying several API calls per PR for a decision we already know would cost more
    than it is worth over the ~90 minutes a bump holds the queue.
    """
    if not merge_ok:
        return "skip", "not mergeable by the gate"
    if in_queue:
        return "skip", "already in the merge queue"
    if evictions_at_head >= escalate:
        if behind > 0:
            return "update_branch", (f"evicted {evictions_at_head}x at this head and {behind} commit(s) "
                                     "behind main; updating onto main to re-test and re-review")
        return "flag", (f"evicted {evictions_at_head}x at this head but not behind main; "
                        "awaiting integration-failure repair")
    return "enqueue", (f"green and not queued ({evictions_at_head} prior eviction(s) at head); "
                       "re-enqueuing")


# ---- gh-backed gather + execute ----

def pr_paths(pr):
    """Every path a PR changes, via the paginated REST endpoint.

    The fallback for a queue entry whose paths one page of the GraphQL `files` connection (100)
    cannot hold. A bump is precisely the PR that exceeds that (the v4.34.0-rc1 bump changed 143
    files), so reading pin-moving-ness from one page would truncate on the one PR it exists for.
    """
    rows = gh_jsonl(["api", "--paginate", f"/repos/{REPO}/pulls/{pr}/files?per_page=100",
                     "--jq", ".[] | {filename}"])
    return [r.get("filename") for r in rows]


def queue_entries():
    """Every merge-queue entry for main: number, PR node id, enqueue time and changed paths.

    FAILS CLOSED. A truncated connection or a partial GraphQL response would otherwise read as "the
    queue is empty" — which, for the reservation, means "no bump is holding it" and lets everything
    merge under a bump. So `hasNextPage` on the entries connection, or any top-level `errors`, raises.

    The queue read itself carries each entry's paths, so a long queue costs one call, not one per
    entry; merge-only reads it on every enqueue and the sweep on every run, under the same quota.
    """
    out = backend.github_entries(REPO, paths=True)
    for entry in out:
        if entry["paths"] is None:
            api_budget.begin_pr()
            entry["paths"] = pr_paths(entry["number"])
    return out


def queue_numbers(entries=None):
    """PR numbers currently in the merge queue for main (skip these — they are already progressing)."""
    return {e["number"] for e in (queue_entries() if entries is None else entries)}


def pull_is_queued(node_id):
    """Read current queue membership for one PR node, failing closed on GraphQL errors."""
    q = gh_json(["api", "graphql", "-f", "query="
                 "query($id:ID!){node(id:$id){... on PullRequest{isInMergeQueue}}}",
                 "-f", f"id={node_id}"])
    if (q or {}).get("errors"):
        raise RuntimeError(f"merge-queue membership query returned errors: {(q or {}).get('errors')}")
    node = (((q or {}).get("data") or {}).get("node") or {})
    return node.get("isInMergeQueue") is True


def dequeue(pr, node_id):
    """Remove a PR from the merge queue, to clear the way for a pin-moving PR's rebuild.

    NOTE the mutation takes `id`, not `pullRequestId` as enqueuePullRequest does, and it is the PULL
    REQUEST's node id, not the queue entry's. Benign outcomes differ from enqueue's too: the entry
    being gone already is a race we lose harmlessly, whereas "not mergeable" is meaningless here, so
    this does not reuse enqueue_is_benign. Auth, permission and server faults stay real failures."""
    if DRY_RUN:
        print(f"[dry-run] would dequeue #{pr}")
        return True
    try:
        if not pull_is_queued(node_id):
            print(f"#{pr}: dequeue not needed (already absent from the queue)")
            return True
    except RuntimeError as e:
        print(f"#{pr}: cannot read queue membership before dequeue: {e}", file=sys.stderr)
        return False
    r = gh(["api", "graphql", "-f", "query="
            "mutation($id:ID!){dequeuePullRequest(input:{id:$id}){mergeQueueEntry{position}}}",
            "-f", f"id={node_id}"])
    out = (r.stdout or "") + (r.stderr or "")
    low = out.lower()
    if r.returncode == 0 and "errors" not in low:
        print(f"dequeued #{pr} (making way for the pin-moving PR)")
        return True
    if any(b in low for b in ("not in the queue", "not in the merge queue", "already merged",
                              "could not resolve", "not found")):
        print(f"#{pr}: dequeue not applied (benign — already gone): {out.strip()}")
        return True
    try:
        if not pull_is_queued(node_id):
            print(f"#{pr}: dequeue raced with another removal; already absent")
            return True
    except RuntimeError as e:
        print(f"#{pr}: cannot re-read queue membership after dequeue failure: {e}", file=sys.stderr)
        return False
    print(f"#{pr}: unexpected dequeue failure: {out.strip()}", file=sys.stderr)
    return False


def reservations_spent(pr):
    """How many times this PR has been kicked out of the queue, across ALL of its heads.

    This is the reservation budget, and it must be per PR rather than per head: EVICT_ESCALATE
    bounds retries at one head only, and its escalation (update_branch) creates a NEW head, which
    moves eviction_cutoff and resets that count to zero. Without a per-PR bound a chronically
    failing bump would reserve, fail, update, and reserve again indefinitely, holding roughly half
    of all queue time. Our own reservation removals are excluded, as in count_evictions."""
    tl = gh_jsonl(["api", "--paginate", f"/repos/{REPO}/issues/{pr}/timeline?per_page=100",
                   "--jq", ".[] | {event, created_at, actor: .actor.login}"])
    return sum(1 for e in tl if e.get("event") == "removed_from_merge_queue"
               and not is_reservation_removal(e.get("actor")))


def mark(pr, label):
    """Add a label, creating it if the repo lacks it. Idempotent enough for a per-run notice."""
    if DRY_RUN:
        print(f"[dry-run] would label #{pr} {label}")
        return True
    r = gh(["pr", "edit", str(pr), "--repo", REPO, "--add-label", label])
    if r.returncode != 0:
        gh(["label", "create", label, "--repo", REPO, "--force", "--color", "D93F0B",
            "--description", "Merge-queue reservation: released, see the sweep log"])
        r = gh(["pr", "edit", str(pr), "--repo", REPO, "--add-label", label])
    if r.returncode != 0:
        print(f"#{pr}: could not label {label}: {r.stderr.strip()}", file=sys.stderr)
        return False
    return True


def reconcile_reservation(entries, holder):
    """Enforce the reservation: with a holder present, no other entry may sit in the queue.

    Run on EVERY invocation, not only just after enqueuing the holder. The two enqueue paths
    (this sweep and merge-only.yml) mutate the queue independently, so a check-then-act race can
    leave an ordinary entry beside the holder; reconciling converges without a lock, and it also
    recovers when a job dies between enqueuing the holder and clearing the queue."""
    if not backend.allow(REPO, "queue"):
        return 0
    failures = 0
    for e in entries:
        api_budget.begin_pr()
        if e["number"] != holder:
            failures += not api_budget.check_result(dequeue(e["number"], e["node_id"]))
    return failures


def status_states(rollup):
    """Read authoritative commit STATUSES posted by trusted base CI from
    a statusCheckRollup. Missing -> '' -> the gate refuses (decide_merge)."""
    def state(ctx):
        for s in rollup or []:
            if s.get("__typename") == "StatusContext" and s.get("context") == ctx:
                return s.get("state") or ""
        return ""
    return state("build"), state("bump-guard"), state("scope")


def current_head(pr):
    """The PR's head right now — re-read just before acting so a push mid-sweep is never acted on."""
    return (gh_json(["pr", "view", str(pr), "--repo", REPO, "--json", "headRefOid"]) or {}).get("headRefOid", "")


def merge_base_now(pr, head):
    """The merge base of the PR's CURRENT base and `head`, re-read just before acting: a retarget
    or a rewritten base changes the reviewed diff under the same head, and enqueueing binds only the
    head. Raises RuntimeError when it cannot be read or the PR no longer targets main."""
    v = gh_json(["pr", "view", str(pr), "--repo", REPO, "--json", "baseRefName,baseRefOid"]) or {}
    if v.get("baseRefName") != os.environ.get("TAUCETI_BASE_BRANCH", "main") or not v.get("baseRefOid"):
        raise RuntimeError(f"base is now {v.get('baseRefName') or 'unknown'}, not main")
    cmp = gh_json(["api", f"/repos/{REPO}/compare/{v['baseRefOid']}...{head}?per_page=1"]) or {}
    merge_base = (cmp.get("merge_base_commit") or {}).get("sha") or ""
    if not merge_base:
        raise RuntimeError("no merge base from the compare API")
    return merge_base


def recheck_after_enqueue(pr, node_id, head, merge_base):
    """Re-read the merge base straight after enqueueing (the mutation binds only the head) and
    dequeue if it moved or can no longer be read, so a retarget or base rewrite racing the enqueue
    never leaves the PR queued on a review of another diff. Returns False only on a failed dequeue."""
    try:
        if merge_base_now(pr, head) == merge_base:
            return True
        why = "moved"
    except RuntimeError as e:
        why = f"could not be re-read ({e})"
    print(f"#{pr}: merge base {why} while enqueueing; dequeuing")
    return dequeue(pr, node_id)


def enqueue(pr, node_id, head):
    """Hand the PR to the merge queue, bound to the reviewed head (expectedHeadOid rejects a racing
    push). Benign outcomes (already queued, head moved, not yet mergeable) are not failures."""
    if not backend.allow(REPO, "queue"):
        return True
    if DRY_RUN:
        print(f"[dry-run] would enqueue #{pr} ({head[:7]})")
        return True
    r = gh(["api", "graphql", "-f", "query="
            "mutation($prId:ID!,$headOid:GitObjectID!){enqueuePullRequest("
            "input:{pullRequestId:$prId,expectedHeadOid:$headOid}){mergeQueueEntry{position state}}}",
            "-f", f"prId={node_id}", "-f", f"headOid={head}"])
    out = (r.stdout or "") + (r.stderr or "")
    if r.returncode == 0 and "errors" not in out.lower():
        print(f"enqueued #{pr}: {out.strip()}")
        return True
    if enqueue_is_benign(out):
        print(f"#{pr}: enqueue not applied (benign — a later sweep retries): {out.strip()}")
        return True
    print(f"#{pr}: unexpected enqueue failure: {out.strip()}", file=sys.stderr)
    return False


def update_branch(pr, head):
    """Update the PR branch onto current main (merge base into head), bound to the reviewed head. Returns
    classify_update's verdict: updated / skip (benign race) / conflict / error."""
    if DRY_RUN:
        print(f"[dry-run] would update-branch #{pr} onto main")
        return "updated"
    r = gh(["api", "--method", "PUT", f"/repos/{REPO}/pulls/{pr}/update-branch",
            "-f", f"expected_head_sha={head}"])
    verdict = classify_update(r.returncode, (r.stdout or "") + (r.stderr or ""))
    msg = ((r.stdout or "") + (r.stderr or "")).strip()
    if verdict == "error":
        print(f"#{pr}: unexpected update-branch failure: {msg}", file=sys.stderr)
    else:
        print(f"#{pr}: update-branch -> {verdict}: {msg}")
    return verdict


def flag(pr, head, comments, *, worker=True, reason="This head needs reconciliation against main after repeated queue evictions."):
    """Publish a head-bound handoff before labelling it, repairing partial failures on retry."""
    if DRY_RUN:
        action = "request worker reconciliation" if worker else "request integration-failure repair (already up to date)"
        print(f"[dry-run] would {action} for #{pr} ({head[:7]}): {reason}")
        return True
    if head not in rebase_request_heads(comments, stalled=not worker):
        template = REBASE_COMMENT if worker else STALLED_COMMENT
        c = gh(["pr", "comment", str(pr), "--repo", REPO, "--body",
                template.format(sha=head[:7], head=head, reason=reason)])
        if c.returncode != 0:
            print(f"#{pr}: handoff comment failed: {c.stderr.strip()}", file=sys.stderr)
            return False
    r = gh(["pr", "edit", str(pr), "--repo", REPO, "--add-label", NEEDS_REBASE_LABEL])
    if r.returncode != 0:
        gh(["label", "create", NEEDS_REBASE_LABEL, "--repo", REPO, "--force", "--color", "D93F0B",
            "--description", "Merge recovery requested; use keep to pause"])
        r = gh(["pr", "edit", str(pr), "--repo", REPO, "--add-label", NEEDS_REBASE_LABEL])
    if r.returncode != 0:
        print(f"#{pr}: handoff label failed: {r.stderr.strip()}", file=sys.stderr)
        return False
    print(f"flagged #{pr} {NEEDS_REBASE_LABEL} at {head[:7]}")
    return True


def reconcile_rebase_request(pr, head, labels, comments):
    """Wait on a pending head; clear our stale label after a push, before reading readiness.

    Returns waiting / ready / error. No recorded request means a human/legacy label
    that this helper must not remove.
    """
    worker_heads = rebase_request_heads(comments)
    requested = worker_heads | rebase_request_heads(comments, stalled=True)
    labelled = NEEDS_REBASE_LABEL in {(l.get("name") or "").lower() for l in labels}
    if head in requested:
        if not labelled and not flag(pr, head, comments, worker=head in worker_heads):
            return "error"
        actor = "its worker to reconcile" if head in worker_heads else "integration-failure repair at"
        print(f"#{pr}: waiting for {actor} head {head[:7]}")
        return "waiting"
    if labelled and requested:
        if DRY_RUN:
            print(f"[dry-run] would clear stale {NEEDS_REBASE_LABEL} from #{pr}")
        else:
            if current_head(pr) != head:
                return "waiting"
            r = gh(["pr", "edit", str(pr), "--repo", REPO, "--remove-label", NEEDS_REBASE_LABEL])
            if r.returncode != 0:
                return "error"
    return "ready"


def recover_branch(pr, head, is_fork, comments):
    """The upstream installation cannot write a fork; its own worker has that access."""
    if is_fork is True:
        return flag(pr, head, comments, reason=(
            "The upstream App cannot update this contributor-owned fork. "
            "This is an access boundary, not evidence of a merge conflict."))
    if is_fork is not False:
        print(f"#{pr}: cannot determine head-repository ownership; refusing update", file=sys.stderr)
        return False
    res = update_branch(pr, head)
    if res == "conflict":
        return flag(pr, head, comments, reason="Updating this branch onto main hit a merge conflict.")
    return res != "error"


def open_prs():
    pages = gh_json(["api", "--paginate", "--slurp", f"repos/{REPO}/pulls?state=open&base=main&per_page=100"])
    if not isinstance(pages, list) or any(not isinstance(page, list) for page in pages):
        raise RuntimeError("incomplete open PR listing")
    return [{**p, "isDraft": p["draft"]} for page in pages for p in page]


def read_sweep_progress():
    path = os.environ.get("SWEEP_PROGRESS_FILE")
    if path:
        try:
            data = json.loads(pathlib.Path(path).read_text())
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return {}


def remember_sweep_attempt(pr):
    path = os.environ.get("SWEEP_PROGRESS_FILE")
    if not path or DRY_RUN:
        return
    _sweep_progress[str(pr["number"])] = {
        "head": (pr.get("head") or {}).get("sha"), "at": time.time()}
    try:
        target = pathlib.Path(path)
        pending = target.with_suffix(".tmp")
        pending.write_text(json.dumps(_sweep_progress))
        pending.replace(target)
    except Exception:
        # Scheduling hints never authorize a merge or gate publication. Losing
        # the cache can repeat reads, but cannot stop this run from proceeding.
        print("merge-sweep: progress checkpoint unavailable; continuing", file=sys.stderr)


def candidates(prs, queue_prs, bors_prs, *, admit=True):
    """Labels select work, never authorize it. Existing approvals go first, then alternate
    with labelled PRs: a bounded run covers far fewer PRs than a busy queue holds, so the queue
    placed wholly ahead would strand every green PR awaiting admission, including those refused
    during a backend handoff.

    Hourly background ordering changes so a bounded run does not always strand the
    same old PRs. Both main queues are inspected under either backend selection.
    """
    global _sweep_progress
    opened = {str(p["number"]) for p in prs}
    _sweep_progress = {k: v for k, v in read_sweep_progress().items() if k in opened}
    active = set(queue_prs) | set(bors_prs)
    priority, hinted, background = [], [], []
    for p in prs:
        labels = {(l.get("name") or "").lower() for l in p.get("labels", [])}
        if p["number"] in active:
            priority.append(p)
        elif not p.get("isDraft") and not has_keep_label(p):
            if labels & {"ready-to-merge", NEEDS_REBASE_LABEL}:
                hinted.append(p)
            else:
                background.append(p)
    if background:
        hour = int(datetime.datetime.now(datetime.timezone.utc).timestamp() // 3600)
        background.sort(key=lambda p: hashlib.sha256(f"{hour}:{p['number']}".encode()).digest())
    # Vary ordering within each priority tier too: a large batch or waiting queue must
    # not monopolize every bounded heartbeat with the same first few PRs.
    slot = int(datetime.datetime.now(datetime.timezone.utc).timestamp() // 300)
    for group in (priority, hinted):
        if group:
            group.sort(key=lambda p: hashlib.sha256(f"{slot}:{p['number']}".encode()).digest())
    if os.environ.get("SWEEP_PROGRESS_FILE"):
        def last_attempt(pr):
            previous = _sweep_progress.get(str(pr["number"]))
            if not isinstance(previous, dict) or previous.get("head") != (pr.get("head") or {}).get("sha"):
                return 0
            stamp = previous.get("at")
            return stamp if isinstance(stamp, (int, float)) else 0
        # Resume unfinished coverage across hosted jobs. A changed head is new
        # work; an attempted PR moves behind untouched peers in its own tier.
        for group in (priority, hinted, background):
            group.sort(key=last_attempt)
    # With admission paused, spend the bounded run on existing approvals first.
    # Published eligibility describes the reviewed head independently of the
    # backend; live backend/drain guards still decide whether it can be admitted.
    if not admit:
        return priority + hinted + ([] if FOCUSED else background)
    alternated = [p for pair in itertools.zip_longest(priority, hinted) for p in pair if p is not None]
    return alternated + ([] if FOCUSED else background)


def bors_approved_prs():
    try:
        observation = backend.bors_observation()
        return {m["pr"] for b in observation["batches"] for m in b["members"]} | \
            {m["pr"] for m in observation["held"]}
    except Exception as e:
        # Full fallback preserves revocation checks when membership is unknown.
        # The budget still bounds work; this does not grant any admissions.
        print(f"merge-sweep: bors membership unavailable ({e}); full fallback", file=sys.stderr)
        return None


def withdraw_both(pr, node_id, head):
    # Both attempts are made even if the first fails. Backend selection is irrelevant.
    quota_error = None
    try:
        ok = dequeue(pr, node_id)
    except api_budget.Exhausted as e:
        quota_error, ok = e, False
        api_budget.check_result(False)
    try:
        backend.publish_eligibility(REPO, pr, head, False, dry_run=DRY_RUN)
    except api_budget.Exhausted as e:
        quota_error = e
        api_budget.check_result(False)
    except Exception as e:
        print(f"#{pr}: bors revocation failed: {e}", file=sys.stderr)
        ok = False
    if quota_error:
        raise quota_error
    return ok


def sweep_bors(prs, admit=True):
    failures = 0
    eligible = 0
    for p in prs:
        api_budget.begin_pr()
        n = p["number"]
        try:
            v = gh_json(["pr", "view", str(n), "--repo", REPO, "--json",
                         "headRefOid,baseRefName,baseRefOid,id,labels,statusCheckRollup"])
            if v["baseRefName"] != os.environ.get("TAUCETI_BASE_BRANCH", "main"):
                continue
            head = v["headRefOid"]
            comments = gh_jsonl(["api", "--paginate", f"/repos/{REPO}/issues/{n}/comments?per_page=100",
                                 "--jq", ".[] | {body, updated_at, created_at, author: .user.login}"])
            mb = merge_base_now(n, head)
            paths = pr_diff(REPO, n, head, mb)
            build, bump, scope = status_states(v.get("statusCheckRollup"))
            decision = decide_from_comments(comments, head, set(rubrics_for(REPO, n)), paths, build, bump,
                                            MERGE_PREFIX, scope=scope, merge_base_sha=mb,
                                            signers=swept_signers())
            if current_head(n) != head or merge_base_now(n, head) != mb:
                continue
            if decision.get("review_safe") is not True:
                failures += not api_budget.check_result(withdraw_both(n, v["id"], head))
            else:
                paused = p.get("isDraft") or has_keep_label(p) or has_keep_label(v)
                if not paused:
                    handoff = reconcile_rebase_request(n, head, v.get("labels") or [], comments)
                    if handoff != "ready":
                        api_budget.check_result(handoff != "error")
                        failures += handoff == "error"
                        continue
                if decision.get("merge") is True:
                    eligible += 1
                    backend.publish_eligibility(REPO, n, head, None if paused else True,
                                                is_pin_moving(paths), DRY_RUN, mb,
                                                reason=decision.get("reason", ""))
                    if not DRY_RUN and merge_base_now(n, head) != mb:
                        failures += not api_budget.check_result(withdraw_both(n, v["id"], head))
                else:
                    backend.publish_eligibility(REPO, n, head, None, is_pin_moving(paths), DRY_RUN, mb,
                                                reason=decision.get("reason", ""))
        except api_budget.Exhausted:
            raise
        except Exception as e:
            print(f"#{n}: bors reconciliation failed: {e}", file=sys.stderr)
            api_budget.check_result(False)
            failures += 1
        finally:
            remember_sweep_attempt(p)
    backend.log(backend="bors", candidates=len(prs), eligible=eligible, dry_run=DRY_RUN)
    return 1 if failures else 0


def sweep_direct(prs):
    """Retry the same direct merge gate; no queues, rebases or base-freshness requirement."""
    from direct_merge import merge
    failures = 0
    for p in candidates(prs, set(), set()):
        api_budget.begin_pr()
        n = p["number"]
        try:
            v = gh_json(["pr", "view", str(n), "--repo", REPO, "--json",
                         "headRefOid,baseRefName,baseRefOid,statusCheckRollup"])
            if v.get("baseRefName") != backend.BASE_BRANCH:
                continue
            head = v["headRefOid"]
            comments = gh_jsonl(["api", "--paginate", f"repos/{REPO}/issues/{n}/comments?per_page=100",
                                 "--jq", ".[] | {body, updated_at, created_at, author: .user.login}"])
            cmp = gh_json(["api", f"repos/{REPO}/compare/{v['baseRefOid']}...{head}?per_page=1"])
            mb = cmp["merge_base_commit"]["sha"]
            paths = pr_diff(REPO, n, head, mb)
            build, bump, scope = status_states(v.get("statusCheckRollup"))
            decision = decide_from_comments(comments, head, set(rubrics_for(REPO, n)), paths,
                                            build, bump, MERGE_PREFIX, scope=scope, merge_base_sha=mb,
                                            signers=swept_signers())
            merge(REPO, n, decision, mb, dry_run=DRY_RUN)
        except api_budget.Exhausted:
            raise
        except (RuntimeError, KeyError) as e:
            print(f"#{n}: direct merge failed ({e})", file=sys.stderr)
            api_budget.check_result(False)
            failures += 1
        finally:
            remember_sweep_attempt(p)
    return 1 if failures else 0


def swept_signers():
    """The signers of the repository being swept, whichever project the environment names."""
    return signers.resolve(signers.configured(REPO))


def main():
    if not REPO:
        print("merge-sweep: REPO env is required", file=sys.stderr)
        return 1
    # Resolve before reading any PR: an unresolved set would read every board as unsigned and
    # withdraw every queued approval.
    try:
        swept_signers()
    except api_budget.Exhausted:
        raise
    except Exception as e:
        print(f"merge-sweep: scoreboard signers unavailable ({e}); not reconciling", file=sys.stderr)
        api_budget.check_result(False)
        return 1
    try:
        mode = backend.selected(REPO)["backend"]
    except api_budget.Exhausted:
        raise
    except Exception as e:
        backend.log(reason="observation_unavailable", error=str(e))
        api_budget.check_result(False)
        mode = "unknown"
    prs = open_prs()
    if mode == "direct":
        return sweep_direct(prs)
    bors_prs = bors_approved_prs()
    queue_prs = set()
    membership_unknown = bors_prs is None
    if FOCUSED or mode != "queue":
        try:
            queue_prs = {e["number"] for e in backend.github_entries(REPO)}
        except api_budget.Exhausted:
            raise
        except Exception as e:
            print(f"merge-sweep: queue membership unavailable ({e}); full fallback", file=sys.stderr)
            membership_unknown = True
    # Incomplete observations expand withdrawal checks; they never grant admission.
    bors_priority = {p["number"] for p in prs} if membership_unknown else bors_prs
    selected_prs = candidates(prs, queue_prs, bors_priority, admit=mode == "bors")
    if mode == "bors":
        return sweep_bors(selected_prs)
    if mode == "unknown":
        return sweep_bors(selected_prs, admit=False)
    failures = 0
    suffix = " [dry-run]" if DRY_RUN else ""
    try:
        entries = queue_entries()
        in_queue = queue_numbers(entries)
    except api_budget.Exhausted:
        raise
    except RuntimeError as e:
        print(f"merge-sweep: cannot read the merge queue ({e}); attempting withdrawals", file=sys.stderr)
        api_budget.check_result(False)
        sweep_bors(candidates(prs, {p["number"] for p in prs}, set()), admit=False)
        return 1
    # Queued PRs need withdrawal checks even when draft/keep pauses admissions.
    cand = candidates(prs, in_queue, bors_priority)
    print(f"merge-sweep: {len(cand)} candidate PR(s); {len(in_queue)} already queued{suffix}")

    if not backend.allow(REPO, "queue"):
        print("merge-sweep: native reservation/recovery deferred during drainage")
        return sweep_bors(candidates(prs, in_queue, bors_priority, admit=False), admit=False)

    # The merge-queue reservation. A pin-moving PR rebuilds everything (83-95 min), and anything
    # landing under it that the new mathlib deprecates evicts it, so it gets the queue to itself.
    labels_by_pr = {p["number"]: {(l.get("name") or "").lower() for l in (p.get("labels") or [])}
                    for p in prs}
    exhausted = {n for n, ls in labels_by_pr.items() if EXHAUSTED_LABEL in ls}
    now = datetime.datetime.now(datetime.timezone.utc)
    holder = reservation_holder(entries, now, MAX_HOLD, exhausted)
    if holder is not None:
        api_budget.begin_pr()
    if holder is not None and reservations_spent(holder) >= MAX_RESERVATIONS:
        print(f"#{holder}: has taken the merge queue {MAX_RESERVATIONS}x without landing; "
              f"labelling {EXHAUSTED_LABEL} and releasing the queue")
        failures += not api_budget.check_result(mark(holder, EXHAUSTED_LABEL))
        exhausted.add(holder)
        holder = reservation_holder(entries, now, MAX_HOLD, exhausted)
    # A pin-moving entry too old to be merely slow is stuck: release the queue and say so.
    for e in entries:
        api_budget.begin_pr()
        if (is_pin_moving(e.get("paths")) and e["number"] != holder
                and e["number"] not in exhausted
                and now - parse_ts(e.get("enqueued_at")) > MAX_HOLD):
            print(f"#{e['number']}: held the merge queue longer than {MAX_HOLD}; "
                  f"dequeuing and labelling {LAPSED_LABEL}")
            failures += not api_budget.check_result(dequeue(e["number"], e["node_id"]))
            failures += not api_budget.check_result(mark(e["number"], LAPSED_LABEL))
    if holder is not None:
        print(f"merge-sweep: merge queue reserved for pin-moving #{holder}; "
              "clearing other entries and holding new ones")
        failures += reconcile_reservation(entries, holder)
        cand = candidates(prs, in_queue, bors_priority, admit=False)

    for p in cand:
        api_budget.begin_pr()
        n = p["number"]
        try:
            v = gh_json(["pr", "view", str(n), "--repo", REPO, "--json",
                         "headRefOid,baseRefName,baseRefOid,id,labels,statusCheckRollup,"
                         "isCrossRepository"])
            head = v["headRefOid"]
            if (v.get("baseRefName") or "") != os.environ.get("TAUCETI_BASE_BRANCH", "main"):
                continue   # the sweep only drives PRs targeting main (the merge queue is main's)
            comments = gh_jsonl(["api", "--paginate", f"/repos/{REPO}/issues/{n}/comments?per_page=100",
                                 "--jq", ".[] | {body, updated_at, created_at, author: .user.login}"])
            paused = p.get("isDraft") or has_keep_label(p) or has_keep_label(v)
            active_approval = n in in_queue or n in bors_priority
            if not paused and not active_approval:
                handoff = reconcile_rebase_request(n, head, v.get("labels") or [], comments)
                if handoff != "ready":
                    api_budget.check_result(handoff != "error")
                    failures += handoff == "error"
                    continue
            # The merge base binds the review to the diff it judged; the changed paths come from
            # the same git helper as merge-only (`gh pr diff` refuses >300 files). pr_diff's git
            # calls are time- and size-bounded and raise RuntimeError, so one PR cannot stall or
            # kill the sweep.
            cmp = gh_json(["api", f"/repos/{REPO}/compare/{v['baseRefOid']}...{head}?per_page=1"])
            merge_base = ((cmp or {}).get("merge_base_commit") or {}).get("sha") or ""
            if not merge_base:
                raise RuntimeError("no merge base from the compare API")
            paths = pr_diff(REPO, n, head, merge_base)
            ci_build, bump_guard, scope = status_states(v.get("statusCheckRollup"))
            required = set(rubrics_for(REPO, n))
            decision = decide_from_comments(comments, head, required, paths, ci_build, bump_guard,
                                            MERGE_PREFIX, scope=scope, merge_base_sha=merge_base,
                                            signers=swept_signers())
            if decision.get("review_safe", True) is not True:
                failures += not api_budget.check_result(withdraw_both(n, v["id"], head))
                continue
            backend.publish_eligibility(REPO, n, head, True if decision.get("merge") and not paused else None,
                                 is_pin_moving(paths), DRY_RUN, merge_base, reason=decision.get("reason", ""))
            if paused:
                continue
            if active_approval:
                handoff = reconcile_rebase_request(n, head, v.get("labels") or [], comments)
                if handoff != "ready":
                    api_budget.check_result(handoff != "error")
                    failures += handoff == "error"
                    continue
            if holder is not None:
                print(f"#{n}: skip admission — merge queue reserved for pin-moving #{holder}")
                continue
            if n in in_queue:
                continue
            if not decision["merge"]:
                continue   # not green at head / not TauCeti-only — the normal gate would not merge it
            head_dt = parse_ts((gh_json(["api", f"/repos/{REPO}/commits/{head}"]) or {})
                               .get("commit", {}).get("committer", {}).get("date"))
            tl = gh_jsonl(["api", "--paginate", f"/repos/{REPO}/issues/{n}/timeline?per_page=100",
                           "--jq", ".[] | {event, created_at, actor: .actor.login}"])
            force_pushes = [parse_ts(e.get("created_at")) for e in tl
                            if e.get("event") == "head_ref_force_pushed"]
            evicted = count_evictions(tl, eviction_cutoff(head_dt, force_pushes))
            behind = 0
            if evicted >= EVICT_ESCALATE:
                # The review uses the recorded base OID; recovery compares with the current branch tip.
                branch = quote(v["baseRefName"], safe="")
                current = gh_json(["api", f"/repos/{REPO}/compare/{branch}...{head}?per_page=1"])
                behind = current.get("behind_by") if isinstance(current, dict) else None
                if type(behind) is not int or behind < 0:
                    raise RuntimeError("no valid behind count from the current-base compare API")
        except api_budget.Exhausted:
            raise
        except (RuntimeError, KeyError, IndexError) as e:
            print(f"#{n}: state fetch failed ({e}); skipping this round", file=sys.stderr)
            continue
        finally:
            remember_sweep_attempt(p)
        action, reason = decide_action(merge_ok=True, in_queue=False, evictions_at_head=evicted,
                                       behind=behind)
        # Re-read the head and the merge base right before acting: if a push, a retarget or a base
        # rewrite landed during the sweep, the decision (and the green review) is for a diff that is no
        # longer current — skip rather than act on it.
        if action != "skip" and not DRY_RUN:
            try:
                if current_head(n) != head:
                    print(f"#{n}: head moved during the sweep; skipping")
                    continue
                if merge_base_now(n, head) != merge_base:
                    print(f"#{n}: merge base moved during the sweep (retargeted or base rewritten); "
                          "skipping")
                    continue
            except RuntimeError as e:
                print(f"#{n}: head/merge-base re-check failed ({e}); skipping", file=sys.stderr)
                continue
        print(f"#{n} ({head[:7]}): {action} — {reason}")
        if action == "enqueue":
            failures += not api_budget.check_result(enqueue(n, v["id"], head))
            if not DRY_RUN:
                failures += not api_budget.check_result(recheck_after_enqueue(n, v["id"], head, merge_base))
        elif action == "update_branch":
            failures += not api_budget.check_result(recover_branch(n, head, v.get("isCrossRepository"), comments))
        elif action == "flag":
            failures += not api_budget.check_result(flag(n, head, comments, worker=False))

    if failures:
        print(f"merge-sweep: {failures} action(s) failed", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    try:
        api_budget.configure(FOCUSED)
        sys.exit(main())
    except api_budget.Exhausted as e:
        sys.exit(api_budget.defer(e))
    except RuntimeError as e:
        print(f"merge-sweep: {e}", file=sys.stderr)
        sys.exit(1)
    finally:
        print(json.dumps({"schema": "tauceti-merge.api-usage/v1", "focused": FOCUSED,
                          "gh_invocations": api_budget.calls,
                          "invocation_limit": api_budget.limit,
                          "action_failures": api_budget.failures,
                          "rate_limited": api_budget.rate_limited}))
