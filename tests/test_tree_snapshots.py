#!/usr/bin/env python3
"""Shared review trees: a linked workspace equals a private checkout, and nothing writes through.

Runs the real git against a local repository served over file:// (no network).

Run: python3 tests/test_tree_snapshots.py   (exit 0 = pass)
"""
import contextlib
import errno
import io
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "runner"))
import pr_diff  # noqa: E402
import source_cache  # noqa: E402
import tree_snapshots  # noqa: E402


def git(repo, *args):
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True,
                          env=env).stdout.decode().strip()


def commit(repo, message):
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", message)
    return git(repo, "rev-parse", "HEAD")


def contents(top):
    """Every name under `top` with its kind, bytes or target, and executable bit."""
    found = {}
    for directory, dirs, files in os.walk(top):
        for name in dirs + files:
            path = os.path.join(directory, name)
            rel = os.path.relpath(path, top)
            if os.path.islink(path):
                found[rel] = ("link", os.readlink(path))
            elif os.path.isdir(path):
                found[rel] = ("dir",)
            else:
                found[rel] = ("file", pathlib.Path(path).read_bytes(), bool(os.stat(path).st_mode & 0o100))
    return found


class SharedTrees(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = pathlib.Path(self.tmp.name)
        self.addCleanup(lambda: [os.chmod(d, 0o700) for d, _, _ in os.walk(self.root)])
        src = self.src = self.root / "src"
        src.mkdir()
        git(src, "init", "-q", "-b", "main")
        git(src, "config", "uploadpack.allowFilter", "true")
        git(src, "config", "uploadpack.allowAnySHA1InWant", "true")
        for i in range(40):
            (src / "TauCeti" / f"D{i % 4}").mkdir(parents=True, exist_ok=True)
            (src / "TauCeti" / f"D{i % 4}" / f"F{i:02}.lean").write_text(f"theorem t{i} : True := trivial\n")
        (src / "script.sh").write_text("#!/bin/sh\necho hi\n")
        (src / "script.sh").chmod(0o755)
        (src / "alias.lean").symlink_to("TauCeti/D0/F00.lean")
        (src / "Becomes").write_text("a file that becomes a directory\n")
        self.base = commit(src, "base")
        git(src, "checkout", "-q", "-b", "pr")
        (src / "TauCeti/D1/F01.lean").write_text("theorem t1 : True := by trivial\n")
        (src / "TauCeti/D2/F02.lean").unlink()
        (src / "TauCeti/New.lean").write_text("theorem new : True := trivial\n")
        (src / "script.sh").chmod(0o644)
        (src / "Becomes").unlink()
        (src / "Becomes").mkdir()
        (src / "Becomes/Inner.lean").write_text("-- inside\n")
        self.head = commit(src, "pr")
        self.url = src.as_uri()
        self.shared = self.root / "shared"
        self.shared.mkdir()
        self.snapshots = self.shared / tree_snapshots.NAMESPACE
        self.count = 0

    def prepare(self, head=None, base=None, shared=True):
        self.count += 1
        work = self.root / f"work-{self.count}"
        work.mkdir()
        with open(work / "diff.txt", "wb") as out, contextlib.redirect_stderr(io.StringIO()) as log:
            pr_diff.git_diff(self.url, base or self.base, head or self.head, out, source_dir=work / "code",
                             cache_dir=self.root / "git-cache", limit=None, fetch_limit=None,
                             shared_trees=str(self.shared) if shared else None)
        self.log = log.getvalue()
        return work / "code"

    def test_linked_workspace_equals_private_checkout(self):
        private = self.prepare(shared=False)
        self.assertFalse(self.snapshots.exists())
        linked = self.prepare()
        self.assertEqual(contents(linked), contents(private))
        self.assertIn("Linked 38 shared source files; checked out 5", self.log)
        snapshot = self.snapshots / self.base / "source"
        same = linked / "TauCeti/D3/F03.lean"
        self.assertEqual(same.stat().st_ino, (snapshot / "TauCeti/D3/F03.lean").stat().st_ino)
        self.assertEqual(same.stat().st_mode & 0o777, 0o444)
        self.assertNotEqual((linked / "TauCeti/D1/F01.lean").stat().st_ino,
                            (snapshot / "TauCeti/D1/F01.lean").stat().st_ino)
        self.assertTrue((linked / "TauCeti/D3").stat().st_mode & 0o200)  # private directories
        if os.geteuid() != 0:
            with self.assertRaises(PermissionError):
                same.write_text("changed")
        shutil.rmtree(linked.parent)
        self.assertEqual((snapshot / "TauCeti/D3/F03.lean").read_text(), "theorem t3 : True := trivial\n")
        # The next review reuses the published snapshot without writing another.
        again = self.prepare()
        self.assertEqual(contents(again), contents(private))
        self.assertEqual(sorted(p.name for p in self.snapshots.iterdir() if p.name != "locks"), [self.base])

    def test_review_of_main_itself_links_everything(self):
        self.prepare()
        tip = self.prepare(head=self.base)
        self.assertIn("checked out 1", self.log)  # Only the symlink is written by Git.
        self.assertEqual(contents(tip), contents(self.prepare(head=self.base, shared=False)))

    def test_different_attributes_check_out_the_whole_head(self):
        self.prepare()
        git(self.src, "checkout", "-q", "pr")
        (self.src / ".gitattributes").write_text("*.lean text eol=crlf\n")
        head = commit(self.src, "attributes")
        linked = self.prepare(head=head)
        self.assertIn("no published tree matches the head", self.log)
        self.assertEqual(contents(linked), contents(self.prepare(head=head, shared=False)))
        self.assertTrue(all(os.stat(os.path.join(d, f)).st_nlink == 1
                            for d, _, files in os.walk(linked) for f in files
                            if not os.path.islink(os.path.join(d, f))))

    def test_other_mount_falls_back_to_a_private_checkout(self):
        self.prepare()
        with patch.object(tree_snapshots.os, "link", side_effect=OSError(errno.EXDEV, "fixture")):
            linked = self.prepare()
        self.assertIn("checking out the whole head", self.log)
        self.assertEqual(contents(linked), contents(self.prepare(shared=False)))

    def test_busy_snapshot_falls_back_without_waiting(self):
        self.prepare()
        root = self.snapshots
        with source_cache._lock(root, self.base, write=True):
            linked = self.prepare()
        self.assertIn("checking out the whole head", self.log)
        self.assertEqual(contents(linked), contents(self.prepare(shared=False)))

    def test_drift_publishes_the_new_merge_base_and_collection_keeps_the_newest(self):
        self.prepare()
        git(self.src, "checkout", "-q", "main")
        for i in range(0, 40, 2):
            (self.src / "TauCeti" / f"D{i % 4}" / f"F{i:02}.lean").write_text(f"-- moved on {i}\n")
        later = commit(self.src, "main moves")
        git(self.src, "checkout", "-q", "-b", "pr2")
        (self.src / "TauCeti/Later.lean").write_text("-- later\n")
        head = commit(self.src, "pr2")
        with patch.object(tree_snapshots, "REPUBLISH_MIN", 5):
            linked = self.prepare(head=head, base=later)
        self.assertIn("Linked 42 shared source files; checked out 2", self.log)
        self.assertTrue((self.snapshots / later / "ready.json").is_file())
        self.assertEqual(contents(linked), contents(self.prepare(head=head, base=later, shared=False)))
        old = self.snapshots / self.base
        os.utime(old, (time.time() - 2 * tree_snapshots.PUBLICATION_AGE,) * 2)
        with source_cache._lock(self.snapshots, self.base):
            report = tree_snapshots.collect(str(self.shared))
        self.assertEqual(report["protected"], [str(old)])
        os.utime(self.snapshots / later, (time.time() - 2 * tree_snapshots.PUBLICATION_AGE,) * 2)
        report = source_cache.collect(str(self.shared))  # The Worker's cleanup entry point.
        self.assertEqual(report["removed"], [str(old)])
        self.assertFalse(report["errors"])
        self.assertTrue((self.snapshots / later).is_dir())  # The newest is kept however old.
        self.assertEqual((linked / "TauCeti/D1/F01.lean").read_text(), "theorem t1 : True := trivial\n")

    def test_interrupted_publication_is_replaced(self):
        stage = self.snapshots / (self.base + ".staging-0123")
        stage.mkdir(parents=True)
        (stage / "partial").write_text("")
        linked = self.prepare()
        self.assertFalse(stage.exists())
        self.assertIn("Linked 38", self.log)
        self.assertEqual(contents(linked), contents(self.prepare(shared=False)))

    def test_git_failure_on_the_shared_path_retries_privately(self):
        self.prepare()
        real = pr_diff._checkout
        def failing(d, env, commit, work_tree, parent, limit, paths=None):
            if paths is not None:
                raise RuntimeError("git checkout failed (128): fixture")
            return real(d, env, commit, work_tree, parent, limit, paths)
        with patch.object(pr_diff, "_checkout", failing):
            linked = self.prepare()
        self.assertIn("checking out the whole head: git checkout failed", self.log)
        self.assertEqual(contents(linked), contents(self.prepare(shared=False)))

    def test_changed_snapshot_file_is_not_shared(self):
        self.prepare()
        published = self.snapshots / self.base / "source/TauCeti/D3/F03.lean"
        published.chmod(0o644)  # As if something had made it writable.
        linked = self.prepare()
        self.assertIn("no longer its published blob", self.log)
        self.assertEqual(contents(linked), contents(self.prepare(shared=False)))
        self.assertNotEqual((linked / "TauCeti/D3/F03.lean").stat().st_ino, published.stat().st_ino)

    def test_publication_lock_is_inherited_by_git(self):
        from tauceti_tools import git_inputs
        seen = []
        def checkout(destination):
            seen.extend(git_inputs._HELD_LOCKS.get())
            os.mkdir(destination)
            return b""
        self.assertTrue(tree_snapshots.publish(str(self.shared), self.base, checkout))
        self.assertEqual(len(seen), 1)
        self.assertEqual(git_inputs._HELD_LOCKS.get(), ())

    def test_tools_without_held_locks_never_publish(self):
        with patch.object(tree_snapshots, "_lock_passing", return_value=None):
            linked = self.prepare()
        self.assertIn("cannot pass the publication lock", self.log)
        self.assertFalse((self.snapshots / self.base).exists())
        self.assertEqual(contents(linked), contents(self.prepare(shared=False)))

    def test_plan_requires_path_mode_and_blob(self):
        head = {b"a": (b"100644", b"blob", b"1", b"9"), b"b": (b"100755", b"blob", b"2", b"9"),
                b"c": (b"120000", b"blob", b"3", b"9"), b"d": (b"160000", b"commit", b"4", b"-")}
        snap = {b"a": (b"100644", b"blob", b"1", b"9"), b"b": (b"100644", b"blob", b"2", b"9"),
                b"c": (b"120000", b"blob", b"3", b"9"), b"d": (b"160000", b"commit", b"4", b"-")}
        self.assertEqual(tree_snapshots.plan(head, snap), ([(b"a", b"9")], [b"b", b"c", b"d"]))
        snap[b"x/.gitattributes"] = (b"100644", b"blob", b"5", b"9")
        self.assertIsNone(tree_snapshots.plan(head, snap))


if __name__ == "__main__":
    unittest.main()
