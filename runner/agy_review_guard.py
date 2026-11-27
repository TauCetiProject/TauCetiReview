#!/usr/bin/env python3
"""PreToolUse read-only guard for `tauceti-review --reviewer agy`.

Imported directly by runner/reviewers.py AND staged into <cwd>/.agents/review_guard.py
for Antigravity's PreToolUse hook, keeping one single validation policy in both places.
Runs as a script (stdlib only), taking the resolved workspace root on sys.argv[1].
"""

import json
import os
import re
import shlex
import sys


_ALLOWED_TOOLS = frozenset({"read_file", "run_command"})
_ALLOWED_CMDS = frozenset({
    "cat", "file", "find", "git", "grep", "head", "ls", "rg", "sort", "stat", "tail", "tree", "wc",
})
_FILE_ARG_CMDS = frozenset({"cat", "file", "head", "ls", "sort", "stat", "tail", "tree", "wc"})
_VALUE_OPTIONS = {
    "cat": frozenset(),
    "file": frozenset({"-m", "--magic-file", "-F", "--separator"}),
    "find": frozenset(),
    "git_global": frozenset({"-C"}),
    "grep": frozenset({"-e", "--regexp", "-m", "--max-count", "-A", "--after-context",
                       "-B", "--before-context", "-C", "--context", "--include", "--exclude",
                       "--exclude-dir", "--label", "--color", "--colour", "--binary-files", "-d", "--directories"}),
    "head": frozenset({"-n", "--lines", "-c", "--bytes"}),
    "ls": frozenset({"-I", "--ignore", "-w", "--width", "--color", "--time-style", "--sort"}),
    "rg": frozenset({"-e", "--regexp", "-g", "--glob", "--iglob", "-t", "--type", "-T", "--type-not",
                     "-m", "--max-count", "-A", "--after-context", "-B", "--before-context",
                     "-C", "--context", "-M", "--max-columns", "-j", "--threads", "--max-depth",
                     "--sort", "--sortr", "--color", "--engine"}),
    "sort": frozenset({"-k", "--key", "-t", "--field-separator", "-S", "--buffer-size"}),
    "stat": frozenset({"-c", "--format", "--printf"}),
    "tail": frozenset({"-n", "--lines", "-c", "--bytes"}),
    "tree": frozenset({"-L", "-P", "-I", "--charset"}),
    "wc": frozenset(),
}
_GIT_SUBCOMMANDS = frozenset({"diff", "grep", "log", "ls-files", "merge-base", "rev-parse", "show", "status"})
_GIT_FORBIDDEN_GLOBAL = frozenset({
    "-c", "--config-env", "--exec-path", "--git-dir", "--work-tree", "--namespace",
    "--super-prefix", "--upload-pack", "--bare", "-p", "--paginate",
})
_GIT_FORBIDDEN_SUB = frozenset({
    "--ext-diff", "--textconv", "--output", "--no-index", "--exec-path", "--git-dir", "--work-tree",
})
_FIND_FORBIDDEN = frozenset({
    "-exec", "-execdir", "-ok", "-okdir", "-delete", "-fprint", "-fprint0", "-fprintf", "-fls",
})
_RG_FORBIDDEN = frozenset({"--pre", "--pre-glob", "--files-from"})
_SORT_FORBIDDEN = frozenset({"-o", "--output", "--compress-program", "--files0-from"})
_SHELL_UNQUOTED_FORBIDDEN = set(";|&><()`")
_SAFE_VAR_CHARS = re.compile(r"^[A-Za-z0-9_({*@?#!-]")


def _contains_parent_ref(raw: str) -> bool:
    return ".." in raw.replace("\\", "/").split("/")


def _looks_like_path_escape(raw: str) -> bool:
    return raw.startswith(("/", "~")) or _contains_parent_ref(raw)


