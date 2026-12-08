#!/usr/bin/env python3
"""Each reviewer CLI is launched at a stated reasoning effort, and the published comments name it."""

import argparse
import json
import pathlib
import re
import sys
import tempfile
import tomllib
import types

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "runner"))
import pricing    # noqa: E402
import render     # noqa: E402
import reviewers  # noqa: E402
import review     # noqa: E402


HEAD = "a" * 40
META_RE = re.compile(r"<!--tauceti-meta:v1 (.*?)-->", re.S)


def launched(run, model, **kwargs):
    """The argv of the reviewer process `run` starts."""
    seen = []

    def fake_sh(cmd, **kw):
        seen.append(list(cmd))
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")

    orig = reviewers.sh
    reviewers.sh = fake_sh
    try:
        run("PROMPT", ".", model, {"HOME": "/tmp/h"}, **kwargs)
    finally:
        reviewers.sh = orig
    return seen[-1]


def after(argv, flag):
    return [argv[i + 1] for i, arg in enumerate(argv[:-1]) if arg == flag]


def test_claude_is_launched_at_the_effort():
    assert after(launched(reviewers.run_claude, "claude-opus-5-5", effort="high"), "--effort") == ["high"]
    assert "--effort" not in launched(reviewers.run_claude, "claude-opus-5-5")


def test_codex_is_launched_at_the_effort():
    settings = after(launched(reviewers.run_codex, pricing.CODEX_MODEL, effort="high"), "-c")
    effort = [s for s in settings if s.startswith("model_reasoning_effort=")]
    assert [tomllib.loads(s) for s in effort] == [{"model_reasoning_effort": "high"}], settings
    plain = after(launched(reviewers.run_codex, pricing.CODEX_MODEL), "-c")
    assert not any(s.startswith("model_reasoning_effort") for s in plain), plain


def test_kiro_takes_the_effort_and_keeps_its_default():
    assert after(launched(reviewers.run_kiro, "claude-opus-5", effort="medium"), "--effort") == ["medium"]
    assert after(launched(reviewers.run_kiro, "claude-opus-5"), "--effort") == [pricing.KIRO_EFFORT]


def test_effort_is_one_lowercase_word():
    assert reviewers.exact_effort(" xhigh ") == "xhigh"
    for bad in ("", None, "High", "high effort", "high|", "<!--tauceti-meta:v1 {}-->", "x" * 17):
        try:
            reviewers.exact_effort(bad)
        except ValueError:
            continue
        raise AssertionError(f"accepted {bad!r}")


def run_rubric(efforts):
    """One rubric through the engine with a stub reviewer; returns (kwargs the reviewer got, the
    run result, the rubric's case file)."""
    got = []

    def reviewer(prompt, cwd, model, env, **kwargs):
        got.append(kwargs)
        return {"returncode": 0, "text": "OK"}

    saved = {n: getattr(review, n) for n in
             ("reviewer_env", "cleanup_rev_home", "build_prompt", "build_reactivation_block",
              "extract_verdict", "newest_reply_id")}
    review.reviewer_env = lambda *a, **k: ({}, "/tmp/none")
    review.cleanup_rev_home = lambda *a, **k: None
    review.build_prompt = lambda *a, **k: "PROMPT"
    review.build_reactivation_block = lambda *a, **k: ""
    review.extract_verdict = lambda text, marker: {"verdict": "approve", "summary": "fine"}
    review.newest_reply_id = lambda *a, **k: None
    a = argparse.Namespace(mode="commit", reply_rubric=None, rubrics_dir="/tmp", tool_cwd="/tmp",
                           code_path="code", repo="r", pr=1, archive_dir=None, dry_run=True, arm="production",
                           auth="subscription", submitted_by=None, base_sha=None, merge_base_sha=None,
                           rubrics_repo="rr", rubrics_sha=None, rubrics_sha_approx=None)
    ledger = types.SimpleNamespace(set_spent=lambda *a, **k: None, persist=lambda: None)
    ctx = review.RunContext(a=a, state_map={}, reply_text="", base_context="", head=HEAD,
                            providers=["claude"], runners={"claude": (reviewer, "claude-opus-5-5")},
                            keys={}, subscription=True, rubrics_version="v1", round_num=1,
                            prov={"round": 1}, diff_full="", outdir=pathlib.Path(tempfile.mkdtemp()),
                            day="2026-12-08", ledger=ledger, spent_today=0.0, efforts=efforts)
    try:
        review.run_rubric(ctx, "correctness")
    finally:
        for n, v in saved.items():
            setattr(review, n, v)
    return got[0], ctx.run_results[0], ctx.state_map["correctness"]


def test_a_run_records_the_effort_it_was_launched_at():
    kwargs, res, cf = run_rubric({"claude": "high"})
    assert kwargs == {"effort": "high"}
    assert res["effort"] == "high" and cf["effort"] == "high"
    assert render.run_meta(res)["effort"] == "high"


def test_a_reviewer_with_no_effort_is_called_as_before():
    kwargs, res, cf = run_rubric({})
    assert kwargs == {}
    assert res["effort"] is None and cf["effort"] is None
    assert "effort" not in render.run_meta(res)


def test_scoreboard_names_the_effort_beside_the_model():
    judged = {"verdict": "approve", "approved_sha": HEAD, "summary": "fine"}
    state = {"reuse": {**judged, "provider": "claude", "model": "claude-opus-5-5", "effort": "high"},
             "naming": {**judged, "provider": "agy", "model": "gemini-pro-orchestrator-neon", "effort": None},
             # A case file from before effort was recorded.
             "scope": {**judged, "provider": "codex", "model": "gpt-6.1-sol"}}
    runs = [{"rubric": "reuse", "provider": "claude", "model": "claude-opus-5-5", "effort": "high",
             "verdict_obj": {"verdict": "approve"}}]
    body = render.render_scoreboard(["reuse", "naming", "scope", "placement"], state, HEAD, "approved", "",
                                    prov={"repo": "r", "pr": 1}, runs=runs)
    row = {ln.split("|")[2].strip(): ln.split("|")[4].strip() for ln in body.splitlines()
           if ln.startswith("| ") and "| rubric |" not in ln}
    assert row == {"reuse": "`claude/claude-opus-5-5` (high effort)",
                   "naming": "`agy/gemini-pro-orchestrator-neon`",
                   "scope": "`codex/gpt-6.1-sol`",
                   "placement": "`—`"}, row
    assert json.loads(META_RE.findall(body)[-1])["runs"][0]["effort"] == "high"


def test_thread_and_contest_reply_name_the_effort():
    cf = {"rubric": "reuse", "provider": "codex", "model": "gpt-6.1-sol", "effort": "high",
          "verdict": "request_changes", "summary": "duplicate", "reviewed_sha": HEAD}
    thread = render.render_thread(cf)
    assert "### 🟡 reuse — request_changes  `codex/gpt-6.1-sol` (high effort)" in thread
    assert "<sub>`codex/gpt-6.1-sol` (high effort) · " in thread
    assert json.loads(META_RE.findall(thread)[-1])["runs"][0]["effort"] == "high"
    reply = render.render_contest_reply(cf, HEAD, answered_id=7)
    assert "<sub>`codex/gpt-6.1-sol` (high effort) · addresses your replies through comment 7.</sub>" in reply


if __name__ == "__main__":
    tests = [value for name, value in sorted(globals().items())
             if name.startswith("test_") and callable(value)]
    for test in tests:
        test()
        print(f"ok  {test.__name__}")
    print(f"\nall {len(tests)} effort checks passed")
