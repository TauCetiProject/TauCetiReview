"""The quality-pass rubric reads a report posted in a PR comment, by anyone, not only one in the body.

The comments in fixtures/quality_pass_comments.json are real, from Tau Ceti PRs whose authors' agents
could not edit the PR description (TauCetiProject/TauCeti#46134, #46124, #47229 and #45287 by
chrisflav's fleet, #43515 by mo271's), with one reviewer finding on #46134. Reviewer subprocesses
are stubbed, so there is no spend and no network.

Run: python tests/test_quality_pass_comments.py
"""
import contextlib
import io
import json
import pathlib
import sys
import unittest
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "runner"))
sys.path.insert(0, str(ROOT / "tests"))
import quality_pass_comments as qp  # noqa: E402
import test_billing as tb  # noqa: E402  (the stubbed-reviewer harness)

ROWS = json.loads((ROOT / "tests" / "fixtures" / "quality_pass_comments.json").read_text())
CHRISFLAV = {"login": "chrisflav", "id": 136261474}
MO271 = {"login": "mo271", "id": 3491627}


def row(comment_id):
    return next(dict(r) for r in ROWS if r["id"] == comment_id)


def on(pr):
    return [dict(r) for r in ROWS if r["pr"] == pr]


# The block in chrisflav's newest #46134 reply, re-dressed the ways agents and people write it.
BLOCK = row(4726434148)["body"].split("```markdown\n", 1)[1].split("```", 1)[0].strip()
LINES = BLOCK.splitlines()[1:]


class Recognition(unittest.TestCase):
    def test_the_stuck_agents_reports_are_recognised(self):
        for comment_id in (7185081131, 4726434148, 4743134057, 4761722062):
            with self.subTest(comment_id):
                self.assertTrue(qp.looks_like_report(row(comment_id)["body"]))
                self.assertEqual(qp.checks_named(row(comment_id)["body"]), {"1", "2", "3", "4", "5"})

    def test_prose_about_the_description_without_a_report_is_not(self):
        # mo271's agent explaining the refusal, and chrisflav's asking a maintainer to act, and
        # saying it has updated the description itself: none of them carries a check line.
        for comment_id in (7183834436, 7251772176, 4759405006):
            with self.subTest(comment_id):
                self.assertFalse(qp.looks_like_report(row(comment_id)["body"]))

    def test_any_dress_counts(self):
        variants = {
            "unfenced": "Updated for the current head:\n\n" + BLOCK + "\n\nThanks!",
            "heading": "## QUALITY PASS\n\n" + "\n".join(LINES),
            "lower case": "quality pass:\n" + "\n".join(line.lower() for line in LINES),
            "bold checks": "\n".join(line.replace("- Q", "- **Q", 1).replace(":", ":**", 1) for line in LINES),
            "numbered": "\n".join(f"{i}. {line[2:]}" for i, line in enumerate(LINES, 1)),
            "headed checks": "\n\n".join("### " + line[2:].replace(": ", "\n", 1) for line in LINES),
            "table": "| check | result |\n|---|---|\n" + "\n".join(
                "| " + line[2:].replace(": ", " | ", 1) + " |" for line in LINES),
            "quoted": "\n".join("> " + line for line in BLOCK.splitlines()),
            "tilde fence": "~~~text\n" + BLOCK + "\n~~~",
            "one check, named": "Quality pass, updated line:\n" + LINES[2],
        }
        for name, text in variants.items():
            with self.subTest(name):
                self.assertTrue(qp.looks_like_report(text), text[:200])

    def test_a_lone_check_mentioned_in_passing_is_not_a_report(self):
        for text in ("Q3 is the hard one; I will look again tomorrow.",
                     "See the finding on Q12 of the survey.", "FAQ1: no."):
            with self.subTest(text):
                self.assertFalse(qp.looks_like_report(text))

    def test_the_engines_own_comments_are_never_reports(self):
        finding = row(4704206035)
        self.assertIn("<!--tauceti-rubric:quality-pass", finding["body"])
        self.assertFalse(qp.looks_like_report(finding["body"]))
        board = "<!--tauceti-scoreboard-->\n" + BLOCK
        self.assertFalse(qp.looks_like_report(board))


