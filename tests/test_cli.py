#!/usr/bin/env python3
"""Focused tests for the user-facing tauceti-review CLI."""
import contextlib
import io
import json
import os
import pathlib
import sys
import tempfile
import types
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "runner"))
import cli  # noqa: E402
import reviewers  # noqa: E402


def test_pr_ref_oids_uses_old_gh_compatible_rest_fields():
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        return types.SimpleNamespace(
            returncode=0,
            stdout=json.dumps({"head": {"sha": "head-sha"}, "base": {"sha": "base-sha"}})
        )

    with patch.object(cli.subprocess, "run", side_effect=fake_run):
        assert cli.pr_ref_oids("owner/repo", 42) == ("head-sha", "base-sha")
    assert len(calls) == 1
    cmd, kwargs = calls[0]
    assert cmd[:2] == ["gh", "api"] and cmd[-1].endswith("/pulls/42"), calls
    assert kwargs.get("capture_output") is True


def test_pr_ref_lookup_does_not_require_new_pr_view_field():
    source = pathlib.Path(cli.__file__).read_text()
    assert '"headRefOid,baseRefOid"' not in source


def test_claude_model_reaches_engine_and_flag_overrides_worker_environment():
    class EngineCalled(Exception):
        def __init__(self, cmd):
            self.cmd = cmd

    def fake_run(cmd, **kwargs):
        if len(cmd) > 1 and pathlib.Path(cmd[1]).name == "review.py":
            raise EngineCalled(cmd)
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")

    cases = [
        ("", ["--require-claude-config-file"], None),
        # Whitespace-only is truthy and easy to produce from a CI variable; it must not reach
        # the engine and fail there as an unpriced model.
        ("   ", [], None),
        ("claude-fable-5-1", [], "claude-fable-5-1"),
        ("", ["--claude-model", "  claude-fable-5-1  "], "claude-fable-5-1"),
        ("", ["--claude-model", "claude-fable-5-1"], "claude-fable-5-1"),
        ("claude-fable-5-1", ["--claude-model", "claude-opus-5"], "claude-opus-5"),
        ("", ["--claude-effort", "medium", "--codex-effort", "xhigh"], None),
    ]
    for env_model, flags, expected in cases:
        with tempfile.TemporaryDirectory() as tmp, contextlib.ExitStack() as stack:
            argv = ["tauceti-review", "1", "--reviewer", "claude", "--no-archive",
                    "--no-mathlib", "--workdir", tmp, "--store", tmp + "/store",
                    "--submitted-by", "test-reviewer", "--max-rounds-per-day", "1", *flags]
            stack.enter_context(patch.object(sys, "argv", argv))
            stack.enter_context(patch.dict(os.environ, {"TAUCETI_CLAUDE_MODEL": env_model}))
            stack.enter_context(patch.object(cli, "run", fake_run))
            stack.enter_context(patch.object(cli, "need"))
            stack.enter_context(patch.object(cli.shutil, "which",
                                            side_effect=lambda name: "/bin/claude" if name == "claude" else None))
            stack.enter_context(patch.object(cli.subprocess, "run", return_value=types.SimpleNamespace(
                returncode=0, stdout=b"diff --git a/x.lean b/x.lean\n+x\n", stderr=b"")))
            stack.enter_context(patch.object(cli, "resolve_repo_dir",
                                            return_value=pathlib.Path(cli.__file__).resolve().parent.parent))
            stack.enter_context(patch.object(cli, "pr_ref_oids", return_value=("a" * 40, "b" * 40)))
            stack.enter_context(patch.object(cli, "gh_json", return_value={}))
            stack.enter_context(patch.object(cli, "fetch_thread_replies", return_value={}))
            stack.enter_context(patch.object(cli, "rubrics_repo_sha", return_value=("c" * 40, False)))
            stack.enter_context(patch.object(cli, "merge_base_sha", return_value="b" * 40))
            stack.enter_context(patch.object(cli, "prepare_review_source"))
            stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
            try:
                cli.main()
            except EngineCalled as call:
                cmd = call.cmd
            else:
                raise AssertionError("CLI did not invoke the review engine")
            assert "--max-rounds-per-day" not in cmd, cmd
            assert ("--require-claude-config-file" in cmd) == ("--require-claude-config-file" in flags), cmd
            actual = cmd[cmd.index("--claude-model") + 1] if "--claude-model" in cmd else None
            assert actual == expected, (env_model, flags, cmd)
            for flag in ("--claude-effort", "--codex-effort", "--kiro-effort"):
                asked = flags[flags.index(flag) + 1] if flag in flags else None
                assert (cmd[cmd.index(flag) + 1] if flag in cmd else None) == asked, (flags, cmd)



