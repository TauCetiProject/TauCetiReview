#!/usr/bin/env python3
"""The two-turn Claude transport writes the rubric turn only after the acknowledgement's result.

Written together, both turns sat in the CLI's stdin queue before the first was answered, and on
loaded hosts the session sometimes ended after the acknowledgement. These tests drive _sh_paced
with a small fake CLI (a Python script) that records whether the second turn was already readable
before it answered the first.

Run: python3 tests/test_paced_turns.py   (exit 0 = pass, 1 = fail)
"""
import json, os, pathlib, subprocess, sys, tempfile, time

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "runner"))
import reviewers  # noqa: E402

RUBRICS = ROOT / "rubrics"
CTX = "This is PR #1.\n## Diff\n```diff\n+theorem foo : True := trivial\n```"

# A stream-json CLI: prints an init line, then for each stdin line reports whether more input was
# already readable when the line was answered, and a result event per line. Behaviour switches:
#   silent-first  never answers the first turn until the second arrives
#   exit-first    answers the first turn and exits without reading more
#   hang          answers nothing
#   eof-first     prints nothing until its stdin closes, then answers every turn
#   no-read       never reads its stdin
#   bad-bytes     starts with an undecodable byte and more than a pipe buffer of output
FAKE = r'''
import json, os, select, sys, time
mode = sys.argv[1]
def emit(event):
    sys.stdout.write(json.dumps(event) + "\n"); sys.stdout.flush()
if mode == "eof-first":
    lines = sys.stdin.readlines()
    for n, line in enumerate(lines, 1):
        emit({"type": "result", "result": json.dumps({"turn": n, "queued": False})})
    sys.exit(0)
if mode == "no-read":
    time.sleep(60); sys.exit(0)
if mode == "bad-bytes":
    sys.stdout.flush(); sys.stdout.buffer.write(b"\xff\n" + b"x" * 200000 + b"\n"); sys.stdout.buffer.flush()
emit({"type": "system", "subtype": "init"})
if mode == "hang":
    sys.stdin.readline(); select.select([], [], [], 60); sys.exit(0)
turn = 0
while True:
    line = sys.stdin.readline()
    if not line:
        break
    turn += 1
    if mode == "silent-first" and turn == 1:
        continue
    queued = bool(select.select([sys.stdin], [], [], 0.3)[0])
    emit({"type": "result", "subtype": "success", "is_error": False,
          "result": json.dumps({"turn": turn, "queued": queued, "text": json.loads(line)["message"]["content"][0]["text"][:20]}),
          "total_cost_usd": 0.01 * turn})
    if mode == "exit-first":
        sys.exit(3)
'''


_FAKE_DIR = tempfile.TemporaryDirectory(prefix="paced-turns-")
_FAKE_PATH = pathlib.Path(_FAKE_DIR.name) / "fake_cli.py"
_FAKE_PATH.write_text(FAKE)


def _fake(mode):
    return [sys.executable, "-I", str(_FAKE_PATH), mode]


def _prompt():
    return reviewers.build_prompt(RUBRICS, "naming", CTX, "MARKER")


def _results(stdout):
    return [json.loads(json.loads(line)["result"]) for line in stdout.splitlines()
            if line.startswith("{") and json.loads(line).get("type") == "result"]


def test_the_rubric_turn_is_written_only_after_the_first_result():
    r = reviewers._sh_paced(_fake("normal"), None, dict(os.environ), reviewers.claude_input(_prompt()))
    assert r.returncode == 0, r.stderr
    got = _results(r.stdout)
    assert [g["turn"] for g in got] == [1, 2]
    # When the CLI answered the acknowledgement, the rubric was not yet on its stdin.
    assert got[0]["queued"] is False
    assert r.stdout.splitlines()[0] == json.dumps({"type": "system", "subtype": "init"})


def test_unpaced_input_queues_both_turns():
    # The same fake, fed as sh() fed it before pacing: the second turn is already readable.
    r = reviewers.sh(_fake("normal"), env=dict(os.environ), stdin_text=reviewers.claude_input(_prompt()))
    assert _results(r.stdout)[0]["queued"] is True


def test_the_wait_for_the_first_result_is_bounded():
    start = time.monotonic()
    r = reviewers._sh_paced(_fake("silent-first"), None, dict(os.environ), reviewers.claude_input(_prompt()),
                            wait_s=0.5)
    assert time.monotonic() - start < 20
    # Past the wait, the rubric turn was sent anyway and answered.
    assert [g["turn"] for g in _results(r.stdout)] == [2] and r.returncode == 0


