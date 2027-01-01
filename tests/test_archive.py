#!/usr/bin/env python3
"""Archive sync: commits built with Git plumbing keep every guarantee of the old checkout sync.

Runs the real git against a local bare repository (no network).

Run: python3 tests/test_archive.py   (exit 0 = pass)
"""
import contextlib
import io
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "runner"))
import archive  # noqa: E402

ENV = {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
       "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
       "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}


def git(repo, *args, **kw):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True,
                          text=True, **kw).stdout.strip()


class Sync(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = pathlib.Path(tmp.name)
        env = patch.dict(os.environ, ENV)
        env.start()
        self.addCleanup(env.stop)
        self.remote = self.root / "remote.git"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(self.remote)], check=True)
        self.seed = self.root / "seed"
        subprocess.run(["git", "clone", "-q", str(self.remote), str(self.seed)], check=True,
                       capture_output=True)
        git(self.seed, "checkout", "-q", "-b", "main")
        self.upstream({"records/rounds/1/a.json": '{"round_id": "a"}\n', "README.md": "data\n"})
        self.outbox = self.root / "store" / "outbox"
        self.data = self.root / "data"

    def upstream(self, files):
        """Another writer pushes these files to the remote's main."""
        git(self.seed, "fetch", "-q", "origin")
        if git(self.seed, "ls-remote", str(self.remote), "main"):
            git(self.seed, "reset", "-q", "--hard", "origin/main")
        for rel, text in files.items():
            path = self.seed / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        git(self.seed, "add", "-A")
        git(self.seed, "commit", "-q", "-m", "upstream")
        git(self.seed, "push", "-q", "origin", "HEAD:main")

    def put(self, rel, text):
        path = self.outbox / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(text, bytes):
            path.write_bytes(text)
        else:
            path.write_text(text)

    def remote_file(self, rel):
        return subprocess.run(["git", "-C", str(self.remote), "show", f"main:{rel}"],
                              capture_output=True).stdout

    def sync(self):
        with contextlib.redirect_stderr(io.StringIO()) as err:
            landed = archive.sync(self.outbox, self.data, remote=str(self.remote))
        self.stderr = err.getvalue()
        return landed

    def test_a_new_clone_has_no_working_tree_and_lands_new_records(self):
        self.put("records/runs/1/r1.json", '{"run_id": "r1"}\n')
        blob = b"\x1f\x8b binary blob"
        self.put("blobs/ab/abc.gz", blob)
        self.assertEqual(self.sync(), 2)
        self.assertEqual(sorted(p.name for p in self.data.iterdir()), [".git"])
        self.assertFalse((self.data / ".git" / "index").exists())
        self.assertEqual(self.remote_file("records/runs/1/r1.json"), b'{"run_id": "r1"}\n')
        self.assertEqual(self.remote_file("blobs/ab/abc.gz"), blob)
        self.assertEqual(self.remote_file("README.md"), b"data\n")  # upstream kept
        self.assertFalse(any(p.is_file() for p in self.outbox.rglob("*")))  # drained
        # The worker's attribution reads a clone only while HEAD matches what was fetched or pushed.
        head = git(self.data, "rev-parse", "HEAD")
        self.assertEqual(head, git(self.remote, "rev-parse", "main"))
        self.assertEqual(head, git(self.data, "rev-parse", "refs/remotes/origin/main"))
        self.assertEqual(git(self.data, "symbolic-ref", "HEAD"), "refs/heads/main")
        self.assertEqual(git(self.data, "ls-files"), "")  # nothing staged in the real index
        leftovers = [p.name for p in (self.data / ".git").iterdir() if p.name.startswith("archive-")]
        self.assertEqual(leftovers, [])

    def test_write_if_absent_commits_nothing_already_upstream(self):
        self.put("records/rounds/1/a.json", '{"round_id": "a"}\n')
        before = git(self.remote, "rev-parse", "main")
        self.assertEqual(self.sync(), 0)
        self.assertEqual(git(self.remote, "rev-parse", "main"), before)
        self.assertFalse((self.outbox / "records/rounds/1/a.json").exists())
        self.assertEqual(git(self.data, "rev-parse", "HEAD"), before)

    def test_a_colliding_record_is_preserved_beside_upstreams(self):
        self.put("records/rounds/1/a.json", '{"round_id": "a", "other": 1}\n')
        self.put("blobs/aa/same.gz", b"x")  # non-JSON: upstream's copy wins silently
        self.upstream({"blobs/aa/same.gz": "y"})
        self.assertEqual(self.sync(), 2)
        self.assertEqual(self.remote_file("records/rounds/1/a.json"), b'{"round_id": "a"}\n')
        self.assertEqual(self.remote_file("blobs/aa/same.gz"), b"y")
        names = git(self.remote, "ls-tree", "--name-only", "main", "records/rounds/1/").split()
        siblings = [n for n in names if n != "records/rounds/1/a.json"]
        self.assertEqual(len(siblings), 1)
        disc = siblings[0].rsplit("-", 1)[1][:-len(".json")]
        record = json.loads(self.remote_file(siblings[0]))
        self.assertEqual(record, {"round_id": f"a-{disc}", "other": 1})
        self.assertIn("collision at a.json; preserved outbox copy as a-", self.stderr)
        # The same collision again adds nothing: the sibling is already upstream.
        self.put("records/rounds/1/a.json", '{"round_id": "a", "other": 1}\n')
        self.assertEqual(self.sync(), 0)

    def test_unpushed_local_commits_are_rescued_into_the_outbox(self):
        self.put("records/runs/1/first.json", "{}\n")
        self.sync()
        # A prior engine committed locally and crashed before pushing; its outbox is gone.
        work = self.root / "work"
        git(self.data, "worktree", "add", "-q", "--detach", str(work), "main")
        (work / "records/runs/1").mkdir(parents=True, exist_ok=True)
        (work / "records/runs/1/lost.json").write_text('{"run_id": "lost"}\n')
        git(work, "add", "-A")
        git(work, "commit", "-q", "-m", "local only")
        git(self.data, "update-ref", "refs/heads/main", git(work, "rev-parse", "HEAD"))
        git(self.data, "worktree", "remove", "--force", str(work))
        self.upstream({"records/runs/2/other.json": "{}\n"})
        self.put("records/runs/1/next.json", "{}\n")
        self.assertEqual(self.sync(), 2)
        self.assertEqual(self.remote_file("records/runs/1/lost.json"), b'{"run_id": "lost"}\n')
        self.assertEqual(self.remote_file("records/runs/2/other.json"), b"{}\n")
        self.assertIn("rescued 1 unpushed file", self.stderr)

    def test_a_detached_head_is_rescued_and_reattached(self):
        self.put("records/runs/1/first.json", "{}\n")
        self.sync()
        work = self.root / "work"
        git(self.data, "worktree", "add", "-q", "--detach", str(work), "main")
        (work / "records/runs/1/detached.json").write_text("{}\n")
        git(work, "add", "-A")
        git(work, "commit", "-q", "-m", "detached, local only")
        detached = git(work, "rev-parse", "HEAD")
        git(self.data, "worktree", "remove", "--force", str(work))
        git(self.data, "update-ref", "--no-deref", "HEAD", detached)  # HEAD detached, off main
        # Every push rejected: the detached commit's file is rescued, and HEAD follows local main.
        hook = self.remote / "hooks" / "pre-receive"
        hook.write_text("#!/bin/sh\nexit 1\n")
        hook.chmod(0o755)
        self.put("records/runs/1/next.json", "{}\n")
        with self.assertRaisesRegex(RuntimeError, "outbox kept"):
            with contextlib.redirect_stderr(io.StringIO()):
                archive.sync(self.outbox, self.data, remote=str(self.remote), retries=1)
        self.assertTrue((self.outbox / "records/runs/1/detached.json").is_file())
        self.assertEqual(git(self.data, "symbolic-ref", "HEAD"), "refs/heads/main")
        self.assertEqual(git(self.data, "show", "HEAD:records/runs/1/next.json"), "{}")
        hook.unlink()
        self.assertEqual(self.sync(), 2)
        self.assertEqual(self.remote_file("records/runs/1/detached.json"), b"{}\n")
        self.assertEqual(git(self.data, "rev-parse", "HEAD"), git(self.remote, "rev-parse", "main"))

    def test_a_checkout_shows_the_outbox_even_when_every_push_fails(self):
        subprocess.run(["git", "clone", "-q", str(self.remote), str(self.data)], check=True,
                       capture_output=True)
        hook = self.remote / "hooks" / "pre-receive"
        hook.write_text("#!/bin/sh\nexit 1\n")
        hook.chmod(0o755)
        self.put("records/rounds/7/g.json", "{}\n")
        with self.assertRaisesRegex(RuntimeError, "outbox kept"):
            with contextlib.redirect_stderr(io.StringIO()):
                archive.sync(self.outbox, self.data, remote=str(self.remote), retries=1)
        self.assertTrue((self.data / "records/rounds/7/g.json").is_file())
        self.assertEqual(git(self.data, "status", "--porcelain"), "")

    def test_divergent_head_and_main_both_keep_their_records(self):
        self.put("records/runs/1/first.json", "{}\n")
        self.sync()
        tips = []
        for body in ('{"run_id": "x", "v": 1}\n', '{"run_id": "x", "v": 2}\n'):
            work = self.root / f"work{len(tips)}"
            git(self.data, "worktree", "add", "-q", "--detach", str(work), "main")
            (work / "records/runs/1/x.json").write_text(body)
            git(work, "add", "-A")
            git(work, "commit", "-q", "-m", "local only")
            tips.append(git(work, "rev-parse", "HEAD"))
            git(self.data, "worktree", "remove", "--force", str(work))
        git(self.data, "update-ref", "refs/heads/main", tips[0])
        git(self.data, "update-ref", "--no-deref", "HEAD", tips[1])
        self.put("records/runs/1/next.json", "{}\n")
        self.put("records/runs/1/x.json", '{"run_id": "x", "v": 2}\n')  # the outbox holds HEAD's
        self.assertEqual(self.sync(), 3)
        names = git(self.remote, "ls-tree", "--name-only", "main", "records/runs/1/").split()
        versions = sorted(json.loads(self.remote_file(n)).get("v") for n in names if "/x" in n)
        self.assertEqual(versions, [1, 2])

    def test_a_tip_version_already_upstream_is_not_republished(self):
        self.put("records/runs/1/x.json", '{"run_id": "x", "v": 1}\n')
        self.sync()  # main == upstream, holding v1
        work = self.root / "work"
        git(self.data, "worktree", "add", "-q", "--detach", str(work), "HEAD~1")
        (work / "records/runs/1").mkdir(parents=True, exist_ok=True)
        (work / "records/runs/1/x.json").write_text('{"run_id": "x", "v": 2}\n')
        git(work, "add", "-A")
        git(work, "commit", "-q", "-m", "detached, local only")
        detached = git(work, "rev-parse", "HEAD")
        git(self.data, "worktree", "remove", "--force", str(work))
        git(self.data, "update-ref", "--no-deref", "HEAD", detached)
        self.assertEqual(self.sync(), 1)  # only HEAD's v2, as a sibling of upstream's v1
        names = git(self.remote, "ls-tree", "--name-only", "main", "records/runs/1/").split()
        versions = sorted(json.loads(self.remote_file(n)).get("v") for n in names)
        self.assertEqual(versions, [1, 2])

    def test_a_sibling_already_upstream_with_other_bytes_stops_the_sync(self):
        body = '{"round_id": "a", "other": 1}\n'
        sib, _ = archive._collision_sibling("records/rounds/1/a.json", body.encode())
        self.upstream({sib: '{"something": "else"}\n'})
        self.put("records/rounds/1/a.json", body)
        with self.assertRaisesRegex(RuntimeError, "already differs upstream"):
            self.sync()
        self.assertTrue((self.outbox / "records/rounds/1/a.json").exists())

    def local_commit(self, files, *, at="main"):
        """A local-only commit on `at`, made in a throwaway worktree; returns its id."""
        work = self.root / f"work-{len(list(self.root.glob('work-*')))}"
        git(self.data, "worktree", "add", "-q", "--detach", str(work), at)
        for rel, body in files.items():
            (work / rel).parent.mkdir(parents=True, exist_ok=True)
            (work / rel).write_bytes(body)
        git(work, "add", "-A")
        git(work, "commit", "-q", "-m", "local only")
        commit = git(work, "rev-parse", "HEAD")
        git(self.data, "worktree", "remove", "--force", str(work))
        return commit

    def test_divergent_tips_are_rescued_into_a_missing_outbox_directory(self):
        self.put("records/runs/1/first.json", "{}\n")
        self.sync()
        a = self.local_commit({"records/runs/5/x.json": b'{"run_id": "x", "v": 1}\n'})
        b = self.local_commit({"records/runs/5/x.json": b'{"run_id": "x", "v": 2}\n'})
        git(self.data, "update-ref", "refs/heads/main", a)
        git(self.data, "update-ref", "--no-deref", "HEAD", b)
        self.assertFalse((self.outbox / "records/runs/5").exists())
        self.assertEqual(self.sync(), 2)
        names = git(self.remote, "ls-tree", "--name-only", "main", "records/runs/5/").split()
        self.assertEqual(sorted(json.loads(self.remote_file(n))["v"] for n in names), [1, 2])

    def test_a_damaged_committed_blob_never_replaces_a_whole_one(self):
        import gzip
        import hashlib
        self.put("records/runs/1/first.json", "{}\n")
        self.sync()
        # Whichever tip comes first and whichever object id sorts first, the whole copy wins.
        for damaged_first in (True, False):
            data = b"transcript %d" % damaged_first
            sha = hashlib.sha256(data).hexdigest()
            rel = f"blobs/{sha[:2]}/{sha}.gz"
            whole = gzip.compress(data, mtime=0)
            a = self.local_commit({rel: whole[:5] if damaged_first else whole})
            b = self.local_commit({rel: whole if damaged_first else whole[:5]})
            git(self.data, "update-ref", "refs/heads/main", a)
            git(self.data, "update-ref", "--no-deref", "HEAD", b)
            self.put(f"records/runs/1/again-{damaged_first}.json", "{}\n")
            self.sync()
            self.assertEqual(self.remote_file(rel), whole)

    def test_a_checkout_never_loses_uncommitted_changes(self):
        subprocess.run(["git", "clone", "-q", str(self.remote), str(self.data)], check=True,
                       capture_output=True)
        self.upstream({"README.md": "data, revised\n"})
        (self.data / "README.md").write_text("someone's edit\n")
        self.put("records/rounds/3/c.json", "{}\n")
        with self.assertRaises(RuntimeError):
            self.sync()
        self.assertEqual((self.data / "README.md").read_text(), "someone's edit\n")
        self.assertTrue((self.outbox / "records/rounds/3/c.json").exists())

    def test_a_damaged_blob_in_the_outbox_is_replaced_by_the_committed_one(self):
        import gzip
        import hashlib
        data = b"transcript"
        sha = hashlib.sha256(data).hexdigest()
        rel = f"blobs/{sha[:2]}/{sha}.gz"
        whole = gzip.compress(data, mtime=0)
        self.put("records/runs/1/first.json", "{}\n")
        self.sync()
        git(self.data, "update-ref", "refs/heads/main", self.local_commit({rel: whole}))
        self.put(rel, whole[:5])  # an interrupted write
        self.assertEqual(self.sync(), 1)
        self.assertEqual(self.remote_file(rel), whole)

    def test_a_blob_that_does_not_decompress_is_replaced(self):
        import gzip
        import hashlib
        data = b"transcript"
        sha = hashlib.sha256(data).hexdigest()
        rel = f"blobs/{sha[:2]}/{sha}.gz"
        whole = gzip.compress(data, mtime=0)
        self.put("records/runs/1/first.json", "{}\n")
        self.sync()
        git(self.data, "update-ref", "refs/heads/main", self.local_commit({rel: whole}))
        self.put(rel, whole[:10] + b"\xff" * 40)  # invalid deflate data, not merely short
        self.assertEqual(self.sync(), 1)
        self.assertEqual(self.remote_file(rel), whole)

    def test_a_short_git_response_is_never_rescued(self):
        self.put("records/runs/1/first.json", "{}\n")
        self.sync()
        body = b'{"run_id": "x"}\n'
        oid = archive._blob_id(body)
        script = self.root / "short-git"
        # A cat-file that dies after three bytes of a 16-byte blob.
        script.write_text(f"#!/bin/sh\ncat >/dev/null\nprintf '{oid} blob {len(body)}\\n{{\"r'\nexit 128\n")
        script.chmod(0o755)
        real = subprocess.Popen

        def popen(args, *a, **k):
            if args[:3] == ["git", "cat-file", "--batch"]:
                args = [str(script)]
            return real(args, *a, **k)

        with patch.object(archive.subprocess, "Popen", popen):
            with self.assertRaisesRegex(RuntimeError, "damaged copy"):
                list(archive._blobs(self.data, [oid]))

    def test_a_crashed_rescue_write_is_never_published(self):
        self.put("records/runs/1/r.json", "{}\n")
        self.put(f"records/runs/1/{archive.INSTALLING}r2.json.abcd", "{}\n")
        self.assertEqual(self.sync(), 1)
        self.assertEqual(git(self.remote, "ls-tree", "-r", "--name-only", "main", "records/runs/1"),
                         "records/runs/1/r.json")
        self.assertFalse(self.outbox.exists() and any(self.outbox.rglob("*.abcd")))

    def test_the_remote_changes_under_the_lock(self):
        self.put("records/runs/1/r.json", "{}\n")
        self.sync()
        real = archive._git

        def watching(args, cwd, *a, **k):
            if args[:2] == ["remote", "set-url"]:
                import fcntl
                with open(self.data / ".git" / archive.SYNC_LOCK) as other:
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return real(args, cwd, *a, **k)

        self.put("records/runs/1/s.json", "{}\n")
        with patch.object(archive, "_git", watching):
            self.assertEqual(self.sync(), 1)

    def test_a_checkout_is_current_before_the_push_moves_origin_main(self):
        subprocess.run(["git", "clone", "-q", str(self.remote), str(self.data)], check=True,
                       capture_output=True)
        self.put("records/rounds/3/c.json", "{}\n")
        real = archive._git
        seen = []

        def watching(args, cwd, *a, **k):
            if args[:1] == ["push"]:
                seen.append((self.data / "records/rounds/3/c.json").is_file())
            return real(args, cwd, *a, **k)

        with patch.object(archive, "_git", watching):
            self.assertEqual(self.sync(), 1)
        self.assertEqual(seen, [True])

    def test_a_line_separator_in_a_name_cannot_shift_lookups(self):
        self.upstream({"records/runs/1/b.json": '{"run_id": "b"}\n'})
        self.put("records/runs/1/a\u2028x.json", "{}\n")
        self.put("records/runs/1/b.json", '{"run_id": "b", "other": 1}\n')
        self.assertEqual(self.sync(), 2)
        # The existing record is kept, and the different outbox copy is preserved beside it.
        self.assertEqual(self.remote_file("records/runs/1/b.json"), b'{"run_id": "b"}\n')
        self.assertEqual(self.remote_file("records/runs/1/a\u2028x.json"), b"{}\n")
        self.assertIn("preserved outbox copy", self.stderr)

    def test_unpushed_records_with_unusual_names_are_rescued_exactly(self):
        self.put("records/runs/1/first.json", "{}\n")
        self.sync()
        rel = "records/runs/5/caf\u00e9 x.json"
        git(self.data, "update-ref", "refs/heads/main",
            self.local_commit({rel: b'{"run_id": "c"}\n'}))
        self.assertEqual(self.sync(), 1)
        self.assertEqual(self.remote_file(rel), b'{"run_id": "c"}\n')

    def test_a_failed_history_read_keeps_the_unpushed_commit(self):
        self.put("records/runs/1/first.json", "{}\n")
        self.sync()
        commit = self.local_commit({"records/runs/5/x.json": b"{}\n"})
        git(self.data, "update-ref", "refs/heads/main", commit)
        real = archive._git

        def failing(args, cwd, *a, **k):
            if args[:1] == ["log"]:
                args = ["log", "--no-such-option"]
            return real(args, cwd, *a, **k)

        self.put("records/runs/1/second.json", "{}\n")
        with patch.object(archive, "_git", failing), self.assertRaises(RuntimeError):
            self.sync()
        self.assertEqual(git(self.data, "rev-parse", "refs/heads/main"), commit)

    def test_git_children_hold_the_archive_lock_too(self):
        self.put("records/runs/1/r.json", "{}\n")
        held = []
        real = archive.subprocess.run

        def run(args, *a, **k):
            if args[:2] == ["git", "push"]:
                held.append(bool(k.get("pass_fds")))
            return real(args, *a, **k)

        with patch.object(archive.subprocess, "run", run):
            self.assertEqual(self.sync(), 1)
        self.assertEqual(held, [True])
        self.assertEqual(archive._HELD, [])

    def test_sync_holds_the_archive_lock(self):
        self.put("records/runs/1/r.json", "{}\n")
        seen = []
        real = archive._sync_locked

        def locked(*a, **k):
            import fcntl
            with open(self.data / ".git" / archive.SYNC_LOCK) as other:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
            seen.append(True)
            return real(*a, **k)

        with patch.object(archive, "_sync_locked", locked):
            self.assertEqual(self.sync(), 1)
        self.assertEqual(seen, [True])

    def test_nested_lfs_routing_refuses_to_sync(self):
        self.upstream({"blobs/.gitattributes": "*.gz filter=lfs diff=lfs merge=lfs -text\n"})
        self.put("blobs/ab/abc.gz", b"x")
        with self.assertRaisesRegex(RuntimeError, "Git LFS"):
            self.sync()

    def test_lfs_routing_refuses_to_sync(self):
        self.upstream({".gitattributes": "*.gz filter=lfs diff=lfs merge=lfs -text\n"})
        self.put("blobs/ab/abc.gz", b"x")
        for which in (lambda name: None, lambda name: "/usr/bin/" + name):
            with patch.object(archive.shutil, "which", which):
                with self.assertRaisesRegex(RuntimeError, "Git LFS"):
                    self.sync()
        self.assertTrue((self.outbox / "blobs/ab/abc.gz").exists())

    def test_a_relative_data_dir_works(self):
        self.put("records/runs/1/r.json", "{}\n")
        cwd = os.getcwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, cwd)
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(archive.sync("store/outbox", "cache/data", remote=str(self.remote)), 1)
        self.assertEqual(self.remote_file("records/runs/1/r.json"), b"{}\n")

    def test_main_advancing_before_the_push_keeps_both_writers(self):
        real = archive._git
        raced = []

        def git(args, cwd, **kw):
            if args[0] == "push" and not raced:
                raced.append(True)
                self.upstream({"records/runs/9/theirs.json": "{}\n"})  # lands between fetch and push
            return real(args, cwd, **kw)

        self.put("records/runs/1/ours.json", "{}\n")
        with patch.object(archive, "_git", git):
            self.assertEqual(self.sync(), 1)
        self.assertEqual(raced, [True])
        self.assertEqual(self.remote_file("records/runs/1/ours.json"), b"{}\n")
        self.assertEqual(self.remote_file("records/runs/9/theirs.json"), b"{}\n")
        self.assertEqual(self.remote_file("records/rounds/1/a.json"), b'{"round_id": "a"}\n')
        self.assertEqual(git(["rev-list", "--count", "main"], self.remote).stdout.strip(), "3")  # seed, theirs, ours

    def test_a_rejected_push_is_retried_on_the_new_main_and_kept_locally(self):
        hook = self.remote / "hooks" / "pre-receive"
        marker = self.root / "rejected-once"
        hook.write_text(f"#!/bin/sh\n[ -e {marker} ] && exit 0\ntouch {marker}\nexit 1\n")
        hook.chmod(0o755)
        self.put("records/runs/1/r.json", "{}\n")
        self.assertEqual(self.sync(), 1)
        self.assertTrue(marker.exists())
        self.assertEqual(self.remote_file("records/runs/1/r.json"), b"{}\n")
        # Every push rejected: the outbox stays, and local main holds the commit for a rescue.
        marker.unlink()
        hook.write_text("#!/bin/sh\nexit 1\n")
        self.put("records/runs/1/s.json", "{}\n")
        with self.assertRaisesRegex(RuntimeError, "outbox kept"):
            with contextlib.redirect_stderr(io.StringIO()):
                archive.sync(self.outbox, self.data, remote=str(self.remote), retries=2)
        self.assertTrue((self.outbox / "records/runs/1/s.json").exists())
        self.assertEqual(git(self.data, "show", "main:records/runs/1/s.json"), "{}")

    def test_an_existing_checkout_is_kept_current(self):
        """Older clones keep a working tree that the worker's attribution reads until it is removed."""
        subprocess.run(["git", "clone", "-q", str(self.remote), str(self.data)], check=True,
                       capture_output=True)
        self.upstream({"records/rounds/2/b.json": "{}\n"})
        self.put("records/rounds/3/c.json", "{}\n")
        self.assertEqual(self.sync(), 1)
        for rel in ("records/rounds/1/a.json", "records/rounds/2/b.json", "records/rounds/3/c.json"):
            self.assertTrue((self.data / rel).is_file(), rel)
        self.assertEqual(git(self.data, "status", "--porcelain"), "")
        self.assertEqual(git(self.data, "rev-parse", "HEAD"), git(self.remote, "rev-parse", "main"))
        # Nothing new: the tree still follows main.
        self.upstream({"records/rounds/4/d.json": "{}\n"})
        self.put("records/rounds/3/c.json", "{}\n")
        self.assertEqual(self.sync(), 0)
        self.assertTrue((self.data / "records/rounds/4/d.json").is_file())
        # Once its index is removed (the first step of removing the tree), it is never checked out.
        (self.data / ".git" / "index").unlink()
        (self.data / "records/rounds/4/d.json").unlink()
        self.upstream({"records/rounds/5/e.json": "{}\n"})
        self.put("records/rounds/6/f.json", "{}\n")
        self.assertEqual(self.sync(), 1)
        self.assertFalse((self.data / "records/rounds/5").exists())
        self.assertFalse((self.data / "records/rounds/4/d.json").exists())
        self.assertFalse((self.data / ".git" / "index").exists())
        self.assertEqual(self.remote_file("records/rounds/6/f.json"), b"{}\n")


if __name__ == "__main__":
    unittest.main()
