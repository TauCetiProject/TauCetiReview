"""Tests for explicit Antigravity (agy) reviewer support and read-only enforcement."""

import json
import os
import pathlib
import subprocess
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "runner"))

import agy_review_guard  # noqa: E402
import cli  # noqa: E402
import pricing  # noqa: E402
import review  # noqa: E402
import reviewers  # noqa: E402


def test_exact_agy_model_and_retired_opus():
    assert reviewers.exact_agy_model("  gemini-pro-orchestrator-neon  ") == "gemini-pro-orchestrator-neon"
    for bad in ("", "   ", "auto", "Auto", "auto-high", "claude-opus-4-8", "claude-opus-4.8"):
        try:
            reviewers.exact_agy_model(bad)
        except ValueError:
            pass
        else:
            raise AssertionError(f"expected ValueError for model {bad!r}")


def test_reviewer_env_agy_copies_minimal_login_state():
    with tempfile.TemporaryDirectory() as real_home, tempfile.TemporaryDirectory() as base_dir:
        src = pathlib.Path(real_home) / ".gemini" / "antigravity-cli"
        src.mkdir(parents=True)
        (src / "installation_id").write_text("inst-123")
        (src / "jetski_state.pbtxt").write_text("oauth_state")
        (src / "jetbox_summaries_proto.pb").write_bytes(b"proto-bytes")
        (src / "conversations").mkdir()
        (src / "conversations" / "secret.json").write_text("do-not-copy")
        (pathlib.Path(real_home) / "AGENTS.md").write_text("personal instructions")
        env = {
            "PATH": os.environ.get("PATH", ""),
            "TAUCETI_AGY_HOME": real_home,
            "TAUCETI_AGY_DISABLE_INNER_SANDBOX": "1",
            "ANTHROPIC_API_KEY": "sk-ant-leak",
            "OPENAI_API_KEY": "sk-oai-leak",
            "OPENROUTER_API_KEY": "sk-or-leak",
        }
        with patch.dict(os.environ, env, clear=True), patch.object(reviewers, "REV_HOME_BASE", base_dir):
            rev_env, isolated = reviewers.reviewer_env(
                "agy", {"anthropic": "sk-ant-leak", "openai": "sk-oai-leak"}, subscription=True
            )
            try:
                copied_dir = pathlib.Path(rev_env["HOME"]) / ".gemini" / "antigravity-cli"
                assert copied_dir.exists()
                assert (copied_dir / "installation_id").read_text() == "inst-123"
                assert (copied_dir / "jetski_state.pbtxt").read_text() == "oauth_state"
                assert (copied_dir / "jetbox_summaries_proto.pb").read_bytes() == b"proto-bytes"
                assert (copied_dir / "jetski_state.pbtxt").stat().st_mode & 0o777 == 0o600
                assert rev_env.get("TAUCETI_AGY_DISABLE_INNER_SANDBOX") == "1"
                assert not (copied_dir / "conversations").exists()
                assert not (pathlib.Path(rev_env["HOME"]) / "AGENTS.md").exists()
                for k in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "OPENROUTER_API_KEY", "KIRO_API_KEY"):
                    assert k not in rev_env
            finally:
                reviewers.cleanup_rev_home(isolated)


def test_reviewer_env_agy_copies_file_oauth_token_without_jetski_state():
    with tempfile.TemporaryDirectory() as real_home, tempfile.TemporaryDirectory() as base_dir:
        src = pathlib.Path(real_home) / ".gemini" / "antigravity-cli"
        src.mkdir(parents=True)
        (src / "antigravity-oauth-token").write_text('{"token":{"access_token":"x"}}')
        with patch.dict(
            os.environ,
            {"PATH": os.environ.get("PATH", ""), "TAUCETI_AGY_HOME": real_home},
            clear=True,
        ), patch.object(reviewers, "REV_HOME_BASE", base_dir):
            rev_env, isolated = reviewers.reviewer_env("agy", {}, subscription=True)
            try:
                copied = pathlib.Path(rev_env["HOME"]) / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"
                assert copied.is_file()
                assert json.loads(copied.read_text()) == {"token": {"access_token": "x"}}
                assert copied.stat().st_mode & 0o777 == 0o600
            finally:
                reviewers.cleanup_rev_home(isolated)


