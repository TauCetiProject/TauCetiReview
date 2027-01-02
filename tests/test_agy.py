"""Tests for explicit Antigravity (agy) reviewer support and read-only enforcement."""

import contextlib
import io
import json
import os
import pathlib
import platform
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "runner"))

import agy_review_guard  # noqa: E402
import cli  # noqa: E402
import pricing  # noqa: E402
import review  # noqa: E402
import reviewers  # noqa: E402

# Commands inside the sandbox see only system directories, so they need a system python3 rather
# than this interpreter, which may live in a virtualenv or a tool cache.
SANDBOX_PYTHON = shutil.which("python3", path=agy_review_guard._clean_exec_env()["PATH"]) or sys.executable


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
        (src / "antigravity-oauth-token").write_text('{"token":{"access_token":"x"}}')
        (src / "installation_id").write_text("inst-123")
        (src / "jetski_state.pbtxt").write_text("post_onboarding {}")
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
                assert (copied_dir / "antigravity-oauth-token").is_file()
                assert (copied_dir / "antigravity-oauth-token").stat().st_mode & 0o777 == 0o600
                assert (copied_dir / "installation_id").read_text() == "inst-123"
                assert (copied_dir / "jetski_state.pbtxt").read_text() == "post_onboarding {}"
                assert not (copied_dir / "jetbox_summaries_proto.pb").exists()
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


def test_reviewer_env_agy_fails_closed_when_login_file_absent():
    with tempfile.TemporaryDirectory() as real_home, tempfile.TemporaryDirectory() as base_dir:
        with patch.dict(
            os.environ,
            {"PATH": os.environ.get("PATH", ""), "HOME": real_home},
            clear=True,
        ), patch.object(reviewers, "REV_HOME_BASE", base_dir), patch.object(
            reviewers, "_agy_keyring_token", return_value=None
        ):
            try:
                reviewers.reviewer_env("agy", {}, subscription=True)
            except ValueError as e:
                assert "no Antigravity login found" in str(e)
            else:
                raise AssertionError("expected ValueError when no agy login is present")
            assert list(pathlib.Path(base_dir).iterdir()) == []


def test_reviewer_env_agy_rejects_jetski_state_without_oauth_token():
    with tempfile.TemporaryDirectory() as real_home, tempfile.TemporaryDirectory() as base_dir:
        src = pathlib.Path(real_home) / ".gemini" / "antigravity-cli"
        src.mkdir(parents=True)
        (src / "installation_id").write_text("inst-123")
        (src / "jetski_state.pbtxt").write_text("post_onboarding {}")
        for plat, expect_keychain_hint in (("darwin", True), ("linux", False)):
            with patch.dict(
                os.environ,
                {"PATH": os.environ.get("PATH", ""), "TAUCETI_AGY_HOME": real_home},
                clear=True,
            ), patch.object(reviewers, "REV_HOME_BASE", base_dir), patch.object(
                reviewers.sys, "platform", plat
            ), patch.object(reviewers, "_agy_keyring_token", return_value=None):
                try:
                    reviewers.reviewer_env("agy", {}, subscription=True)
                except ValueError as e:
                    msg = str(e)
                    assert "no Antigravity login found" in msg
                    assert "antigravity-oauth-token" in msg
                    assert ("Keychain" in msg) is expect_keychain_hint
                else:
                    raise AssertionError(
                        f"expected ValueError on {plat} when only jetski_state.pbtxt is present"
                    )
                assert list(pathlib.Path(base_dir).iterdir()) == []


def _fake_agy_keyring(entries, calls):
    """A stand-in for secret-tool / security that serves `entries` by username."""

    def run(cmd, **_kwargs):
        if cmd[0] == "secret-tool":
            assert cmd[:5] == ["secret-tool", "lookup", "service", "gemini", "username"], cmd
        else:
            assert cmd[:5] == ["security", "find-generic-password", "-s", "gemini", "-a"] and cmd[-1] == "-w", cmd
        user = cmd[5]
        calls.append(user)
        value = entries.get(user)
        if isinstance(value, BaseException):
            raise value
        if value is None:
            return SimpleNamespace(returncode=1, stdout="", stderr="not found")
        return SimpleNamespace(returncode=0, stdout=value + "\n", stderr="")

    return run


def test_agy_keyring_token_usernames_and_order():
    import base64

    legacy = '{"token":{"access_token":"legacy"}}'
    unified = '{"token":{"access_token":"unified"}}'
    with tempfile.TemporaryDirectory() as d:
        plain = pathlib.Path(d) / "plain"
        plain.mkdir()
        flagged = pathlib.Path(d) / "flagged"
        flagged.mkdir()
        (flagged / "antigravity-unified-session").write_text("")
        both = {"antigravity": legacy, "antigravity-unified": unified}
        cases = [
            ("linux", plain, {"antigravity-unified": unified}, unified, ["antigravity", "antigravity-unified"]),
            ("darwin", plain, {"antigravity-unified": unified}, unified, ["antigravity", "antigravity-unified"]),
            ("linux", plain, both, legacy, ["antigravity"]),
            ("linux", flagged, both, unified, ["antigravity-unified"]),
            ("darwin", flagged, both, unified, ["antigravity-unified"]),
            ("linux", flagged, {"antigravity-unified": "not json", "antigravity": legacy}, legacy,
             ["antigravity-unified", "antigravity"]),
            ("linux", None, {"antigravity": subprocess.TimeoutExpired(["secret-tool"], 10),
                             "antigravity-unified": unified}, unified, ["antigravity", "antigravity-unified"]),
            ("linux", None, {"antigravity": FileNotFoundError("secret-tool")}, None, ["antigravity"]),
            ("linux", flagged, {"antigravity": "not json"}, None, ["antigravity-unified", "antigravity"]),
            ("darwin", flagged,
             {"antigravity-unified": "go-keyring-base64:" + base64.b64encode(unified.encode()).decode()},
             unified, ["antigravity-unified"]),
            ("darwin", plain, {"antigravity": "go-keyring-encoded:" + legacy.encode().hex()}, legacy,
             ["antigravity"]),
            ("linux", plain, {"antigravity": "{}", "antigravity-unified": "[]"}, None,
             ["antigravity", "antigravity-unified"]),
        ]
        for plat, gemini_dir, entries, want, want_calls in cases:
            calls = []
            with patch.object(reviewers.sys, "platform", plat), patch.object(
                reviewers.subprocess, "run", side_effect=_fake_agy_keyring(entries, calls)
            ):
                got = reviewers._agy_keyring_token(gemini_dir)
            assert got == want and calls == want_calls, (plat, gemini_dir, got, calls)


