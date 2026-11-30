"""The description every rubric reads: the PR body, or the author's replacement from a comment."""
import json
import pathlib
import sys
import tempfile
import types
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "runner"))
import pr_description as P
from render import render_scoreboard

BODY = """Roadmap: Example

This PR adds `foo`.

<!--
Quality pass: the template's own comment, never replaced.
-->
Quality pass:
- Q1 Mathlib duplicates: …
- Q2 Tau Ceti duplicates, on main and in open PRs: …

🤖 Prepared with an agent"""

BLOCK = """Quality pass:
- Q1 Mathlib duplicates: checked — searched Mathlib for `foo`.
- Q2 Tau Ceti duplicates, on main and in open PRs: checked — searched `TauCeti/` for `foo`."""

PR = {"title": "feat: foo", "body": BODY, "author": "alice", "body_edited_at": "2026-11-01T00:00:00Z"}


def comment(id, body, login="alice", at="2026-11-02T00:00:00Z", updated=None, review=False):
    kind = f"discussion_r{id}" if review else f"issuecomment-{id}"
    return {"id": id, "body": body, "user": {"login": login}, "created_at": at,
            "updated_at": updated or at, "html_url": f"https://github.com/o/r/pull/1#{kind}"}


def refusal(block, info="markdown"):
    return ("This sandbox cannot edit the PR description (`gh pr edit` only allows "
            "`--add-label self-tested`). Please replace the `Quality pass:` block with:\n\n"
            f"```{info}\n{block}\n```\n\n🤖 Prepared with an agent")


class EffectiveDescription(unittest.TestCase):
    def test_the_body_stands_without_a_qualifying_comment(self):
        self.assertEqual(P.effective_description(PR, [], []), (BODY, None))
        chatter = [comment(1, "Fixed the docstring in `abc1234`."),
                   comment(2, "```lean\nQuality pass:\n```")]
        self.assertEqual(P.effective_description(PR, chatter, []), (BODY, None))

    def test_a_quality_pass_block_replaces_only_that_section(self):
        body, source = P.effective_description(PR, [comment(7, refusal(BLOCK))], [])
        self.assertIn(BLOCK, body)
        self.assertNotIn("Q1 Mathlib duplicates: …", body)
        self.assertTrue(body.startswith("Roadmap: Example\n\nThis PR adds `foo`."))
        self.assertIn("Quality pass: the template's own comment, never replaced.", body)
        self.assertTrue(body.endswith("🤖 Prepared with an agent"))
        self.assertEqual(source["section"]["url"], "https://github.com/o/r/pull/1#issuecomment-7")
        self.assertNotIn("description", source)

    def test_only_the_pr_author_counts(self):
        for login in ("mallory", "alice-bot", "maintainer"):
            self.assertEqual(P.effective_description(PR, [comment(7, refusal(BLOCK), login=login)], []),
                             (BODY, None))
        # The same identity, as GitHub spells an App or a login in other letter case.
        for login in ("Alice", "alice[bot]"):
            self.assertIsNotNone(P.effective_description(PR, [comment(7, refusal(BLOCK), login=login)], [])[1])
        self.assertEqual(P.effective_description({**PR, "author": ""}, [comment(7, refusal(BLOCK))], []),
                         (BODY, None))

    def test_a_later_edit_to_the_body_takes_over(self):
        edited = {**PR, "body_edited_at": "2026-11-03T00:00:00Z"}
        self.assertEqual(P.effective_description(edited, [comment(7, refusal(BLOCK))], []), (BODY, None))

    def test_review_output_under_the_authors_login_is_not_a_description(self):
        for marker in ("<!--tauceti-scoreboard-->", "<!--tauceti-rubric:quality-pass-->",
                       "<!--tauceti-reply:quality-pass:through:5-->"):
            self.assertEqual(P.effective_description(PR, [], [comment(7, marker + "\n" + refusal(BLOCK), review=True)]),
                             (BODY, None))

    def test_the_newest_block_wins_with_its_current_text(self):
        older = comment(7, refusal(BLOCK.replace("`foo`", "`old`")), at="2026-11-02T00:00:00Z")
        # Edited after the newer comment was posted: creation order still decides, current text is used.
        newer = comment(9, refusal(BLOCK), at="2026-11-02T05:00:00Z")
        older["updated_at"] = "2026-11-04T00:00:00Z"
        body, source = P.effective_description(PR, [older], [newer])
        self.assertIn("searched Mathlib for `foo`", body)
        self.assertEqual(source["section"]["id"], 9)
        # Within one comment, the last block is the correction.
        both = comment(7, refusal(BLOCK.replace("`foo`", "`draft`")) + "\n\nCorrected:\n\n" + refusal(BLOCK))
        self.assertIn("for `foo`", P.effective_description(PR, [both], [])[0])

    def test_an_unfenced_block_in_a_review_reply_counts(self):
        reply = ("The sandbox refuses `gh pr edit --body`, so here is the updated report for the "
                 "description:\n\n" + BLOCK + "\n\nThanks!")
        body, source = P.effective_description(PR, [], [comment(4, reply, review=True)])
        self.assertIn(BLOCK, body)
        self.assertNotIn("Thanks!", body)
        self.assertEqual(source["section"]["url"], "https://github.com/o/r/pull/1#discussion_r4")
        quoted = "Your finding says `Quality pass:` is incomplete; I disagree."
        self.assertEqual(P.effective_description(PR, [comment(5, quoted)], []), (BODY, None))

    def test_a_whole_replacement_description(self):
        replacement = "Roadmap: Example\n\nThis PR adds `foo` and `bar`.\n\n" + BLOCK
        body, source = P.effective_description(
            PR, [comment(7, "Please replace the PR description with:\n\n~~~~markdown\n" + replacement + "\n~~~~")], [])
        self.assertEqual(body, replacement)
        self.assertEqual(set(source), {"description"})
        # Without a mention of the description, a block with a Roadmap line is just a quotation.
        self.assertEqual(P.effective_description(PR, [comment(8, "```\n" + replacement + "\n```")], []),
                         (BODY, None))

    def test_a_replacement_without_a_report_keeps_the_bodys(self):
        replacement = "Roadmap: Example\n\nThis PR adds `foo` and `bar`."
        body, _ = P.effective_description(
            PR, [comment(7, "The PR body is stale; replacement:\n\n```markdown\n" + replacement + "\n```")], [])
        self.assertTrue(body.startswith(replacement))
        self.assertIn("- Q1 Mathlib duplicates: …", body)

    def test_the_explicit_marker(self):
        replacement = "This PR adds `foo`, with no roadmap line."
        body, source = P.effective_description(PR, [comment(7, f"```tauceti-description\n{replacement}\n```")], [])
        self.assertTrue(body.startswith(replacement))
        body, source = P.effective_description(PR, [comment(8, refusal(BLOCK, info="tauceti-description"))], [])
        self.assertIn(BLOCK, body)
        self.assertEqual(set(source), {"section"})

    def test_a_section_newer_than_the_replacement_is_spliced_into_it(self):
        replacement = "Roadmap: Example\n\nThis PR adds `bar`.\n\nQuality pass:\n- Q1 Mathlib duplicates: stale"
        whole = comment(7, "Replacement PR description:\n\n```markdown\n" + replacement + "\n```",
                        at="2026-11-02T00:00:00Z")
        section = comment(9, refusal(BLOCK), at="2026-11-02T05:00:00Z")
        body, source = P.effective_description(PR, [whole, section], [])
        self.assertTrue(body.startswith("Roadmap: Example\n\nThis PR adds `bar`."))
        self.assertIn(BLOCK, body)
        self.assertNotIn("stale", body)
        self.assertEqual(set(source), {"description", "section"})
        note = P.provenance_note(source)
        self.assertIn("issuecomment-7", note)
        self.assertIn("issuecomment-9", note)
        # An older section does not override a newer whole description.
        section["created_at"] = "2026-11-01T12:00:00Z"
        body, source = P.effective_description(PR, [whole, section], [])
        self.assertEqual((body, set(source)), (replacement, {"description"}))

    def test_a_body_without_a_section_gets_it_appended(self):
        body, _ = P.effective_description({**PR, "body": "Roadmap: Example\n"}, [comment(7, refusal(BLOCK))], [])
        self.assertEqual(body, "Roadmap: Example\n\n" + BLOCK)


