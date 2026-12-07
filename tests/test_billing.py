#!/usr/bin/env python3
"""Characterization test for the run_one billing/persistence loop in review.py.

The CI suite covers pricing, posting, and coordination, but nothing exercised the per-rubric
spend loop: cost accumulation, the per-call daily-budget reservation, the block halt, incremental
ledger persistence, and the appended round record. This pins that observable behaviour (with the
reviewer subprocesses stubbed, so no spend and no network) so the run_one -> run_rubric/Ledger
refactor can be verified behaviour-preserving.

Run: python3 tests/test_billing.py   (exit 0 = pass, 1 = fail)
"""
import contextlib
import io
import json
import pathlib
import re
import sys
import tempfile

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "runner"))
import review  # noqa: E402  (runner/ on path; same import the engine uses)

HEAD = "a" * 40
COST = 0.01
_VERDICTS = {}   # rubric -> "approve" | "request_changes" | "block"; set per scenario


def _fake_runner(prompt, cwd, model, env):
    """Stand in for run_claude/run_codex/run_pi: find which rubric this prompt is for (each rubric
    file carries an ANGLE:<name> sentinel), echo the one-time marker, and emit the desired verdict."""
    marker = re.search(r"TAUCETI-VERDICT-\w+", prompt).group(0)
    rubric = re.search(r"ANGLE:(\S+)", prompt).group(1)
    verdict = _VERDICTS.get(rubric, "approve")
    vo = {"verdict": verdict, "summary": f"{rubric} says {verdict}",
          "findings": ([{"file": f"code/{rubric}.lean", "what": "x"}]
                       if verdict != "approve" else [])}
    text = ("unparseable reviewer output" if verdict == "error"
            else f"analysis for {rubric}\n{marker}\n{json.dumps(vo)}")
    return {"returncode": 0, "text": text, "cost_usd": COST,
            "usage": {"input_tokens": 100, "cached_input_tokens": 0, "output_tokens": 50}}


def _install_stubs():
    review.run_claude = _fake_runner
    review.run_codex = _fake_runner
    review.run_pi = _fake_runner
    review.reviewer_env = lambda provider, keys, subscription=False: ({}, None)
    review.cleanup_rev_home = lambda home: None
    review.sweep_rev_homes = lambda *a, **k: None


def _workspace(rubrics):
    d = pathlib.Path(tempfile.mkdtemp(prefix="tauceti-billing-"))
    rd = d / "rubrics"; rd.mkdir()
    (rd / "_common.md").write_text("common rubric preamble\n")
    for r in rubrics:
        (rd / f"{r}.md").write_text(f"ANGLE:{r}\nreview angle for {r}\n")
    (d / "diff.txt").write_text("diff --git a/code/x.lean b/code/x.lean\n+x\n")
    (d / "code").mkdir()
    store = d / "store"; store.mkdir()
    return d, rd, store


def _seed(store, state, rounds=None, **pr_fields):
    pr = {"rounds": rounds or [], "state": state, "scoreboard_comment_id": 500, **pr_fields}
    (store / "ledger.json").write_text(json.dumps({"days": {}, "prs": {"1": pr}}, indent=2))


def _run(store, rd, diff, *, mode, rubrics, daily_budget=5.0, max_call_cost=1.0, extra=None):
    argv = ["review", "--pr", "1", "--repo", "Owner/Repo", "--rubrics", ",".join(rubrics),
            "--rubrics-dir", str(rd), "--tool-cwd", str(store.parent / "code"),
            "--diff-file", str(diff), "--store", str(store), "--head-sha", HEAD,
            "--mode", mode, "--auth", "subscription", "--no-post", "--providers", "claude",
            "--daily-budget", str(daily_budget), "--max-call-cost", str(max_call_cost)]
    if extra:
        argv += extra
    old = sys.argv
    sys.argv = argv
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            review.main()
    finally:
        sys.argv = old
    return json.loads((store / "ledger.json").read_text())


fails = 0


def check(name, got, want):
    global fails
    ok = got == want
    print(f"  [{'OK ' if ok else 'FAIL'}] {name}" + ("" if ok else f"  got={got!r} want={want!r}"))
    if not ok:
        fails += 1


def today():
    return review.today()


