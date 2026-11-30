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


def comment(id, body, login="alice", at="2026-11-02T00:00:00Z", updated=None, review=False, user_id=None):
    kind = f"discussion_r{id}" if review else f"issuecomment-{id}"
    user = {"login": login, **({"id": user_id} if user_id is not None else {})}
    return {"id": id, "body": body, "user": user, "created_at": at,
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
        # An App named after the author is another account.
        self.assertEqual(P.effective_description(PR, [comment(7, refusal(BLOCK), login="alice[bot]")], []),
                         (BODY, None))
        self.assertIsNotNone(P.effective_description(PR, [comment(7, refusal(BLOCK), login="Alice")], [])[1])
        # With account IDs, they decide: a renamed author still counts, a reused login does not.
        by_id = {**PR, "author": {"login": "alice", "id": 42}}
        self.assertIsNotNone(P.effective_description(by_id, [comment(7, refusal(BLOCK), login="alice2", user_id=42)], [])[1])
        self.assertEqual(P.effective_description(by_id, [comment(7, refusal(BLOCK), user_id=43)], []), (BODY, None))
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
        # Without words offering it as the description, a block is just a quotation.
        self.assertEqual(P.effective_description(PR, [comment(8, "```\n" + replacement + "\n```")], []),
                         (BODY, None))
        stale = "The description is wrong. Do NOT use this stale example:\n\n```markdown\nRoadmap: Wrong\n```"
        self.assertEqual(P.effective_description(PR, [comment(9, stale)], []), (BODY, None))
        # The offer must come before this block, not before an earlier one.
        late = ("Replacement PR body:\n\n```markdown\nRoadmap: Example\n```\n\nThe old one read:\n\n"
                "```markdown\nRoadmap: Old\n```")
        self.assertEqual(P.effective_description(PR, [comment(10, late)], [])[0].split("\n")[0], "Roadmap: Example")
        # Real phrasings: a title and body pair, and a replacement with no roadmap line.
        for lead in ("Verified replacement PR title and body matching `0ed0e9b`:\n\n**Body:**",
                     "Here is the accurate replacement PR body:"):
            got = P.effective_description(PR, [comment(11, lead + "\n\n```markdown\nThis PR adds `baz`.\n```")], [])
            self.assertTrue(got[0].startswith("This PR adds `baz`."), lead)

    def test_a_replacement_without_a_report_keeps_the_bodys(self):
        replacement = "Roadmap: Example\n\nThis PR adds `foo` and `bar`."
        whole = comment(7, "The PR body is stale; replacement:\n\n```markdown\n" + replacement + "\n```",
                        at="2026-11-02T05:00:00Z")
        body, source = P.effective_description(PR, [whole], [])
        self.assertTrue(body.startswith(replacement))
        self.assertIn("- Q1 Mathlib duplicates: …", body)
        self.assertEqual(set(source), {"description"})
        # A report supplied before the replacement is the one kept, not the body's stale one.
        earlier = comment(5, refusal(BLOCK), at="2026-11-02T00:00:00Z")
        body, source = P.effective_description(PR, [earlier, whole], [])
        self.assertTrue(body.startswith(replacement))
        self.assertIn(BLOCK, body)
        self.assertNotIn("…", body)
        self.assertEqual(set(source), {"description", "section"})

    def test_the_description_command(self):
        replacement = "This PR adds `foo`, with no roadmap line.\n\n" + BLOCK
        body, source = P.effective_description(PR, [comment(7, P.COMMAND + "\r\n" + replacement)], [])
        self.assertEqual((body, set(source)), (replacement, {"description"}))
        # Only as the first line, and never empty.
        self.assertEqual(P.effective_description(PR, [comment(8, "Note:\n" + P.COMMAND + "\nThis PR adds `foo`.")], []),
                         (BODY, None))
        self.assertEqual(P.effective_description(PR, [comment(9, P.COMMAND + "\n\n")], []), (BODY, None))
        # A fenced block with an unknown info string is not a description.
        self.assertEqual(P.effective_description(PR, [comment(10, refusal(BLOCK, info="lean"))], []), (BODY, None))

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

    def test_section_boundaries(self):
        spaced = "Intro\n\nQuality pass:\n- Q1 a: …\n\n- Q2 b: …\n  continued\n\nOutro"
        self.assertEqual(P.splice_section(spaced, BLOCK), "Intro\n\n" + BLOCK + "\n\nOutro")
        heading = "Quality pass:\n- Q1 a: …\n## Dependencies\n- #12"
        self.assertEqual(P.splice_section(heading, BLOCK), BLOCK + "\n## Dependencies\n- #12")
        fenced = "```\nQuality pass:\n- Q1 example\n```\nQuality pass:\n- Q1 a: …"
        self.assertEqual(P.splice_section(fenced, BLOCK), "```\nQuality pass:\n- Q1 example\n```\n" + BLOCK)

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
                    "author": {"login": "alice", "databaseId": 42}}}}})
            else:
                out = json.dumps(comment(1, "x")) + "\n" + json.dumps(comment(2, "y")) + "\n"
            return types.SimpleNamespace(returncode=0, stdout=out, stderr="")

        pr, issue, review = P.fetch_github("o/r", 1, run=run)
        self.assertEqual(pr, {"title": "t", "body": "b", "author": {"login": "alice", "id": 42},
                              "body_edited_at": "2026-11-01T00:00:00Z"})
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