def test_reviewer_env_agy_fallback_when_login_file_absent():
    with tempfile.TemporaryDirectory() as real_home, tempfile.TemporaryDirectory() as base_dir:
        with patch.dict(
            os.environ,
            {"PATH": os.environ.get("PATH", ""), "HOME": real_home},
            clear=True,
        ), patch.object(reviewers, "REV_HOME_BASE", base_dir):
            rev_env, isolated = reviewers.reviewer_env("agy", {}, subscription=True)
            try:
                assert rev_env["HOME"] == real_home
            finally:
                reviewers.cleanup_rev_home(isolated)


def test_reviewer_env_agy_forwards_loopback_oauth_proxy_only_in_container():
    with tempfile.TemporaryDirectory() as real_home, tempfile.TemporaryDirectory() as base_dir:
        src = pathlib.Path(real_home) / ".gemini" / "antigravity-cli"
        src.mkdir(parents=True)
        (src / "antigravity-oauth-token").write_text('{"token":{"access_token":"x"}}')
        with patch.dict(
            os.environ,
            {
                "PATH": os.environ.get("PATH", ""),
                "TAUCETI_AGY_HOME": real_home,
                "TAUCETI_AGY_DISABLE_INNER_SANDBOX": "1",
                "TAUCETI_AGY_OAUTH_PROXY": "http://127.0.0.1:43210",
            },
            clear=True,
        ), patch.object(reviewers, "REV_HOME_BASE", base_dir):
            rev_env, isolated = reviewers.reviewer_env("agy", {}, subscription=True)
            try:
                assert rev_env.get("HTTPS_PROXY") == "http://127.0.0.1:43210"
                assert "daily-cloudcode-pa.googleapis.com" in rev_env.get("NO_PROXY", "")
                assert "oauth2.googleapis.com" not in rev_env.get("NO_PROXY", "")
            finally:
                reviewers.cleanup_rev_home(isolated)

        # Ignored when TAUCETI_AGY_DISABLE_INNER_SANDBOX is unset, and rejects non-loopback/malformed URLs
        for extra in (
            {"TAUCETI_AGY_OAUTH_PROXY": "http://127.0.0.1:43210"},
            {"TAUCETI_AGY_DISABLE_INNER_SANDBOX": "1", "TAUCETI_AGY_OAUTH_PROXY": "http://10.0.0.1:8080"},
            {"TAUCETI_AGY_DISABLE_INNER_SANDBOX": "1", "TAUCETI_AGY_OAUTH_PROXY": "https://127.0.0.1:8080"},
            {"TAUCETI_AGY_DISABLE_INNER_SANDBOX": "1", "TAUCETI_AGY_OAUTH_PROXY": "http://127.0.0.1:8080/x"},
            {"TAUCETI_AGY_DISABLE_INNER_SANDBOX": "1", "TAUCETI_AGY_OAUTH_PROXY": "http://127.0.0.1:99999"},
            {"TAUCETI_AGY_DISABLE_INNER_SANDBOX": "1", "TAUCETI_AGY_OAUTH_PROXY": "http://u@127.0.0.1:8080"},
        ):
            with patch.dict(
                os.environ,
                {"PATH": os.environ.get("PATH", ""), "TAUCETI_AGY_HOME": real_home, **extra},
                clear=True,
            ), patch.object(reviewers, "REV_HOME_BASE", base_dir):
                rev_env, isolated = reviewers.reviewer_env("agy", {}, subscription=True)
                try:
                    assert "HTTPS_PROXY" not in rev_env, f"unexpected HTTPS_PROXY for {extra!r}"
                    assert "NO_PROXY" not in rev_env, f"unexpected NO_PROXY for {extra!r}"
                finally:
                    reviewers.cleanup_rev_home(isolated)