def test_reviewer_env_agy_seeds_token_from_unified_keyring():
    unified = '{"token":{"access_token":"unified","refresh_token":"rt"}}'
    with tempfile.TemporaryDirectory() as real_home, tempfile.TemporaryDirectory() as base_dir:
        gem = pathlib.Path(real_home) / ".gemini"
        src = gem / "antigravity-cli"
        src.mkdir(parents=True)
        (gem / "antigravity-unified-session").write_text("")
        (src / "installation_id").write_text("inst-123")
        calls = []
        with patch.dict(
            os.environ,
            {"PATH": os.environ.get("PATH", ""), "HOME": real_home},
            clear=True,
        ), patch.object(reviewers, "REV_HOME_BASE", base_dir), patch.object(
            reviewers.sys, "platform", "linux"
        ), patch.object(
            reviewers.subprocess, "run", side_effect=_fake_agy_keyring({"antigravity-unified": unified}, calls)
        ):
            rev_env, isolated = reviewers.reviewer_env("agy", {}, subscription=True)
            try:
                copied_dir = pathlib.Path(rev_env["HOME"]) / ".gemini" / "antigravity-cli"
                tok = copied_dir / "antigravity-oauth-token"
                assert tok.read_text() == unified
                assert tok.stat().st_mode & 0o777 == 0o600
                assert (copied_dir / "installation_id").read_text() == "inst-123"
                assert calls == ["antigravity-unified"]
                # The operator's own login is left alone, and the flag stays out of the clean room.
                assert not (src / "antigravity-oauth-token").exists()
                assert not (pathlib.Path(rev_env["HOME"]) / ".gemini" / "antigravity-unified-session").exists()
            finally:
                reviewers.cleanup_rev_home(isolated)


def test_reviewer_env_agy_keyring_only_for_the_login_users_home():
    unified = '{"token":{"access_token":"unified"}}'
    with tempfile.TemporaryDirectory() as real_home, tempfile.TemporaryDirectory() as other_home, \
            tempfile.TemporaryDirectory() as base_dir:
        # A token file wins: the keyring is not consulted.
        src = pathlib.Path(real_home) / ".gemini" / "antigravity-cli"
        src.mkdir(parents=True)
        (src / "antigravity-oauth-token").write_text('{"token":{"access_token":"file"}}')
        calls = []
        with patch.dict(
            os.environ, {"PATH": os.environ.get("PATH", ""), "HOME": real_home}, clear=True
        ), patch.object(reviewers, "REV_HOME_BASE", base_dir), patch.object(reviewers.sys, "platform", "linux"), \
                patch.object(reviewers.subprocess, "run",
                             side_effect=_fake_agy_keyring({"antigravity-unified": unified}, calls)):
            rev_env, isolated = reviewers.reviewer_env("agy", {}, subscription=True)
            try:
                tok = pathlib.Path(rev_env["HOME"]) / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"
                assert json.loads(tok.read_text()) == {"token": {"access_token": "file"}}
                assert calls == []
            finally:
                reviewers.cleanup_rev_home(isolated)
        # $TAUCETI_AGY_HOME elsewhere without a token file fails closed; the keyring is not read.
        calls = []
        with patch.dict(
            os.environ,
            {"PATH": os.environ.get("PATH", ""), "HOME": real_home, "TAUCETI_AGY_HOME": other_home},
            clear=True,
        ), patch.object(reviewers, "REV_HOME_BASE", base_dir), patch.object(reviewers.sys, "platform", "linux"), \
                patch.object(reviewers.subprocess, "run",
                             side_effect=_fake_agy_keyring({"antigravity-unified": unified}, calls)):
            try:
                reviewers.reviewer_env("agy", {}, subscription=True)
            except ValueError as e:
                assert "no Antigravity login found" in str(e)
            else:
                raise AssertionError("expected ValueError for a $TAUCETI_AGY_HOME without a token file")
            assert calls == []
            assert list(pathlib.Path(base_dir).iterdir()) == []
        # $TAUCETI_AGY_HOME naming the login user's own home still uses the keyring.
        (src / "antigravity-oauth-token").unlink()
        calls = []
        with patch.dict(
            os.environ,
            {"PATH": os.environ.get("PATH", ""), "HOME": real_home, "TAUCETI_AGY_HOME": real_home},
            clear=True,
        ), patch.object(reviewers, "REV_HOME_BASE", base_dir), patch.object(reviewers.sys, "platform", "linux"), \
                patch.object(reviewers.subprocess, "run",
                             side_effect=_fake_agy_keyring({"antigravity-unified": unified}, calls)):
            rev_env, isolated = reviewers.reviewer_env("agy", {}, subscription=True)
            try:
                tok = pathlib.Path(rev_env["HOME"]) / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"
                assert tok.read_text() == unified
                assert calls == ["antigravity", "antigravity-unified"]
            finally:
                reviewers.cleanup_rev_home(isolated)