def _inside_workspace(raw_path: str, real_root: str) -> tuple[bool, str]:
    if not isinstance(raw_path, str) or not raw_path or "\x00" in raw_path:
        return False, "empty or invalid path"
    if raw_path.startswith("~"):
        return False, f"home-relative path is outside workspace: {raw_path!r}"
    try:
        candidate = raw_path if os.path.isabs(raw_path) else os.path.join(real_root, raw_path)
        resolved = os.path.realpath(candidate)
        if os.path.commonpath([resolved, real_root]) != real_root:
            return False, f"path escapes workspace: {raw_path!r}"
        agents_dir = os.path.join(real_root, ".agents")
        if os.path.commonpath([resolved, agents_dir]) == agents_dir:
            return False, f"access to .agents guard directory is denied: {raw_path!r}"
    except (OSError, ValueError) as e:
        return False, f"unresolvable path {raw_path!r}: {e}"
    return True, resolved


def _check_shell_syntax(cmd: str) -> str | None:
    if "\n" in cmd or "\r" in cmd or "\x00" in cmd:
        return "command must be a single line with no NUL or newline characters"
    in_single = False
    in_double = False
    escaped = False
    n = len(cmd)
    for i, ch in enumerate(cmd):
        if escaped:
            escaped = False
            continue
        if in_single:
            if ch == "'":
                in_single = False
            continue
        if ch == "\\":
            escaped = True
            continue
        if in_double:
            if ch == '"':
                in_double = False
            elif ch == "`":
                return "command substitution is not allowed"
            elif ch == "$" and i + 1 < n and _SAFE_VAR_CHARS.match(cmd[i + 1]):
                return "variable or command expansion is not allowed outside single quotes"
            continue
        if ch == "'":
            in_single = True
        elif ch == '"':
            in_double = True
        elif ch in _SHELL_UNQUOTED_FORBIDDEN:
            return f"shell operator {ch!r} is not allowed in read-only review mode"
        elif ch == "$":
            return "unquoted '$' expansion is not allowed in read-only review mode"
    if escaped or in_single or in_double:
        return "unterminated quote or escape in command"
    return None


def _check_grep_like(prog: str, rest: list[str], real_root: str) -> tuple[bool, str]:
    value_opts = _VALUE_OPTIONS[prog]
    has_explicit_pattern = False
    expect_val_for = None
    after_double_dash = False
    positionals = []
    search_files_mode = prog == "rg" and "--files" in rest

    for tok in rest:
        if expect_val_for is not None:
            if _looks_like_path_escape(tok):
                ok, reason = _inside_workspace(tok, real_root)
                if not ok:
                    return False, reason
            if expect_val_for in ("-e", "--regexp"):
                has_explicit_pattern = True
            expect_val_for = None
            continue
        if after_double_dash:
            positionals.append(tok)
            continue
        if tok == "--":
            after_double_dash = True
            continue
        if tok.startswith("--"):
            opt = tok.split("=", 1)[0]
            if prog == "rg" and opt in _RG_FORBIDDEN:
                return False, f"forbidden rg flag: {opt}"
            if opt == "--file":
                return False, f"forbidden {prog} pattern-file flag: --file"
            if "=" in tok:
                _, val = tok.split("=", 1)
                if opt == "--regexp":
                    has_explicit_pattern = True
                if _looks_like_path_escape(val):
                    ok, reason = _inside_workspace(val, real_root)
                    if not ok:
                        return False, reason
            elif opt in value_opts:
                expect_val_for = opt
            continue
        if tok.startswith("-") and tok != "-":
            flags = tok[1:]
            if "f" in flags:
                return False, f"forbidden {prog} pattern-file flag: -f"
            if "e" in flags:
                has_explicit_pattern = True
                # If anything follows -e in the same token, it is the pattern; else next arg is pattern.
                if flags.endswith("e"):
                    expect_val_for = "-e"
                continue
            if len(flags) >= 2 and f"-{flags[0]}" in value_opts and flags[0] in ("m", "A", "B", "C", "g", "t", "T", "M", "j"):
                val = flags[1:]
                if _looks_like_path_escape(val):
                    ok, reason = _inside_workspace(val, real_root)
                    if not ok:
                        return False, reason
                continue
            if f"-{flags[-1]}" in value_opts:
                expect_val_for = f"-{flags[-1]}"
            continue
        positionals.append(tok)

    if expect_val_for is not None:
        return False, f"missing argument for {expect_val_for}"
    path_args = positionals if (has_explicit_pattern or search_files_mode) else positionals[1:]
    for p in path_args:
        ok, reason = _inside_workspace(p, real_root)
        if not ok:
            return False, reason
    if not has_explicit_pattern and not search_files_mode and positionals:
        # Even the pattern token must not smuggle a path-like flag check or be omitted; handled above.
        pass
    return True, ""