def test_review_guard_policy():
    with tempfile.TemporaryDirectory() as root:
        root_p = pathlib.Path(root).resolve()
        (root_p / "code").mkdir()
        (root_p / "code" / "Main.lean").write_text("theorem ok : True := trivial\n")
        (root_p / ".agents").mkdir()
        (root_p / ".agents" / "hooks.json").write_text("{}")

        def check(tool, args):
            return reviewers._agy_review_guard_decision({"toolCall": {"name": tool, "args": args}}, str(root_p))

        # Allowed read_file & single read-only commands inside workspace
        assert check("read_file", {"Path": "code/Main.lean"})[0]
        assert check("read_file", {"Path": str(root_p / "code" / "Main.lean")})[0]
        assert check("run_command", {"CommandLine": "rg -n 'theorem ok' code"})[0]
        assert check("run_command", {"CommandLine": "rg -e 'foo$' code"})[0]
        assert check("run_command", {"CommandLine": "grep -rn 'trivial' code/Main.lean"})[0]
        assert check("run_command", {"CommandLine": "find code -name '*.lean'"})[0]
        assert check("run_command", {"CommandLine": "git diff main..HEAD -- code/Main.lean"})[0]
        assert check("run_command", {"CommandLine": f"git -C {root_p} log -n 5 --oneline"})[0]
        assert check("run_command", {"CommandLine": "ls -la code"})[0]

        # Denied tools & escapes
        assert not check("write_file", {"Path": "code/Main.lean", "Content": "x"})[0]
        assert not check("edit_file", {"Path": "code/Main.lean"})[0]
        assert not check("search_web", {"query": "secrets"})[0]
        assert not check("read_file", {"Path": "/etc/passwd"})[0]
        assert not check("read_file", {"Path": "../outside.txt"})[0]
        assert not check("read_file", {"Path": ".agents/hooks.json"})[0]

        # Denied command flags, operators, and escapes
        assert not check("run_command", {"CommandLine": "ls", "BypassSandbox": True})[0]
        assert not check("run_command", {"CommandLine": "ls", "IsDaemon": True})[0]
        assert not check("run_command", {"CommandLine": "rg foo | cat"})[0]
        assert not check("run_command", {"CommandLine": "ls && id"})[0]
        assert not check("run_command", {"CommandLine": "cat code/Main.lean > out.txt"})[0]
        assert not check("run_command", {"CommandLine": "ls $(id)"})[0]
        assert not check("run_command", {"CommandLine": 'rg "a$(id)" code'})[0]
        assert not check("run_command", {"CommandLine": 'cat "$HOME/.ssh/id_rsa"'})[0]
        assert not check("run_command", {"CommandLine": "python3 -c 'print(1)'"})[0]
        assert not check("run_command", {"CommandLine": "find code -exec rm {} +"})[0]
        assert not check("run_command", {"CommandLine": "find code -delete"})[0]
        assert not check("run_command", {"CommandLine": "rg --pre echo foo code"})[0]
        assert not check("run_command", {"CommandLine": "rg -f /etc/passwd code"})[0]
        assert not check("run_command", {"CommandLine": "grep -nf /etc/passwd foo"})[0]
        assert not check("run_command", {"CommandLine": "sort -o out.txt code/Main.lean"})[0]
        assert not check("run_command", {"CommandLine": "git -c core.pager=sh diff"})[0]
        assert not check("run_command", {"CommandLine": "git commit -m x"})[0]
        assert not check("run_command", {"CommandLine": "git push"})[0]
        assert not check("run_command", {"CommandLine": "git diff --no-index /etc/passwd /etc/hosts"})[0]
        assert not check("run_command", {"CommandLine": "cat /etc/passwd"})[0]
        assert not check("run_command", {"CommandLine": "cat .agents/hooks.json"})[0]