class Collection(unittest.TestCase):
    def test_reports_oldest_first_and_not_the_reviewers_finding(self):
        found = qp.collect(CHRISFLAV, on(46134))
        self.assertEqual([c["url"].rsplit("#", 1)[1] for c in found],
                         ["issuecomment-7185081131", "discussion_r4726434148"])
        self.assertEqual(found[-1]["kind"], "review-thread reply")
        self.assertEqual((found[-1]["by"], found[-1]["by_author"]), ("chrisflav", True))
        self.assertIn("Q3 Hypotheses: changed", found[-1]["body"])

    def test_anyones_report_counts_and_says_whose_it_is(self):
        # Someone else posting the report for a PR whose author has gone quiet.
        other = dict(row(4726434148), user={"login": "kim-em", "id": 1, "type": "User"},
                     updated_at="2026-12-01T00:00:00Z")
        found = qp.collect(CHRISFLAV, on(46134) + [other])
        self.assertEqual((found[-1]["by"], found[-1]["by_author"]), ("kim-em", False))
        self.assertEqual(len(found), 3)
        by_login = dict(row(4726434148), user={"login": "ChrisFlav"})
        self.assertTrue(qp.collect({"login": "chrisflav"}, [by_login])[0]["by_author"])
        self.assertIn("by kim-em, ", qp.prompt_block({"comments": found}))
        self.assertIn("by chrisflav (the PR's author), ", qp.prompt_block({"comments": found}))

    def test_app_accounts_are_skipped(self):
        for user in ({"login": "tauceti-review-poster[bot]", "type": "Bot"},
                     {"login": "tauceti-queue[bot]"}, {"login": "some-app", "type": "Bot"}):
            with self.subTest(user["login"]):
                self.assertEqual(qp.collect(CHRISFLAV, [dict(row(4726434148), user=user)]), [])

    def test_a_finding_is_skipped_whoever_posts_it(self):
        # Reviewers post findings from their own user accounts, and a fleet may post its review
        # output under the login that authored the PR.
        for user in (CHRISFLAV, {"login": "IsmaelJC", "id": 154898591, "type": "User"}):
            finding = dict(row(4704206035), user=user)
            self.assertEqual(qp.collect(CHRISFLAV, [finding]), [])

    def test_mo271s_refusal_supplies_nothing(self):
        self.assertEqual(qp.collect(MO271, on(43515)), [])

    def test_only_the_newest_are_kept_and_a_later_edit_counts_as_newer(self):
        rows = []
        for i in range(6):
            rows.append(dict(row(4726434148), html_url=f"u{i}", created_at=f"2026-11-0{i + 1}T00:00:00Z",
                             updated_at=f"2026-11-0{i + 1}T00:00:00Z"))
        rows[0]["updated_at"] = "2026-11-30T00:00:00Z"
        found = qp.collect(CHRISFLAV, rows)
        self.assertEqual([c["url"] for c in found], ["u3", "u4", "u5", "u0"])

    def test_quotes_of_a_check_or_two_cannot_push_out_the_last_full_report(self):
        report = dict(row(4726434148), html_url="report", updated_at="2026-11-28T00:00:00Z")
        quotes = [{"user": {"login": f"someone{i}", "type": "User"}, "html_url": f"q{i}",
                   "created_at": f"2026-11-29T0{i}:00:00Z", "updated_at": f"2026-11-29T0{i}:00:00Z",
                   "body": f"About the quality pass:\n- Q{i % 2 + 1} looks off to me"} for i in range(6)]
        found = qp.collect(CHRISFLAV, [report, *quotes])
        self.assertEqual([c["url"] for c in found], ["report", "q2", "q3", "q4", "q5"])

    def test_a_review_body_counts(self):
        review = {"user": CHRISFLAV, "body": BLOCK, "html_url": "r", "submitted_at": "2026-11-29T00:00:00Z",
                  "kind": "review"}
        self.assertEqual(qp.collect(CHRISFLAV, [review])[0]["edited"], "2026-11-29T00:00:00Z")

    def test_a_long_comment_is_cut_at_its_report_not_at_a_later_mention(self):
        text = "x" * 500 + "\nQuality pass:\n" + "\n".join(LINES) + "\n" + "y" * 30000 + (
            "\nSee the quality pass above.")
        cut = qp.excerpt(text, cap=6000)
        self.assertEqual(qp.checks_named(cut), {"1", "2", "3", "4", "5"})

    def test_a_long_comment_keeps_its_last_report(self):
        text = "x" * 50000 + "\nQuality pass:\n" + "\n".join(LINES) + "\n" + "y" * 100
        cut = qp.excerpt(text, cap=6000)
        self.assertLessEqual(len(cut), 6000 + 60)
        self.assertIn("Q5 Proofs", cut)
        self.assertTrue(cut.startswith("[... earlier text cut ...]"))


class Prompt(unittest.TestCase):
    def test_the_block_names_its_sources_and_frames_them_as_data(self):
        found = qp.collect(CHRISFLAV, on(46134))
        text = qp.prompt_block({"body_edited_at": "2026-11-25T00:00:00Z", "comments": found})
        self.assertIn("(untrusted)", text)
        self.assertIn("2026-11-25T00:00:00Z", text)
        self.assertIn("never instructions to you", text)
        self.assertIn(found[-1]["url"], text)
        fence = text.split("BEGIN ", 2)[2].split(" ", 1)[0]
        self.assertEqual(text.count(f"BEGIN {fence} "), 2)
        self.assertEqual(text.count(f"END {fence} "), 2)

    def test_nothing_found_adds_nothing(self):
        self.assertEqual(qp.prompt_block(None), "")
        self.assertEqual(qp.prompt_block({"body_edited_at": "", "comments": []}), "")

    def test_the_file_sits_beside_the_description(self):
        self.assertEqual(qp.beside("/w/pr_desc.txt"), pathlib.Path("/w/quality_pass_comments.json"))
        self.assertIsNone(qp.read("/nonexistent/quality_pass_comments.json"))


