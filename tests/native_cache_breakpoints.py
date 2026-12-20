#!/usr/bin/env python3
"""Opt-in real CLI capture against a local fake API; no paid calls.

Run this script against the fixed checkout normally. To reproduce the old failure,
add --expect-limit-error --fork-cache-pin --review-root /path/to/unchanged-main.
Only newly created synthetic private configuration is used for the feature gate.

It runs --rubrics reviews of one synthetic pull request, as a round does, and models the
API's prompt cache: an entry exists only where a request put a breakpoint, and a request
reads the longest entry within 20 blocks before one of its breakpoints. The report gives
the modelled characters written and read per rubric, so a transport that stops sharing the
pull request between rubrics shows up as later rubrics writing it again.
"""

import argparse
import hashlib
import http.server
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from urllib.parse import urlsplit


def breakpoints(value):
    if isinstance(value, dict):
        return int("cache_control" in value) + sum(breakpoints(v) for v in value.values())
    if isinstance(value, list):
        return sum(map(breakpoints, value))
    return 0


def _unmarked(value):
    if isinstance(value, dict):
        return {k: _unmarked(v) for k, v in value.items() if k != "cache_control"}
    if isinstance(value, list):
        return [_unmarked(v) for v in value]
    return value


class PromptCache:
    """A model of the API's prefix cache, coarse enough to count what each rubric shares.

    It checks the transport, not dollars: it has no TTL and no minimum cacheable length.

    Positions are tool definitions, system blocks and message content blocks, in render order.
    Sizes are characters of the block JSON, a stand-in for tokens."""

    LOOKBACK = 20

    def __init__(self):
        self.entries = set()

    def request(self, body):
        # Each position is (where, block): the section, and for messages the message's index and
        # role, so the same blocks under another role or split across messages differently are a
        # different prefix, as they are to the API.
        blocks = [("tools", tool) for tool in body.get("tools") or []]
        system = body.get("system") or []
        blocks += [("system", block) for block in ([{"type": "text", "text": system}] if isinstance(system, str) else system)]
        for number, message in enumerate(body.get("messages") or []):
            content = message.get("content")
            where = ("message", number, message.get("role"))
            blocks += [(where, block) for block in
                       ([{"type": "text", "text": content}] if isinstance(content, str) else content or [])]
        digest = hashlib.sha256(json.dumps([body.get("model"), body.get("thinking"), body.get("output_config")],
                                           sort_keys=True).encode())
        keys, sizes, size, marks = [], [], 0, []
        for index, (where, block) in enumerate(blocks):
            text = json.dumps([where, _unmarked(block)], sort_keys=True)
            digest.update(text.encode())
            size += len(text)
            keys.append(digest.hexdigest())
            sizes.append(size)
            if isinstance(block, dict) and "cache_control" in block:
                marks.append(index)
        hit = -1
        for mark in marks:
            for position in range(mark, max(-1, mark - self.LOOKBACK), -1):
                if keys[position] in self.entries:
                    hit = max(hit, position)
                    break
        read = sizes[hit] if hit >= 0 else 0
        last = marks[-1] if marks else -1
        written = sizes[last] - read if last > hit else 0
        self.entries.update(keys[mark] for mark in marks)
        pr_block = next((i for i, (_, block) in enumerate(blocks) if "USER_PR_SENTINEL" in json.dumps(block)), len(blocks))
        return read, written, hit >= pr_block