def test_stage_guard_cleans_up_and_runs_as_hook():
    with tempfile.TemporaryDirectory() as root:
        root_p = pathlib.Path(root).resolve()
        settings_holder = {}
        try:
            with reviewers._stage_agy_review_guard(str(root_p)) as settings_path:
                settings_holder["path"] = pathlib.Path(settings_path)
                assert settings_holder["path"].is_file()
                guard_path = root_p / ".agents" / "review_guard.py"
                hooks_path = root_p / ".agents" / "hooks.json"
                agent_path = root_p / ".agents" / "agents" / "tauceti-reviewer.md"
                assert guard_path.is_file()
                assert hooks_path.is_file()
                assert agent_path.is_file()
                hooks = json.loads(hooks_path.read_text())
                assert hooks["tauceti-review-guard"]["PreToolUse"][0]["matcher"] == "*"
                r_allow = subprocess.run(
                    [sys.executable, str(guard_path), str(root_p)],
                    input=json.dumps({"toolCall": {"name": "run_command", "args": {"CommandLine": "ls"}}}),
                    text=True,
                    capture_output=True,
                    check=True,
                )
                assert json.loads(r_allow.stdout) == {"decision": "allow"}
                r_deny = subprocess.run(
                    [sys.executable, str(guard_path), str(root_p)],
                    input=json.dumps({"toolCall": {"name": "run_command", "args": {"CommandLine": "rm -rf ."}}}),
                    text=True,
                    capture_output=True,
                    check=True,
                )
                assert json.loads(r_deny.stdout)["decision"] == "deny"
                raise RuntimeError("boom")
        except RuntimeError:
            pass
        assert not (root_p / ".agents").exists()
        assert not settings_holder["path"].exists()


def test_run_agy_and_tool_trace():
    with tempfile.TemporaryDirectory() as root:
        root_p = pathlib.Path(root).resolve()
        (root_p / "code").mkdir()
        (root_p / "code" / "Foo.lean").write_text("-- foo\n")
        stream = "\n".join([
            json.dumps({"event": "init", "conversation_id": "conv-123", "init": {"model": pricing.AGY_MODEL}}),
            json.dumps({"event": "step_update", "step_update": {
                "step_index": 1, "state": "ACTIVE", "step_type": "tool",
                "tool_name": "read_file", "tool_info": {"name": "read_file", "parameters": {"Path": "code/Foo.lean"}},
            }}),
            json.dumps({"event": "step_update", "step_update": {
                "step_index": 1, "state": "DONE", "step_type": "tool",
                "tool_name": "read_file", "tool_info": {"name": "read_file", "parameters": {"Path": "code/Foo.lean"}},
            }}),
            json.dumps({"event": "step_update", "step_update": {
                "step_index": 2, "state": "DONE", "step_type": "tool",
                "tool_name": "run_command", "tool_info": {"name": "run_command", "parameters": {"CommandLine": "rg secret-token code"}},
            }}),
            json.dumps({"event": "step_update", "step_update": {
                "step_index": 3, "state": "ERROR", "step_type": "tool",
                "tool_name": "write_file", "tool_info": {"name": "write_file", "error": {"type": "PERMISSION_DENIED", "message": "denied"}},
            }}),
            json.dumps({"event": "result", "conversation_id": "conv-123", "result": {
                "conversation_id": "conv-123",
                "status": "SUCCESS",
                "response": "Looks good",
                "usage": {"input_tokens": 120, "cache_read_tokens": 800, "output_tokens": 30, "thinking_tokens": 10},
            }}),
        ])
        captured = {}

        def fake_sh(cmd, cwd=None, env=None, stdin_text=None):
            captured["cmd"] = cmd
            captured["cwd"] = cwd
            captured["stdin"] = stdin_text
            sfile = pathlib.Path(cmd[cmd.index("--settings") + 1])
            captured["settings_exists_during_run"] = sfile.is_file()
            captured["settings_json"] = json.loads(sfile.read_text())
            captured["hooks_exist_during_run"] = (root_p / ".agents" / "hooks.json").is_file()
            return SimpleNamespace(returncode=0, stdout=stream, stderr="")

        with patch.object(reviewers, "sh", fake_sh):
            out = reviewers.run_agy("REVIEW_PROMPT", str(root_p), pricing.AGY_MODEL, {"HOME": "/tmp/h"})

        cmd = captured["cmd"]
        assert cmd[0] == "agy"
        assert "--sandbox" in cmd
        assert "--disable-slash-commands" in cmd
        assert "--dangerously-skip-permissions" not in cmd
        assert cmd[cmd.index("--agent") + 1] == "tauceti-reviewer"
        assert cmd[cmd.index("--model") + 1] == pricing.AGY_MODEL
        assert "--effort" not in cmd
        assert captured["settings_exists_during_run"]
        assert captured["hooks_exist_during_run"]
        assert captured["settings_json"]["toolPermission"] == "proceed-in-sandbox"
        assert captured["settings_json"]["enableTerminalSandbox"] is True
        assert "unsandboxed(*)" in captured["settings_json"]["permissions"]["deny"]
        assert not (root_p / ".agents").exists()
        assert json.loads(captured["stdin"]) == {
            "event": "user", "message": {"role": "user", "content": "REVIEW_PROMPT"},
        }
        assert out["text"] == "Looks good"
        assert out["session_id"] == "conv-123"
        assert out["usage"] == {"input_tokens": 120, "cache_read_input_tokens": 800, "output_tokens": 40}
        assert "cost_usd" not in out
        assert "secret-token" not in json.dumps(out["tool_trace"])
        assert out["tool_trace"][0] == {"tool": "read_file", "target": "code/Foo.lean", "ok": True}
        assert out["tool_trace"][1] == {"tool": "run_command", "ok": True}
        assert out["tool_trace_meta"] == {"total_calls": 3, "successful_calls": 2, "trace_truncated": False, "denied_calls": 1}

        tot_tok = pricing.sum_usage([{"provider": "agy", "usage": out["usage"]}])
        assert tot_tok == {
            "input_tokens": 920,
            "fresh_input_tokens": 120,
            "cached_input_tokens": 800,
            "cache_creation_input_tokens": 0,
            "output_tokens": 40,
            "reasoning_output_tokens": 0,
        }