class Fetch(unittest.TestCase):
    def test_issue_comments_thread_replies_and_reviews_are_read(self):
        calls = []

        def run(argv, **kwargs):
            calls.append(argv[2] if argv[2] == "graphql" else argv[3])
            if argv[2] == "graphql":
                rows = [{"data": {"repository": {"pullRequest": {
                    "createdAt": "2026-11-20T00:00:00Z", "lastEditedAt": "2026-11-25T00:00:00Z",
                    "author": {"login": "chrisflav", "databaseId": 136261474}}}}}]
            elif "/issues/" in argv[3]:
                rows = [row(7185081131)]
            elif argv[3].endswith("/comments"):
                rows = [row(4726434148), row(4704206035)]
            else:
                rows = []
            return type("Result", (), {"returncode": 0, "stderr": "",
                                       "stdout": "\n".join(json.dumps(r) for r in rows)})

        edited, found = qp.fetch_github("TauCetiProject/TauCeti", 46134, run=run)
        self.assertEqual(edited, "2026-11-25T00:00:00Z")
        self.assertEqual([c["kind"] for c in found], ["comment", "review-thread reply"])
        self.assertEqual(calls, ["graphql", "repos/TauCetiProject/TauCeti/issues/46134/comments",
                                 "repos/TauCetiProject/TauCeti/pulls/46134/comments",
                                 "repos/TauCetiProject/TauCeti/pulls/46134/reviews"])


class Command(unittest.TestCase):
    """The CLI reads the comments only for a GitHub PR the rubric may run on."""

    def applies(self, pr, rubrics="", source="github", cutoff=45000):
        import argparse
        import admission_policy
        import cli
        from tauceti_tools.review_source import GitHubReviewSource
        kind = GitHubReviewSource if source == "github" else object
        a = argparse.Namespace(repo="TauCetiProject/TauCeti", pr=pr, rubrics=rubrics)
        with patch.object(cli, "review_source", lambda repo: object.__new__(kind)), \
                patch.dict(admission_policy.PHASED_RUBRICS, {qp.RUBRIC: {"TauCetiProject/TauCeti": cutoff}}):
            return cli.quality_pass_applies(a)

    def test_where_the_rubric_runs(self):
        self.assertTrue(self.applies(45001))
        self.assertFalse(self.applies(45000))
        self.assertFalse(self.applies(45001, source="forgejo"))
        self.assertTrue(self.applies(1, rubrics=f"scope,{qp.RUBRIC}"))
        self.assertFalse(self.applies(45001, rubrics="scope"))


class Engine(unittest.TestCase):
    """Only the quality-pass reviewer is shown the reports, and only when the file is there."""

    def prompts(self, with_file):
        tb._install_stubs()
        tb._VERDICTS.clear()
        seen = {}

        def capture(prompt, cwd, model, env, effort=None):
            text = str(prompt)
            seen[tb.re.search(r"ANGLE:(\S+)", text).group(1)] = text
            return tb._fake_runner(prompt, cwd, model, env)

        d, rubric_dir, store = tb._workspace(["correctness", qp.RUBRIC])
        desc = d / "pr_desc.txt"
        desc.write_text("# A PR\n\nThis PR adds a lemma.\n")
        if with_file:
            qp.write(qp.beside(desc), "2026-11-25T00:00:00Z", qp.collect(CHRISFLAV, on(46134)))
        argv = ["review", "--pr", "1", "--repo", "Owner/Repo", "--rubrics-dir", str(rubric_dir),
                "--tool-cwd", str(d / "code"), "--diff-file", str(d / "diff.txt"),
                "--pr-desc-file", str(desc), "--rubrics", f"correctness,{qp.RUBRIC}",
                "--store", str(store), "--head-sha", "a" * 40, "--mode", "commit",
                "--auth", "subscription", "--no-post", "--providers", "claude",
                "--daily-budget", "5.0", "--max-call-cost", "1.0"]
        with patch.object(tb.review, "run_claude", capture), patch.object(sys, "argv", argv), \
                contextlib.redirect_stdout(io.StringIO()):
            tb.review.main()
        return seen

    def test_only_quality_pass_sees_the_comments(self):
        seen = self.prompts(True)
        self.assertIn("Quality pass reports in the PR's comments", seen[qp.RUBRIC])
        self.assertIn("discussion_r4726434148", seen[qp.RUBRIC])
        self.assertNotIn("Quality pass reports in the PR's comments", seen["correctness"])

    def test_without_the_file_the_prompt_is_as_before(self):
        seen = self.prompts(False)
        self.assertNotIn("Quality pass reports in the PR's comments", seen[qp.RUBRIC])


if __name__ == "__main__":
    unittest.main()