def main():
    _install_stubs()

    # --- A: manual, both approve → both run, all green, spend = 2*COST, one round ---
    print("A. manual, all approve")
    _VERDICTS.clear(); _VERDICTS.update(correctness="approve", reuse="approve")
    d, rd, store = _workspace(["correctness", "reuse"])
    plan_path = d / "plan.json"
    led = _run(store, rd, d / "diff.txt", mode="manual", rubrics=["correctness", "reuse"],
               extra=["--post-plan-file", str(plan_path)])
    check("clean review signals no error", json.loads(plan_path.read_text())["review_error"], False)
    pr = led["prs"]["1"]
    check("spend = 2*COST", round(led["days"][today()], 6), round(2 * COST, 6))
    check("one round recorded", len(pr["rounds"]), 1)
    check("round ran both", pr["rounds"][0]["ran"], ["correctness", "reuse"])
    check("round cost", round(pr["rounds"][0]["cost"], 6), round(2 * COST, 6))
    check("not halted", pr["rounds"][0]["halted_at"], None)
    check("both green", pr["rounds"][0]["states"], {"correctness": "green", "reuse": "green"})
    check("case file verdict", pr["state"]["correctness"]["verdict"], "approve")
    check("scoreboard written", (store / "reviews/1/1/scoreboard.md").exists(), True)

    # --- B: commit, correctness blocks → halt after it; reuse never runs; spend = 1*COST ---
    print("B. commit, first rubric blocks → halt")
    _VERDICTS.clear(); _VERDICTS.update(correctness="block", reuse="approve")
    d, rd, store = _workspace(["correctness", "reuse"])
    led = _run(store, rd, d / "diff.txt", mode="commit", rubrics=["correctness", "reuse"])
    pr = led["prs"]["1"]
    check("only correctness ran", pr["rounds"][0]["ran"], ["correctness"])
    check("halted at correctness", pr["rounds"][0]["halted_at"], "correctness")
    check("spend = 1*COST", round(led["days"][today()], 6), round(COST, 6))
    check("correctness blocking", pr["rounds"][0]["states"]["correctness"], "blocking_block")

    # --- C: #1943 shape: a blocker persisted before the crash, another rubric resumes. The final
    # plan must include BOTH the rubric that ran and the carried blocker whose thread never landed.
    print("C. recovered round publishes a carried blocker that did not re-run")
    _VERDICTS.clear(); _VERDICTS.update(reuse="approve")
    d, rd, store = _workspace(["correctness", "reuse"])
    _seed(store, {"correctness": {
        "rubric": "correctness", "provider": "claude", "model": "m",
        "verdict": "request_changes", "summary": "persisted before SIGTERM",
        "findings": [{"file": "code/x.lean", "issue": "x"}],
        "reviewed_sha": HEAD, "run_id": "r-crashed", "thread": None,
        "author_replies": []}})
    plan_path, threads_dir = d / "plan.json", d / "threads"
    led = _run(store, rd, d / "diff.txt", mode="commit",
               rubrics=["correctness", "reuse"],
               extra=["--post-plan-file", str(plan_path), "--threads-dir", str(threads_dir)])
    plan = json.loads(plan_path.read_text())
    check("only the unfinished rubric ran", led["prs"]["1"]["rounds"][0]["ran"], ["reuse"])
    check("carried blocker is a required upsert",
          [(t["rubric"], t["action"], t["required"]) for t in plan["threads"]],
          [("correctness", "upsert", True)])

    # --- D: a pending update to an existing root is a model-free publication repair. It produces a
    # required PATCH plan but consumes neither a model call nor a review round.
    print("D. pending thread update repairs without a review round")
    _VERDICTS.clear()
    d, rd, store = _workspace(["correctness"])
    _seed(store, {"correctness": {
        "rubric": "correctness", "provider": "claude", "model": "m",
        "verdict": "request_changes", "summary": "new finding body",
        "findings": [{"file": "code/x.lean", "issue": "x"}],
        "reviewed_sha": HEAD, "run_id": "r-new", "pending_thread_run_id": "r-new",
        "thread": {"comment_id": 41, "path": "code/x.lean"}, "author_replies": []}},
        rounds=[{"round": 1, "mode": "commit", "ts": "2026-01-01T00:00:00Z", "cost": 1}])
    plan_path = d / "plan.json"
    led = _run(store, rd, d / "diff.txt", mode="commit", rubrics=["correctness"],
               extra=["--post-plan-file", str(plan_path)])
    plan = json.loads(plan_path.read_text())
    check("repair records no new round", len(led["prs"]["1"]["rounds"]), 1)
    check("repair plans current run", (plan["threads"][0]["run_id"],
                                        plan["threads"][0]["comment_id"]), ("r-new", 41))

    # --- E: a long-running repair remains reviewable after twelve rounds in one UTC day.
    print("E. reviews continue beyond the former daily round cap")
    _VERDICTS.clear(); _VERDICTS.update(correctness="approve")
    d, rd, store = _workspace(["correctness"])
    _seed(store, {"correctness": {
        "rubric": "correctness", "provider": "claude", "model": "m",
        "verdict": "request_changes", "summary": "earlier head needs repair", "findings": [],
        "reviewed_sha": "b" * 40, "run_id": "r-old", "thread": None,
        "author_replies": []}},
        rounds=[{"round": i + 1, "mode": "commit", "ts": today() + "T00:00:00Z", "cost": 1}
                for i in range(12)])
    led = _run(store, rd, d / "diff.txt", mode="commit", rubrics=["correctness"])
    pr = led["prs"]["1"]
    check("thirteenth round recorded", len(pr["rounds"]), 13)
    check("reviewer actually ran", pr["rounds"][-1]["ran"], ["correctness"])
    check("new head approved", pr["state"]["correctness"]["approved_sha"], HEAD)

    # --- F: all-green scoreboard recovery uses the PR marker and errors never create threads.
    print("F. scoreboard marker repairs green state; errors stay threadless")
    d, rd, store = _workspace(["correctness"])
    _seed(store, {"correctness": {
        "rubric": "correctness", "provider": "claude", "model": "m",
        "verdict": "approve", "summary": "green", "findings": [],
        "reviewed_sha": HEAD, "approved_sha": HEAD, "run_id": "r-green",
        "thread": None, "author_replies": []}},
        rounds=[{"round": 1, "mode": "commit", "ts": "2026-01-01T00:00:00Z", "cost": 1}],
        pending_publication_head_sha=HEAD)
    plan_path = d / "plan.json"
    led = _run(store, rd, d / "diff.txt", mode="commit", rubrics=["correctness"],
               extra=["--post-plan-file", str(plan_path)])
    check("green scoreboard retry adds no round", len(led["prs"]["1"]["rounds"]), 1)
    error_actions = review.thread_action_rubrics(
        ["correctness"], [], {"correctness": {
            "verdict": "error", "reviewed_sha": HEAD,
            "pending_thread_run_id": "r-error", "thread": None}}, HEAD)
    check("infra error excluded from thread repair", error_actions, [])

    # --- G: manual, daily budget allows only one call (reservation) → second is deferred ---
    print("G. daily-budget reservation stops the second rubric")
    _VERDICTS.clear(); _VERDICTS.update(correctness="approve", reuse="approve")
    d, rd, store = _workspace(["correctness", "reuse"])
    led = _run(store, rd, d / "diff.txt", mode="manual", rubrics=["correctness", "reuse"],
               daily_budget=1.5 * COST, max_call_cost=COST)
    pr = led["prs"]["1"]
    check("only one rubric ran (reserved)", pr["rounds"][0]["ran"], ["correctness"])
    check("spend = 1*COST", round(led["days"][today()], 6), round(COST, 6))

    # --- H: report errors from this actual review invocation in the trusted post plan. A crash
    # alone is withheld (tests/test_crash_withhold.py), so pair it with a genuine adverse verdict.
    print("H. unparseable reviewer output signals a failed review after publication")
    _VERDICTS.clear(); _VERDICTS.update(correctness="error", reuse="request_changes")
    d, rd, store = _workspace(["correctness", "reuse"])
    plan_path = d / "plan.json"
    led = _run(store, rd, d / "diff.txt", mode="commit", rubrics=["correctness", "reuse"],
               extra=["--post-plan-file", str(plan_path)])
    check("error verdict retained", led["prs"]["1"]["state"]["correctness"]["verdict"], "error")
    check("post plan signals review error", json.loads(plan_path.read_text())["review_error"], True)

    # --- I: model prose is not a second, implicit review verdict.
    print("I. summary caveats preserve the structured verdict without extra attempts")
    original_runner = review.run_claude

    def caveated_runner(prompt, cwd, model, env):
        result = _fake_runner(prompt, cwd, model, env)
        result["text"] = result["text"].replace(
            f"correctness says {_VERDICTS['correctness']}",
            "Filesystem inspection was unavailable because the command sandbox failed to start.")
        return result

    try:
        review.run_claude = caveated_runner
        for verdict in ("approve", "request_changes", "block"):
            _VERDICTS.clear(); _VERDICTS.update(correctness=verdict)
            d, rd, store = _workspace(["correctness"])
            led = _run(store, rd, d / "diff.txt", mode="commit", rubrics=["correctness"])
            check("structured verdict retained", led["prs"]["1"]["state"]["correctness"]["verdict"], verdict)
            check("one attempt", round(led["days"][today()], 6), round(COST, 6))
    finally:
        review.run_claude = original_runner

    # --- J: the first review after a fix re-runs approvals from the earlier head beside the
    # blockers, blockers first, so a late finding surfaces in this round. A `block` still halts
    # the round before the stale approvals spend.
    print("J. first review of a new head re-runs stale approvals with the blockers")
    old_head = "b" * 40

    def fixed_pr(store):
        _seed(store, {
            "correctness": {"rubric": "correctness", "provider": "claude", "model": "m",
                            "verdict": "request_changes", "summary": "needs a fix", "findings": [],
                            "reviewed_sha": old_head, "thread": None, "author_replies": []},
            "reuse": {"rubric": "reuse", "provider": "claude", "model": "m",
                      "verdict": "approve", "summary": "fine then", "findings": [],
                      "reviewed_sha": old_head, "approved_sha": old_head, "thread": None,
                      "author_replies": []}},
            rounds=[{"round": 1, "mode": "commit", "ts": "2026-01-01T00:00:00Z", "cost": 1,
                     "head_sha": old_head}])

    _VERDICTS.clear(); _VERDICTS.update(correctness="request_changes", reuse="request_changes")
    d, rd, store = _workspace(["reuse", "correctness"])
    fixed_pr(store)
    led = _run(store, rd, d / "diff.txt", mode="commit", rubrics=["reuse", "correctness"])
    r = led["prs"]["1"]["rounds"][-1]
    check("blocker first, then the stale approval", r["ran"], ["correctness", "reuse"])
    check("the late finding is on this round", r["states"],
          {"reuse": "blocking_request", "correctness": "blocking_request"})
    check("a full review round", r["mode"], "commit")

    _VERDICTS.clear(); _VERDICTS.update(correctness="block")
    d, rd, store = _workspace(["reuse", "correctness"])
    fixed_pr(store)
    led = _run(store, rd, d / "diff.txt", mode="commit", rubrics=["reuse", "correctness"])
    r = led["prs"]["1"]["rounds"][-1]
    check("a block halts before the stale approval", (r["ran"], r["halted_at"]),
          (["correctness"], "correctness"))
    check("which stays stale", r["states"]["reuse"], "stale")

    _VERDICTS.clear(); _VERDICTS.update(correctness="approve", reuse="approve")
    d, rd, store = _workspace(["reuse", "correctness"])
    fixed_pr(store)
    led = _run(store, rd, d / "diff.txt", mode="commit", rubrics=["reuse", "correctness"])
    r = led["prs"]["1"]["rounds"][-1]
    check("a clean fix runs each rubric once", r["ran"], ["correctness", "reuse"])
    check("and approves", r["states"], {"reuse": "green", "correctness": "green"})

    # Once judged at this head, a rubric is not re-run by a later commit round there.
    led = _run(store, rd, d / "diff.txt", mode="commit", rubrics=["reuse", "correctness"])
    check("nothing re-runs at a judged head", led["prs"]["1"]["rounds"][-1]["ran"],
          ["correctness", "reuse"])
    check("no new round", len(led["prs"]["1"]["rounds"]), 2)

    print(f"\n{'PASS' if not fails else 'FAIL'}: {fails} failure(s)")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