def test_run_agy_container_mode_relaxes_only_inner_sandbox():
    with tempfile.TemporaryDirectory() as root:
        root_p = pathlib.Path(root).resolve()
        stream = json.dumps({"event": "result", "conversation_id": "c1", "result": {"status": "SUCCESS", "response": "ok"}})
        captured = {}

        def fake_sh(cmd, cwd=None, env=None, stdin_text=None):
            captured["cmd"] = cmd
            sfile = pathlib.Path(cmd[cmd.index("--settings") + 1])
            captured["settings"] = json.loads(sfile.read_text())
            captured["hooks_exist"] = (root_p / ".agents" / "hooks.json").is_file()
            return SimpleNamespace(returncode=0, stdout=stream, stderr="")

        with patch.object(reviewers, "sh", fake_sh):
            out = reviewers.run_agy(
                "REVIEW_PROMPT",
                str(root_p),
                pricing.AGY_MODEL,
                {"HOME": "/tmp/h", "TAUCETI_AGY_DISABLE_INNER_SANDBOX": "1"},
            )

        assert out["text"] == "ok"
        cmd = captured["cmd"]
        assert "--sandbox" not in cmd
        assert "--dangerously-skip-permissions" not in cmd
        assert "--disable-slash-commands" in cmd
        assert cmd[cmd.index("--agent") + 1] == "tauceti-reviewer"
        assert captured["hooks_exist"]
        s = captured["settings"]
        assert s["toolPermission"] == "always-proceed"
        assert s["enableTerminalSandbox"] is False
        assert s["allowNonWorkspaceAccess"] is False
        assert "unsandboxed(*)" not in s["permissions"]["deny"]
        for kept in ("write_file(*)", "read_url(*)", "execute_url(*)", "download_url(*)", "mcp(*)"):
            assert kept in s["permissions"]["deny"]
        assert not (root_p / ".agents").exists()