def test_unresolved_merge_base_stops_before_the_diff_or_review():
    # A scoreboard without a merge base can never pass the merge gate, so nothing may be spent.
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")

    with tempfile.TemporaryDirectory() as tmp, contextlib.ExitStack() as stack:
        argv = ["tauceti-review", "1", "--reviewer", "claude", "--no-archive", "--no-mathlib",
                "--workdir", tmp, "--store", tmp + "/store", "--submitted-by", "test-reviewer"]
        stack.enter_context(patch.object(sys, "argv", argv))
        stack.enter_context(patch.object(cli, "run", fake_run))
        stack.enter_context(patch.object(cli, "need"))
        stack.enter_context(patch.object(cli.shutil, "which",
                                         side_effect=lambda n: "/bin/claude" if n == "claude" else None))
        sub = stack.enter_context(patch.object(cli.subprocess, "run"))
        replies = stack.enter_context(patch.object(cli, "fetch_thread_replies", return_value=None))
        comments = stack.enter_context(patch.object(cli, "issue_comments", return_value=None))
        stack.enter_context(patch.object(cli, "prior_board_signers", return_value=frozenset({"reviewer"})))
        stack.enter_context(patch.object(cli, "resolve_repo_dir",
                                         return_value=pathlib.Path(cli.__file__).resolve().parent.parent))
        stack.enter_context(patch.object(cli, "pr_ref_oids", return_value=("a" * 40, "b" * 40)))
        stack.enter_context(patch.object(cli, "merge_base_sha", return_value=""))
        stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
        assert cli.main() == cli.PREPARATION_WAIT_EXIT
    replies.assert_called_once(); comments.assert_called_once()
    assert all(pathlib.Path(c.args[0][1]).name == "handoff.py" for c in sub.call_args_list)
    assert not any(len(c) > 1 and str(c[1]).endswith("review.py") for c in calls)

def test_fable_review_preserves_exact_model_and_reported_cost():
    # Exercise the actual engine dispatch and ledger, with only model I/O stubbed.
    import test_billing as billing
    import pricing

    model = "claude-fable-5-1"
    seen = []

    def fake_claude(prompt, cwd, requested_model, env, effort=None):
        seen.append(requested_model)
        return billing._fake_runner(prompt, cwd, requested_model, env)

    with contextlib.ExitStack() as stack:
        stack.enter_context(patch.object(billing.review, "run_claude", fake_claude))
        stack.enter_context(patch.object(billing.review, "reviewer_env", return_value=({}, None)))
        stack.enter_context(patch.object(billing.review, "cleanup_rev_home"))
        stack.enter_context(patch.object(billing.review, "sweep_rev_homes"))
        d, rd, store = billing._workspace(["correctness"])
        stack.callback(cli.shutil.rmtree, d)
        ledger = billing._run(store, rd, d / "diff.txt", mode="manual", rubrics=["correctness"],
                              extra=["--claude-model", model])
    assert seen == [model], seen
    assert ledger["prs"]["1"]["state"]["correctness"]["model"] == model
    assert ledger["prs"]["1"]["rounds"][0]["cost"] == billing.COST
    assert pricing.CACHE_READ[model] == 0.25


def test_build_status_context_reaches_the_trusted_prompt():
    # The actual shape returned for TauCeti PR #8073, whose sandboxed build and
    # workflow-pinned audits passed. There is no CheckRun.name/conclusion here.
    meta = {
        "headRefOid": "reviewed-head",
        "statusCheckRollup": [
            {"__typename": "StatusContext", "context": "build", "state": "SUCCESS"},
        ],
    }
    status = cli.ci_build_status(meta, "reviewed-head")
    assert status == "success"
    assert "passed `lake build` and the axiom audit" in reviewers.ci_status_block(
        status, "reviewed-head"
    )


def test_check_run_build_is_still_recognized():
    meta = {
        "headRefOid": "reviewed-head",
        "statusCheckRollup": [
            {"__typename": "CheckRun", "name": "build", "conclusion": "SUCCESS"},
        ],
    }
    assert cli.ci_build_status(meta, "reviewed-head") == "success"


def test_node_types_are_discriminated_by_typename():
    # The two vocabularies must never cross-read: a StatusContext carries `state`, a
    # CheckRun carries `conclusion`. Keying on `__typename` keeps that structural.
    meta = {
        "headRefOid": "reviewed-head",
        "statusCheckRollup": [
            {"__typename": "StatusContext", "context": "build", "state": "SUCCESS"},
            {"__typename": "CheckRun", "name": "build", "conclusion": "SUCCESS"},
        ],
    }
    assert cli.ci_build_status(meta, "reviewed-head") == "success"
    # A CheckRun that has not concluded must not be read through the StatusContext branch.
    meta["statusCheckRollup"][1] = {
        "__typename": "CheckRun", "name": "build", "conclusion": None, "state": "SUCCESS",
    }
    assert cli.ci_build_status(meta, "reviewed-head") == ""
    # StatusContext-only states that are not SUCCESS stay untrusted.
    for state in ("ERROR", "EXPECTED", "PENDING"):
        assert cli.ci_build_status({
            "headRefOid": "reviewed-head",
            "statusCheckRollup": [
                {"__typename": "StatusContext", "context": "build", "state": state}],
        }, "reviewed-head") == "", state


