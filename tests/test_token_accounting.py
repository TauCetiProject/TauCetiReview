#!/usr/bin/env python3
"""Provider cache fields produce comparable totals in comments, ledgers, and cost reports."""

import contextlib
import io
import json
import pathlib
import re
import sys
import tempfile
from datetime import datetime

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "runner"))

from runner import costs  # noqa: E402
from pricing import sum_usage, usage_totals  # noqa: E402
from render import render_thread, run_meta  # noqa: E402


CLAUDE = {"input_tokens": 98, "cache_read_input_tokens": 171774,
          "cache_creation_input_tokens": 1000, "output_tokens": 13259}
CODEX = {"input_tokens": 400000, "cached_input_tokens": 300000,
         "cache_write_input_tokens": 1000, "output_tokens": 1200}
PI = {"input_tokens": 200, "cached_input_tokens": 800, "output_tokens": 50}


def test_provider_totals():
    assert usage_totals("claude", CLAUDE) == {
        "input_tokens": 172872, "fresh_input_tokens": 98,
        "cached_input_tokens": 171774, "cache_creation_input_tokens": 1000,
        "output_tokens": 13259, "reasoning_output_tokens": 0}
    assert usage_totals("sonnet", CLAUDE)["input_tokens"] == 172872
    assert usage_totals("codex", CODEX)["input_tokens"] == 400000
    assert usage_totals("codex", CODEX)["fresh_input_tokens"] == 99000
    assert usage_totals("deepseek", PI)["input_tokens"] == 1000
    assert usage_totals("claude", {"input_tokens": 0, "cache_read_input_tokens": 500})["input_tokens"] == 500


def test_comment_and_ledger():
    cf = {"rubric": "placement", "provider": "claude", "model": "claude-fable-5-1",
          "usage": CLAUDE, "verdict": "request_changes"}
    body = render_thread(cf)
    assert "172.9k in (171.8k cache read, 1k cache write) / 13.3k out tokens" in body
    meta = json.loads(re.search(r"<!--tauceti-meta:v1 (.*?)-->", body).group(1))
    assert meta["runs"][0]["tok"] == {"in": 172872, "cin": 171774, "win": 1000, "out": 13259}
    assert run_meta({"provider": "codex", "usage": CODEX})["tok"]["in"] == 400000
    assert sum_usage([{"provider": "claude", "usage": CLAUDE},
                      {"provider": "codex", "usage": CODEX},
                      {"provider": "deepseek", "usage": PI}]) == {
        "input_tokens": 573872, "fresh_input_tokens": 99298,
        "cached_input_tokens": 472574, "cache_creation_input_tokens": 2000,
        "output_tokens": 14509, "reasoning_output_tokens": 0}


SMALL = {"input_tokens": 1000, "output_tokens": 10}


def _records():
    return {name: {"pr": 42, "round": 1, "run_id": name, "provider": provider, "rubric": name,
                   "model": model, "usage": usage, "started_at": "2026-09-26T21:20:20Z",
                   "cost_usd": 1.7, "cost_estimated": estimated}
            for name, provider, model, usage, estimated in (
                ("claude", "claude", "claude-fable-5-1", CLAUDE, False),
                ("codex", "codex", "gpt-5.6-sol", CODEX, True),
                ("codex-small", "codex", "gpt-5.6-sol", SMALL, True),
                ("codex-billed", "codex", "gpt-5.6-sol", CODEX, False),
                ("codex-unlisted", "codex", "gpt-99-sol", CODEX, True),
                ("pi", "deepseek", "deepseek/deepseek-v4-pro", PI, True))}


def _check_ingested(con):
    rows = {r["rubric"]: r for r in con.execute("SELECT * FROM rubric_runs")}
    assert (rows["claude"]["input_tokens"], rows["claude"]["cached_input_tokens"]) == (172872, 171774)
    assert rows["claude"]["cost_usd"] == 1.7  # provider-billed cost remains authoritative
    assert (rows["codex"]["input_tokens"], rows["codex"]["cached_input_tokens"]) == (400000, 300000)
    # 400K in total, over the 272K threshold, which applies to each request and not to their sum.
    for field, day in (("cost_usd", rows["codex"]["ts"][:10]), ("cost_today", f"{datetime.now():%Y-%m-%d}")):
        win = costs.price_window(costs.load_history(), "gpt-5.6-sol", day)
        assert CODEX["input_tokens"] > win["long_context"]["threshold"]
        want = (100000 * win["input"] + 300000 * win["cache_read"] + 1200 * win["output"]) / 1e6
        assert abs(rows["codex"][field] - want) < 1e-12, (field, rows["codex"][field], want)
    assert (rows["pi"]["input_tokens"], rows["pi"]["cached_input_tokens"]) == (1000, 800)
    assert con.execute("SELECT input_tokens FROM review_rounds").fetchone()[0] == 1374872
    # codex and codex-unlisted; not the small run, nor the one whose cost the provider billed.
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        costs.report(con)
    assert "a lower bound: 2 run(s) total more input than" in out.getvalue(), out.getvalue()


def test_cost_report_ingestion():
    with tempfile.TemporaryDirectory() as raw:
        root = pathlib.Path(raw)
        runs, reviews = root / "records" / "runs" / "42", root / "reviews" / "42" / "1"
        for folder in (runs, reviews):
            folder.mkdir(parents=True)
            for name, record in _records().items():
                (folder / f"{name}.json").write_text(json.dumps(record))
        for ingest in (costs.ingest_data, costs.ingest_store):
            con = costs.connect(root / f"{ingest.__name__}.db")
            try:
                assert ingest(con, root) == (1, 6)
                _check_ingested(con)
            finally:
                con.close()


def test_a_run_total_is_priced_at_the_standard_rates():
    win = {"input": 2.0, "output": 10.0, "cache_read": 0.2,
           "long_context": {"threshold": 1000, "input": 4.0, "output": 15.0, "cache_read": 0.4}}
    standard = (1001 - 400) * 2.0 + 400 * 0.2 + 10 * 10.0
    assert abs(costs.run_cost(win, 1001, 400, 10) * 1e6 - standard) < 1e-6


if __name__ == "__main__":
    for test in (test_provider_totals, test_comment_and_ledger, test_cost_report_ingestion,
                 test_a_run_total_is_priced_at_the_standard_rates):
        test()
        print(f"ok  {test.__name__}")
