#!/usr/bin/env python3
"""The claude reviewer has no shell, and no way to reach the network.

This is the property the rest of the module is built on and it was not true. `run_claude` passed
`--allowedTools Read Grep Glob`, which grants permission WITHIN whatever tool set exists; it does
not restrict the set. The reviewer therefore still had Bash, and used it: of 427 traced tool calls
across 20 rubric runs, 295 were Bash and 278 of those succeeded. Reproduced directly, in the shape
reviewer_env builds — `claude -p --disable-slash-commands --allowedTools Read Grep Glob` answering
"SHELL_IS_AVAILABLE".

Why it matters, in this module's own words. reviewer_env: the isolation is load-bearing "with
public transcripts and no redaction gate, a prompt-injected reviewer must have nothing worth
leaking", with the residual being that "a reviewer can still read its OWN key via
/proc/self/environ". A shell, plus the egress a reviewer needs to reach its provider, turns that
residual into a direct exfiltration path. run_pi already states the intended property for the
OpenRouter reviewers: "a read-only tool set (PI_TOOLS, no bash) means it has no shell to leak it
with."

The assertions below are about the SET, not about a flag's spelling, so a future rewrite that keeps
the tools read-only passes and one that quietly readmits a shell does not.

Exit 0 = all assertions hold; 1 = a mismatch.
"""

import pathlib
import sys
import tempfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "runner"))
import reviewers  # noqa: E402

fails = 0

# Anything that runs a command, writes a file, or leaves the machine. A reviewer needs none of them:
# the rubrics ask it to read the diff and grep the vendored sources, both of which are file reads.
FORBIDDEN = {
    "Bash", "BashOutput", "KillShell", "Shell", "Execute",
    "Write", "Edit", "MultiEdit", "NotebookEdit", "Create",
    "WebFetch", "WebSearch", "Fetch",
    "Task", "Agent", "ToolSearch",
}


def check(name, cond):
    global fails
    fails += not cond
    print(f"[{'OK ' if cond else 'BAD'}] {name}")


def captured_argv():
    seen = {}

    class R:
        returncode, stdout, stderr = 0, "", ""

    orig = reviewers.sh
    reviewers.sh = lambda argv, **kw: (seen.update(argv=list(argv)), R)[1]
    try:
        reviewers.run_claude("prompt", ".", "claude-opus-5", {})
    finally:
        reviewers.sh = orig
    return seen["argv"]


def flag_values(argv, flag):
    """The values following `flag`, up to the next flag."""
    if flag not in argv:
        return None
    out = []
    for tok in argv[argv.index(flag) + 1:]:
        if tok.startswith("--"):
            break
        out.append(tok)
    return out


def grok_argv():
    seen = {}

    class R:
        returncode, stdout, stderr = 0, "", ""

    orig = reviewers.sh
    reviewers.sh = lambda argv, **kw: (seen.update(argv=list(argv)), R)[1]
    try:
        with tempfile.TemporaryDirectory() as home:
            reviewers.run_grok("prompt", ".", "grok-4.7", {"HOME": home})
    finally:
        reviewers.sh = orig
    return seen["argv"]


def comma_values(argv, flag):
    """Grok takes ONE comma-joined value per flag, unlike claude's space-separated list."""
    if flag not in argv:
        return None
    return [t.strip() for t in argv[argv.index(flag) + 1].split(",") if t.strip()]


# Grok Build's ids for everything that runs, writes, delegates, or reaches the network. `use_tool`
# is the MCP meta-tool dispatcher: a live streaming-json probe showed `--tools read_file,grep,list_dir`
# alone still exposed it, so it must be explicitly denied.
GROK_FORBIDDEN = {"run_terminal_cmd", "write", "search_replace", "web_search", "web_fetch",
                  "search_tool", "use_tool", "task"}

# The exact denylist the design fixes. Pinned by equality, not superset: dropping an entry, or
# adding one silently, is a reviewed change to the boundary and must update this list.
GROK_DENYLIST = {"run_terminal_cmd", "write", "search_replace", "web_search", "web_fetch",
                 "search_tool", "use_tool", "task", "todo_write", "lsp", "monitor", "workflow",
                 "enter_plan_mode", "image_gen"}