def test_build_hint_never_uses_another_head_or_unverified_success():
    success = {"context": "build", "state": "SUCCESS"}
    for meta in (
        {"headRefOid": "newer-head", "statusCheckRollup": [success]},
        {"statusCheckRollup": [success]},
        {"headRefOid": "reviewed-head", "statusCheckRollup": None},
        {"headRefOid": "reviewed-head", "statusCheckRollup": [
            {"context": "scope", "state": "SUCCESS"}]},
        {"headRefOid": "reviewed-head", "statusCheckRollup": [
            {"context": "build", "state": "PENDING"}]},
        {"headRefOid": "reviewed-head", "statusCheckRollup": [
            {"context": "build", "state": "FAILURE"}]},
        {"headRefOid": "reviewed-head", "statusCheckRollup": [
            {"name": "build", "conclusion": "SKIPPED"}]},
        {"headRefOid": "reviewed-head", "statusCheckRollup": [
            success, {"name": "build", "conclusion": None, "status": "IN_PROGRESS"}]},
        {"headRefOid": "reviewed-head", "statusCheckRollup": [
            success, {"name": "build", "conclusion": "FAILURE"}]},
    ):
        status = cli.ci_build_status(meta, "reviewed-head")
        assert status == "", meta
        assert reviewers.ci_status_block(status, "reviewed-head") == "", meta


CI_HEAD = "a" * 40


class _CISource:
    """A real review source whose exact-head head/status projection is canned for the test."""

    def __init__(self, source, meta):
        self.source, self.meta = source, meta

    def __getattr__(self, name):
        return getattr(self.source, name)

    def projection(self, number, fields):
        if isinstance(self.meta, BaseException):
            raise self.meta
        return self.meta


def _ci_meta(nodes, head=CI_HEAD):
    return {"headRefOid": head, "statusCheckRollup": nodes}


def _ci_status(state, **extra):
    return {"__typename": "StatusContext", "context": "build", "state": state, **extra}


def _ci_forgejo_status(state, **extra):
    # ForgejoReviewSource.projection reads commit statuses and returns no `__typename`.
    return {"context": "build", "state": state, **extra}


def _ci_check(conclusion, status="COMPLETED", **extra):
    return {"__typename": "CheckRun", "name": "build", "status": status,
            "conclusion": conclusion, **extra}


def test_ci_build_result_names_every_non_green_state():
    cases = [
        ("success", _ci_meta([_ci_status("SUCCESS")]), True),
        ("success", _ci_meta([_ci_check("SUCCESS")]), True),
        ("pending", _ci_meta([_ci_status("PENDING")]), False),
        ("pending", _ci_meta([_ci_status("EXPECTED")]), False),
        ("pending", _ci_meta([_ci_check(None, "IN_PROGRESS")]), False),
        ("failed", _ci_meta([_ci_status("FAILURE")]), False),
        ("failed", _ci_meta([_ci_check("FAILURE")]), False),
        ("failed", _ci_meta([_ci_check("TIMED_OUT")]), False),
        ("cancelled", _ci_meta([_ci_check("CANCELLED")]), False),
        ("missing", _ci_meta([]), False),
        ("missing", _ci_meta([{"__typename": "CheckRun", "name": "scope",
                               "status": "COMPLETED", "conclusion": "SUCCESS"}]), False),
        ("missing", {"headRefOid": CI_HEAD, "statusCheckRollup": None}, False),
        ("indeterminate", _ci_meta([_ci_check("SKIPPED")]), False),
        ("indeterminate", _ci_meta([_ci_status("SOMETHING_NEW")]), False),
        ("indeterminate", _ci_meta(["not-a-node"]), False),
        # A success on another commit is never evidence for this one.
        ("head-mismatch", _ci_meta([_ci_status("SUCCESS")], head="b" * 40), False),
        # One pending/failed build alongside a success still blocks: all entries must be green.
        ("failed", _ci_meta([_ci_status("SUCCESS"), _ci_check("FAILURE")]), False),
    ]
    for expected, meta, ok in cases:
        result = cli.ci_build_result(meta, CI_HEAD)
        assert result["ok"] is ok and result["state"] == expected, (expected, meta, result)
        assert cli.ci_build_status(meta, CI_HEAD) == ("success" if ok else ""), (meta, result)


