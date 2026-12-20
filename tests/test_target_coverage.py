"""The review of a full target marker against its whole roadmap section (runner/target_coverage.py).

The markers are written as the worker writes them (TauCetiWorker, tauceti_worker/targets.py
`target_markers`). Roadmap repositories are synthetic local Git repositories, and reviewer
subprocesses are stubbed, so there is no spend and no network.

Run: python tests/test_target_coverage.py
"""
import contextlib
import io
import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "runner"))
sys.path.insert(0, str(ROOT / "tests"))
import target_coverage as tc  # noqa: E402
import test_billing as tb  # noqa: E402  (the stubbed-reviewer harness)

HEAD = "a" * 40
GIT_ENV = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"}

README = """\
# Roadmap: synthetic functors

Conventions: every category is locally small.

## Layer F1: Functors

Introduction to the layer.

### F1.1 The functor

Construct the functor `Phi : C ⥤ D`.

```lean
# not a heading
```

#### Remarks

A remark inside F1.1.

### F1.2 Naturality

Prove that `Phi` is natural in `C`:

1. in each object;
2. in each morphism.

### Dependencies

F1.2 needs F1.1.

## Layer F2:extra: A layer without sections

Prove the extra statement.
"""


def marker(ident="Functors.F1.1", focus="Functors", partial=False, **fields):
    """A marker exactly as the worker renders one (compact JSON, `partial` last)."""
    value = {"focus": focus, "id": ident, "fp": "0123456789ab", "fp_rule": 1, "roadmap_sha": None}
    value.update(fields)
    value = {k: v for k, v in value.items() if v is not None}
    ident_json = json.dumps(value, separators=(",", ":"), ensure_ascii=False)[:-1]
    tail = ',"partial":true' if partial else ""
    return f"<!--tauceti-target:v1 {ident_json}{tail}}}-->"


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], env=GIT_ENV, check=True,
                          capture_output=True, text=True).stdout


def git_callable(repo):
    def run(*args):
        r = subprocess.run(["git", "-C", str(repo), *args], env=GIT_ENV, capture_output=True,
                           text=True)
        if r.returncode:
            raise RuntimeError(r.stderr)
        return r.stdout
    return run