def test_a_session_that_ends_after_the_first_turn_is_returned_as_is():
    r = reviewers._sh_paced(_fake("exit-first"), None, dict(os.environ), reviewers.claude_input(_prompt()))
    assert r.returncode == 3 and [g["turn"] for g in _results(r.stdout)] == [1]


def test_the_overall_timeout_kills_the_session():
    start = time.monotonic()
    try:
        reviewers._sh_paced(_fake("hang"), None, dict(os.environ), reviewers.claude_input(_prompt()),
                            wait_s=0.2, timeout=2)
    except subprocess.TimeoutExpired as e:
        assert "init" in (e.output or "")
    else:
        raise AssertionError("a hung session must time out")
    assert time.monotonic() - start < 20


def test_a_session_silent_until_its_stdin_closes_still_gets_the_rubric():
    start = time.monotonic()
    r = reviewers._sh_paced(_fake("eof-first"), None, dict(os.environ), reviewers.claude_input(_prompt()),
                            start_wait_s=0.5)
    assert time.monotonic() - start < 20
    assert [g["turn"] for g in _results(r.stdout)] == [1, 2] and r.returncode == 0


def test_the_overall_timeout_holds_while_stdin_is_blocked():
    # A CLI that never reads its stdin: the first turn's write blocks on a full pipe.
    p = reviewers.build_prompt(RUBRICS, "naming", CTX + "\n+x\n" * 200000, "MARKER")
    start = time.monotonic()
    try:
        reviewers._sh_paced(_fake("no-read"), None, dict(os.environ), reviewers.claude_input(p), timeout=1)
    except subprocess.TimeoutExpired:
        pass
    else:
        raise AssertionError("a blocked session must time out")
    assert time.monotonic() - start < 10


def test_an_undecodable_byte_does_not_stop_the_readers():
    r = reviewers._sh_paced(_fake("bad-bytes"), None, dict(os.environ), reviewers.claude_input(_prompt()),
                            timeout=60)
    assert [g["turn"] for g in _results(r.stdout)] == [1, 2] and "\ufffd" in r.stdout


def test_a_large_first_turn_is_paced_too():
    # Larger than a pipe buffer, so the write blocks until the CLI reads it.
    p = reviewers.build_prompt(RUBRICS, "naming", CTX + "\n+x\n" * 200000, "MARKER")
    r = reviewers._sh_paced(_fake("normal"), None, dict(os.environ), reviewers.claude_input(p))
    got = _results(r.stdout)
    assert [g["turn"] for g in got] == [1, 2] and got[0]["queued"] is False


def test_run_claude_paces_only_the_two_turn_transport():
    from unittest.mock import patch
    seen = []

    def fake(argv, **kw):
        seen.append(kw.get("pace_turns"))
        R = type("R", (), {"returncode": 0, "stderr": ""})
        R.stdout = json.dumps({"type": "result", "subtype": "success", "is_error": False,
                               "result": "the review\nMARKER", "total_cost_usd": 0.01}) + "\n"
        return R

    with patch.object(reviewers, "sh", fake):
        reviewers.run_claude(_prompt(), ".", "claude-opus-5-5", {"HOME": "/h"})
        reviewers.run_claude("plain prompt", ".", "claude-opus-5-5", {"HOME": "/h"})
        with patch.dict(os.environ, {"TAUCETI_REVIEW_CLAUDE_TRANSPORT": "single-turn"}):
            reviewers.run_claude(_prompt(), ".", "claude-opus-5-5", {"HOME": "/h"})
    assert seen == [True, False, False]


def test_the_acknowledgement_fallback_reruns_unpaced():
    from unittest.mock import patch
    seen = []
    ready = json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "READY",
                        "total_cost_usd": 0.01}) + "\n"
    review = json.dumps({"type": "result", "subtype": "success", "is_error": False,
                         "result": "the review\nMARKER", "total_cost_usd": 0.05}) + "\n"
    outputs = [ready, review]

    def fake(argv, **kw):
        seen.append(kw.get("pace_turns"))
        R = type("R", (), {"returncode": 0, "stderr": ""})
        R.stdout = outputs.pop(0)
        return R

    with patch.object(reviewers, "sh", fake):
        out = reviewers.run_claude(_prompt(), ".", "claude-opus-5-5", {"HOME": "/h"})
    assert seen == [True, False]
    assert out["tool_trace_meta"]["transport_fallback"] == "acknowledgement_only"


def run():
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for t in tests:
        t()
        print(f"ok  {t.__name__}")
    print(f"\n{len(tests)} passed")


if __name__ == "__main__":
    run()