def test_ci_build_result_records_check_identity_and_completion_time():
    result = cli.ci_build_result(_ci_meta([_ci_check(
        "SUCCESS", completedAt="2026-12-06T01:02:03Z",
        detailsUrl="https://example.test/actions/runs/1")]), CI_HEAD)
    assert result["ok"] is True
    assert result["completed_at"] == "2026-12-06T01:02:03Z"
    assert result["identity"] == "https://example.test/actions/runs/1"
    # StatusContexts often only carry their creation time; it is still recorded best-effort.
    status = cli.ci_build_result(_ci_meta([_ci_status(
        "SUCCESS", startedAt="2026-12-06T01:00:00Z",
        targetUrl="https://example.test/status/1")]), CI_HEAD)
    assert status["completed_at"] == "2026-12-06T01:00:00Z"
    assert status["identity"] == "https://example.test/status/1"


def _run_post_cli(tmp, meta, *, extra=(), post=True, shadow=False):
    """Run the CLI to the inference boundary with canned exact-head CI metadata.

    Returns (exit code, ordered coordination/review/post events, captured engine inputs, stderr,
    result-file path). The engine is stubbed to raise SystemExit(99) once it is invoked, so an
    invocation that never reaches it leaves `events` empty.
    """
    events, captured = [], {}
    real_source = cli.review_source

    def fake_run(cmd, **kwargs):
        if len(cmd) > 1 and pathlib.Path(cmd[1]).name == "review.py":
            events.append("review")
            captured["cmd"] = cmd
            captured["env"] = kwargs.get("env") or {}
            raise SystemExit(99)
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")

    def fake_coordinate(*args, **kwargs):
        events.append("coordinate")
        return ["claude"]

    root = pathlib.Path(tmp)
    argv = ["tauceti-review", "1", "--reviewer", "claude", "--no-mathlib",
            "--workdir", str(root / "work"), "--store", str(root / "store"),
            "--submitted-by", "test-reviewer"]
    if shadow:
        argv += ["--shadow", "--label", "arm"]
    else:
        argv.append("--no-archive")
        if post:
            argv.append("--post")
    argv += list(extra)
    stderr = io.StringIO()
    with contextlib.ExitStack() as stack:
        stack.enter_context(patch.object(sys, "argv", argv))
        stack.enter_context(patch.dict(os.environ, {
            "TAUCETI_REVIEW_RESULT_FILE": str(root / "result.json")}))
        stack.enter_context(patch.object(cli, "run", fake_run))
        stack.enter_context(patch.object(cli, "need"))
        stack.enter_context(patch.object(cli.shutil, "which",
                                         side_effect=lambda n: "/bin/claude" if n == "claude" else None))
        stack.enter_context(patch.object(cli.subprocess, "run", return_value=types.SimpleNamespace(
            returncode=0, stdout=b"", stderr=b"")))
        stack.enter_context(patch.object(
            cli, "resolve_repo_dir",
            return_value=pathlib.Path(cli.__file__).resolve().parent.parent))
        stack.enter_context(patch.object(cli, "pr_ref_oids", return_value=(CI_HEAD, "b" * 40)))
        stack.enter_context(patch.object(cli, "gh_json", return_value={}))
        stack.enter_context(patch.object(cli, "fetch_thread_replies", return_value={}))
        stack.enter_context(patch.object(cli, "issue_comments", return_value=[]))
        stack.enter_context(patch.object(cli, "rubrics_repo_sha", return_value=("c" * 40, False)))
        stack.enter_context(patch.object(cli, "merge_base_sha", return_value="b" * 40))
        stack.enter_context(patch.object(cli, "prepare_review_source"))
        stack.enter_context(patch.object(cli, "coordinate", side_effect=fake_coordinate))
        stack.enter_context(patch.object(cli.publication, "prepare_review"))
        stack.enter_context(patch.object(cli.publication.post, "transport_for",
                                         return_value=types.SimpleNamespace(
                                             identity=lambda: "test-reviewer")))
        stack.enter_context(patch.object(cli.publication, "publish",
                                         side_effect=lambda *args: events.append("post") or 0))
        stack.enter_context(patch.object(
            cli, "review_source",
            side_effect=lambda repo: _CISource(real_source(repo), meta)))
        stack.enter_context(contextlib.redirect_stderr(stderr))
        stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        code = None
        try:
            code = cli.main()
        except SystemExit as stop:
            code = stop.code
    return code, events, captured, stderr.getvalue(), root / "result.json"