def _check_git(rest: list[str], real_root: str) -> tuple[bool, str]:
    i = 0
    while i < len(rest):
        tok = rest[i]
        if tok == "-C":
            if i + 1 >= len(rest):
                return False, "git -C requires a directory argument"
            ok, reason = _inside_workspace(rest[i + 1], real_root)
            if not ok:
                return False, reason
            i += 2
            continue
        if tok in ("--no-pager", "-P", "--literal-pathspecs"):
            i += 1
            continue
        if tok.startswith("-"):
            opt = tok.split("=", 1)[0]
            if opt in _GIT_FORBIDDEN_GLOBAL or tok.startswith("-c") or tok.startswith("-C"):
                return False, f"forbidden git global option: {tok}"
            return False, f"unsupported git global option: {tok}"
        break
    if i >= len(rest):
        return False, "missing git subcommand"
    sub = rest[i]
    if sub not in _GIT_SUBCOMMANDS:
        return False, f"git subcommand {sub!r} is not allowed in read-only review mode"
    sub_args = rest[i + 1:]

    if sub == "grep":
        return _check_grep_like("grep", sub_args, real_root)

    after_double_dash = False
    for tok in sub_args:
        if after_double_dash:
            ok, reason = _inside_workspace(tok, real_root)
            if not ok:
                return False, reason
            continue
        if tok == "--":
            after_double_dash = True
            continue
        if tok.startswith("-"):
            opt = tok.split("=", 1)[0]
            if opt in _GIT_FORBIDDEN_SUB or tok.startswith("-O"):
                return False, f"forbidden git {sub} flag: {tok}"
            if "=" in tok:
                _, val = tok.split("=", 1)
                if _looks_like_path_escape(val):
                    ok, reason = _inside_workspace(val, real_root)
                    if not ok:
                        return False, reason
            continue
        if _looks_like_path_escape(tok) or tok == ".agents" or tok.startswith(".agents/"):
            ok, reason = _inside_workspace(tok, real_root)
            if not ok:
                return False, reason
    return True, ""


def _check_find(rest: list[str], real_root: str) -> tuple[bool, str]:
    in_expr = False
    for tok in rest:
        if not in_expr and (tok.startswith("-") or tok in ("(", ")", "!", ",")):
            in_expr = True
        if not in_expr:
            ok, reason = _inside_workspace(tok, real_root)
            if not ok:
                return False, reason
            continue
        if tok.lower() in _FIND_FORBIDDEN:
            return False, f"forbidden find action: {tok}"
        if _looks_like_path_escape(tok):
            ok, reason = _inside_workspace(tok, real_root)
            if not ok:
                return False, reason
    return True, ""