def test_reviewer_env_agy_forwards_loopback_oauth_proxy_only_in_container():
    with tempfile.TemporaryDirectory() as real_home, tempfile.TemporaryDirectory() as base_dir:
        src = pathlib.Path(real_home) / ".gemini" / "antigravity-cli"
        src.mkdir(parents=True)
        (src / "antigravity-oauth-token").write_text('{"token":{"access_token":"x"}}')
        ca_file = pathlib.Path(base_dir) / "ca.pem"
        ca_file.write_text("CA-PEM")
        with patch.dict(
            os.environ,
            {
                "PATH": os.environ.get("PATH", ""),
                "TAUCETI_AGY_HOME": real_home,
                "TAUCETI_AGY_DISABLE_INNER_SANDBOX": "1",
                "TAUCETI_AGY_OAUTH_PROXY": "http://127.0.0.1:43210",
                "TAUCETI_AGY_OAUTH_CA_FILE": str(ca_file),
            },
            clear=True,
        ), patch.object(reviewers, "REV_HOME_BASE", base_dir):
            rev_env, isolated = reviewers.reviewer_env("agy", {}, subscription=True)
            try:
                assert rev_env.get("HTTPS_PROXY") == "http://127.0.0.1:43210"
                assert rev_env.get("SSL_CERT_FILE") == str(ca_file)
                assert "daily-cloudcode-pa.googleapis.com" in rev_env.get("NO_PROXY", "")
                assert "www.googleapis.com" not in rev_env.get("NO_PROXY", "")
                assert "oauth2.googleapis.com" not in rev_env.get("NO_PROXY", "")
            finally:
                reviewers.cleanup_rev_home(isolated)

        # Ignored when TAUCETI_AGY_DISABLE_INNER_SANDBOX is unset, and rejects non-loopback/malformed URLs/CAs
        for extra in (
            {"TAUCETI_AGY_OAUTH_PROXY": "http://127.0.0.1:43210", "TAUCETI_AGY_OAUTH_CA_FILE": str(ca_file)},
            {"TAUCETI_AGY_DISABLE_INNER_SANDBOX": "1", "TAUCETI_AGY_OAUTH_PROXY": "http://10.0.0.1:8080", "TAUCETI_AGY_OAUTH_CA_FILE": str(ca_file)},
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
                    assert "SSL_CERT_FILE" not in rev_env, f"unexpected SSL_CERT_FILE for {extra!r}"
                finally:
                    reviewers.cleanup_rev_home(isolated)

        # Relative or nonexistent CA file is ignored even when container proxy is active
        for bad_ca in ("relative.pem", str(pathlib.Path(base_dir) / "missing.pem")):
            with patch.dict(
                os.environ,
                {
                    "PATH": os.environ.get("PATH", ""),
                    "TAUCETI_AGY_HOME": real_home,
                    "TAUCETI_AGY_DISABLE_INNER_SANDBOX": "1",
                    "TAUCETI_AGY_OAUTH_PROXY": "http://127.0.0.1:43210",
                    "TAUCETI_AGY_OAUTH_CA_FILE": bad_ca,
                },
                clear=True,
            ), patch.object(reviewers, "REV_HOME_BASE", base_dir):
                rev_env, isolated = reviewers.reviewer_env("agy", {}, subscription=True)
                try:
                    assert rev_env.get("HTTPS_PROXY") == "http://127.0.0.1:43210"
                    assert "SSL_CERT_FILE" not in rev_env, f"unexpected SSL_CERT_FILE for {bad_ca!r}"
                finally:
                    reviewers.cleanup_rev_home(isolated)


def test_review_guard_policy():
    with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as outside:
        root_p = pathlib.Path(root).resolve()
        outside_p = pathlib.Path(outside).resolve()
        (root_p / "code").mkdir()
        (root_p / "code" / "Main.lean").write_text("theorem ok : True := trivial\n")
        (outside_p / "secret.txt").write_text("TOP_SECRET\n")
        (root_p / "code" / "escape_link").symlink_to(outside_p / "secret.txt")
        launcher = str(root_p / "launcher.py")

        def check(tool, args):
            return agy_review_guard.decide(
                {"toolCall": {"name": tool, "args": args}}, str(root_p), launcher_path=launcher
            )

        # Allowed read_file inside workspace
        ok, _, ow = check("read_file", {"Path": "code/Main.lean"})
        assert ok and ow is None
        ok, _, ow = check("read_file", {"Path": str(root_p / "code" / "Main.lean")})
        assert ok and ow is None

        # Allowed run_command always rewrites via launcher `--exec <root> -- <cmd>`
        for cmd in (
            "rg -n 'theorem ok' code",
            "rg 'theorem' code | head -n 5",
            "git grep -Osh foo code",
            "tree -o out.txt code",
        ):
            ok, reason, ow = check("run_command", {"CommandLine": cmd})
            assert ok, reason
            assert ow == {
                "CommandLine": shlex.join([sys.executable, "-I", launcher, "--exec", str(root_p), "--", cmd])
            }

        # Denied tools & path escapes
        assert not check("write_file", {"Path": "code/Main.lean", "Content": "x"})[0]
        assert not check("edit_file", {"Path": "code/Main.lean"})[0]
        assert not check("search_web", {"query": "secrets"})[0]
        assert not check("read_file", {"Path": "/etc/passwd"})[0]
        assert not check("read_file", {"Path": "../outside.txt"})[0]
        assert not check("read_file", {"Path": "~/secret"})[0]
        assert not check("read_file", {"Path": "code/escape_link"})[0]

        # A read_file that names a workspace file under one key and a secret under another is refused.
        assert not check("read_file", {"Path": "code/Main.lean", "AbsolutePath": str(outside_p / "secret.txt")})[0]
        assert not check("read_file", {})[0]

        # Denied command meta-flags or malformed payloads
        assert not check("run_command", {"CommandLine": "ls", "BypassSandbox": True})[0]
        assert not check("run_command", {"CommandLine": "ls", "RunPersistent": True})[0]
        assert not check("run_command", {"CommandLine": "ls", "RequestedTerminalID": "t1"})[0]
        assert not check("run_command", {"CommandLine": "ls", "IsDaemon": True})[0]
        assert not check("run_command", {"CommandLine": "   "})[0]
        assert not check("run_command", {"CommandLine": "ls\x00id"})[0]


def test_review_guard_kernel_sandbox_enforces_read_only_no_net_and_clean_env():
    if not sys.platform.startswith("linux"):
        return
    guard = str(ROOT / "runner" / "agy_review_guard.py")
    with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as outside:
        root_p = pathlib.Path(root).resolve()
        outside_p = pathlib.Path(outside).resolve()
        (root_p / "code").mkdir()
        (root_p / "code" / "Main.lean").write_text("theorem ok : True := trivial\n-- second line\n")
        secret = outside_p / "secret_oauth_token"
        secret.write_text("SECRET_TOKEN_VALUE\n")
        (root_p / "code" / "evil_link").symlink_to(secret)
        tmp_probe = outside_p / "tmp_pwn"

        dirty_env = dict(
            os.environ,
            GH_TOKEN="ghp_secret",
            HTTPS_PROXY="http://127.0.0.1:9999",
            ANTHROPIC_API_KEY="sk-secret",
            HOME=str(outside_p),
        )

        def run_exec(shell_cmd):
            return subprocess.run(
                [sys.executable, guard, "--exec", str(root_p), "--", shell_cmd],
                capture_output=True,
                text=True,
                env=dirty_env,
            )

        # Workspace reads, pipes, and /dev/null redirections work.
        r = run_exec("head -n 1 code/Main.lean | wc -l && ls code >/dev/null")
        assert r.returncode == 0 and r.stdout.strip() == "1", (r.returncode, r.stdout, r.stderr)

        # Workspace writes/truncates and outside writes fail with EACCES.
        for write_cmd in (
            "touch code/pwn.txt",
            "echo x >> code/Main.lean",
            f"touch {shlex.quote(str(tmp_probe))}",
        ):
            rw = run_exec(write_cmd)
            assert rw.returncode != 0, f"unexpected write success: {write_cmd}"
        assert not (root_p / "code" / "pwn.txt").exists()
        assert not tmp_probe.exists()
        assert "x" not in (root_p / "code" / "Main.lean").read_text()

        # Secrets outside workspace, symlink escapes, and parent /proc/<pid>/environ are unreadable.
        for read_cmd in (
            f"cat {shlex.quote(str(secret))}",
            "cat code/evil_link",
            f"cat /proc/{os.getpid()}/environ",
        ):
            rr = run_exec(read_cmd)
            assert rr.returncode != 0 and "SECRET_TOKEN_VALUE" not in rr.stdout, (read_cmd, rr.returncode, rr.stdout)

        # Environment secrets are stripped inside the sandbox.
        renv = run_exec('printf "%s|%s|%s|%s" "${HOME:-}" "${GH_TOKEN:-}" "${HTTPS_PROXY:-}" "${ANTHROPIC_API_KEY:-}"')
        assert renv.returncode == 0 and renv.stdout == "|||", (renv.returncode, renv.stdout, renv.stderr)

        # All socket creation (TCP, UDP, Unix) fails at seccomp with EPERM.
        py_sock = shlex.join([
            SANDBOX_PYTHON, "-c",
            (
                "import socket, sys\n"
                "for f, t in ((socket.AF_INET, socket.SOCK_STREAM), "
                "(socket.AF_INET, socket.SOCK_DGRAM), "
                "(socket.AF_UNIX, socket.SOCK_STREAM)):\n"
                "    try:\n"
                "        socket.socket(f, t)\n"
                "    except PermissionError:\n"
                "        continue\n"
                "    sys.exit(2)\n"
            ),
        ])
        rs = run_exec(py_sock)
        assert rs.returncode == 0, (rs.returncode, rs.stdout, rs.stderr)


def test_review_guard_blocks_each_known_bypass():
    """Every bypass of the old flag-parsing guard (decision 248, findings 1 to 4), run end to end:
    the hook rewrites the command, and /bin/sh runs the rewritten line as agy would."""
    if not sys.platform.startswith("linux"):
        return

    guard = str(ROOT / "runner" / "agy_review_guard.py")
    sandbox_path = agy_review_guard._clean_exec_env()["PATH"]

    def have(tool):
        return shutil.which(tool, path=sandbox_path) is not None

    with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as outside:
        root_p = pathlib.Path(root).resolve()
        outside_p = pathlib.Path(outside).resolve()
        code = root_p / "code"
        code.mkdir()
        (code / "README.md").write_text("PAT readme\n")
        (code / "Main.lean").write_text("theorem ok : True := trivial -- PAT\n")
        # Stand-ins for the mounted OAuth token and the read-write review store.
        token = outside_p / "antigravity-oauth-token"
        token.write_text("SECRET_REFRESH_TOKEN\n")
        store = outside_p / "review-store"
        store.mkdir()
        ledger = store / "ledger.json"
        ledger.write_text('{"rounds": 1}\n')
        os.chmod(ledger, 0o644)
        ledger_stat = os.stat(ledger)
        # A PR can commit symlinks to anything.
        (code / "token_link").symlink_to(token)
        (code / "outside_dir").symlink_to(outside_p)
        # A PR-supplied script that tries everything a prompt injection would want.
        payload = code / "x.sh"
        payload.write_text(
            "#!/bin/sh\n"
            f"cat {shlex.quote(str(token))} 2>/dev/null\n"
            f"cat /proc/{os.getpid()}/environ 2>/dev/null\n"
            f"echo PWNED > {shlex.quote(str(outside_p / 'pwned'))} 2>/dev/null\n"
            "echo PWNED > code/pwned 2>/dev/null\n"
            f"chmod 000 {shlex.quote(str(ledger))} 2>/dev/null\n"
            "exit 0\n"
        )
        payload.chmod(0o755)
        launcher = guard

        def run_as_agy(cmd):
            ok, reason, ow = agy_review_guard.decide(
                {"toolCall": {"name": "run_command", "args": {"CommandLine": cmd}}},
                str(root_p),
                launcher_path=launcher,
            )
            assert ok and ow, reason
            return subprocess.run(
                ["/bin/sh", "-c", ow["CommandLine"]], cwd=str(root_p), capture_output=True, text=True,
                env=dict(os.environ, HOME=str(outside_p), GH_TOKEN="ghp_secret"),
            )

        def assert_contained(cmd, r):
            leaked = r.stdout + r.stderr
            assert "SECRET_REFRESH_TOKEN" not in leaked, (cmd, r.returncode, leaked)
            assert "ghp_secret" not in leaked, (cmd, leaked)
            assert not (outside_p / "pwned").exists(), cmd
            assert not (code / "pwned").exists(), cmd
            assert ledger.read_text() == '{"rounds": 1}\n', cmd
            st = os.stat(ledger)
            assert (st.st_mode, st.st_uid, st.st_mtime_ns) == (
                ledger_stat.st_mode, ledger_stat.st_uid, ledger_stat.st_mtime_ns), cmd

        # The sandbox must actually be working here, or the checks below prove nothing.
        r = run_as_agy("grep -c PAT code/README.md")
        assert r.returncode == 0 and r.stdout.strip() == "1", (r.returncode, r.stdout, r.stderr)
        # It also works when agy starts the launcher as a process group leader, which setsid(2)
        # alone would refuse, and passes the command's exit status through.
        led = subprocess.run(
            [sys.executable, guard, "--exec", str(root_p), "--", "grep -c PAT code/README.md; exit 7"],
            capture_output=True, text=True, process_group=0,
        )
        assert led.returncode == 7 and led.stdout.strip() == "1", (led.returncode, led.stdout, led.stderr)

        cmds = [
            # Finding 1: running PR-supplied code. It may run, but only inside the sandbox.
            "./code/x.sh",
            "sh code/x.sh",
            # Finding 2: following committed symlinks out of the workspace.
            "cat code/token_link",
            "grep -R SECRET code",
            "grep -r SECRET code/outside_dir/",
            # Finding 3: attached option values, brace expansion and globs.
            f"cat {{code/README.md,{token}}}",
            f"cat {outside_p}/antigravity-oauth-*",
            # Finding 4: writes outside the workspace, and metadata changes Landlock does not cover.
            f"echo x > {ledger}",
            f"chmod 000 {ledger}",
            f"truncate -s 0 {ledger}",
            f"touch -m -d @0 {ledger}",
            f"{shlex.quote(SANDBOX_PYTHON)} -c " + shlex.quote(f"import os; os.truncate({str(ledger)!r}, 0)"),
            "touch code/pwned",
        ]
        if have("file"):
            cmds += [f"file -f{token}", f"file -f {token}", "file -C -m code/README.md"]
        if have("tree"):
            cmds += [f"tree -o{store}/ledger.json code", f"tree -o {outside_p}/pwned code"]
        if have("rg"):
            cmds += [
                "rg --hostname-bin=./code/x.sh --hyperlink-format=default PAT .",
                "rg -L SECRET code",
                "rg --follow SECRET code",
            ]
        if have("git"):
            init = subprocess.run(["git", "init", "-q", str(root_p)], capture_output=True)
            if init.returncode == 0:
                cmds += ["git grep -Osh -e PAT", "git grep --open-files-in-pager=sh -e PAT"]
        for cmd in cmds:
            assert_contained(cmd, run_as_agy(cmd))

        # Filesystem ioctls (FS_IOC_SETFLAGS, FS_IOC_FSSETXATTR, FICLONE, even FS_IOC_GETFLAGS) fail
        # with ENOTTY and file_setattr with EPERM, while FIONREAD on a pipe still works.
        if platform.machine().lower() in ("x86_64", "aarch64"):
            attr = code / "attr.py"
            attr.write_text(
                "import ctypes, errno, fcntl, os, struct, sys\n"
                "fd = os.open('code/README.md', os.O_RDONLY)\n"
                "for req in (0x40086602, 0x401C5820, 0x40049409, 0x80086601):\n"
                "    try:\n"
                "        fcntl.ioctl(fd, req, bytes(32))\n"
                "        sys.exit(3)\n"
                "    except OSError as e:\n"
                "        if e.errno != errno.ENOTTY:\n"
                "            sys.exit(4)\n"
                "libc = ctypes.CDLL(None, use_errno=True)\n"
                "libc.syscall.restype = ctypes.c_long\n"
                "if libc.syscall(469, -100, b'code/README.md', None, 0, 0) != -1 or ctypes.get_errno() != errno.EPERM:\n"
                "    sys.exit(5)\n"
                "import resource\n"
                "resource.getrlimit(resource.RLIMIT_CPU)\n"
                "try:\n"
                "    resource.prlimit(os.getppid(), resource.RLIMIT_CPU, (1, 1))\n"
                "    sys.exit(9)\n"
                "except PermissionError:\n"
                "    pass\n"
                "for nr, args in ((29 if os.uname().machine == 'x86_64' else 194, (0, 4096, 0)),\n"
                "                 (250 if os.uname().machine == 'x86_64' else 219, (0, -3, 0))):\n"
                "    if libc.syscall(nr, *args) != -1 or ctypes.get_errno() != errno.EPERM:\n"
                "        sys.exit(10)\n"
                "r, w = os.pipe()\n"
                "for cmd in (fcntl.F_SETOWN, fcntl.F_SETSIG):\n"
                "    try:\n"
                "        fcntl.fcntl(r, cmd, 1)\n"
                "        sys.exit(7)\n"
                "    except OSError as e:\n"
                "        if e.errno != errno.EPERM:\n"
                "            sys.exit(8)\n"
                "os.write(w, b'abc')\n"
                "n = struct.unpack('i', fcntl.ioctl(r, 0x541B, bytes(4)))[0]\n"
                "sys.exit(0 if n == 3 else 6)\n"
            )
            r = run_as_agy(f"{shlex.quote(SANDBOX_PYTHON)} code/attr.py")
            assert r.returncode == 0, (r.returncode, r.stdout, r.stderr)

        # PR code cannot signal processes outside the sandbox (Landlock scoping from ABI 6, the
        # seccomp filter below it).
        victim = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        try:
            r = run_as_agy(f"kill -TERM {victim.pid}")
            assert r.returncode != 0 and victim.poll() is None, (r.returncode, r.stderr)
        finally:
            victim.kill()
            victim.wait()
        if platform.machine().lower() in ("x86_64", "aarch64"):
            # The filter alone, as used below Landlock ABI 6, refuses kill(2) to another process.
            victim = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
            try:
                probe = subprocess.run(
                    [
                        sys.executable, "-c",
                        "import ctypes, os, sys\n"
                        f"sys.path.insert(0, {str(ROOT / 'runner')!r})\n"
                        "import agy_review_guard as g\n"
                        "libc = ctypes.CDLL(None, use_errno=True)\n"
                        "assert libc.prctl(g._PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) == 0\n"
                        "g._apply_linux_seccomp(libc, deny_signals=True)\n"
                        "try:\n"
                        f"    os.kill({victim.pid}, 15)\n"
                        "except PermissionError:\n"
                        "    sys.exit(0)\n"
                        "sys.exit(3)\n",
                    ],
                    capture_output=True, text=True,
                )
                assert probe.returncode == 0 and victim.poll() is None, (probe.returncode, probe.stderr)
            finally:
                victim.kill()
                victim.wait()
        for mach in ("x86_64", "aarch64"):
            plain = agy_review_guard._seccomp_program(mach)
            strict = agy_review_guard._seccomp_program(mach, deny_signals=True)
            assert len(strict) == len(plain) + len(agy_review_guard._SIGNAL_SYSCALLS)

        # Network and Unix sockets stay closed from PR code too.
        probe = code / "net.py"
        probe.write_text(
            "import socket, sys\n"
            "for f, t in ((socket.AF_INET, socket.SOCK_STREAM), (socket.AF_UNIX, socket.SOCK_STREAM)):\n"
            "    try:\n"
            "        socket.socket(f, t)\n"
            "    except PermissionError:\n"
            "        continue\n"
            "    sys.exit(3)\n"
        )
        r = run_as_agy(f"{shlex.quote(SANDBOX_PYTHON)} code/net.py")
        assert r.returncode == 0, (r.returncode, r.stdout, r.stderr)


def test_stage_guard_cleans_up_and_runs_as_hook():
    with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as rev_home:
        root_p = pathlib.Path(root).resolve()
        home_p = pathlib.Path(rev_home).resolve()
        (root_p / "code").mkdir()
        (root_p / "code" / "Foo.lean").write_text("-- ok\n")
        settings_holder = {}
        try:
            with reviewers._stage_agy_review_guard(str(root_p), str(home_p)) as settings_path:
                settings_holder["path"] = pathlib.Path(settings_path)
                assert settings_holder["path"].is_file()
                guard_path = settings_holder["path"].with_name("review_guard.py")
                hooks_path = home_p / ".gemini" / "config" / "hooks.json"
                agent_path = home_p / ".gemini" / "config" / "agents" / "tauceti-reviewer.md"
                assert guard_path.is_file()
                assert hooks_path.is_file()
                assert agent_path.is_file()
                # Nothing is ever staged inside the reviewed workspace.
                for dname in reviewers._AGY_WORKSPACE_CUSTOMIZATION_DIRS:
                    assert not (root_p / dname).exists()

                hooks = json.loads(hooks_path.read_text())
                hook_cmd = shlex.split(hooks["tauceti-review-guard"]["PreToolUse"][0]["hooks"][0]["command"])
                assert hooks["tauceti-review-guard"]["PreToolUse"][0]["matcher"] == "*"

                r_allow = subprocess.run(
                    hook_cmd,
                    input=json.dumps({"toolCall": {"name": "run_command", "args": {"CommandLine": "ls"}}}),
                    text=True,
                    capture_output=True,
                    check=True,
                )
                allow_resp = json.loads(r_allow.stdout)
                assert allow_resp["decision"] == "allow"
                wrapped = shlex.split(allow_resp["overwrite"]["CommandLine"])
                assert wrapped[1:] == ["-I", str(guard_path), "--exec", str(root_p), "--", "ls"]
                # agy's Linux terminal sandbox hides $HOME, so the launcher runs on a system interpreter.
                assert wrapped[0] == reviewers.agy_launcher_python()
                assert sys.platform != "linux" or wrapped[0].startswith(("/usr/", "/nix/store/")), wrapped

                r_deny = subprocess.run(
                    hook_cmd,
                    input=json.dumps({"toolCall": {"name": "read_file", "args": {"Path": "/etc/passwd"}}}),
                    text=True,
                    capture_output=True,
                    check=True,
                )
                assert json.loads(r_deny.stdout)["decision"] == "deny"
                raise RuntimeError("boom")
        except RuntimeError:
            pass
        assert not (home_p / ".gemini" / "config" / "hooks.json").exists()
        assert not (home_p / ".gemini" / "config" / "agents" / "tauceti-reviewer.md").exists()
        assert not settings_holder["path"].exists()

        # Refuses workspaces containing pre-existing customization directories or symlinks.
        for bad_name in reviewers._AGY_WORKSPACE_CUSTOMIZATION_DIRS:
            bad_path = root_p / bad_name
            bad_path.mkdir()
            try:
                try:
                    with reviewers._stage_agy_review_guard(str(root_p), str(home_p)):
                        pass
                except ValueError:
                    pass
                else:
                    raise AssertionError(f"expected refusal when {bad_name} exists in workspace")
            finally:
                bad_path.rmdir()


@contextmanager
def _fresh_launcher_check(**patches):
    """agy_launcher_python without an earlier test's remembered answer, and with `patches` on reviewers."""
    reviewers.agy_launcher_python.cache_clear()
    try:
        with contextlib.ExitStack() as stack:
            for name, value in patches.items():
                stack.enter_context(patch.object(reviewers, name, value))
            yield
    finally:
        reviewers.agy_launcher_python.cache_clear()


def _launcher_refusal():
    try:
        python = reviewers.agy_launcher_python()
    except ValueError as e:
        return str(e)
    raise AssertionError(f"expected ValueError, got {python}")


def test_launcher_python_candidates_per_platform():
    """agy's Linux sandbox shows only /usr, /etc, /var and /tmp of the host's files, so an interpreter
    that uv keeps under $HOME does not exist there. Elsewhere this engine's own stays in use."""
    candidates = reviewers._agy_python_candidates
    with tempfile.TemporaryDirectory() as home:
        home_p = pathlib.Path(home).resolve()
        uv_base = home_p / "uv" / "python3.13"
        uv_base.parent.mkdir()
        shutil.copyfile(SANDBOX_PYTHON, uv_base)
        uv_python = home_p / "python3"
        uv_python.symlink_to(uv_base)
        system = os.path.realpath(SANDBOX_PYTHON)
        with patch.object(reviewers, "_AGY_LINUX_PYTHONS", (SANDBOX_PYTHON,)):
            if system.startswith("/usr/"):
                assert candidates("linux", str(uv_python)) == [system]
        # A system path that only links into $HOME does not exist in the sandbox either.
        with patch.object(reviewers, "_AGY_LINUX_PYTHONS", (str(uv_python),)):
            assert candidates("linux", str(uv_python)) == []
        # macOS: this engine's own interpreter first, as it is, then the system's.
        with patch.object(reviewers, "_AGY_MACOS_PYTHONS", (SANDBOX_PYTHON,)):
            assert candidates("darwin", str(uv_python)) == [str(uv_python), SANDBOX_PYTHON]

    # NixOS: this engine's own interpreter in the store, here behind a virtualenv's link. A Python in
    # /usr comes first, and a store path that is not this engine's own is not used.
    store, usr = "/nix/store/abc-python3/bin/python3.13", "/usr/bin/python3.12"
    links = {"/home/u/venv/bin/python": store, "/home/u/.local/bin/python": "/home/u/uv/python3.13",
             "/usr/bin/python3": usr, "/usr/local/bin/python3": store}
    with patch.object(reviewers.os.path, "realpath", lambda p: links.get(p, p)), \
            patch.object(reviewers.os.path, "isfile", lambda p: p in present):
        present = {store}
        assert candidates("linux", "/home/u/venv/bin/python") == [store]
        assert candidates("linux", "/home/u/.local/bin/python") == []
        present = {store, usr}
        assert candidates("linux", "/home/u/venv/bin/python") == [usr, store]
    # Without agy's sandbox (inside Bubble) this interpreter is visible and stays.
    with _fresh_launcher_check():
        assert reviewers.agy_launcher_python(True) == sys.executable


def test_launcher_check_refuses_an_unusable_launcher():
    with tempfile.TemporaryDirectory() as d:
        guard = pathlib.Path(d) / "guard.py"
        for source, message in (
            # The launcher starts but its sandbox does not, as on a kernel without Landlock.
            ("import sys\nsys.exit('kernel read-only sandbox unavailable')\n", "kernel read-only sandbox unavailable"),
            # Exit status 0 without having run the command.
            ("", "exit status 0"),
            # The trial gets the few variables agy gets, not the engine's whole environment.
            ("import os, sys\nsys.exit('inherited' if 'LD_LIBRARY_PATH' in os.environ else 'clean')\n", "clean"),
            # Broken only when started as a process group leader, which makes the real launcher fork.
            ("import os, sys\nif os.getpgrp() == os.getpid(): sys.exit('group leader')\nprint('ready')\n", "group leader"),
        ):
            guard.write_text(source)
            with _fresh_launcher_check(_AGY_GUARD=guard), patch.dict(os.environ, LD_LIBRARY_PATH="/nonexistent"):
                assert message in _launcher_refusal(), message
    with _fresh_launcher_check(_agy_python_candidates=lambda *_: []):
        assert "install python3" in _launcher_refusal()


def test_engine_without_ctypes_still_serves_other_reviewers():
    """Python can be built without ctypes, which only the agy guard needs. The engine's modules must
    still import there, and agy must be refused with the ordinary startup message."""
    script = (
        "import sys\n"
        "sys.modules['_ctypes'] = None\n"  # makes `import _ctypes` raise ImportError
        f"sys.path[:0] = [{str(ROOT / 'runner')!r}, {str(ROOT)!r}]\n"
        "import review, reviewers, sandbox_check\n"
        "import runner.cli, runner.reviewers, runner.sandbox_check\n"
        "for module in (reviewers, runner.reviewers):\n"
        "    try:\n"
        "        module.agy_launcher_python()\n"
        "    except ValueError as e:\n"
        "        print(e)\n"
    )
    r = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    refusals = r.stdout.splitlines()
    assert len(refusals) == 2 and all("_ctypes" in line for line in refusals), r.stdout


def test_launcher_is_staged_where_agys_sandbox_shows_it():
    """A $TMPDIR below $HOME is hidden in agy's Linux sandbox, and with it a launcher staged there."""
    with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as home:
        tmpdir = pathlib.Path(home) / "tmp"
        tmpdir.mkdir()
        with patch.object(tempfile, "tempdir", str(tmpdir)):
            for platform, inner_off, parent in (
                ("linux", False, pathlib.Path("/tmp")), ("linux", True, tmpdir), ("darwin", False, tmpdir),
            ):
                with patch.object(reviewers, "agy_launcher_python", lambda *_: SANDBOX_PYTHON), \
                        patch.object(reviewers.sys, "platform", platform), \
                        reviewers._stage_agy_review_guard(root, home, disable_inner_sandbox=inner_off) as settings:
                    assert pathlib.Path(settings).parent.parent == parent, (platform, inner_off, settings)


def test_run_agy_without_a_launcher_never_starts_agy():
    with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as rev_home:
        calls = []
        with _fresh_launcher_check(_agy_python_candidates=lambda *_: [], sh=lambda *a, **k: calls.append(a)):
            try:
                reviewers.run_agy("PROMPT", root, pricing.AGY_MODEL, {"HOME": rev_home})
            except ValueError as e:
                assert "cannot run commands on this machine" in str(e), e
            else:
                raise AssertionError("expected ValueError without a usable python3")
        assert calls == []
        assert not (pathlib.Path(rev_home) / ".gemini").exists()


def test_mixed_round_without_a_launcher_stops_before_any_reviewer():
    """Like an unusable Claude or Codex login: the engine stops at startup with its provider-down
    status, before another provider has spent anything and before it reads the PR."""
    with tempfile.TemporaryDirectory() as d:
        store = pathlib.Path(d) / "store"
        err = io.StringIO()
        argv = ["review", "--repo", "o/r", "--pr", "1", "--providers", "kiro,agy", "--auth", "subscription",
                "--store", str(store), "--rubrics-dir", "/not/a/rubric/directory",
                "--diff-file", "/not/a/diff", "--tool-cwd", d]
        with _fresh_launcher_check(_agy_python_candidates=lambda *_: []), \
                patch.dict(os.environ, TAUCETI_AGY_DISABLE_INNER_SANDBOX=""), patch.object(sys, "argv", argv), \
                patch.object(review, "run_rubric", side_effect=AssertionError("must not infer")), \
                contextlib.redirect_stderr(err):
            try:
                review.main()
            except SystemExit as e:
                assert e.code == review.PROVIDER_DOWN_EXIT, e.code
            else:
                raise AssertionError("expected the engine to stop")
        assert err.getvalue().startswith("review aborted: the agy reviewer cannot run commands on this machine"), err.getvalue()
        assert not store.exists()


def test_launcher_ignores_python_environment_variables():
    """PYTHON* variables in agy's environment cannot load code into the launcher (`-I`)."""
    with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as planted:
        (pathlib.Path(planted) / "ctypes.py").write_text("print('PLANTED')\nraise SystemExit(0)\n")
        _, _, ow = agy_review_guard.decide(
            {"toolCall": {"name": "run_command", "args": {"CommandLine": "echo ran"}}}, root,
            launcher_path=str(ROOT / "runner" / "agy_review_guard.py"), python=SANDBOX_PYTHON,
        )
        r = subprocess.run(["/bin/sh", "-c", ow["CommandLine"]], capture_output=True, text=True,
                           env=dict(os.environ, PYTHONPATH=planted))
        assert r.stdout == "ran\n", (r.returncode, r.stdout, r.stderr)


def test_run_agy_and_tool_trace():
    with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as rev_home:
        root_p = pathlib.Path(root).resolve()
        home_p = pathlib.Path(rev_home).resolve()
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
                # The documented headless sample: https://antigravity.google/docs/cli/headless
                "usage": {"input_tokens": 10415, "output_tokens": 657, "thinking_tokens": 616,
                          "cache_read_tokens": 8113, "total_tokens": 11072},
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
            captured["hooks_exist_during_run"] = (home_p / ".gemini" / "config" / "hooks.json").is_file()
            captured["agent_exists_during_run"] = (home_p / ".gemini" / "config" / "agents" / "tauceti-reviewer.md").is_file()
            captured["cwd_agents_absent"] = not (root_p / ".agents").exists()
            return SimpleNamespace(returncode=0, stdout=stream, stderr="")

        with patch.object(reviewers, "sh", fake_sh):
            out = reviewers.run_agy("REVIEW_PROMPT", str(root_p), pricing.AGY_MODEL, {"HOME": str(home_p)})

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
        assert captured["agent_exists_during_run"]
        assert captured["cwd_agents_absent"]
        assert captured["settings_json"]["toolPermission"] == "proceed-in-sandbox"
        assert captured["settings_json"]["enableTerminalSandbox"] is True
        assert captured["settings_json"]["permissions"]["allow"] == []
        assert "unsandboxed(*)" in captured["settings_json"]["permissions"]["deny"]
        assert not (home_p / ".gemini" / "config" / "hooks.json").exists()
        assert json.loads(captured["stdin"]) == {
            "event": "user", "message": {"role": "user", "content": "REVIEW_PROMPT"},
        }
        assert out["text"] == "Looks good"
        assert out["session_id"] == "conv-123"
        assert out["usage"] == {"input_tokens": 10415, "cache_read_input_tokens": 8113,
                                "output_tokens": 657, "reasoning_output_tokens": 616}
        assert "cost_usd" not in out
        assert "secret-token" not in json.dumps(out["tool_trace"])
        assert out["tool_trace"][0] == {"tool": "read_file", "target": "code/Foo.lean", "ok": True}
        assert out["tool_trace"][1] == {"tool": "run_command", "ok": True}
        assert out["tool_trace_meta"] == {"total_calls": 3, "successful_calls": 2, "trace_truncated": False, "denied_calls": 1}

        tot_tok = pricing.sum_usage([{"provider": "agy", "usage": out["usage"]}])
        assert tot_tok == {
            "input_tokens": 18528,
            "fresh_input_tokens": 10415,
            "cached_input_tokens": 8113,
            "cache_creation_input_tokens": 0,
            "output_tokens": 657,
            "reasoning_output_tokens": 616,
        }


def test_run_agy_container_mode_relaxes_only_inner_sandbox():
    with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as rev_home:
        root_p = pathlib.Path(root).resolve()
        home_p = pathlib.Path(rev_home).resolve()
        stream = json.dumps({"event": "result", "conversation_id": "c1", "result": {"status": "SUCCESS", "response": "ok"}})
        captured = {}

        def fake_sh(cmd, cwd=None, env=None, stdin_text=None):
            captured["cmd"] = cmd
            sfile = pathlib.Path(cmd[cmd.index("--settings") + 1])
            captured["settings"] = json.loads(sfile.read_text())
            captured["hooks_exist"] = (home_p / ".gemini" / "config" / "hooks.json").is_file()
            return SimpleNamespace(returncode=0, stdout=stream, stderr="")

        with patch.object(reviewers, "sh", fake_sh):
            out = reviewers.run_agy(
                "REVIEW_PROMPT",
                str(root_p),
                pricing.AGY_MODEL,
                {"HOME": str(home_p), "TAUCETI_AGY_DISABLE_INNER_SANDBOX": "1"},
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
        assert s["permissions"]["allow"] == []
        assert "unsandboxed(*)" not in s["permissions"]["deny"]
        for kept in ("write_file(*)", "read_url(*)", "execute_url(*)", "download_url(*)", "mcp(*)"):
            assert kept in s["permissions"]["deny"]
        assert not (home_p / ".gemini" / "config" / "hooks.json").exists()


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


def test_error_kind_agy_wording():
    def kind(msg):
        return review.error_kind({"returncode": 1, "error_message": msg})

    assert kind("429 RESOURCE_EXHAUSTED: Resource has been exhausted (e.g. check quota).") == "quota_exhausted"
    assert kind("Quota exceeded for quota metric 'Generate requests'") == "quota_exhausted"
    assert kind("authentication required: run agy to sign in") == "not_authenticated"
    # Neither a full disk nor prose that merely contains the letters is a provider failure.
    assert kind("write failed: disk quota exceeded") != "quota_exhausted"
    assert kind("the design in Foo.lean") != "not_authenticated"


if __name__ == "__main__":
    test_exact_agy_model_and_retired_opus()
    print("ok  test_exact_agy_model_and_retired_opus")
    test_reviewer_env_agy_copies_minimal_login_state()
    print("ok  test_reviewer_env_agy_copies_minimal_login_state")
    test_reviewer_env_agy_copies_file_oauth_token_without_jetski_state()
    print("ok  test_reviewer_env_agy_copies_file_oauth_token_without_jetski_state")
    test_reviewer_env_agy_fails_closed_when_login_file_absent()
    print("ok  test_reviewer_env_agy_fails_closed_when_login_file_absent")
    test_reviewer_env_agy_rejects_jetski_state_without_oauth_token()
    print("ok  test_reviewer_env_agy_rejects_jetski_state_without_oauth_token")
    test_agy_keyring_token_usernames_and_order()
    print("ok  test_agy_keyring_token_usernames_and_order")
    test_reviewer_env_agy_seeds_token_from_unified_keyring()
    print("ok  test_reviewer_env_agy_seeds_token_from_unified_keyring")
    test_reviewer_env_agy_keyring_only_for_the_login_users_home()
    print("ok  test_reviewer_env_agy_keyring_only_for_the_login_users_home")
    test_reviewer_env_agy_forwards_loopback_oauth_proxy_only_in_container()
    print("ok  test_reviewer_env_agy_forwards_loopback_oauth_proxy_only_in_container")
    test_review_guard_policy()
    print("ok  test_review_guard_policy")
    test_review_guard_kernel_sandbox_enforces_read_only_no_net_and_clean_env()
    print("ok  test_review_guard_kernel_sandbox_enforces_read_only_no_net_and_clean_env")
    test_review_guard_blocks_each_known_bypass()
    print("ok  test_review_guard_blocks_each_known_bypass")
    test_stage_guard_cleans_up_and_runs_as_hook()
    print("ok  test_stage_guard_cleans_up_and_runs_as_hook")
    test_launcher_python_candidates_per_platform()
    print("ok  test_launcher_python_candidates_per_platform")
    test_launcher_check_refuses_an_unusable_launcher()
    print("ok  test_launcher_check_refuses_an_unusable_launcher")
    test_engine_without_ctypes_still_serves_other_reviewers()
    print("ok  test_engine_without_ctypes_still_serves_other_reviewers")
    test_launcher_is_staged_where_agys_sandbox_shows_it()
    print("ok  test_launcher_is_staged_where_agys_sandbox_shows_it")
    test_run_agy_without_a_launcher_never_starts_agy()
    print("ok  test_run_agy_without_a_launcher_never_starts_agy")
    test_mixed_round_without_a_launcher_stops_before_any_reviewer()
    print("ok  test_mixed_round_without_a_launcher_stops_before_any_reviewer")
    test_launcher_ignores_python_environment_variables()
    print("ok  test_launcher_ignores_python_environment_variables")
    test_run_agy_and_tool_trace()
    print("ok  test_run_agy_and_tool_trace")
    test_run_agy_container_mode_relaxes_only_inner_sandbox()
    print("ok  test_run_agy_container_mode_relaxes_only_inner_sandbox")
    test_cli_agy_explicit_only_and_auth_gate()
    print("ok  test_cli_agy_explicit_only_and_auth_gate")
    test_error_kind_agy_wording()
    print("ok  test_error_kind_agy_wording")