def test_post_refuses_every_non_green_exact_head_ci_before_spend_or_post():
    cases = [
        ("pending", _ci_meta([_ci_status("PENDING")])),
        ("failed", _ci_meta([_ci_check("FAILURE")])),
        ("cancelled", _ci_meta([_ci_check("CANCELLED")])),
        ("missing", _ci_meta([{"__typename": "CheckRun", "name": "scope",
                               "status": "COMPLETED", "conclusion": "SUCCESS"}])),
        ("indeterminate", _ci_meta([_ci_check("SKIPPED")])),
        ("head-mismatch", _ci_meta([_ci_status("SUCCESS")], head="b" * 40)),
        ("unavailable", OSError("gh is down")),
    ]
    for state, meta in cases:
        with tempfile.TemporaryDirectory() as tmp:
            # A matching --expect-head narrows the head but must not bypass the CI precondition.
            code, events, captured, stderr, result = _run_post_cli(
                tmp, meta, extra=["--expect-head", CI_HEAD])
            assert code == cli.CI_NOT_READY_EXIT and code != 0, (state, code, stderr)
            assert events == [], (state, events)
            assert "refusing --post" in stderr and state in stderr, (state, stderr)
            outcome = json.loads(result.read_text())
            assert outcome == {"head_sha": CI_HEAD, "changed": False,
                               "outcome": "ci-not-ready", "ci_state": state}, outcome


def test_post_forgejo_status_build_is_gated_before_coordination():
    for state, expected_state, expected_code, expected_events in [
        ("SUCCESS", None, 99, ["coordinate", "review"]),
        ("PENDING", "pending", cli.CI_NOT_READY_EXIT, []),
    ]:
        meta = _ci_meta([_ci_forgejo_status(
            state, startedAt="2026-12-06T01:00:00Z")])
        with tempfile.TemporaryDirectory() as tmp:
            code, events, captured, stderr, result = _run_post_cli(tmp, meta)
            assert code == expected_code, (state, code, stderr)
            assert events == expected_events, (state, events)
            if expected_state is None:
                assert "authoritative `build` verified green" in stderr, stderr
                assert captured["env"]["TAUCETI_CI_COMPLETED_AT"] == "2026-12-06T01:00:00Z"
            else:
                assert "refusing --post" in stderr and expected_state in stderr, (state, stderr)
                outcome = json.loads(result.read_text())
                assert outcome == {"head_sha": CI_HEAD, "changed": False,
                                   "outcome": "ci-not-ready", "ci_state": expected_state}, outcome


def test_post_verifies_ci_before_coordination_and_records_identity():
    meta = _ci_meta([_ci_check("SUCCESS", completedAt="2026-12-06T01:02:03Z",
                               detailsUrl="https://example.test/actions/runs/1")])
    with tempfile.TemporaryDirectory() as tmp:
        code, events, captured, stderr, _ = _run_post_cli(tmp, meta)
        assert code == 99, (code, stderr)
        assert events == ["coordinate", "review"], events
        assert "authoritative `build` verified green" in stderr, stderr
        cmd, env = captured["cmd"], captured["env"]
        assert cmd[cmd.index("--ci-build") + 1] == "success", cmd
        assert env["TAUCETI_CI_BUILD"] == "success"
        assert env["TAUCETI_CI_COMPLETED_AT"] == "2026-12-06T01:02:03Z"
        assert env["TAUCETI_CI_IDENTITY"] == "https://example.test/actions/runs/1"
        assert len(env["TAUCETI_CI_VERIFIED_AT"]) == 20 and env["TAUCETI_CI_VERIFIED_AT"].endswith("Z")
        context = json.loads((pathlib.Path(tmp) / "work" / "review-context.json").read_text())
        assert context["ci"] == {"head_sha": CI_HEAD, "state": "success",
                                 "verified_at": env["TAUCETI_CI_VERIFIED_AT"],
                                 "completed_at": "2026-12-06T01:02:03Z",
                                 "identity": "https://example.test/actions/runs/1"}, context


def test_non_post_runs_keep_best_effort_ci_and_never_post():
    pending = _ci_meta([_ci_status("PENDING")])
    for kwargs in ({"post": False}, {"shadow": True}):
        with tempfile.TemporaryDirectory() as tmp:
            code, events, captured, _, _ = _run_post_cli(tmp, pending, **kwargs)
            assert code == 99, (kwargs, code)
            assert events == ["review"], (kwargs, events)
            assert "post" not in events
            # The gate's verification record is absent; the prompt hint stays best-effort.
            assert "TAUCETI_CI_VERIFIED_AT" not in captured["env"], kwargs


