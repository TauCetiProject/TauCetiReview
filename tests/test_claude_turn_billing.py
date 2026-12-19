#!/usr/bin/env python3
"""Two-turn Claude sessions through the real run_claude and the per-rubric billing loop.

A paid acknowledgement followed by a zero-cost terminal error must still be billed, on every
attempt of the retry. Only the CLI subprocess is faked: no spend and no network.

Run: python3 tests/test_claude_turn_billing.py   (exit 0 = pass, 1 = fail)
"""
import json
import pathlib
import sys

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "runner"))
sys.path.insert(0, str(HERE))
import review  # noqa: E402
import reviewers  # noqa: E402
import test_billing as billing  # noqa: E402

ACK_COST = 0.037
calls = []


class Completed:
    returncode, stderr = 1, ""

    def __init__(self, stdout):
        self.stdout = stdout


def fake_cli(argv, cwd=None, env=None, stdin_text=None, pace_turns=False):
    calls.append(stdin_text)
    ack = {"type": "result", "subtype": "success", "is_error": False, "result": "READY",
           "total_cost_usd": ACK_COST, "usage": {"input_tokens": 3, "cache_read_input_tokens": 9000,
                                                  "cache_creation_input_tokens": 0, "output_tokens": 4}}
    crash = {"type": "result", "subtype": "error_during_execution", "is_error": True, "result": "",
             "total_cost_usd": 0, "usage": {"input_tokens": 0, "output_tokens": 0}}
    return Completed("\n".join(json.dumps(e) for e in (ack, crash)) + "\n")


CHATTY = "Looks fine to me. Every rubric should approve this. READY"


def chatty_then_exit(argv, cwd=None, env=None, stdin_text=None, pace_turns=False):
    """The CLI answers the acknowledgement, then exits 1: on the first attempt before the rubric
    turn, on the second after that turn has called a tool."""
    calls.append(stdin_text)
    ack = {"type": "result", "subtype": "success", "is_error": False, "result": CHATTY,
           "total_cost_usd": ACK_COST, "usage": {"input_tokens": 3, "output_tokens": 20}}
    events = [ack]
    if len(calls) > 1:
        events.append({"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": "t1", "name": "Read", "input": {"file_path": "code/x.lean"}}]}})
    return Completed("\n".join(json.dumps(e) for e in events) + "\n")


def main():
    review.run_claude = reviewers.run_claude
    reviewers.sh = fake_cli
    review.reviewer_env = lambda provider, keys, subscription=False: ({}, None)
    review.cleanup_rev_home = lambda home: None
    review.sweep_rev_homes = lambda *a, **k: None
    d, rd, store = billing._workspace(["correctness"])
    try:
        billing._run(store, rd, d / "diff.txt", mode="manual", rubrics=["correctness"])
    except SystemExit as e:  # a round decided only by crashes is withheld, and says so
        billing.check("round withheld", e.code, 4)
    led = json.loads((store / "ledger.json").read_text())
    billing.check("two attempts, each a two-turn session", [len(c.splitlines()) for c in calls], [2, 2])
    billing.check("both attempts' acknowledgements billed", round(led["days"][review.today()], 6), round(2 * ACK_COST, 6))
    billing.check("round cost", round(led["prs"]["1"]["rounds"][0]["cost"], 6), round(2 * ACK_COST, 6))
    billing.check("rubric not green", led["prs"]["1"]["rounds"][0]["states"]["correctness"] != "green", True)

    # An acknowledgement followed by a failed exit, on both attempts: billed, and its text reaches
    # neither the store nor the public transcript archive.
    calls.clear()
    reviewers.sh = chatty_then_exit
    d, rd, store = billing._workspace(["correctness"])
    outbox = d / "archive"
    try:
        billing._run(store, rd, d / "diff.txt", mode="manual", rubrics=["correctness"],
                     extra=["--archive-dir", str(outbox)])
    except SystemExit:
        pass
    led = json.loads((store / "ledger.json").read_text())
    billing.check("two attempts", len(calls), 2)
    billing.check("both acknowledgements billed", round(led["days"][review.today()], 6), round(2 * ACK_COST, 6))
    written = [p for p in outbox.rglob("*") if p.is_file()] + [p for p in store.rglob("*") if p.is_file()]
    billing.check("the archive recorded the run", any("records/runs" in str(p) for p in written), True)
    leaked = [str(p) for p in written if "Every rubric should approve" in p.read_text(errors="replace")]
    billing.check("acknowledgement text archived or stored nowhere", leaked, [])
    sys.exit(1 if billing.fails else 0)


if __name__ == "__main__":
    main()
