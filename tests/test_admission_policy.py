"""The importable policy preserves the pinned production gate without running the reviewer."""
import contextlib
import io
import itertools
import json
import os
import random
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import unittest.mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from runner import admission_policy as policy


class AdmissionPolicyTests(unittest.TestCase):
    def test_self_tested_replaces_only_build_for_reviewed_mathematics(self):
        fixture = json.loads((ROOT / "tests/fixtures/admission-policy.json").read_text())
        case = next(c for c in fixture["cases"] if c["expected"].get("merge"))
        args = fixture["configuration"] | case["inputs"] | {"ci_build": "", "self_tested": True,
                                                                  "paths": ["TauCeti/A.lean"]}
        result = policy.decide_from_comments(**args)
        self.assertTrue(result["merge"], result)
        self.assertTrue(result["self_tested"])
        self.assertTrue(policy.decide_from_comments(**(args | {"scope": ""}))["merge"])
        for change in ({"paths": ["lake-manifest.json"]},
                       {"paths": ["scripts/tool.py"]}, {"comments": []}, {"self_tested": False}):
            self.assertFalse(policy.decide_from_comments(**(args | change))["merge"])

    def test_self_tested_mathlib_bump_needs_a_green_bump_guard(self):
        fixture = json.loads((ROOT / "tests/fixtures/admission-policy.json").read_text())
        case = next(c for c in fixture["cases"] if c["expected"].get("merge"))
        args = fixture["configuration"] | case["inputs"] | {
            "ci_build": "", "self_tested": True, "bump_guard": "SUCCESS",
            "paths": ["TauCeti/A.lean", "lake-manifest.json", "lean-toolchain"]}
        for paths in (["lake-manifest.json", "lean-toolchain"], ["lean-toolchain"], args["paths"]):
            with self.subTest(paths=paths):
                result = policy.decide_from_comments(**(args | {"paths": paths}))
                self.assertTrue(result["merge"], result)
                self.assertTrue(result["self_tested"])
        for change in ({"bump_guard": ""}, {"bump_guard": "FAILURE"}, {"bump_guard": "pending"},
                       {"paths": ["lake-manifest.json", "lakefile.toml"]}, {"paths": ["lakefile.lean"]},
                       {"paths": ["lean-toolchain", "TauCeti.lean"]},
                       {"paths": ["lean-toolchain", "scripts/tool.py"]},
                       {"self_tested": False}):
            with self.subTest(change=change):
                self.assertFalse(policy.decide_from_comments(**(args | change))["merge"])
        # A green build keeps the ordinary pin rule: bump-guard is still required.
        ordinary = args | {"ci_build": "SUCCESS", "self_tested": False}
        self.assertTrue(policy.decide_from_comments(**ordinary)["merge"])
        self.assertFalse(policy.decide_from_comments(**(ordinary | {"bump_guard": ""}))["merge"])

    def test_trusted_recovery_holds_keep_their_head_and_author_binding(self):
        head = "a" * 40
        for stalled, marker in ((False, "tauceti-rebase"), (True, "tauceti-merge-stalled")):
            body = f"Merge-queue recovery for head `{head}`: repair needed\n\n<!--{marker}:v1 {head}-->"
            for author in ("tauceti-review-bot[bot]", "tau-ceti-bors[bot]"):
                self.assertEqual(policy.rebase_request_heads([{"author": author, "body": body}], stalled=stalled), {head})
                self.assertEqual(policy.rebase_request_heads([{"user": {"login": author}, "body": body}], stalled=stalled), {head})
            self.assertEqual(policy.rebase_request_heads([{"author": "contributor", "body": body}], stalled=stalled), set())
            self.assertEqual(policy.rebase_request_heads([{"author": "tau-ceti-bors[bot]", "body": "prefix " + body}], stalled=stalled), set())

    def test_pinned_production_decisions(self):
        fixture = json.loads((ROOT / "tests/fixtures/admission-policy.json").read_text())
        self.assertIn("2b4a9560", fixture["source"])
        for case in fixture["cases"]:
            with self.subTest(case=case["name"]):
                self.assertEqual(policy.decide_from_comments(**(fixture["configuration"] | case["inputs"])),
                                 case["expected"])

    def test_package_import_does_not_bootstrap_or_import_the_reviewer(self):
        script = """
import subprocess, sys
def forbidden(*args, **kwargs):
    raise AssertionError('policy import attempted a subprocess')
subprocess.run = forbidden
subprocess.Popen = forbidden
from runner import admission_policy
assert not any(name in sys.modules for name in ('review', 'runner.review', 'reviewers', 'tauceti_tools'))
assert not admission_policy.decide_from_comments([], 'a' * 40, {'correctness'},
    {'TauCeti/A.lean'}, 'SUCCESS', '', scope='SUCCESS',
    merge_path_prefix='TauCeti/', merge_allow_file=[], table_rubrics=['correctness'],
    signers={'reviewer'})['merge']
"""
        result = subprocess.run([sys.executable, "-c", script], cwd=ROOT,
                                env={**os.environ, "TAUCETI_CONF": "/nonexistent/policy-test.toml"},
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_legacy_rendered_review_accepts_explicit_project_rubrics(self):
        head, base = "a" * 40, "b" * 40
        meta = {"head_sha": head, "merge_base_sha": base, "mode": "commit"}
        board = "<!--tauceti-scoreboard-->\n<!--tauceti-meta:v1 " + json.dumps(meta) + "-->\n"
        board += "| 🟢 | [custom-rubric](url) | approved | judge | reason |"
        decision = policy.decide_from_comments([{"body": board, "author": "reviewer"}], head,
                                              {"custom-rubric"}, {"Project/A.lean"}, "SUCCESS", "",
                                              merge_path_prefix="Project/", merge_allow_file=[],
                                              table_rubrics=["custom-rubric"], signers={"reviewer"},
                                              scope="SUCCESS", merge_base_sha=base)
        self.assertTrue(decision["review_safe"] and decision["merge"], decision)

    def test_cli_loads_configuration_before_rubric_and_path_defaults(self):
        """Both configuration entry paths must enforce extra required rubrics and custom roots."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            conf = root / "tauceti.toml"
            conf.write_text('schema_version = 1\n[repositories]\ncontent = "Owner/Project"\n'
                            'roadmap = "Owner/Roadmap"\n[lean]\nroots = ["Project"]\n'
                            '[review]\nrubrics = ["security"]\n')
            comments = root / "comments.json"
            paths = root / "paths.z"
            paths.write_bytes(b"Project.lean\0")
            head, base = "a" * 40, "b" * 40
            fixture = json.loads((ROOT / "tests/fixtures/admission-policy.json").read_text())
            for selection in ("flag", "environment"):
                for state, expected in (("blocking_block", False), ("green", True)):
                    with self.subTest(selection=selection, security=state):
                        states = {r: "green" for r in fixture["configuration"]["table_rubrics"]}
                        states["security"] = state
                        meta = {"head_sha": head, "merge_base_sha": base, "states": states}
                        comments.write_text(json.dumps([{"body": "<!--tauceti-scoreboard-->\n"
                            "<!--tauceti-meta:v1 " + json.dumps(meta) + "-->", "author": "reviewer"}]))
                        env = {k: v for k, v in os.environ.items() if not k.startswith("TAUCETI_")}
                        env["TAUCETI_SCOREBOARD_SIGNERS"] = "reviewer"
                        argv = [sys.executable, str(ROOT / "runner/merge_from_scoreboard.py"),
                                "--pr", "1", "--head-sha", head, "--merge-base-sha", base,
                                "--comments-file", str(comments), "--paths-file", str(paths),
                                "--ci-build", "SUCCESS", "--scope", "SUCCESS"]
                        if selection == "flag":
                            argv.extend(["--conf", str(conf)])
                        else:
                            env["TAUCETI_CONF"] = str(conf)
                        result = subprocess.run(argv, cwd=root, env=env, capture_output=True, text=True)
                        self.assertEqual(result.returncode, 0, result.stderr)
                        self.assertEqual(json.loads(result.stdout)["merge"], expected, result.stdout)

    def test_same_second_scoreboards_resolve_by_comment_id_in_any_order(self):
        head = "a" * 40

        def board(cid, state):
            meta = {"head_sha": head, "merge_base_sha": "b" * 40, "states": {"reuse": state}}
            return {"id": cid, "updated_at": "2026-11-16T18:00:00Z", "author": "reviewer",
                    "body": "<!--tauceti-scoreboard-->\n<!--tauceti-meta:v1 " + json.dumps(meta) + "-->"}

        boards = [board(7, "green"), board(12, "blocking_request"), board(9, "green")]
        for comments in itertools.permutations(boards):
            with self.subTest(order=[c["id"] for c in comments]):
                self.assertEqual(policy.latest_current_scoreboard(list(comments), head, {"reviewer"})[0]["id"], 12)
        self.assertEqual(policy.comment_id({"id": True}), -1)
        self.assertEqual(policy.comment_id({"id": " 5"}), -1)

    def test_queue_and_worker_readers_choose_the_same_current_scoreboard(self):
        """When the newest completed scoreboard is for the current head, admission must count the
        same one the worker's shared reader (TauCetiTools survey_facts) reports."""
        try:
            from tauceti_tools.survey_facts import scoreboard as worker_scoreboard
        except ImportError:
            self.skipTest("tauceti-tools is not installed")
        rng = random.Random(48)
        head, other = "a" * 40, "c" * 40
        compared = 0
        for _ in range(400):
            comments = []
            for cid in rng.sample(range(1, 40), rng.randrange(1, 7)):
                meta = {"head_sha": rng.choice([head, head, other]), "merge_base_sha": "b" * 40,
                        "states": {"reuse": rng.choice(["green", "blocking_request"])}, "n": cid}
                if rng.random() < 0.2:
                    meta["mode"] = "init"
                comments.append({"id": cid, "created_at": "2026-11-16T00:00:00Z", "author": "reviewer",
                                 "updated_at": "2026-11-16T0%d:00:00Z" % rng.randrange(3),
                                 "body": "<!--tauceti-scoreboard-->\n<!--tauceti-meta:v1 "
                                         + json.dumps(meta) + "-->"})
            rng.shuffle(comments)
            seen = worker_scoreboard(comments)
            if not seen or seen["head_sha"] != head:
                continue
            compared += 1
            self.assertEqual(policy.latest_current_scoreboard(comments, head, {"reviewer"})[1]["n"], seen["n"])
        self.assertGreater(compared, 100)


class SignerTests(unittest.TestCase):
    HEAD, BASE = "a" * 40, "b" * 40

    def board(self, author, state, updated="2026-11-20T00:00:00Z", raw=False):
        meta = {"head_sha": self.HEAD, "merge_base_sha": self.BASE, "mode": "commit",
                "states": {"correctness": state}}
        row = {"body": "<!--tauceti-scoreboard-->\n<!--tauceti-meta:v1 " + json.dumps(meta) + "-->",
               "updated_at": updated}
        return row | ({"user": {"login": author}} if raw else {"author": author})

    def decide(self, comments, signers):
        return policy.decide_from_comments(
            comments, self.HEAD, {"correctness"}, {"TauCeti/A.lean"}, "SUCCESS", "", scope="SUCCESS",
            merge_path_prefix="TauCeti/", merge_allow_file=[], table_rubrics=["correctness"],
            signers=signers, merge_base_sha=self.BASE)

    def test_only_a_signer_board_can_approve(self):
        self.assertTrue(self.decide([self.board("Reviewer", "green")], {"reviewer"})["merge"])
        self.assertTrue(self.decide([self.board("reviewer", "green", raw=True)], {"REVIEWER"})["merge"])
        refused = self.decide([self.board("author", "green")], {"reviewer"})
        self.assertFalse(refused["review_safe"] or refused["merge"], refused)
        self.assertFalse(self.decide([self.board("", "green")], {"reviewer"})["merge"])

    def test_an_outsider_board_cannot_supersede_a_signed_one(self):
        comments = [self.board("reviewer", "blocking_request", "2026-11-20T00:00:00Z"),
                    self.board("author", "green", "2026-11-21T00:00:00Z")]
        self.assertFalse(self.decide(comments, {"reviewer"})["review_safe"])
        self.assertEqual(policy.comment_author(
            policy.latest_current_scoreboard(comments, self.HEAD, {"reviewer"})[0]), "reviewer")

    def test_a_board_last_edited_before_the_rule_began_counts_whoever_posted_it(self):
        sys.path.insert(0, str(ROOT / "runner"))
        import signers
        signers.resolve.cache_clear()
        rule = signers.resolve("reviewer since 2026-12-01T00:00:00Z")
        self.assertEqual(rule, {"reviewer", "since:1796083200"} | policy.APP_SIGNERS)
        self.assertEqual(signers.resolve("reviewer since 2026-12-01T01:00:00+01:00"), rule)
        for updated, counts in (("2026-11-30T23:59:59Z", True), ("2026-12-01T00:59:59+01:00", True),
                                ("2026-12-01T00:00:00Z", False), ("2026-12-02T00:00:00Z", False),
                                ("2026-11-30T23:59:59", False), ("", False), (None, False)):
            with self.subTest(updated=updated):
                self.assertIs(self.decide([self.board("author", "green", updated)], rule)["merge"], counts)
        self.assertTrue(self.decide([self.board("reviewer", "green", "2026-12-02T00:00:00Z")], rule)["merge"])
        # Among the boards that count the newest still decides, whoever posted it.
        comments = [self.board("reviewer", "blocking_request", "2026-11-20T00:00:00Z"),
                    self.board("author", "green", "2026-11-21T00:00:00Z")]
        self.assertTrue(self.decide(comments, rule)["merge"])
        comments = [self.board("author", "green", "2026-11-21T00:00:00Z"),
                    self.board("reviewer", "blocking_request", "2026-12-02T00:00:00Z")]
        self.assertFalse(self.decide(comments, rule)["review_safe"])
        with unittest.mock.patch.dict(os.environ, {
                "TAUCETI_SCOREBOARD_SIGNERS": "@Org/team-x since 2026-12-01T00:00:00Z"}):
            self.assertIs(signers.names_team("Other/Project"), True)
        # Until the instant every board predates it, so no team is listed and nothing is kept.
        with unittest.mock.patch.object(signers.time, "time", return_value=1796083199), \
                unittest.mock.patch.object(signers.api_budget, "run") as run:
            self.assertEqual(signers.resolve("@Org/team-x since 2026-12-01T00:00:00Z"), {policy.ANYONE})
            self.assertEqual(signers.resolve_forgejo(None, "@Org/team-x since 2026-12-01T00:00:00Z"),
                             {policy.ANYONE})
        run.assert_not_called()
        self.assertEqual(signers.resolve("reviewer since 2026-12-01T00:00:00Z"), rule)
        for spec in ("* since 2026-12-01T00:00:00Z", "reviewer since 2026-12-01T00:00:00",
                     "reviewer since tomorrow", "since 2026-12-01T00:00:00Z"):
            with self.subTest(spec=spec), self.assertRaises(RuntimeError):
                signers.resolve(spec)

    def test_no_signers_refuses_everything(self):
        for signers in (None, set(), "reviewer", {""}):
            with self.subTest(signers=signers):
                decision = self.decide([self.board("reviewer", "green")], signers)
                self.assertFalse(decision["review_safe"] or decision["merge"])
                self.assertIn("signers", decision["reason"])

    def test_resolve_reads_a_team_or_a_login_list(self):
        sys.path.insert(0, str(ROOT / "runner"))
        import signers
        signers.resolve.cache_clear()
        self.assertEqual(signers.resolve("Alice, bob"), {"alice", "bob"} | policy.APP_SIGNERS)
        pages = json.dumps([[{"login": "Alice"}], [{"login": "carol"}]])
        ok = subprocess.CompletedProcess([], 0, pages, "")
        with unittest.mock.patch.object(signers.api_budget, "run", return_value=ok) as run:
            self.assertEqual(signers.resolve("@Org/team-x"), {"alice", "carol"} | policy.APP_SIGNERS)
        self.assertIn("orgs/Org/teams/team-x/members?per_page=100", run.call_args.args[0])
        for stdout, code in (("[[]]", 0), ("", 1), ("{}", 0), ('[[{"login": 3}]]', 0)):
            with self.subTest(stdout=stdout, code=code), unittest.mock.patch.object(
                    signers.api_budget, "run", return_value=subprocess.CompletedProcess([], code, stdout, "no")):
                signers.resolve.cache_clear()
                with self.assertRaises(RuntimeError):
                    signers.resolve("@Org/team-x")
        for spec in ("", "@team", "@Org/team/extra", "bob; rm -rf /"):
            with self.subTest(spec=spec), self.assertRaises(RuntimeError):
                signers.resolve(spec)

    def test_both_review_apps_sign_under_any_setting(self):
        sys.path.insert(0, str(ROOT / "runner"))
        import signers
        resolved = signers.resolve("alice")
        for app in ("tauceti-review-bot[bot]", "tauceti-review-poster[bot]"):
            with self.subTest(app=app):
                self.assertTrue(self.decide([self.board(app, "green", raw=True)], resolved)["merge"])
        # Without the suffix it is an ordinary login that anyone may register.
        self.assertFalse(self.decide([self.board("tauceti-review-poster", "green")], resolved)["merge"])

    def signers_module(self):
        sys.path.insert(0, str(ROOT / "runner"))
        import signers
        signers.resolve.cache_clear()
        return signers

    def test_the_wildcard_counts_every_board(self):
        self.assertTrue(self.decide([self.board("author", "green")], {policy.ANYONE})["merge"])
        self.assertTrue(self.decide([self.board("", "green")], {policy.ANYONE, "reviewer"})["merge"])

    def test_a_refusal_counts_the_boards_it_ignored(self):
        refused = self.decide([self.board("author", "green"), self.board("other", "green")], {"reviewer"})
        self.assertIn("2 from other accounts ignored", refused["reason"])
        self.assertIn("no scoreboard comment", self.decide([], {"reviewer"})["reason"])

    def test_an_unset_or_empty_setting_is_the_project_default(self):
        signers = self.signers_module()
        with unittest.mock.patch.dict(os.environ):
            os.environ.pop("TAUCETI_REPO", None)
            for value in (None, "", "  "):
                with self.subTest(value=value):
                    os.environ.pop("TAUCETI_SCOREBOARD_SIGNERS", None)
                    if value is not None:
                        os.environ["TAUCETI_SCOREBOARD_SIGNERS"] = value
                    self.assertEqual(signers.configured(), signers.DEFAULT)
                    self.assertEqual(signers.configured("forge.example/TauCetiProject/TauCeti"), signers.DEFAULT)
                    self.assertEqual(signers.configured("Other/Project"), policy.ANYONE)
            os.environ["TAUCETI_REPO"] = "Other/Project"
            self.assertEqual(signers.resolve(), {policy.ANYONE})
            os.environ["TAUCETI_SCOREBOARD_SIGNERS"] = "a_b, c.d"
            self.assertEqual(signers.resolve(), {"a_b", "c.d"} | policy.APP_SIGNERS)
            os.environ["TAUCETI_SCOREBOARD_SIGNERS"] = "*"
            self.assertEqual(signers.resolve(), {policy.ANYONE})

    def test_a_failed_listing_is_asked_once_per_process(self):
        signers = self.signers_module()
        failed = subprocess.CompletedProcess([], 1, "", "HTTP 403")
        with unittest.mock.patch.object(signers.api_budget, "run", return_value=failed) as run:
            for _ in range(3):
                with self.assertRaisesRegex(RuntimeError, "Members: read"):
                    signers.resolve("@Org/team-x")
        self.assertEqual(run.call_count, 1)
        signers.resolve.cache_clear()

    def test_a_rate_limited_listing_is_asked_once_and_stays_a_budget_stop(self):
        signers = self.signers_module()
        limited = subprocess.CompletedProcess([], 1, "", "HTTP 403: API rate limit exceeded")
        with unittest.mock.patch.object(signers.api_budget.subprocess, "run", return_value=limited) as run, \
                contextlib.redirect_stdout(io.StringIO()):
            for _ in range(3):
                with self.assertRaises(signers.api_budget.Exhausted):
                    signers.resolve("@Org/team-x")
        self.assertEqual(run.call_count, 1)
        signers.api_budget.rate_limited = False
        signers.resolve.cache_clear()

    def test_only_a_team_setting_needs_the_members_permission(self):
        signers = self.signers_module()
        with unittest.mock.patch.dict(os.environ):
            for setting, repository, team in (("", "TauCetiProject/TauCeti", True), ("", "Other/Project", False),
                                              ("@Org/team-x", "Other/Project", True),
                                              ("alice,bob", "TauCetiProject/TauCeti", False),
                                              ("*", "TauCetiProject/TauCeti", False)):
                with self.subTest(setting=setting, repository=repository):
                    os.environ["TAUCETI_SCOREBOARD_SIGNERS"] = setting
                    self.assertIs(signers.names_team(repository), team)

    def test_the_cli_takes_its_default_signers_from_the_repository_it_judges(self):
        signers = self.signers_module()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "gh").write_text("#!/bin/sh\necho \"asked $*\" >&2\nexit 1\n")
            (root / "gh").chmod(0o755)
            (root / "comments.json").write_text(json.dumps([self.board("outsider", "green")]))
            (root / "paths.z").write_bytes(b"TauCeti/A.lean\0")
            for repo, named, lists in (("Other/Project", None, False),
                                       ("Other/Project", "TauCetiProject/TauCeti", False),
                                       ("TauCetiProject/TauCeti", "Other/Project", True)):
                with self.subTest(repo=repo, named=named):
                    env = {k: v for k, v in os.environ.items() if not k.startswith("TAUCETI_")}
                    env["PATH"] = f"{root}{os.pathsep}{env['PATH']}"
                    if named:
                        env["TAUCETI_REPO"] = named
                    result = subprocess.run(
                        [sys.executable, str(ROOT / "runner/merge_from_scoreboard.py"), "--repo", repo,
                         "--pr", "1", "--head-sha", self.HEAD, "--merge-base-sha", self.BASE,
                         "--comments-file", "comments.json", "--paths-file", "paths.z",
                         "--rubrics", "correctness", "--ci-build", "SUCCESS", "--scope", "SUCCESS"],
                        cwd=root, env=env, capture_output=True, text=True)
                    # Tau Ceti's default lists its team only once its `since` instant has passed.
                    if lists and not signers.pending(signers.DEFAULT):
                        self.assertNotEqual(result.returncode, 0, result.stdout)
                        self.assertIn("orgs/TauCetiProject/teams/reviewers/members", result.stderr)
                    else:
                        self.assertEqual(result.returncode, 0, result.stderr)
                        self.assertTrue(json.loads(result.stdout)["merge"], result.stdout)

    def test_the_listing_token_is_used_for_the_listing_alone(self):
        signers = self.signers_module()
        ok = subprocess.CompletedProcess([], 0, json.dumps([[{"login": "alice"}]]), "")
        for token, expected in (("members-only", "members-only"), ("", None)):
            with self.subTest(token=token), unittest.mock.patch.dict(
                    os.environ, {"GH_TOKEN": "job", "TAUCETI_SIGNERS_TOKEN": token}), \
                    unittest.mock.patch.object(signers.api_budget, "run", return_value=ok) as run:
                signers.resolve.cache_clear()
                signers.resolve("@Org/team-x")
                env = run.call_args.kwargs["env"]
                self.assertEqual(env and env["GH_TOKEN"], expected)
                self.assertEqual(os.environ["GH_TOKEN"], "job")
        signers.resolve.cache_clear()

    def test_a_forgejo_team_is_listed_on_its_own_instance(self):
        signers = self.signers_module()
        asked = []

        class Api:
            def request(self, method, path):
                asked.append((method, path))
                return {"ok": True, "data": [{"id": 5, "name": "reviewers-old"}, {"id": 4, "name": "reviewers"}]}

            def collection(self, path):
                asked.append(path)
                return [{"login": "Alice"}, {"login": "b_c"}]

        self.assertEqual(signers.resolve_forgejo(Api(), "@Org/reviewers"), {"alice", "b_c"})
        self.assertEqual(asked, [("GET", "orgs/Org/teams/search?q=reviewers"), "teams/4/members"])
        self.assertEqual(signers.resolve_forgejo(Api(), "Alice, bob"), {"alice", "bob"})
        self.assertEqual(signers.resolve_forgejo(Api(), "*"), {policy.ANYONE})
        with self.assertRaises(RuntimeError):
            signers.resolve_forgejo(Api(), "@Org/absent")


if __name__ == "__main__":
    unittest.main()