def test_checkout_dirty_ignores_untracked_files_only():
    import subprocess
    with tempfile.TemporaryDirectory() as d:
        git = ["git", "-C", d, "-c", "user.name=t", "-c", "user.email=t@t"]
        subprocess.run(["git", "init", "-q", d], check=True)
        (pathlib.Path(d) / "f").write_text("a")
        subprocess.run(git + ["add", "f"], check=True)
        subprocess.run(git + ["commit", "-qm", "c"], check=True)
        assert not cli.checkout_dirty(d)
        (pathlib.Path(d) / "untracked").write_text("x")
        assert not cli.checkout_dirty(d)
        (pathlib.Path(d) / "f").write_text("b")
        assert cli.checkout_dirty(d)


def test_checkout_dirty_when_status_unreadable():
    with tempfile.TemporaryDirectory() as d:
        assert cli.checkout_dirty(d)  # not a repository at all


def test_rubric_blobs_match_git_and_cover_only_reviewed_files():
    import subprocess
    with tempfile.TemporaryDirectory() as d:
        root = pathlib.Path(d)
        (root / "references").mkdir()
        (root / "a.md").write_text("alpha\n")
        (root / "references" / "r.md").write_text("ref\n")
        (root / "notes.txt").write_text("not a rubric")
        blobs = cli.rubric_blobs(root)
        assert set(blobs) == {"rubrics/a.md", "rubrics/references/r.md"}, blobs
        want = subprocess.run(["git", "hash-object", str(root / "a.md")], capture_output=True,
                              text=True, check=True).stdout.strip()
        assert blobs["rubrics/a.md"] == want


def _publication(listing, commit, local):
    """rubrics_publication against canned `gh api` answers: `listing`/`commit` are (rc, stdout,
    stderr) for the tree listing and the commit lookup."""
    def fake_run(cmd, **kwargs):
        rc, out, err = listing if "/git/trees/" in cmd[2] else commit
        return types.SimpleNamespace(returncode=rc, stdout=out, stderr=err)

    with tempfile.TemporaryDirectory() as d, patch.object(cli, "run", fake_run):
        for name, text in local.items():
            (pathlib.Path(d) / name).write_text(text)
        return cli.rubrics_publication(d, "s" * 40)


def test_rubrics_publication_detects_drift_and_unpublished_commits():
    with tempfile.TemporaryDirectory() as d:
        (pathlib.Path(d) / "a.md").write_text("alpha\n")
        blob = cli.rubric_blobs(d)["rubrics/a.md"]
    tree = lambda sha: (0, json.dumps({"truncated": False, "tree": [
        {"path": "rubrics/a.md", "type": "blob", "sha": sha},
        {"path": "runner/cli.py", "type": "blob", "sha": "ignored"}]}), "")
    found = (0, "s" * 40 + "\n", "")
    missing = (1, "", "gh: No commit found for SHA: sss (HTTP 422)")
    assert _publication(tree(blob), found, {"a.md": "alpha\n"}) == (False, True)
    assert _publication(tree("0" * 40), found, {"a.md": "alpha\n"}) == (True, True)
    # A rubric added locally (or deleted on main) is drift too.
    assert _publication(tree(blob), found, {"a.md": "alpha\n", "b.md": "new\n"}) == (True, True)
    assert _publication(tree(blob), missing, {"a.md": "alpha\n"}) == (False, False)


def test_rubrics_publication_unknown_when_github_is_unreachable():
    down = (1, "", "error connecting to api.github.com")
    truncated = (0, json.dumps({"truncated": True, "tree": []}), "")
    assert _publication(down, down, {"a.md": "x"}) == (None, None)
    assert _publication(truncated, down, {"a.md": "x"}) == (None, None)
    assert _publication((0, "not json", ""), down, {"a.md": "x"}) == (None, None)


def test_rubric_blobs_ignore_crlf_and_refuse_symlinks():
    with tempfile.TemporaryDirectory() as d:
        root = pathlib.Path(d)
        (root / "a.md").write_bytes(b"one\ntwo\n")
        lf = cli.rubric_blobs(root)
        (root / "a.md").write_bytes(b"one\r\ntwo\r\n")
        assert cli.rubric_blobs(root) == lf
        (root / "b.md").symlink_to(root / "a.md")
        assert cli.rubric_blobs(root) is None


def test_other_422s_leave_publication_unknown():
    with tempfile.TemporaryDirectory() as d:
        (pathlib.Path(d) / "a.md").write_text("alpha\n")
        blob = cli.rubric_blobs(d)["rubrics/a.md"]
    tree = (0, json.dumps({"tree": [{"path": "rubrics/a.md", "type": "blob", "sha": blob}]}), "")
    spam = (1, "", "gh: Validation Failed (HTTP 422)")
    assert _publication(tree, spam, {"a.md": "alpha\n"}) == (False, None)