def check_grok():
    argv = grok_argv()
    read = set(reviewers.GROK_READ_TOOLS)
    denied = set(reviewers.GROK_DENIED_TOOLS)
    check("grok: the built-in tool set is restricted", "--tools" in argv)
    check(f"grok: ...to exactly read/search/list ({comma_values(argv, '--tools')})",
          set(comma_values(argv, "--tools") or []) == read == {"read_file", "grep", "list_dir"})
    check("grok: the denylist covers shell, write, web, MCP meta-tools and subagents",
          denied >= GROK_FORBIDDEN)
    check(f"grok: the denylist is exactly the pinned set ({sorted(denied ^ GROK_DENYLIST)} differ)",
          denied == GROK_DENYLIST and len(reviewers.GROK_DENIED_TOOLS) == len(GROK_DENYLIST))
    check("grok: --disallowed-tools passes the whole denylist",
          "--disallowed-tools" in argv
          and argv[argv.index("--disallowed-tools") + 1] == ",".join(reviewers.GROK_DENIED_TOOLS))
    check("grok: no read tool is also denied", not (read & denied))
    check("grok: no forbidden tool is in the read set", not (read & GROK_FORBIDDEN))
    for danger in ("--always-approve", "--trust", "bypassPermissions"):
        check(f"grok: the launch does not pass {danger}", danger not in argv)
    check("grok: permission mode is dontAsk",
          "--permission-mode" in argv and argv[argv.index("--permission-mode") + 1] == "dontAsk")


def main():
    argv = captured_argv()

    # 1) The tool SET is restricted, not merely permitted. Without this the reviewer has a shell.
    tools = flag_values(argv, "--tools")
    check("the built-in tool set is restricted", tools is not None)
    check(f"...to read-only tools ({tools})", set(tools or []) == set(reviewers._REVIEW_TOOLS))
    check("no shell is in the set", not (set(tools or []) & FORBIDDEN))

    # 2) And the remaining tools still do not prompt, or a headless round stalls on the first read.
    allowed = flag_values(argv, "--allowedTools")
    check("the remaining tools are permitted", set(allowed or []) == set(tools or []))

    # 3) The declared set itself carries nothing that runs, writes, or fetches.
    check("the declared review tools are read-only", not (set(reviewers._REVIEW_TOOLS) & FORBIDDEN))
    check("...and are exactly read/search/list", set(reviewers._REVIEW_TOOLS) == {"Read", "Grep", "Glob"})

    # 4) Nothing else in the launch quietly re-grants what the set removed.
    for danger in ("--dangerously-skip-permissions", "--permission-mode"):
        check(f"the launch does not pass {danger}", danger not in argv)
    check("slash commands stay disabled", "--disable-slash-commands" in argv)

    # 5) No MCP servers: --tools restricts only built-in tools, and on a subscription host Claude
    # Code would otherwise connect the account's claude.ai connectors into the session.
    check("MCP is limited to an explicit config", "--strict-mcp-config" in argv)
    check("...and none is given", "--mcp-config" not in argv)

    # 6) Except where an organization's managed-mcp.json exists: Claude Code refuses the flag beside
    # it, and that file then controls MCP exclusively. Leave the flag out rather than fail to start.
    orig_exists = reviewers.os.path.exists
    managed = reviewers.os.path.join(reviewers._MANAGED_MCP_DIRS.get(reviewers.sys.platform, "/etc/claude-code"),
                                     "managed-mcp.json")
    reviewers.os.path.exists = lambda p: p == managed or orig_exists(p)
    try:
        managed_argv = captured_argv()
    finally:
        reviewers.os.path.exists = orig_exists
    check("a managed MCP config drops the strict flag", "--strict-mcp-config" not in managed_argv)
    check("...and adds no MCP config of ours", "--mcp-config" not in managed_argv)

    check_grok()

    print("FAIL" if fails else "PASS")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