def roadmap_repo(tmp):
    """A synthetic roadmap repository: one active roadmap, one nested under an area, a side branch."""
    repo = pathlib.Path(tmp) / "roadmap-repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    (repo / "TauCetiRoadmap" / "Functors").mkdir(parents=True)
    (repo / "TauCetiRoadmap" / "Functors" / "README.md").write_text(README)
    (repo / "TauCetiRoadmap" / "Functors" / "Suggested.lean").write_text("def Phi := 0\n")
    (repo / "TauCetiRoadmap" / "Area" / "Inner").mkdir(parents=True)
    (repo / "TauCetiRoadmap" / "Area" / "Inner" / "README.md").write_text("## Layer 1: L\n\n### 1.1 S\n\nState it.\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "roadmaps")
    on_main = git(repo, "rev-parse", "HEAD").strip()
    git(repo, "checkout", "-q", "-b", "side")
    (repo / "TauCetiRoadmap" / "Functors" / "README.md").write_text(README.replace("natural", "trivial"))
    git(repo, "commit", "-q", "-am", "side")
    off_main = git(repo, "rev-parse", "HEAD").strip()
    git(repo, "checkout", "-q", "main")
    return repo, on_main, off_main


class Markers(unittest.TestCase):
    def test_full_markers_skip_partial_ones_and_keep_their_basis(self):
        sha = "c" * 40
        body = "\n".join([marker(roadmap_sha=sha), marker("Functors.F1.2", partial=True, roadmap_sha=sha)])
        self.assertEqual(tc.full_markers(body), [{"focus": "Functors", "id": "Functors.F1.1",
                                                  "fp": "0123456789ab", "fp_rule": 1, "roadmap_sha": sha}])

    def test_a_marker_without_a_basis_or_in_another_form_cannot_be_compared(self):
        self.assertEqual(tc.full_markers(marker())[0]["problem"], "no-basis")
        self.assertEqual(tc.full_markers(marker(fp=None, fp_rule=None))[0]["problem"], "no-basis")
        for bad in ({"roadmap_sha": "abc"}, {"fp": "XYZ"}, {"fp_rule": "1"}, {"fp_rule": True}):
            self.assertEqual(tc.full_markers(marker(**{"roadmap_sha": "c" * 40, **bad}))[0]["problem"],
                             "malformed", bad)

    def test_markers_with_unusable_names_are_ignored_and_a_long_list_is_cut(self):
        sha = "c" * 40
        self.assertEqual(tc.full_markers(marker("../x", roadmap_sha=sha)), [])
        self.assertEqual(tc.full_markers(marker(focus="a b", roadmap_sha=sha)), [])
        for long in ({"ident": "F." + "1" * tc.MAX_NAME}, {"focus": "F" * (tc.MAX_NAME + 1)}):
            self.assertEqual(tc.full_markers(marker(roadmap_sha=sha, **long)), [], long)
        body = "".join(marker(f"Functors.F1.{n}", roadmap_sha=sha) for n in range(5))
        found = tc.full_markers(body + marker("Functors.F1.0", roadmap_sha=sha))
        self.assertEqual([m.get("problem") for m in found], [None] * 3 + ["too-many-markers"] * 2)


# The goal generator's fixture `test_exclusion_through_two_goals` (TauCetiRoadmap,
# .github/scripts/test_gen_goals.py `ROUTE`): Layer 1 is an item for its own construction, and the
# nested comparison layer, which that test's goals exclude, is a separate unit.
ROUTE = """# Roadmap: route

## Layer 1: the route

A construction stated in one piece.

*Needs:* Alpha §1.2.

### Layer 2: Comparison with the standard theory

#### 2.1 The standard objects

*Needs:* Layer 1; Zeta §1.1.

#### Dependencies

Gamma §2.1.
"""

LABELS = """# Roadmap: labels

## Layer 3: labelled work

### 3.1 Bold steps

Opening of 3.1.

**3.1.1 First step.** Do the first step.

**3.1.2 Second step.** Do the second step.

### 3.2 Paragraph steps

3.2.1. Prove the first claim
over two lines.

3.2.2. Prove the second claim.

A closing remark of 3.2.
"""


class Sections(unittest.TestCase):
    def test_a_section_owns_its_text_to_the_next_heading_of_its_level(self):
        text = tc.unit_text(README, "Functors", "Functors.F1.1")
        self.assertTrue(text.startswith("### F1.1 The functor"))
        self.assertIn("A remark inside F1.1.", text)
        self.assertNotIn("Naturality", text)

    def test_a_layer_owns_its_introduction_and_dependencies_not_its_sections(self):
        text = tc.unit_text(README, "Functors", "Functors.LayerF1")
        self.assertIn("Introduction to the layer.", text)
        self.assertIn("F1.2 needs F1.1.", text)
        self.assertNotIn("Construct the functor", text)
        self.assertNotIn("natural in", text)
        self.assertIn("[nested unit `Functors.F1.1` left out by the runner", text)
        self.assertIn("[nested unit `Functors.F1.2` left out by the runner", text)
        self.assertIn("Prove the extra statement.", tc.unit_text(README, "Functors", "Functors.LayerF2-extra"))
        self.assertIsNone(tc.unit_text(README, "Functors", "Functors.F9.9"))

    def test_a_layer_marker_is_not_held_to_its_excluded_nested_layer(self):
        layer = tc.unit_text(ROUTE, "FamRoute", "FamRoute.Layer1")
        self.assertEqual(layer, "## Layer 1: the route\n\nA construction stated in one piece.\n\n"
                                "*Needs:* Alpha §1.2.\n\n[nested unit `FamRoute.Layer2` left out by the "
                                "runner: a separate item, not part of this obligation]")
        for child in ("Comparison with the standard theory", "The standard objects", "Zeta", "Gamma"):
            self.assertNotIn(child, layer)
        nested = tc.unit_text(ROUTE, "FamRoute", "FamRoute.Layer2")
        self.assertIn("Gamma §2.1.", nested)
        self.assertNotIn("Zeta", nested)
        self.assertEqual(tc.unit_text(ROUTE, "FamRoute", "FamRoute.2.1"),
                         "#### 2.1 The standard objects\n\n*Needs:* Layer 1; Zeta §1.1.")

    def test_bold_labels_and_labelled_paragraphs_are_units_of_their_own(self):
        self.assertEqual(tc.unit_text(LABELS, "Labels", "Labels.3.1"),
                         "### 3.1 Bold steps\n\nOpening of 3.1.\n\n"
                         "[nested unit `Labels.3.1.1` left out by the runner: a separate item, not part "
                         "of this obligation]\n"
                         "[nested unit `Labels.3.1.2` left out by the runner: a separate item, not part "
                         "of this obligation]")
        self.assertEqual(tc.unit_text(LABELS, "Labels", "Labels.3.1.2"),
                         "**3.1.2 Second step.** Do the second step.")
        # a labelled paragraph owns no lines of its section's own text: the generator's items share them
        self.assertIn("3.2.1. Prove the first claim", tc.unit_text(LABELS, "Labels", "Labels.3.2"))
        self.assertEqual(tc.unit_text(LABELS, "Labels", "Labels.3.2.1"),
                         "3.2.1. Prove the first claim\nover two lines.")

    def test_a_unit_named_by_its_place_in_a_list_is_not_located(self):
        self.assertIsNone(tc.unit_text(README, "Functors", "Functors.F1.2.1"))

    def test_roadmap_paths(self):
        self.assertEqual(tc.roadmap_paths("Functors", "Functors.F1.1"),
                         ["TauCetiRoadmap/Functors", "TauCetiRoadmap/Functors/Functors"])
        self.assertEqual(tc.roadmap_paths("Area", "Inner.1.1"), ["TauCetiRoadmap/Area/Inner"])
        self.assertEqual(tc.roadmap_paths("Completed/Old", "Old.1"), ["Completed/Old", "Completed/Old/Old"])


class Prepare(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo, self.on_main, self.off_main = roadmap_repo(self.tmp.name)
        self.work = pathlib.Path(self.tmp.name) / "work"
        self.work.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def prepared(self, body, git=None):
        git = git_callable(self.repo) if git is None else git
        index = tc.prepare(body, git, self.work, self.work)
        return {e["id"]: e for e in index["sections"]} if index else None

    def test_files_at_the_markers_commit_land_in_the_workspace(self):
        got = self.prepared(marker(roadmap_sha=self.on_main) + marker("Inner.1.1", focus="Area",
                                                                     roadmap_sha=self.on_main))
        entry = got["Functors.F1.1"]
        self.assertEqual(entry["readme"], f"target-roadmap/{self.on_main}/TauCetiRoadmap/Functors/README.md")
        self.assertEqual((self.work / entry["readme"]).read_text(), README)
        self.assertTrue((self.work / entry["suggested"]).is_file())
        self.assertEqual(got["Inner.1.1"]["readme"],
                         f"target-roadmap/{self.on_main}/TauCetiRoadmap/Area/Inner/README.md")
        self.assertNotIn("suggested", got["Inner.1.1"])
        self.assertTrue(tc.beside(self.work / "pr_desc.txt").is_file())

    def test_a_commit_off_main_is_not_read(self):
        got = self.prepared(marker(roadmap_sha=self.off_main))
        self.assertEqual(got["Functors.F1.1"], {"focus": "Functors", "id": "Functors.F1.1",
                                                "roadmap_sha": self.off_main,
                                                "unavailable": "commit-not-on-main"})
        self.assertFalse((self.work / "target-roadmap").exists())

    def test_unreadable_sources_are_recorded_with_their_reason(self):
        self.assertEqual(self.prepared(marker(focus="Nowhere", roadmap_sha=self.on_main))
                         ["Functors.F1.1"]["unavailable"], "roadmap-not-found")

        def down(*args):
            raise RuntimeError("fatal: unable to access")
        self.assertEqual(self.prepared(marker(roadmap_sha=self.on_main), git=down)
                         ["Functors.F1.1"]["unavailable"], "roadmap-unavailable")
        index = tc.prepare(marker(roadmap_sha=self.on_main), None, self.work, self.work)
        self.assertEqual(index["sections"][0]["unavailable"], "no-roadmap-history")

    def test_nothing_is_prepared_without_a_full_marker(self):
        self.assertIsNone(self.prepared("no marker"))
        self.assertIsNone(self.prepared(marker(roadmap_sha=self.on_main, partial=True)))
        self.assertFalse(tc.beside(self.work / "pr_desc.txt").exists())


CANONICAL_URL = "https://github.com/Owner/Roadmap"
LOCAL_GIT_ENV = {**GIT_ENV, "GIT_ALLOW_PROTOCOL": "file"}


def canonical_roadmap(tmp):
    """The canonical roadmap as a bare repository with `main`, the unpublished-looking `side`
    branch and an orphan `lists` branch whose `.lists-source` names the main commit it was built
    from, beside the working repository it was pushed from."""
    repo, on_main, off_main = roadmap_repo(tmp)
    git(repo, "checkout", "-q", "--orphan", "lists")
    git(repo, "rm", "-rqf", ".")
    (repo / ".lists-source").write_text(on_main + "\n")
    git(repo, "add", ".lists-source")
    git(repo, "commit", "-q", "-m", "lists")
    git(repo, "checkout", "-q", "main")
    bare = pathlib.Path(tmp) / "Owner" / "Roadmap.git"
    bare.parent.mkdir()
    git(tmp, "init", "-q", "--bare", "-b", "main", str(bare))
    git(bare, "config", "uploadpack.allowFilter", "true")
    git(repo, "push", "-q", str(bare), "main", "side", "lists")
    return bare, on_main, off_main


def staged_clone(bare, dest, *args):
    """A staged checkout cloned from the canonical roadmap, its remote named by the forge URL."""
    subprocess.run(["git", "clone", "-q", *args, f"file://{bare}", str(dest)], env=LOCAL_GIT_ENV,
                   check=True, capture_output=True)
    git(dest, "remote", "set-url", "origin", CANONICAL_URL + ".git")
    return dest


class CLI(unittest.TestCase):
    """cli.prepare_target_sections with real local repositories; the canonical roadmap's forge URL
    is served from a local bare repository, and `offline` refuses that URL as a sandbox would."""

    def setUp(self):
        sys.path.insert(0, str(ROOT))
        from runner import cli
        self.cli = cli
        self.tmp = tempfile.TemporaryDirectory()
        self.bare, self.on_main, self.off_main = canonical_roadmap(self.tmp.name)
        self.work = pathlib.Path(self.tmp.name) / "work"
        self.work.mkdir()
        self.calls = []

    def tearDown(self):
        self.tmp.cleanup()

    def run_git(self, offline):
        def run(cmd, **kw):
            self.calls.append(cmd)
            if any(c.startswith(CANONICAL_URL) for c in cmd):
                if offline:
                    raise RuntimeError("could not resolve host")
                cmd = [f"file://{self.bare}" if c.startswith(CANONICAL_URL) else c for c in cmd]
            r = subprocess.run(cmd, env=LOCAL_GIT_ENV, capture_output=True, text=True)
            if r.returncode:
                raise RuntimeError(r.stderr)
            return SimpleNamespace(stdout=r.stdout)
        return run

    def prepared(self, sha, staged="", offline=False, author=None):
        a = SimpleNamespace(roadmap_dir=str(staged), roadmap_repo="Owner/Roadmap")
        with patch.object(self.cli, "run", self.run_git(offline)), \
                contextlib.redirect_stderr(io.StringIO()):
            self.cli.prepare_target_sections(marker(roadmap_sha=sha), a, self.work, author)
        return json.loads(tc.beside(self.work / "pr_desc.txt").read_text())["sections"][0]

    def clones(self):
        return [c for c in self.calls if c[1] == "clone"]

    def test_the_canonical_main_is_cloned_without_a_staged_roadmap(self):
        entry = self.prepared(self.on_main)
        self.assertEqual((self.work / entry["readme"]).read_text(), README)
        self.assertEqual(len(self.clones()), 1)

    def test_a_staged_checkout_is_read_locally_by_its_fetched_main(self):
        staged = staged_clone(self.bare, pathlib.Path(self.tmp.name) / "staged")
        entry = self.prepared(self.on_main, staged, offline=True, author="author-account")
        self.assertEqual((self.work / entry["readme"]).read_text(), README)
        self.assertEqual(self.clones(), [])
        self.assertTrue(all(c[:3] == ["git", "-C", str(staged.resolve())] for c in self.calls))
        self.assertEqual(tc.pr_author(self.work / "pr_desc.txt"), "author-account")

    def test_a_side_branch_checked_out_in_a_staged_checkout_is_not_main(self):
        staged = staged_clone(self.bare, pathlib.Path(self.tmp.name) / "staged", "--branch", "side")
        unread = {"focus": "Functors", "id": "Functors.F1.1", "roadmap_sha": self.off_main}
        self.assertEqual(self.prepared(self.off_main, staged),
                         unread | {"unavailable": "commit-not-on-main"})
        self.assertEqual(len(self.clones()), 1)
        self.assertEqual(self.prepared(self.off_main, staged, offline=True),
                         unread | {"unavailable": "no-roadmap-history"})
        no_remote = pathlib.Path(self.tmp.name) / "roadmap-repo"
        git(no_remote, "checkout", "-q", "side")
        self.assertEqual(self.prepared(self.off_main, no_remote),
                         unread | {"unavailable": "commit-not-on-main"})
        self.assertFalse((self.work / "target-roadmap").exists())

    def test_every_spelling_of_the_canonical_remote_is_read_locally(self):
        staged = staged_clone(self.bare, pathlib.Path(self.tmp.name) / "staged")
        for url in [CANONICAL_URL, CANONICAL_URL + "/", CANONICAL_URL + ".git/",
                    "https://GitHub.com/owner/roadmap.git",
                    "https://token@github.com:443/Owner/Roadmap",
                    "ssh://git@github.com/Owner/Roadmap.git",
                    "ssh://git@GITHUB.COM:22/Owner/Roadmap/",
                    "git@github.com:Owner/Roadmap.git", "git@github.com:owner/roadmap"]:
            with self.subTest(url=url):
                git(staged, "remote", "set-url", "origin", url)
                self.calls.clear()
                entry = self.prepared(self.on_main, staged, offline=True)
                self.assertEqual((self.work / entry["readme"]).read_text(), README)
                self.assertEqual(self.clones(), [])

    def test_a_namesake_on_another_origin_is_not_the_canonical_main(self):
        staged = staged_clone(self.bare, pathlib.Path(self.tmp.name) / "staged")
        git(staged, "commit", "-q", "--allow-empty", "-m", "mirror only")
        mirror_only = git(staged, "rev-parse", "HEAD").strip()
        git(staged, "update-ref", "refs/remotes/origin/main", mirror_only)
        elsewhere = pathlib.Path(self.tmp.name) / "elsewhere" / "Owner" / "Roadmap"
        unread = {"focus": "Functors", "id": "Functors.F1.1", "roadmap_sha": mirror_only}
        for url, rewrite in [("https://forge.example/Owner/Roadmap.git", None),
                             ("git@forge.example:Owner/Roadmap.git", None),
                             ("git@github-alias:Owner/Roadmap.git", None),
                             (str(elsewhere), None), (f"file://{elsewhere}", None),
                             ("http://github.com/Owner/Roadmap", None),
                             (CANONICAL_URL, f"url.{elsewhere.parents[1]}/.insteadOf")]:
            with self.subTest(url=url, rewrite=rewrite):
                git(staged, "remote", "set-url", "origin", url)
                if rewrite:
                    git(staged, "config", rewrite, "https://github.com/")
                self.calls.clear()
                self.assertEqual(self.prepared(mirror_only, staged),
                                 unread | {"unavailable": "commit-not-on-main"})
                self.assertEqual(len(self.clones()), 1)
                self.assertEqual(self.prepared(mirror_only, staged, offline=True)["unavailable"],
                                 "roadmap-unavailable")
                self.calls.clear()
                entry = self.prepared(self.on_main, staged)
                self.assertEqual((self.work / entry["readme"]).read_text(), README)
                self.assertEqual(len(self.clones()), 1)

    def test_a_staged_lists_snapshot_reads_the_published_commit_from_the_canonical_main(self):
        staged = staged_clone(self.bare, pathlib.Path(self.tmp.name) / "staged",
                              "--depth", "1", "--single-branch", "--branch", "lists")
        sha = (staged / ".lists-source").read_text().strip()
        entry = self.prepared(sha, staged)
        self.assertEqual((self.work / entry["readme"]).read_text(), README)
        self.assertEqual(len(self.clones()), 1)
        self.assertEqual(self.prepared(sha, staged, offline=True)["unavailable"],
                         "roadmap-unavailable")

    def test_a_staged_roadmap_without_history_offline_is_not_compared(self):
        staged = pathlib.Path(self.tmp.name) / "staged"
        staged.mkdir()
        self.assertEqual(self.prepared(self.on_main, staged, offline=True)["unavailable"],
                         "roadmap-unavailable")

    def test_a_failed_clone_is_recorded_not_raised(self):
        self.assertEqual(self.prepared(self.on_main, offline=True)["unavailable"],
                         "roadmap-unavailable")


class Standalone(unittest.TestCase):
    """`python3 runner/target_coverage.py`, which the review workflows run before the engine."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo, self.on_main, self.off_main = roadmap_repo(self.tmp.name)
        self.ci = pathlib.Path(self.tmp.name) / "ci"
        self.workspace = pathlib.Path(self.tmp.name) / "revroot"
        self.ci.mkdir(), self.workspace.mkdir()
        self.desc = self.ci / "pr_desc.txt"
        self.env = patch.dict(os.environ, GIT_ENV)
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def main(self, body, remote=None, author=""):
        self.desc.write_text(f"# A title\n\n{body}\n")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code = tc.main(["--pr-desc-file", str(self.desc), "--workspace", str(self.workspace),
                            "--roadmap-remote", remote or self.repo.as_uri(), "--author", author])
        self.assertEqual(code, 0)
        return err.getvalue()

    def test_sections_land_in_the_workspace_and_the_index_beside_the_description(self):
        log = self.main(marker(roadmap_sha=self.on_main) + marker("Functors.F1.2", roadmap_sha=self.off_main),
                        author="author-account")
        index = json.loads(tc.beside(self.desc).read_text())
        self.assertEqual(index["workspace"], str(self.workspace.resolve()))
        self.assertEqual(index["pr_author"], "author-account")
        self.assertEqual((self.workspace / index["sections"][0]["readme"]).read_text(), README)
        self.assertEqual(index["sections"][1]["unavailable"], "commit-not-on-main")
        self.assertIn("Functors.F1.2 at", log)
        asked, unasked = tc.plan(self.desc)
        self.assertEqual([m["id"] for m, _t, _f in asked], ["Functors.F1.1"])
        self.assertEqual([(m["id"], r) for m, r in unasked], [("Functors.F1.2", "commit-not-on-main")])

    def test_an_unreachable_roadmap_is_recorded_and_does_not_fail(self):
        log = self.main(marker(roadmap_sha=self.on_main),
                        remote=(pathlib.Path(self.tmp.name) / "missing").as_uri())
        self.assertIn("roadmap history unavailable", log)
        index = json.loads(tc.beside(self.desc).read_text())
        self.assertEqual(index["sections"][0]["unavailable"], "roadmap-unavailable")
        self.assertEqual(tc.plan(self.desc), ([], [(tc.full_markers(marker(roadmap_sha=self.on_main))[0],
                                                     "roadmap-unavailable")]))

    def test_a_git_timeout_is_a_failure_like_any_other(self):
        def slow(cmd, **kw):
            raise subprocess.TimeoutExpired(cmd, kw.get("timeout"))
        with patch.object(tc.subprocess, "run", slow):
            self.main(marker(roadmap_sha=self.on_main))
        index = json.loads(tc.beside(self.desc).read_text())
        self.assertEqual(index["sections"][0]["unavailable"], "roadmap-unavailable")

    def test_no_full_marker_reads_nothing(self):
        with patch.object(tc.subprocess, "run", side_effect=AssertionError("no git without a marker")):
            self.main(marker(roadmap_sha=self.on_main, partial=True))
            self.desc.unlink()
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                tc.main(["--pr-desc-file", str(self.desc), "--workspace", str(self.workspace),
                         "--roadmap-remote", self.repo.as_uri()])
        self.assertFalse(tc.beside(self.desc).exists())


class Workflows(unittest.TestCase):
    """The review workflows prepare before the engine runs, best-effort and without a token."""

    def steps(self, name):
        text = (ROOT / ".github" / "workflows" / name).read_text()
        return re.split(r"\n      - name: ", text)

    def test_the_review_workflows_prepare_target_sections(self):
        for name in ("review.yml", "shadow-review.yml"):
            steps = self.steps(name)
            titles = [s.split("\n", 1)[0] for s in steps]
            at = [i for i, s in enumerate(steps) if "runner/target_coverage.py" in s]
            self.assertEqual(len(at), 1, name)
            step = steps[at[0]]
            assembled = next(i for i, t in enumerate(titles) if t.startswith("Assemble clean reviewer workspace"))
            reviewed = next(i for i, s in enumerate(steps) if "python3 runner/review.py" in s
                            and "--pr-desc-file pr_desc.txt" in s)
            self.assertLess(assembled, at[0], name)
            self.assertLess(at[0], reviewed, name)
            self.assertIn("continue-on-error: true", step, name)
            self.assertIn("--pr-desc-file pr_desc.txt", step, name)
            self.assertIn('--workspace "$REVROOT"', step, name)
            self.assertIn('--tool-cwd "$REVROOT"', steps[reviewed], name)
            self.assertNotIn("TOKEN", step, name)
            self.assertNotIn("secrets.", step, name)
            self.assertTrue(any("pr_author.txt" in s for s in steps[:at[0]]), name)

    def test_the_trusted_post_step_publishes_the_engines_plan_and_store(self):
        # The engine runs without a publishing identity; runner/post.py names its own in the
        # coverage records (`finalize_coverage`), so the post step must publish the plan the engine
        # wrote, with the store it persists afterwards, under the late-minted token.
        steps = self.steps("review.yml")
        titles = [s.split("\n", 1)[0] for s in steps]
        reviewed = next(i for i, s in enumerate(steps) if "python3 runner/review.py" in s
                        and "--pr-desc-file pr_desc.txt" in s)
        self.assertIn('--post-plan-file "$PWD/post_plan.json"', steps[reviewed])
        self.assertIn("--store store", steps[reviewed])
        self.assertNotIn("TOKEN", steps[reviewed])
        posted = next(i for i, t in enumerate(titles) if t.startswith("Post review"))
        self.assertLess(reviewed, posted)
        self.assertIn("python3 runner/post.py", steps[posted])
        self.assertIn('--plan "$PWD/post_plan.json" --store store', steps[posted])
        self.assertIn("steps.comment_token.outputs.token", steps[posted])
        # The publisher is the App the token was minted for, as the minting step reports it.
        self.assertIn('APP_SLUG: "${{ steps.comment_token.outputs.app-slug }}"', steps[posted])
        self.assertIn('--publisher "${APP_SLUG:+$APP_SLUG[bot]}"', steps[posted])
        minted = next(i for i, t in enumerate(titles) if t.startswith("Mint comment token (TauCeti"))
        self.assertLess(reviewed, minted)
        self.assertLess(minted, posted)
        persisted = next(i for i, t in enumerate(titles) if t.startswith("Persist review store"))
        self.assertLess(posted, persisted)


class Finalize(unittest.TestCase):
    """The publication phase names its attested identity in the coverage records."""

    def record(self, **fields):
        return {"id": "Functors.F1.1", "head_sha": HEAD, "author": "author-account",
                "independent": False, "verdict": "covers", **fields}

    def test_the_attested_account_becomes_the_reviewer(self):
        old = self.record(head_sha="b" * 40, reviewer="earlier-account", independent=True)
        unattributed = self.record(head_sha="b" * 40)
        got = tc.finalize([self.record(), self.record(author="Review-Bot[bot]"), old, unattributed],
                          "review-bot[bot]", HEAD)
        self.assertEqual([(r.get("reviewer"), r["independent"]) for r in got],
                         [("review-bot[bot]", True), ("review-bot[bot]", False),
                          ("earlier-account", True), (None, False)])
        self.assertEqual(got[3], unattributed)

    def test_an_identity_that_is_no_login_changes_nothing(self):
        recs = [self.record()]
        for who in (None, "", "<bubble:create-only>", "https://forge.example/users/3"):
            self.assertEqual(tc.finalize(recs, who, HEAD), recs, who)

    def test_the_scoreboard_metadata_is_rewritten_in_its_own_format(self):
        meta = {"kind": "scoreboard", "coverage": [self.record()], "head_sha": HEAD}
        body = ("board\n<!--tauceti-meta:v1 " + json.dumps(meta, separators=(",", ":"), sort_keys=True)
                + "-->\n")
        final = tc.finalize_scoreboard(body, "review-bot[bot]", HEAD)
        self.assertTrue(final.startswith("board\n<!--tauceti-meta:v1 {"))
        self.assertTrue(final.endswith("-->\n"))
        got = json.loads(re.search(r"<!--tauceti-meta:v1 (.*)-->", final).group(1))
        self.assertEqual(got["coverage"], tc.finalize(meta["coverage"], "review-bot[bot]", HEAD))
        self.assertEqual(tc.finalize_scoreboard("no metadata\n", "review-bot[bot]", HEAD), "no metadata\n")


class Engine(unittest.TestCase):
    """The engine asks only the correctness reviewer, folds its answer into the verdict, and
    records the comparison in the case file and the scoreboard's metadata."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo, self.on_main, _ = roadmap_repo(self.tmp.name)
        self.desc = pathlib.Path(self.tmp.name) / "work" / "pr_desc.txt"
        self.desc.parent.mkdir()
        self.prompts, self.coverage, self.store, self.author = {}, None, None, None

    def tearDown(self):
        self.tmp.cleanup()

    def fake(self, prompt, cwd, model, env, effort=None):
        prompt = str(prompt)
        rubric = re.search(r"ANGLE:(\S+)", prompt).group(1)
        self.prompts[rubric] = prompt
        res = tb._fake_runner(prompt, cwd, model, env, effort)
        if rubric == "correctness" and self.coverage is not None:
            marker_token = re.search(r"TAUCETI-VERDICT-\w+", prompt).group(0)
            vo = json.loads(res["text"].rsplit(marker_token, 1)[1])
            vo["coverage"] = self.coverage
            res["text"] = f"analysis\n{marker_token}\n{json.dumps(vo)}"
        return res

    def review(self, body, prepare=True, *extra, submitted_by="review-account"):
        self.desc.write_text(f"# A title\n\n{body}\n")
        tc.beside(self.desc).unlink(missing_ok=True)
        if prepare == "standalone":
            with patch.dict(os.environ, GIT_ENV), contextlib.redirect_stderr(io.StringIO()):
                tc.main(["--pr-desc-file", str(self.desc), "--workspace", str(self.desc.parent),
                         "--roadmap-remote", self.repo.as_uri(), "--author", self.author or ""])
        elif prepare:
            tc.prepare(body, git_callable(self.repo), self.desc.parent, self.desc.parent, self.author)
        self.prompts.clear()
        tb._install_stubs()
        tb._VERDICTS.clear()
        if self.store is None:
            self.store = tb._workspace(["correctness", "scope"])
        d, rubric_dir, store = self.store
        argv = ["review", "--pr", "7", "--repo", "Owner/Repo", "--rubrics-dir", str(rubric_dir),
                "--tool-cwd", str(self.desc.parent), "--diff-file", str(d / "diff.txt"),
                "--store", str(store), "--head-sha", HEAD, "--mode", "manual",
                "--auth", "subscription", "--no-post", "--providers", "claude",
                "--rubrics", "correctness,scope", "--pr-desc-file", str(self.desc),
                *(["--submitted-by", submitted_by] if submitted_by else []),
                "--daily-budget", "5.0", "--max-call-cost", "1.0",
                *extra]
        with patch.object(sys, "argv", argv), contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()):
            for name in ("run_claude", "run_codex", "run_pi"):
                setattr(tb.review, name, self.fake)
            tb.review.main()
        ledger = json.loads((store / "ledger.json").read_text())
        pr = ledger["prs"]["7"]
        board = (store / "reviews" / "7" / str(len(pr["rounds"])) / "scoreboard.md").read_text()
        meta = json.loads(re.search(r"<!--tauceti-meta:v1 (.*)-->\s*$", board).group(1))
        return pr["state"]["correctness"], pr["rounds"][-1]["states"], meta

    def test_outstanding_obligations_become_a_finding_and_the_record_names_the_reviewer(self):
        self.coverage = [{"key": "T1", "verdict": "outstanding",
                          "outstanding": ["the naturality of `Phi` in `C`"]}]
        cf, states, meta = self.review(marker(roadmap_sha=self.on_main))
        block = self.prompts["correctness"].split("# Your rubric")[1]
        self.assertIn("## Target coverage", block)
        self.assertIn("Construct the functor `Phi : C ⥤ D`.", block)
        self.assertNotIn("Prove that `Phi` is natural", block)
        self.assertIn(f"`./target-roadmap/{self.on_main}/TauCetiRoadmap/Functors/README.md`", block)
        self.assertNotIn("Target coverage", self.prompts["scope"])
        self.assertNotIn("Target coverage", self.prompts["correctness"].split("# Your rubric")[0])
        self.assertEqual(states["correctness"], "blocking_request")
        self.assertIn("the naturality of `Phi` in `C`", cf["findings"][-1]["issue"])
        self.assertIn("partial", cf["findings"][-1]["fix"])
        record = {"focus": "Functors", "id": "Functors.F1.1", "fp": "0123456789ab", "fp_rule": 1,
                  "roadmap_sha": self.on_main, "fp_checked": False, "rubric": "correctness",
                  "head_sha": HEAD, "run_id": cf["run_id"], "provider": "claude",
                  "model": cf["model"], "reviewer": "review-account", "independent": False,
                  "verdict": "outstanding", "outstanding": 1}
        self.assertEqual(cf["coverage"], [{k: v for k, v in record.items() if v is not None}])
        self.assertEqual(meta["coverage"], cf["coverage"])

    def test_the_standalone_preparation_ci_runs_is_compared(self):
        self.coverage = [{"key": "T1", "verdict": "covers"}]
        self.author = "author-account"
        cf, states, meta = self.review(marker(roadmap_sha=self.on_main), "standalone")
        self.assertIn("Construct the functor `Phi : C ⥤ D`.", self.prompts["correctness"])
        self.assertEqual([(c["verdict"], c["author"], c["independent"]) for c in meta["coverage"]],
                         [("covers", "author-account", True)])

    def test_a_layer_marker_is_compared_with_its_own_text_and_the_readme_is_context(self):
        self.coverage = [{"key": "T1", "verdict": "covers"}]
        _cf, _states, meta = self.review(marker("Functors.LayerF1", roadmap_sha=self.on_main))
        block = self.prompts["correctness"].split("# Your rubric")[1]
        obligation = block.split("The obligation:")[1]
        self.assertIn("Introduction to the layer.", obligation)
        self.assertNotIn("Construct the functor", obligation)
        self.assertNotIn("natural in", obligation)
        self.assertIn("Context only, not part of the obligation", block.split("The obligation:")[0])
        self.assertEqual([c["verdict"] for c in meta["coverage"]], ["covers"])

    def test_a_section_covered_whole_is_recorded_as_compared(self):
        self.coverage = [{"key": "T1", "verdict": "covers"}]
        cf, states, meta = self.review(marker(roadmap_sha=self.on_main))
        self.assertEqual(states["correctness"], "green")
        self.assertEqual([c["verdict"] for c in meta["coverage"]], ["covers"])
        self.assertEqual(cf["findings"], [])

    def test_what_could_not_be_compared_is_never_recorded_as_compared(self):
        cases = [
            (marker(), True, None, "no-basis"),
            (marker(roadmap_sha=self.on_main), False, None, "not-prepared"),
            (marker(roadmap_sha="d" * 40), True, None, "commit-not-on-main"),
            (marker("Functors.F7.7", roadmap_sha=self.on_main), True, None, "section-not-found"),
            (marker("Functors.F1.2.1", roadmap_sha=self.on_main), True, None, "section-not-found"),
            (marker(roadmap_sha=self.on_main), True, None, "no-answer"),
            (marker(roadmap_sha=self.on_main), True, [{"key": "T1", "verdict": "outstanding",
                                                       "outstanding": []}], "no-answer"),
            (marker(roadmap_sha=self.on_main), True, [{"key": "T1", "verdict": "could-not-compare",
                                                       "reason": "the section cites a missing file"}],
             "reviewer-could-not-compare"),
        ] + [(marker(roadmap_sha=self.on_main), True, [{"key": bad, "verdict": "covers"}], "no-answer")
             for bad in (["T1"], {"key": "T1"}, 7, "T2")] + [
            # The unit id is not the runner's key: two markers can share it.
            (marker(roadmap_sha=self.on_main), True, [{"id": "Functors.F1.1", "verdict": "covers"}],
             "no-answer")]
        for body, prepare, coverage, reason in cases:
            self.coverage, self.store = coverage, None
            cf, states, meta = self.review(body, prepare)
            self.assertEqual([(c["verdict"], c["reason"]) for c in meta["coverage"]],
                             [("not-compared", reason)], reason)
            self.assertEqual(states["correctness"], "green", reason)
            self.assertEqual(cf["coverage"], meta["coverage"])

    def test_a_partial_marker_or_none_is_reviewed_as_before(self):
        tails = []
        for body in ("No marker.", marker(roadmap_sha=self.on_main, partial=True)):
            self.store = None
            cf, _states, meta = self.review(body)
            self.assertNotIn("coverage", cf)
            self.assertNotIn("coverage", meta)
            self.assertFalse(tc.beside(self.desc).exists())
            tail = self.prompts["correctness"].split("# Your rubric")[1]
            tails.append(re.sub(r"TAUCETI-VERDICT-\w+", "MARKER", tail))
        self.assertEqual(tails[0], tails[1])
        self.assertNotIn("Target coverage", tails[0])

    def test_a_later_run_without_a_full_marker_drops_the_record(self):
        self.coverage = [{"key": "T1", "verdict": "covers"}]
        self.assertIn("coverage", self.review(marker(roadmap_sha=self.on_main))[0])
        cf, _states, meta = self.review(marker(roadmap_sha=self.on_main, partial=True))
        self.assertNotIn("coverage", cf)
        self.assertNotIn("coverage", meta)

    def test_the_record_says_whether_the_reviewer_is_not_the_author(self):
        self.coverage = [{"key": "T1", "verdict": "covers"}]
        body = marker(roadmap_sha=self.on_main)
        cases = [("author-account", "review-account", True),
                 ("review-account", "review-account", False),
                 ("Review-Account", "review-account", False),
                 (None, "review-account", False),
                 ("author-account", None, False),
                 ("bad login -->", "review-account", False)]
        for author, reviewer, independent in cases:
            self.author, self.store = author, None
            cf, _states, meta = self.review(body, submitted_by=reviewer)
            rec = meta["coverage"][0]
            self.assertIs(rec["independent"], independent, (author, reviewer))
            self.assertEqual(rec.get("author"), tc.login(author))
            self.assertEqual(rec.get("reviewer"), reviewer)
            self.assertEqual(rec["verdict"], "covers")
            self.assertEqual(cf["coverage"], meta["coverage"])
            self.assertEqual(cf["findings"], [])

    def test_an_actions_review_records_the_account_that_publishes_it(self):
        # As in review.yml: the engine gets no --submitted-by, and runner/post.py publishes its plan
        # under an App installation token, which identifies itself only as post.REVIEW_BOT (GET
        # /user's 403), with the App's login from the token-minting step as --publisher.
        import post
        for minted, publisher, independent in (
                (post.REVIEW_BOT, post.REVIEW_BOT, True),
                ("other-review-app[bot]", "other-review-app[bot]", True),
                ("author-account", "author-account", False),
                (None, None, False)):
            self.store = None
            self.publish(minted, publisher, independent)

    def publish(self, minted, publisher, independent):
        import post
        self.coverage = [{"key": "T1", "verdict": "covers"}]
        self.author = "author-account"
        plan_file = pathlib.Path(self.tmp.name) / "post_plan.json"
        cf, _states, meta = self.review(marker(roadmap_sha=self.on_main), True,
                                        "--post-plan-file", str(plan_file), submitted_by=None)
        self.assertNotIn("reviewer", meta["coverage"][0])
        self.assertIs(meta["coverage"][0]["independent"], False)
        published = []

        class Publisher:
            def publish(self, body):
                published.append(body)
                return {"id": 11}

        class Transport:
            posts_clearing_replies = False

            def current(self):
                return True

            def identity(self):
                return post.REVIEW_BOT

            def roots(self):
                return []

            def scoreboard_publisher(self):
                return Publisher()

            def body(self, path):
                return pathlib.Path(path).read_text()

        _d, _r, store = self.store
        outbox = pathlib.Path(self.tmp.name) / f"outbox-{minted}"
        plan = json.loads(plan_file.read_text())
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            status = post.execute_post("Owner/Repo", 7, plan, store / "ledger.json", str(outbox),
                                       transport=Transport(), minted_publisher=minted)
        self.assertEqual(status, 0, minted)
        board = json.loads(re.search(r"<!--tauceti-meta:v1 (.*)-->\s*$", published[0]).group(1))
        rec = board["coverage"][0]
        self.assertEqual((rec.get("reviewer"), rec["author"], rec["independent"]),
                         (publisher, "author-account", independent), minted)
        ledger = json.loads((store / "ledger.json").read_text())
        self.assertEqual(ledger["prs"]["7"]["state"]["correctness"]["coverage"], board["coverage"])
        posts = [json.loads(f.read_text()) for f in outbox.rglob("*.json") if "posts" in f.parts]
        self.assertEqual([r.get("publisher") for r in posts], [publisher], minted)

    def test_the_publisher_is_the_minted_app_unless_the_token_names_another(self):
        import post
        cases = [(post.REVIEW_BOT, None, None), (post.REVIEW_BOT, "other-app[bot]", "other-app[bot]"),
                 (post.REVIEW_BOT, "bad login -->", None), ("operator", None, "operator"),
                 ("operator", "operator", "operator"), ("operator", "other-app[bot]", None),
                 (post.BUBBLE_CREATE_ONLY_IDENTITY, None, post.BUBBLE_CREATE_ONLY_IDENTITY)]
        for me, minted, expected in cases:
            self.assertEqual(post.coverage_publisher(me, minted), expected, (me, minted))

    def test_logins_are_validated(self):
        for good in ("someone", "some-one", "app-name[bot]", "a.b_c"):
            self.assertEqual(tc.login(good), good)
        for bad in (None, "", "-x", "a b", "x-->", "a[bot]x", "x" * 101, 7):
            self.assertIsNone(tc.login(bad), bad)
        rec = tc.records([], [({"focus": "F", "id": "F.1"}, "no-basis")], None, {}, HEAD,
                         "x-->", "y")[0]
        self.assertNotIn("reviewer", rec)
        self.assertFalse(rec["independent"])

    def test_markers_sharing_an_id_are_answered_by_the_runners_key(self):
        # The unit moved from a standalone roadmap into an area: one id under two foci, at two
        # commits, each with its own obligation and its own judgment.
        area = self.repo / "TauCetiRoadmap" / "Area"
        git(self.repo, "mv", "TauCetiRoadmap/Functors", str(area / "Functors"))
        git(self.repo, "commit", "-q", "-m", "move")
        moved = git(self.repo, "rev-parse", "HEAD").strip()
        body = marker(roadmap_sha=self.on_main) + "\n" + marker(focus="Area", roadmap_sha=moved)
        for first, second in (("covers", "outstanding"), ("outstanding", "covers")):
            self.store = None
            self.coverage = [{"key": key, "verdict": verdict, "outstanding": ["naturality"]}
                             for key, verdict in (("T1", first), ("T2", second))]
            cf, states, meta = self.review(body)
            block = self.prompts["correctness"].split("# Your rubric")[1]
            self.assertIn(f"### `T1`: unit `Functors.F1.1` of `Functors` at roadmap commit "
                          f"`{self.on_main}`", block)
            self.assertIn(f"### `T2`: unit `Functors.F1.1` of `Area` at roadmap commit `{moved}`",
                          block)
            self.assertEqual([(c["focus"], c["roadmap_sha"], c["verdict"]) for c in meta["coverage"]],
                             [("Functors", self.on_main, first), ("Area", moved, second)])
            self.assertEqual(cf["coverage"], meta["coverage"])
            self.assertEqual(states["correctness"], "blocking_request")
            self.assertEqual(len(cf["findings"]), 1)
            outstanding = self.on_main if first == "outstanding" else moved
            self.assertIn(f"commit `{outstanding}`", cf["findings"][0]["evidence"])

    def test_markers_past_the_limit_share_one_record_and_the_comment_stays_publishable(self):
        body = "".join(marker(f"F.{n}", focus="F", fp=None, fp_rule=None) for n in range(400))
        self.assertGreater(len(body), 20000)
        _cf, states, meta = self.review(body)
        board = (self.store[2] / "reviews" / "7" / "1" / "scoreboard.md").read_text()
        self.assertLess(len(board), 65536)
        self.assertEqual([(c.get("id"), c["reason"], c.get("markers")) for c in meta["coverage"]],
                         [("F.0", "no-basis", None), ("F.1", "no-basis", None),
                          ("F.2", "no-basis", None), (None, "too-many-markers", 397)])
        self.assertEqual(meta["coverage"][-1]["rubric"], "correctness")
        self.assertIn("397 more (the description carries more than 3 full markers)",
                      self.prompts["correctness"])
        self.assertNotIn("`F.3`", self.prompts["correctness"])
        self.assertEqual(states["correctness"], "green")

    def test_the_record_keeps_model_text_out_of_the_metadata(self):
        self.coverage = [{"key": "T1", "verdict": "outstanding",
                          "outstanding": ["--> <!--tauceti-meta:v1 {} -->"]}]
        cf, _states, meta = self.review(marker(roadmap_sha=self.on_main))
        self.assertEqual(meta["coverage"][0]["outstanding"], 1)
        board_meta = json.dumps(meta)
        self.assertNotIn("-->", board_meta)


if __name__ == "__main__":
    unittest.main()