def test_drift_warning_matches_engine_and_is_added_once():
    import render
    assert cli.DRIFT_WARNING == render.DRIFT_WARNING
    with tempfile.TemporaryDirectory() as d:
        sb = pathlib.Path(d) / "scoreboard.md"
        sb.write_text("<!--tauceti-scoreboard-->\n## AI review\n\nintro\n\n| | rubric |\n|---|---|\n")
        cli.ensure_drift_warning(sb)
        text = sb.read_text()
        assert text.index(cli.DRIFT_WARNING) < text.index("| | rubric |")
        cli.ensure_drift_warning(sb)  # an engine that already rendered it is left alone
        assert sb.read_text().count(cli.DRIFT_WARNING) == 1
        sb.write_text("## AI review\nno table\n")
        cli.ensure_drift_warning(sb)
        assert sb.read_text().split("\n")[1] == f"> {cli.DRIFT_WARNING}"


def test_review_error_exits_after_posting_and_coordination_skip_stays_successful():
    for review_error, skipped in [(False, False), (True, False), (True, True)]:
        with tempfile.TemporaryDirectory() as tmp, contextlib.ExitStack() as stack:
            events = []
            def fake_run(cmd, **kwargs):
                if len(cmd) > 1 and pathlib.Path(cmd[1]).name == "review.py":
                    events.append("review")
                    pathlib.Path(tmp, "scoreboard.md").write_text("test scoreboard")
                    pathlib.Path(tmp, "post_plan.json").write_text(json.dumps({
                        "review_error": review_error, "head_sha": "a" * 40,
                        "scoreboard_body": str(pathlib.Path(tmp, "scoreboard.md")), "threads": []}))
                if len(cmd) > 1 and pathlib.Path(cmd[1]).name == "post.py":
                    events.append("post")
                return types.SimpleNamespace(returncode=0, stdout="test-token", stderr="")
            argv = ["tauceti-review", "1", "--reviewer", "claude", "--no-archive", "--post",
                    "--no-mathlib", "--workdir", tmp, "--store", tmp + "/store",
                    "--submitted-by", "test-reviewer"]
            stack.enter_context(patch.object(sys, "argv", argv))
            stack.enter_context(patch.object(cli, "run", fake_run))
            stack.enter_context(patch.object(cli.publication.post, "transport_for",
                                            return_value=types.SimpleNamespace(identity=lambda: "test-reviewer")))
            stack.enter_context(patch.object(cli.publication, "publish",
                                            side_effect=lambda *args: events.append("post") or 0))
            stack.enter_context(patch.object(cli, "need"))
            stack.enter_context(patch.object(cli, "coordinate", return_value=[] if skipped else ["claude"]))
            stack.enter_context(patch.object(cli.shutil, "which",
                                            side_effect=lambda n: "/bin/claude" if n == "claude" else None))
            stack.enter_context(patch.object(cli.subprocess, "run", return_value=types.SimpleNamespace(
                returncode=0, stdout=b"diff --git a/x.lean b/x.lean\n+x\n", stderr=b"")))
            stack.enter_context(patch.object(cli, "resolve_repo_dir",
                                            return_value=pathlib.Path(cli.__file__).resolve().parent.parent))
            stack.enter_context(patch.object(cli, "pr_ref_oids", return_value=("a" * 40, "b" * 40)))
            stack.enter_context(patch.object(cli, "gh_json", return_value={}))
            stack.enter_context(patch.object(cli, "fetch_thread_replies", return_value={}))
            stack.enter_context(patch.object(cli, "rubrics_repo_sha", return_value=("c" * 40, False)))
            stack.enter_context(patch.object(cli, "merge_base_sha", return_value="b" * 40))
            stack.enter_context(patch.object(cli, "prepare_review_source"))
            real_source = cli.review_source
            ci_success = {"headRefOid": "a" * 40, "statusCheckRollup": [
                {"__typename": "CheckRun", "name": "build", "status": "COMPLETED",
                 "conclusion": "SUCCESS"}]}
            stack.enter_context(patch.object(
                cli, "review_source",
                side_effect=lambda repo: _CISource(real_source(repo), ci_success)))
            stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
            stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
            status = 0
            try:
                status = cli.main() or 0
            except SystemExit as e:
                status = e.code
            assert status == (81 if skipped else 1 if review_error else 0), (review_error, skipped, status)
            assert events == ([] if skipped else ["review", "post"]), events