def _check_file_cmd(prog: str, rest: list[str], real_root: str) -> tuple[bool, str]:
    value_opts = _VALUE_OPTIONS[prog]
    expect_val = False
    after_double_dash = False
    for tok in rest:
        if expect_val:
            if _looks_like_path_escape(tok):
                ok, reason = _inside_workspace(tok, real_root)
                if not ok:
                    return False, reason
            expect_val = False
            continue
        if after_double_dash:
            ok, reason = _inside_workspace(tok, real_root)
            if not ok:
                return False, reason
            continue
        if tok == "--":
            after_double_dash = True
            continue
        if tok.startswith("--"):
            opt = tok.split("=", 1)[0]
            if prog == "sort" and opt in _SORT_FORBIDDEN:
                return False, f"forbidden sort option: {opt}"
            if "=" in tok:
                _, val = tok.split("=", 1)
                if _looks_like_path_escape(val):
                    ok, reason = _inside_workspace(val, real_root)
                    if not ok:
                        return False, reason
            elif opt in value_opts:
                expect_val = True
            continue
        if tok.startswith("-") and tok != "-":
            flags = tok[1:]
            if prog == "sort" and "o" in flags:
                return False, f"forbidden sort option: {tok}"
            if len(flags) == 1 and tok in value_opts:
                expect_val = True
            elif f"-{flags[0]}" in value_opts and len(flags) > 1:
                val = flags[1:]
                if _looks_like_path_escape(val):
                    ok, reason = _inside_workspace(val, real_root)
                    if not ok:
                        return False, reason
            continue
        if tok == "-" and prog in ("cat", "head", "tail", "wc", "sort"):
            continue
        ok, reason = _inside_workspace(tok, real_root)
        if not ok:
            return False, reason
    if expect_val:
        return False, f"{prog}: missing option argument"
    return True, ""


def decide(payload: object, workspace_root: str) -> tuple[bool, str]:
    """Return `(allowed, reason)` for one Antigravity `PreToolUse` payload."""
    if not isinstance(payload, dict):
        return False, "invalid PreToolUse payload"
    tool_call = payload.get("toolCall")
    if not isinstance(tool_call, dict):
        return False, "missing toolCall in PreToolUse payload"
    name = tool_call.get("name")
    args = tool_call.get("args")
    if args is None:
        args = {}
    if not isinstance(args, dict):
        return False, "invalid toolCall.args"
    if name not in _ALLOWED_TOOLS:
        return False, f"tool {name!r} is disabled in read-only review mode"

    real_root = os.path.realpath(workspace_root)
    if name == "read_file":
        raw = args.get("Path") if "Path" in args else (args.get("path") if "path" in args else args.get("file_path"))
        ok, reason = _inside_workspace(raw, real_root)
        return (True, "") if ok else (False, reason)

    if args.get("BypassSandbox"):
        return False, "BypassSandbox is forbidden in read-only review mode"
    if args.get("IsDaemon"):
        return False, "IsDaemon is forbidden in read-only review mode"
    cmd = args.get("CommandLine")
    if not isinstance(cmd, str) or not cmd.strip():
        return False, "empty CommandLine"
    syntax_err = _check_shell_syntax(cmd)
    if syntax_err:
        return False, syntax_err
    try:
        tokens = shlex.split(cmd, posix=True)
    except ValueError as e:
        return False, f"could not parse CommandLine: {e}"
    if not tokens:
        return False, "empty CommandLine"
    prog, rest = tokens[0], tokens[1:]
    if "/" in prog or prog not in _ALLOWED_CMDS:
        return False, f"command {prog!r} is not allowed in read-only review mode"
    if prog in ("rg", "grep"):
        return _check_grep_like(prog, rest, real_root)
    if prog == "git":
        return _check_git(rest, real_root)
    if prog == "find":
        return _check_find(rest, real_root)
    if prog in _FILE_ARG_CMDS:
        return _check_file_cmd(prog, rest, real_root)
    return False, f"unsupported command {prog!r}"


def main() -> int:
    if len(sys.argv) < 2:
        print(json.dumps({"decision": "deny", "reason": "missing workspace root argument"}))
        return 0
    try:
        payload = json.load(sys.stdin)
    except Exception as e:
        print(json.dumps({"decision": "deny", "reason": f"malformed PreToolUse JSON: {e}"}))
        return 0
    ok, reason = decide(payload, sys.argv[1])
    if ok:
        print(json.dumps({"decision": "allow"}))
    else:
        print(json.dumps({"decision": "deny", "reason": reason}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