class Files(unittest.TestCase):
    def test_the_sidecar_follows_the_description_file(self):
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory) / "pr_desc.txt"
            source = {"section": {"id": 7, "url": "https://github.com/o/r/pull/1#issuecomment-7"}}
            P.write(path, "feat: foo", "body", source)
            self.assertEqual(path.read_text(), "# feat: foo\n\nbody\n")
            self.assertEqual(P.read_source(path), source)
            self.assertIn("supplied in author comment https://github.com/o/r/pull/1#issuecomment-7",
                          P.provenance_note(P.read_source(path)))
            P.write(path, "feat: foo", "body", None)
            self.assertFalse(P.source_path(path).exists())
            self.assertIsNone(P.read_source(path))
            self.assertEqual(P.provenance_note(None), "")

    def test_the_scoreboard_names_the_comment(self):
        prov = {"description_source": "https://github.com/o/r/pull/1#issuecomment-7"}
        board = render_scoreboard(["quality-pass"], {}, "a" * 40, "in progress", "", prov=prov)
        self.assertIn("PR description taken from [author comment](https://github.com/o/r/pull/1#issuecomment-7)", board)
        self.assertNotIn("PR description taken", render_scoreboard(["quality-pass"], {}, "a" * 40, "x", ""))

    def test_fetch_reads_graphql_and_every_comment_page(self):
        calls = []

        def run(cmd, **kwargs):
            calls.append(cmd)
            if "graphql" in cmd:
                out = json.dumps({"data": {"repository": {"pullRequest": {
                    "title": "t", "body": "b", "createdAt": "2026-11-01T00:00:00Z", "lastEditedAt": None,
                    "author": {"login": "alice"}}}}})
            else:
                out = json.dumps(comment(1, "x")) + "\n" + json.dumps(comment(2, "y")) + "\n"
            return types.SimpleNamespace(returncode=0, stdout=out, stderr="")

        pr, issue, review = P.fetch_github("o/r", 1, run=run)
        self.assertEqual(pr, {"title": "t", "body": "b", "author": "alice", "body_edited_at": "2026-11-01T00:00:00Z"})
        self.assertEqual([c["id"] for c in issue], [1, 2])
        self.assertEqual(len(review), 2)
        self.assertTrue(any("repos/o/r/issues/1/comments" in c for c in calls))
        self.assertTrue(any("repos/o/r/pulls/1/comments" in c for c in calls))
        self.assertTrue(all("--paginate" in c for c in calls if "graphql" not in c))

        def failing(cmd, **kwargs):
            return types.SimpleNamespace(returncode=1, stdout="", stderr="HTTP 502")

        with self.assertRaises(RuntimeError):
            P.fetch_github("o/r", 1, run=failing)


if __name__ == "__main__":
    unittest.main()