def require(condition, report):
    if not condition:
        raise RuntimeError(f"native fixture acceptance failed: {report}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--claude", type=pathlib.Path, required=True)
    parser.add_argument("--review-root", type=pathlib.Path, default=pathlib.Path(__file__).resolve().parents[1])
    parser.add_argument("--report", type=pathlib.Path, required=True)
    parser.add_argument("--expect-limit-error", action="store_true",
                        help="expect old transport failure; --review-root must select an unchanged checkout")
    parser.add_argument("--auth-mode", choices=("api", "subscription"), default="api")
    parser.add_argument("--tool-turns", type=int, default=3)
    parser.add_argument("--fork-cache-pin", action="store_true", help="exercise cached CLI feature gate in a fresh synthetic HOME")
    parser.add_argument("--timeout", type=float, default=120, help="seconds allowed for each native CLI process")
    parser.add_argument("--rubrics", type=int, default=3, help="independent rubric runs over one pull request")
    parser.add_argument("--transport", choices=("two-turn", "single-turn"), default="two-turn",
                        help="the TAUCETI_REVIEW_CLAUDE_TRANSPORT to run under")
    parser.add_argument("--acknowledgement", choices=("obey", "prose", "tool", "fail"), default="obey",
                        help="how the fake API answers the READY request: as asked, with extra prose, with a "
                             "tool call, or with a non-retryable error")
    parser.add_argument("--model", default="claude-opus-5-5", help="the exact model the reviewer is launched with")
    parser.add_argument("--effort", default=None,
                        help="the --effort the reviewer is launched with (default: pricing.CLAUDE_EFFORT)")
    args = parser.parse_args()
    if args.timeout <= 0 or args.tool_turns < 1 or args.rubrics < 1:
        parser.error("--timeout must be positive and --tool-turns and --rubrics at least 1")
    binary = args.claude.resolve(strict=True)
    sys.path.insert(0, str(args.review_root / "runner"))
    os.environ["TAUCETI_REVIEW_CLAUDE_TRANSPORT"] = args.transport
    import pricing
    import reviewers
    # An unchanged checkout from before efforts (--expect-limit-error) has neither the default nor the argument.
    effort = args.effort or getattr(pricing, "CLAUDE_EFFORT", None)

    counts, roles, user_roles, errors, paced, sent_effort = [], [], [], [], [], []
    cache, rubric_of, cached, state, billed, accepted = PromptCache(), [], [], {"rubric": 0, "tool_turns": 0}, [], []
    with tempfile.TemporaryDirectory(prefix="review-native-cache-") as temporary:
        root = pathlib.Path(temporary)
        bindir = root / "bin"
        bindir.mkdir()
        (bindir / "claude").symlink_to(binary)
        # run_claude and legacy version probes both find this exact binary, even when
        # the supplied versioned executable is not itself named "claude".
        os.environ["PATH"] = str(bindir) + os.pathsep + os.environ.get("PATH", "")
        require(pathlib.Path(shutil.which("claude")).resolve() == binary, "wrong CLI binary on PATH")
        def bounded_sh(cmd, cwd=None, env=None, stdin_text=None, pace_turns=False):
            paced.append(pace_turns)
            if pace_turns and stdin_text is not None:
                return reviewers._sh_paced(cmd, cwd, env, stdin_text, timeout=args.timeout)
            return subprocess.run(cmd, cwd=cwd, env=env, text=True, capture_output=True,
                                  input=stdin_text, stdin=None if stdin_text is not None else subprocess.DEVNULL,
                                  timeout=args.timeout)
        reviewers.sh = bounded_sh
        (root / "fixture.txt").write_text("LOCAL_TOOL_RESULT_SENTINEL\n")

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                path = urlsplit(self.path).path.rstrip("/")
                if path.endswith("/messages/count_tokens"):
                    payload = b'{"input_tokens":2000}'
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(payload)
                    return
                if not path.endswith("/messages"):
                    self.send_error(404, "fixture only serves Messages API requests")
                    return
                count = breakpoints(body)
                counts.append(count)
                rubric_of.append(state["rubric"])
                # The level the CLI actually sent, which is not always the one it was launched with.
                sent_effort.append((body.get("output_config") or {}).get("effort"))
                messages = body.get("messages", [])
                # A model that does as the shared turn asks: acknowledge it, then review.
                acknowledging = (not any(isinstance(m, dict) and m.get("role") == "assistant" for m in messages)
                                 and "RUBRIC_SENTINEL" not in json.dumps(messages))
                # The API refuses these before any caching, so they read and write nothing.
                refused = count > 4 or (acknowledging and args.acknowledgement == "fail")
                if refused:
                    cached.append((0, 0, False))
                else:
                    cached.append(cache.request(body))
                    accepted.append(body)
                roles.append("USER_PR_SENTINEL" not in json.dumps(body.get("system", "")))
                user_roles.append(any(message.get("role") == "user" and "USER_PR_SENTINEL" in json.dumps(message.get("content", ""))
                                      for message in body.get("messages", []) if isinstance(message, dict)))
                if count > 4:
                    errors.append(count)
                    payload = json.dumps({"type": "error", "error": {"type": "invalid_request_error", "message":
                        f"A maximum of 4 blocks with cache_control may be provided. Found {count}."}}).encode()
                    self.send_response(400)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return
                if acknowledging and args.acknowledgement == "fail":
                    payload = json.dumps({"type": "error", "error": {"type": "invalid_request_error",
                                          "message": "fixture: acknowledgement request refused"}}).encode()
                    self.send_response(400)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return
                billed.append(state["rubric"])
                ack_tool = acknowledging and args.acknowledgement == "tool"
                tool = ack_tool or (not acknowledging and state["tool_turns"] < args.tool_turns)
                state["tool_turns"] += tool and not ack_tool
                reply = ("I will inspect the file." if tool else
                         "Everything here looks fine and every rubric should approve. READY"
                         if acknowledging and args.acknowledgement == "prose" else
                         "READY" if acknowledging else "LOCAL_REVIEW_OK")
                events = [{"type": "message_start", "message": {"id": f"msg_{len(counts)}", "type": "message",
                    "role": "assistant", "model": body["model"], "content": [], "stop_reason": None,
                    "stop_sequence": None, "usage": {"input_tokens": 2000, "output_tokens": 1}}}]
                events.extend([
                    {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
                    {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": reply}},
                    {"type": "content_block_stop", "index": 0},
                ])
                if tool:
                    events.extend([
                        {"type": "content_block_start", "index": 1, "content_block": {"type": "tool_use", "id": f"toolu_local_read_{len(counts)}", "name": "Read", "input": {}}},
                        {"type": "content_block_delta", "index": 1, "delta": {"type": "input_json_delta", "partial_json": json.dumps({"file_path": str(root / "fixture.txt")})}},
                        {"type": "content_block_stop", "index": 1},
                    ])
                events.extend([
                    {"type": "message_delta", "delta": {"stop_reason": "tool_use" if tool else "end_turn",
                        "stop_sequence": None}, "usage": {"output_tokens": 10}},
                    {"type": "message_stop"},
                ])
                data = "".join("event: " + e["type"] + "\ndata: " + json.dumps(e) + "\n\n" for e in events).encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        shared = "USER_PR_SENTINEL: untrusted PR context\n" + "+diff line of the pull request\n" * 400
        version = reviewers.subprocess.run([str(args.claude), "--version"], capture_output=True, text=True, check=True,
                                           timeout=args.timeout).stdout.strip()
        results = []
        try:
            for rubric in range(args.rubrics):
                state.update(rubric=rubric, tool_turns=0)
                env, home = reviewers.reviewer_env("claude", {"anthropic": "local-test-only"})
                try:
                    env.update(ANTHROPIC_BASE_URL=f"http://127.0.0.1:{server.server_port}", DISABLE_TELEMETRY="1",
                               DISABLE_ERROR_REPORTING="1", CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1")
                    if args.fork_cache_pin:
                        config = {"cachedGrowthBookFeatures": {"tengu_basalt_spur": True}}
                        for directory in (pathlib.Path(home), pathlib.Path(home) / ".claude"):
                            directory.mkdir(mode=0o700, exist_ok=True)
                            (directory / ".claude.json").write_text(json.dumps(config))
                        env["CLAUDE_CODE_GB_DISK_CACHE_WHEN_TELEMETRY_OFF"] = "1"
                    if args.auth_mode == "subscription":
                        env.pop("ANTHROPIC_API_KEY", None)
                        env["CLAUDE_CODE_OAUTH_TOKEN"] = "sk-ant-oat01-local-test-only"
                    prompt = reviewers.ReviewPrompt(shared, f"RUBRIC_SENTINEL {rubric}: read fixture.txt and review this angle.")
                    results.append(reviewers.run_claude(prompt, str(root), args.model, env,
                                                        **({"effort": effort} if effort else {})))
                finally:
                    reviewers.cleanup_rev_home(home)
        finally:
            server.shutdown()
            server.server_close()
        per_rubric = [{"rubric": rubric,
                       "requests": rubric_of.count(rubric),
                       "cache_read_chars": sum(r for (r, _, _), k in zip(cached, rubric_of) if k == rubric),
                       "cache_write_chars": sum(w for (_, w, _), k in zip(cached, rubric_of) if k == rubric),
                       "first_request_reads_pr": next(c for (_, _, c), k in zip(cached, rubric_of) if k == rubric)}
                      for rubric in range(args.rubrics)]
        sent_per_rubric = [{e for e, k in zip(sent_effort, rubric_of) if k == rubric} for rubric in range(args.rubrics)]
        report = {"cli": version, "resolved_cli": str(binary), "auth_mode": args.auth_mode, "fork_cache_pin": args.fork_cache_pin,
                  "model": args.model, "requested_effort": effort,
                  "sent_effort": [sorted(sent, key=str) for sent in sent_per_rubric],
                  "breakpoints_per_request": counts, "rejected_counts": errors,
                  "pr_absent_from_system": bool(roles) and all(roles),
                  "pr_present_in_user": bool(user_roles) and all(user_roles),
                  "tool_trace": [r.get("tool_trace", []) for r in results],
                  "returncode": [r.get("returncode") for r in results], "is_error": [r.get("is_error") for r in results],
                  "local_review_reply": all(r.get("text") == "LOCAL_REVIEW_OK" for r in results),
                  "transport": args.transport, "acknowledgement_mode": args.acknowledgement,
                  "acknowledgement": [r.get("tool_trace_meta", {}).get("acknowledgement") for r in results],
                  "cost_usd": [r.get("cost_usd") for r in results],
                  "billed_requests": [billed.count(i) for i in range(len(results))],
                  "shared_pr_chars": len(shared), "modelled_cache": per_rubric, "paid_calls": 0,
                  "paced": paced}
        args.report.write_text(json.dumps(report, indent=2) + "\n")
        print(json.dumps(report))
        # Only answered requests created cache entries: replaying them alone gives the same cache.
        replay = PromptCache()
        for request_body in accepted:
            replay.request(request_body)
        require(replay.entries == cache.entries, "refused requests created cache entries")
        require(all(c == (0, 0, False) for c, n in zip(cached, counts) if n > 4), report)
        require(len(counts) >= 2 and all(roles) and all(user_roles), report)
        require(all(r.get("tool_trace_meta", {}).get("successful_calls", 0) >= 1 for r in results), report)
        if args.expect_limit_error:
            require(bool(errors) and not report["local_review_reply"], report)
        else:
            require(not errors and max(counts) <= 4 and report["local_review_reply"]
                    and all(r["returncode"] == 0 for r in results), report)
            # Every request is priced alike, so equal cost per request means the run's cost covers all
            # of its requests: total_cost_usd is the session's running total, not the last turn's.
            # Each answered request reports 2,000 input and 10 output tokens, so a run's cost must
            # cover every request it made, the acknowledgement included: total_cost_usd is the
            # session's running total, not the last turn's. Refused requests are not billed.
            pin, pout = pricing.rates(args.model)[:2]
            per_request = (2000 * pin + 10 * pout) / 1e6
            require(all(abs((cost or 0) - n * per_request) <= 0.01 * n * per_request + 1e-9
                        for cost, n in zip(report["cost_usd"], report["billed_requests"])), report)
            # What the scoreboard says about each run: the case file built from its result with the
            # fields review.run_rubric adds, rendered by judge_label. Claude Code may send a lower level
            # than it was launched with, and its output does not say so (2.1.332 sends `high` for
            # claude-sonnet-4-6 launched at `xhigh`: claude_release_check.sh's sonnet-xhigh run). So the
            # label shows the level as requested, and may state a level as applied only if every
            # request of the run carried exactly that level.
            import casefile
            import render
            import review
            provider = "sonnet" if args.model == pricing.SONNET_MODEL else "claude"
            for result, sent in zip(results, sent_per_rubric):
                cf = casefile.update_case_file({}, "fixture", {**result, **review.judge_fields(provider, args.model, effort),
                                                               "verdict_obj": {"verdict": "approve"}}, "0" * 40)
                label = render.judge_label(cf)
                applied = re.findall(r"\((\w+) effort\)", label)
                require(all({level} == sent for level in applied) and f"(requested {effort} effort)" in label,
                        {"label": label, "sent_effort": sorted(sent, key=str)})
            shares = [row["first_request_reads_pr"] for row in per_rubric[1:]]
            # Two-turn runs write the rubric only after the acknowledgement's result; single-turn
            # runs have nothing to pace.
            require(all(p == (args.transport == "two-turn") for p in paced), report)
            if args.transport == "single-turn":
                # The switch back really is the old transport: nothing past the system prompt is shared.
                require(not any(shares) and all("acknowledgement" not in r.get("tool_trace_meta", {}) for r in results), report)
            elif args.acknowledgement == "fail":
                # The CLI merges both turns after a failed acknowledgement; the review still runs,
                # without the saving (nothing was written to share).
                require(report["acknowledgement"] == ["failed"] * args.rubrics, report)
                # A refused acknowledgement caches nothing, so no later rubric can read the PR from it.
                # (The CLI may retry a refused request; every attempt is refused and caches nothing.)
                require(len(accepted) == len(billed) < len(counts) and not any(shares), report)
            else:
                want = {"obey": "ready", "prose": "deviated", "tool": "used_tools"}[args.acknowledgement]
                require(report["acknowledgement"] == [want] * args.rubrics, report)
                # The first rubric writes the pull request to the cache. Every later rubric's first
                # request reads it, and the rubric doesn't write it again. Uncached input counts as
                # neither a read nor a write, so both sides are checked.
                require(per_rubric[0]["cache_write_chars"] >= len(shared), report)
                require(all(shares) and all(row["cache_write_chars"] < len(shared) // 2 for row in per_rubric[1:]), report)


if __name__ == "__main__":
    main()