def test_cli_agy_explicit_only_and_auth_gate():
    import io

    class StopAtRepoResolve(RuntimeError):
        pass

    assert "agy" not in pricing.dispatch_models()
    assert review.AGY_MODEL == "gemini-pro-orchestrator-neon"

    with tempfile.TemporaryDirectory() as d:
        fake_bin = pathlib.Path(d)
        for name in ("git", "gh", "claude", "codex", "agy"):
            p = fake_bin / name
            p.write_text("#!/bin/sh\nexit 0\n")
            p.chmod(0o755)
        fake_source = SimpleNamespace(publisher_key=lambda: "tester")
        base_env = {
            "PATH": str(fake_bin),
            "HOME": d,
            "ANTHROPIC_API_KEY": "k1",
            "OPENAI_API_KEY": "k2",
        }
        # Never auto-drawn in subscription mode (claude,codex only)
        err_default = io.StringIO()
        with (
            patch.dict(os.environ, base_env, clear=True),
            patch.object(sys, "argv", ["tauceti-review", "42"]),
            patch.object(cli, "review_source", return_value=fake_source),
            patch.object(cli, "resolve_repo_dir", side_effect=StopAtRepoResolve()),
            patch("sys.stderr", err_default),
        ):
            try:
                cli.main()
            except StopAtRepoResolve:
                pass
        assert "reviewers: claude,codex\n" in err_default.getvalue(), err_default.getvalue()

        # Enabled when explicitly selected with --reviewer agy in subscription mode
        err_explicit = io.StringIO()
        with (
            patch.dict(os.environ, base_env, clear=True),
            patch.object(sys, "argv", ["tauceti-review", "42", "--reviewer", "agy"]),
            patch.object(cli, "review_source", return_value=fake_source),
            patch.object(cli, "resolve_repo_dir", side_effect=StopAtRepoResolve()),
            patch("sys.stderr", err_explicit),
        ):
            try:
                cli.main()
            except StopAtRepoResolve:
                pass
        assert "reviewers: agy\n" in err_explicit.getvalue(), err_explicit.getvalue()

        # Rejected under --auth api
        with (
            patch.dict(os.environ, base_env, clear=True),
            patch.object(sys, "argv", ["tauceti-review", "42", "--auth", "api", "--reviewer", "agy"]),
            patch.object(cli, "review_source", return_value=fake_source),
            patch("sys.stderr", io.StringIO()),
        ):
            try:
                cli.main()
            except SystemExit as exc:
                assert exc.code != 0
            else:
                raise AssertionError("expected SystemExit for --auth api --reviewer agy")

        # review.py also rejects --providers agy with --auth api
        r = subprocess.run(
            [
                sys.executable, str(ROOT / "runner" / "review.py"),
                "--pr", "42", "--diff-file", "/dev/null", "--store", d,
                "--auth", "api", "--providers", "agy",
            ],
            capture_output=True,
            text=True,
        )
        assert r.returncode != 0
        assert "subscription" in r.stderr


if __name__ == "__main__":
    test_exact_agy_model_and_retired_opus()
    print("ok  test_exact_agy_model_and_retired_opus")
    test_reviewer_env_agy_copies_minimal_login_state()
    print("ok  test_reviewer_env_agy_copies_minimal_login_state")
    test_reviewer_env_agy_copies_file_oauth_token_without_jetski_state()
    print("ok  test_reviewer_env_agy_copies_file_oauth_token_without_jetski_state")
    test_reviewer_env_agy_fallback_when_login_file_absent()
    print("ok  test_reviewer_env_agy_fallback_when_login_file_absent")
    test_reviewer_env_agy_forwards_loopback_oauth_proxy_only_in_container()
    print("ok  test_reviewer_env_agy_forwards_loopback_oauth_proxy_only_in_container")
    test_review_guard_policy()
    print("ok  test_review_guard_policy")
    test_stage_guard_cleans_up_and_runs_as_hook()
    print("ok  test_stage_guard_cleans_up_and_runs_as_hook")
    test_run_agy_and_tool_trace()
    print("ok  test_run_agy_and_tool_trace")
    test_run_agy_container_mode_relaxes_only_inner_sandbox()
    print("ok  test_run_agy_container_mode_relaxes_only_inner_sandbox")
    test_cli_agy_explicit_only_and_auth_gate()
    print("ok  test_cli_agy_explicit_only_and_auth_gate")