def test_head_mismatch_is_nonzero_and_structured_before_inference():
    for writable in (True, False):
        with tempfile.TemporaryDirectory() as tmp, contextlib.ExitStack() as stack:
            result = pathlib.Path(tmp) / 'outcome.json'
            argv = ['tauceti-review', '42', '--reviewer', 'claude', '--no-archive',
                    '--expect-head', 'a' * 40, '--workdir', tmp, '--store', tmp + '/store', '--submitted-by', 'tester']
            stack.enter_context(patch.object(sys, 'argv', argv))
            stack.enter_context(patch.dict(os.environ, {'TAUCETI_REVIEW_RESULT_FILE': str(result)}))
            stack.enter_context(patch.object(cli, 'need'))
            stack.enter_context(patch.object(cli.shutil, 'which', return_value='/bin/claude'))
            stack.enter_context(patch.object(cli, 'resolve_repo_dir', return_value=pathlib.Path(tmp)))
            stack.enter_context(patch.object(cli, 'pr_ref_oids', return_value=('b' * 40, 'c' * 40)))
            stack.enter_context(patch.object(cli, 'coordinate', side_effect=AssertionError('claimed stale head')))
            stack.enter_context(patch.object(cli, 'run', side_effect=AssertionError('unexpected subprocess')))
            stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
            if not writable:
                stack.enter_context(patch.object(pathlib.Path, 'write_text', side_effect=OSError('disk full')))
            try:
                cli.main()
            except SystemExit as error:
                assert error.code == cli.HEAD_CHANGED_EXIT and error.code != 0
            else:
                raise AssertionError('review continued after mismatch')
            if writable:
                outcome = json.loads(result.read_text())
                assert outcome == {'head_sha': 'b' * 40, 'changed': False,
                                   'outcome': 'head-changed', 'expected_head': 'a' * 40}


def test_auth_defaults_from_environment_and_flag_overrides():
    class EngineCalled(Exception):
        def __init__(self, cmd):
            self.cmd = cmd

    def fake_run(cmd, **kwargs):
        if len(cmd) > 1 and pathlib.Path(cmd[1]).name == "review.py":
            raise EngineCalled(cmd)
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")

    cases = [
        ("", [], "subscription"),
        ("   ", [], "subscription"),
        ("api", [], "api"),
        (" api ", [], "api"),
        ("api", ["--auth", "subscription"], "subscription"),
        ("", ["--auth", "api"], "api"),
    ]
    for env_auth, flags, expected in cases:
        with tempfile.TemporaryDirectory() as tmp, contextlib.ExitStack() as stack:
            argv = ["tauceti-review", "1", "--reviewer", "claude", "--no-archive",
                    "--no-mathlib", "--workdir", tmp, "--store", tmp + "/store",
                    "--submitted-by", "test-reviewer", *flags]
            stack.enter_context(patch.object(sys, "argv", argv))
            stack.enter_context(patch.dict(os.environ, {"TAUCETI_REVIEW_AUTH": env_auth,
                                                        "ANTHROPIC_API_KEY": "test-key"}))
            stack.enter_context(patch.object(cli, "run", fake_run))
            stack.enter_context(patch.object(cli, "need"))
            stack.enter_context(patch.object(cli.shutil, "which",
                                            side_effect=lambda name: "/bin/claude" if name == "claude" else None))
            stack.enter_context(patch.object(cli.subprocess, "run", return_value=types.SimpleNamespace(
                returncode=0, stdout=b"diff --git a/x.lean b/x.lean\n+x\n", stderr=b"")))
            stack.enter_context(patch.object(cli, "resolve_repo_dir",
                                            return_value=pathlib.Path(cli.__file__).resolve().parent.parent))
            stack.enter_context(patch.object(cli, "pr_ref_oids", return_value=("a" * 40, "b" * 40)))
            stack.enter_context(patch.object(cli, "gh_json", return_value={}))
            stack.enter_context(patch.object(cli, "fetch_thread_replies", return_value={}))
            stack.enter_context(patch.object(cli, "rubrics_repo_sha", return_value=("c" * 40, False)))
            stack.enter_context(patch.object(cli, "merge_base_sha", return_value="b" * 40))
            stack.enter_context(patch.object(cli, "prepare_review_source"))
            stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
            try:
                cli.main()
            except EngineCalled as call:
                cmd = call.cmd
            else:
                raise AssertionError("CLI did not invoke the review engine")
            assert cmd[cmd.index("--auth") + 1] == expected, (env_auth, flags, cmd)


def test_invalid_auth_environment_is_rejected():
    with contextlib.ExitStack() as stack:
        stack.enter_context(patch.object(sys, "argv", ["tauceti-review", "1"]))
        stack.enter_context(patch.dict(os.environ, {"TAUCETI_REVIEW_AUTH": "apikey"}))
        stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
        try:
            cli.main()
        except SystemExit as exit:
            assert exit.code not in (0, None)
        else:
            raise AssertionError("an unknown TAUCETI_REVIEW_AUTH was accepted")


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for test in tests:
        test()
        print(f"ok  {test.__name__}")
    print(f"\nall {len(tests)} CLI checks passed")
