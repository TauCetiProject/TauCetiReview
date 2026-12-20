#!/usr/bin/env python3
"""Each reviewer CLI is launched at a stated reasoning effort, and the published comments name it as
requested: the CLI may apply a lower level and does not say so."""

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


def run_rubric(efforts, provider="claude", model="claude-opus-5-5"):
    """One rubric through the engine with a stub reviewer; returns (kwargs the reviewer got, the
    run result, the rubric's case file, its archive record)."""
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
    archive_dir = pathlib.Path(tempfile.mkdtemp())
    a = argparse.Namespace(mode="commit", reply_rubric=None, rubrics_dir="/tmp", tool_cwd="/tmp",
                           code_path="code", repo="r", pr=1, archive_dir=str(archive_dir), dry_run=False,
                           arm="production", auth="subscription", submitted_by=None, base_sha=None,
                           merge_base_sha=None, rubrics_repo="rr", rubrics_sha=None, rubrics_sha_approx=None,
                           pr_desc_file="")
    ledger = types.SimpleNamespace(set_spent=lambda *a, **k: None, persist=lambda: None)
    ctx = review.RunContext(a=a, state_map={}, reply_text="", base_context="", head=HEAD,
                            providers=[provider], runners={provider: (reviewer, model)},
                            keys={}, subscription=True, rubrics_version="v1", round_num=1,
                            prov={"round": 1}, diff_full="", outdir=pathlib.Path(tempfile.mkdtemp()),
                            day="2026-12-08", ledger=ledger, spent_today=0.0, efforts=efforts)
    try:
        review.run_rubric(ctx, "correctness")
    finally:
        for n, v in saved.items():
            setattr(review, n, v)
    [record] = [json.loads(f.read_text()) for f in archive_dir.glob("records/runs/1/*.json")]
    return got[0], ctx.run_results[0], ctx.state_map["correctness"], record


def test_a_run_records_the_effort_it_requested():
    kwargs, res, cf, record = run_rubric({"claude": "high"})
    assert kwargs == {"effort": "high"}
    assert res["requested_effort"] == cf["requested_effort"] == record["requested_effort"] == "high"
    # Nothing records the level as applied: the CLI does not say which level it sent.
    assert not any("effort" in d for d in (res, cf, record)), (res, cf, record)
    meta = render.run_meta(res)
    assert meta["requested_effort"] == "high" and "effort" not in meta


def test_a_reviewer_with_no_effort_is_called_as_before():
    kwargs, res, cf, record = run_rubric({})
    assert kwargs == {}
    assert res["requested_effort"] is None and cf["requested_effort"] is None
    assert "requested_effort" not in record and "requested_effort" not in render.run_meta(res)
    assert render.judge_label(cf) == "`claude/claude-opus-5-5`"


def test_sonnet_at_xhigh_is_shown_as_requested():
    # Claude Code 2.1.332 takes `--effort xhigh` for claude-sonnet-4-6 and sends `high`, saying nothing
    # (tests/claude_release_check.sh's sonnet-xhigh run sees it at the API). So the label may only say
    # what was asked for.
    kwargs, res, cf, record = run_rubric({"sonnet": "xhigh"}, provider="sonnet", model=pricing.SONNET_MODEL)
    assert kwargs == {"effort": "xhigh"}
    assert render.judge_label(cf) == f"`sonnet/{pricing.SONNET_MODEL}` (requested xhigh effort)"


def test_scoreboard_names_the_requested_effort_beside_the_model():
    judged = {"verdict": "approve", "approved_sha": HEAD, "summary": "fine"}
    state = {"reuse": {**judged, "provider": "claude", "model": "claude-opus-5-5", "requested_effort": "high"},
             "naming": {**judged, "provider": "agy", "model": "gemini-pro-orchestrator-neon",
                        "requested_effort": None},
             # A case file from before effort was recorded.
             "scope": {**judged, "provider": "codex", "model": "gpt-6.1-sol"}}
    runs = [{"rubric": "reuse", "provider": "claude", "model": "claude-opus-5-5", "requested_effort": "high",
             "verdict_obj": {"verdict": "approve"}}]
    body = render.render_scoreboard(["reuse", "naming", "scope", "placement"], state, HEAD, "approved", "",
                                    prov={"repo": "r", "pr": 1}, runs=runs)
    row = {ln.split("|")[2].strip(): ln.split("|")[4].strip() for ln in body.splitlines()
           if ln.startswith("| ") and "| rubric |" not in ln}
    assert row == {"reuse": "`claude/claude-opus-5-5` (requested high effort)",
                   "naming": "`agy/gemini-pro-orchestrator-neon`",
                   "scope": "`codex/gpt-6.1-sol`",
                   "placement": "`—`"}, row
    run = json.loads(META_RE.findall(body)[-1])["runs"][0]
    assert run["requested_effort"] == "high" and "effort" not in run


def test_thread_and_contest_reply_name_the_requested_effort():
    cf = {"rubric": "reuse", "provider": "codex", "model": "gpt-6.1-sol", "requested_effort": "high",
          "verdict": "request_changes", "summary": "duplicate", "reviewed_sha": HEAD}
    thread = render.render_thread(cf)
    assert "### 🟡 reuse — request_changes  `codex/gpt-6.1-sol` (requested high effort)" in thread
    assert "<sub>`codex/gpt-6.1-sol` (requested high effort) · " in thread
    assert json.loads(META_RE.findall(thread)[-1])["runs"][0]["requested_effort"] == "high"
    reply = render.render_contest_reply(cf, HEAD, answered_id=7)
    assert ("<sub>`codex/gpt-6.1-sol` (requested high effort) · addresses your replies through comment 7.</sub>"
            in reply)


if __name__ == "__main__":
    tests = [value for name, value in sorted(globals().items())
             if name.startswith("test_") and callable(value)]
    for test in tests:
        test()
        print(f"ok  {test.__name__}")
    print(f"\nall {len(tests)} effort checks passed")
