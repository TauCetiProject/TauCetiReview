#!/usr/bin/env python3
"""The prompt-cache model in tests/native_cache_breakpoints.py, which the native release check
relies on to tell a transport that shares the pull request between rubrics from one that doesn't.

Run: python3 tests/test_native_cache_model.py   (exit 0 = pass)
"""
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from native_cache_breakpoints import PromptCache  # noqa: E402

MARK = {"type": "ephemeral"}
PR = "USER_PR_SENTINEL " + "+diff\n" * 200


def text(value, mark=False):
    return {"type": "text", "text": value, **({"cache_control": MARK} if mark else {})}


def body(messages, system="system prompt"):
    return {"model": "m", "system": [text(system, mark=True)], "tools": [{"name": "Read"}], "messages": messages}


def first(mark=True):
    return [{"role": "user", "content": [text(PR)]}, {"role": "system", "content": [text("env", mark=mark)]}]


def test_an_identical_first_request_reads_the_whole_marked_prefix():
    cache = PromptCache()
    read, written, covers = cache.request(body(first()))
    assert read == 0 and written > len(PR) and not covers
    read, written, covers = cache.request(body(first()))
    assert written == 0 and read > len(PR) and covers


def test_a_later_turn_reads_the_earlier_entry_through_the_lookback():
    cache = PromptCache()
    cache.request(body(first()))
    later = first(mark=False) + [{"role": "assistant", "content": [text("READY")]},
                                 {"role": "user", "content": [text("rubric", mark=True)]}]
    read, written, covers = cache.request(body(later))
    assert covers and 0 < written < len(PR)


def test_a_different_role_is_a_different_prefix():
    cache = PromptCache()
    cache.request(body(first()))
    other = [{"role": "assistant", "content": [text(PR)]}, {"role": "system", "content": [text("env", mark=True)]}]
    read, written, covers = cache.request(body(other))
    assert not covers and written > len(PR)
    after = first(mark=False) + [{"role": "user", "content": [text("rubric", mark=True)]}]
    swapped = first(mark=False) + [{"role": "assistant", "content": [text("rubric", mark=True)]}]
    cache.request(body(after))
    read, written, _ = cache.request(body(swapped))
    assert written > 0, "a changed role after the cached prefix must not be a full hit"


def test_different_message_boundaries_are_a_different_prefix():
    cache = PromptCache()
    one = [{"role": "user", "content": [text(PR), text("tail", mark=True)]}]
    two = [{"role": "user", "content": [text(PR)]}, {"role": "user", "content": [text("tail", mark=True)]}]
    cache.request(body(one))
    read, written, covers = cache.request(body(two))
    assert not covers and written > len(PR)


def test_an_unmarked_prefix_is_never_an_entry():
    cache = PromptCache()
    cache.request(body([{"role": "user", "content": [text(PR), text("rubric A", mark=True)]}]))
    read, written, covers = cache.request(body([{"role": "user", "content": [text(PR), text("rubric B", mark=True)]}]))
    assert not covers and written > len(PR)


def test_the_lookback_is_twenty_positions():
    cache = PromptCache()
    cache.request(body(first()))
    filler = [{"role": "user", "content": [text(f"f{i}") for i in range(25)] + [text("end", mark=True)]}]
    read, written, covers = cache.request(body(first(mark=False) + filler))
    assert not covers


def run():
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for t in tests:
        t()
        print(f"ok  {t.__name__}")
    print(f"\n{len(tests)} passed")


if __name__ == "__main__":
    run()
