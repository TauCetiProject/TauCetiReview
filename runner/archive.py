#!/usr/bin/env python3
"""Write-time archival for the Tau Ceti review runner.

Reviews are durable the moment they finish: the runner writes one JSON record per execution
into a local OUTBOX (`<store>/outbox/`), and a separate sync step drains the outbox into a
clone of TauCetiProject/TauCetiData (write-if-absent, commit, push; no working tree). The split is
load-bearing: a data-repo push outage must never fail an otherwise-good review, and in CI the
outbox rides along in the reviews-branch store commit, so an unsynced record survives the
runner and syncs on a later run.

Records are public: they are built by the caller from an explicit field allowlist (no provider
session ids, no raw stderr), and blob text passes through redact() here. Blobs (reviewed diffs,
reviewer transcripts) are content-addressed under blobs/<aa>/<sha256>.gz so identical content
is stored once and a later move to LFS/release assets is a file move, not a schema change.

Usage as a library: archive_run / archive_round / archive_post.
Usage as a command:  python3 archive.py sync --store <store> --data-dir <clone> [--remote URL]
"""
import argparse
import contextlib
import fcntl
import gzip
import hashlib
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import zlib

SYNC_LOCK = "tauceti-archive-sync.lock"
# Prefix of a rescue's temporary file in the outbox, until it is renamed into place.
INSTALLING = ".tauceti-installing."
DATA_REPO = os.environ.get("TAUCETI_DATA_REPO", "TauCetiProject/TauCetiData")

# Conservative scrubbing for blob text that may quote tool/CLI output: known credential shapes
# and home paths. Records themselves never carry these fields, so this is defense in depth.
_REDACT = [
    (re.compile(r"\b(sk-[A-Za-z0-9_-]{8,}|ghp_[A-Za-z0-9]{8,}|gho_[A-Za-z0-9]{8,}|"
                r"github_pat_[A-Za-z0-9_]{8,}|xoxb-[A-Za-z0-9-]{8,})\b"), "[REDACTED]"),
    (re.compile(r"\b([A-Z][A-Z0-9_]*(?:KEY|TOKEN|SECRET|PASSWORD)[A-Z0-9_]*)=\S+"),
     r"\1=[REDACTED]"),
    (re.compile(r"(/home/|/Users/)[^/\s]+"), r"\1[user]"),
]


def redact(text):
    for pat, rep in _REDACT:
        text = pat.sub(rep, text)
    return text


def write_blob(outbox, text):
    """Store text content-addressed (sha256 of the redacted bytes); return the key."""
    data = redact(text).encode()
    sha = hashlib.sha256(data).hexdigest()
    path = pathlib.Path(outbox) / "blobs" / sha[:2] / f"{sha}.gz"
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        # mtime=0 keeps the gzip output deterministic for a given content.
        with gzip.GzipFile(filename="", mode="wb", fileobj=open(path, "wb"), mtime=0) as f:
            f.write(data)
    return sha


def write_record(outbox, rel, record, id_field=None):
    """Write-if-absent, but never lossy on a collision.

    Same path + identical content is a no-op. Same path + *different* content is a real id
    collision: rather than clobber the existing record or drop the new one, we preserve both by
    writing the newcomer to a content-disambiguated sibling `<stem>-<disc>.json`. Crucially we
    also rewrite the record's own primary key (`id_field`, e.g. run_id / round_id) to carry the
    same `disc`, because the derived DB keys those columns PRIMARY KEY: a sibling file that kept
    the original id would silently collapse back to one row on the next `build_db`. The real
    defense against collisions is unique-at-source ids (see review.py); this is the backstop.

    Records carrying git conflict markers are refused outright so a botched merge can never be
    committed as data (it would otherwise be silently skipped by the DB loader)."""
    outbox = pathlib.Path(outbox)
    body = json.dumps(record, indent=1, sort_keys=True) + "\n"
    if "<<<<<<<" in body or "\n>>>>>>>" in body:
        raise RuntimeError(f"refusing to archive record with conflict markers at {rel}")
    path = outbox / rel
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body)
        return path
    if path.read_text() == body:
        return path
    disc = hashlib.sha256(body.encode()).hexdigest()[:12]
    if id_field and record.get(id_field):
        record = dict(record, **{id_field: f"{record[id_field]}-{disc}"})
        body = json.dumps(record, indent=1, sort_keys=True) + "\n"
    sib = path.with_name(f"{path.stem}-{disc}{path.suffix}")
    if sib.exists():
        if sib.read_text() == body:
            return sib
        raise RuntimeError(f"archive collision at {rel}: sibling {sib.name} already differs")
    sib.write_text(body)
    print(f"archive: id collision at {rel}; preserved newcomer as {sib.name}", file=sys.stderr)
    return sib


def archive_run(outbox, record, transcript_text=None, diff_text=None):
    if transcript_text:
        record["transcript_blob"] = write_blob(outbox, transcript_text)
    if diff_text:
        record["diff_blob"] = write_blob(outbox, diff_text)
    return write_record(outbox, f"records/runs/{record['pr']}/{record['run_id']}.json",
                        record, id_field="run_id")


def archive_round(outbox, record):
    return write_record(outbox, f"records/rounds/{record['pr']}/{record['round_id']}.json",
                        record, id_field="round_id")


def archive_post(outbox, record):
    # The timestamp disambiguates multiple posts within one ledger round (e.g. an init-mode
    # "running now" post followed by the real one, or a budget-capped round that never appends
    # a ledger round record).
    ts = re.sub(r"[-:]|\..*", "", record.get("posted_at") or "")
    rid = f"{record['pr']}-{record.get('round') or 'r'}" + (f"-{ts}" if ts else "")
    return write_record(outbox, f"records/posts/{record['pr']}/{rid}.json", record)


# The sync lock's descriptor while a sync holds it. Every Git child inherits it, so the flock lasts
# as long as any Git process this sync started, even one that outlives a killed sync.
_HELD = []


def _git(args, cwd, check=True, input=None, binary=False, env=None):
    r = subprocess.run(["git", *args], cwd=cwd, text=not binary, capture_output=True, input=input,
                       env=env, pass_fds=tuple(_HELD))
    if check and r.returncode != 0:
        err = r.stderr if not binary else r.stderr.decode(errors="replace")
        raise RuntimeError(f"git {' '.join(args)} failed: {err[-500:]}")
    return r


def _checked_out(data_dir):
    """Whether this clone still has a working tree that readers use.

    Clones made before syncs stopped checking out (about 500k files each) still have one, and the
    worker's review attribution reads `records/rounds` from those files. Sync keeps such a tree
    current after each attempt, as it always did. Removing a tree starts with `.git/index`, so a
    half-removed tree is never checked out again; a clone without an index is never checked out."""
    return (data_dir / ".git" / "index").is_file()


def _heal(data_dir):
    """Clear any half-finished rebase/merge left by a crash or a botched prior sync. A stale
    .git/rebase-merge is exactly what wedged the checkout for days: every `pull --rebase` then
    aborted with 'already a rebase-merge directory' and every push stayed non-fast-forward."""
    for op in ("rebase", "merge", "cherry-pick"):
        _git([op, "--abort"], data_dir, check=False)
    for d in (".git/rebase-merge", ".git/rebase-apply"):
        shutil.rmtree(data_dir / d, ignore_errors=True)


def _blob(data_dir, rev, rel):
    """Bytes of `rev:rel`, or None if it is not a blob there."""
    r = _git(["cat-file", "blob", f"{rev}:{rel}"], data_dir, check=False, binary=True)
    return r.stdout if r.returncode == 0 else None


def _assert_no_lfs(data_dir, rev):
    """The store is plain gzipped blobs today, no Git LFS. Sync writes blobs as raw bytes (no clean
    filters), so if a .gitattributes ever starts routing paths through LFS, fail loudly rather
    than push content where LFS pointers belong, whether or not git-lfs is installed."""
    # Reads only the attribute files of the tree, wherever they are (exit 1: no match).
    r = _git(["grep", "-l", "-F", "filter=lfs", rev, "--", ".gitattributes",
              ":(glob)**/.gitattributes"], data_dir, check=False)
    if r.returncode not in (0, 1):
        raise RuntimeError(f"could not check {DATA_REPO} for Git LFS: {r.stderr[-300:]}")
    if r.returncode == 0:
        raise RuntimeError(f"{DATA_REPO} now uses Git LFS, which archive sync does not support; "
                           "teach it LFS before syncing to avoid committing content LFS expects as "
                           "pointer files")


def _rescue_unpushed(data_dir, outbox, base):
    """Before rebuilding on origin/main abandons local commits, copy back any file they added that
    is not already in the outbox. Rebuilding is only safe because the outbox is the source of
    truth; this guard upholds that invariant even if a prior run committed locally but never
    pushed. Contents come from the commit, so no working tree is needed."""
    # HEAD and local main (an indexless clone's HEAD may have been left detached), once each.
    tips = []
    for ref in ("HEAD", "refs/heads/main"):
        r = _git(["rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"], data_dir, check=False)
        if r.returncode == 0 and r.stdout.strip() not in tips:
            tips.append(r.stdout.strip())
    if not tips:
        return
    # NUL-separated and unquoted, so every path comes back exactly; a failed walk stops the sync
    # before the local tips move (it is all that holds unpushed records).
    r = _git(["log", "-z", "--name-only", "--diff-filter=A", "--pretty=format:", *tips, "--not",
              base], data_dir)
    rels = sorted({rel for rel in r.stdout.split("\0") if rel.strip()})
    if not rels:
        return
    # One batched lookup of every path at base and at each tip; bodies only for what is missing.
    revs = [base, *tips]
    found = _existing(data_dir, None, [f"{rev}:{rel}" for rel in rels for rev in revs], raw=True)
    rescued = 0
    wanted = {}
    for rel in rels:
        dst = outbox / rel
        upstream = found.get(f"{base}:{rel}", (None,))[0]
        held = _blob_id(dst.read_bytes()) if dst.exists() else None
        # Each tip's version that is neither upstream already nor the outbox's copy.
        ids = list(dict.fromkeys(
            oid for oid, kind in (found.get(f"{t}:{rel}", (None, None)) for t in tips)
            if kind == "blob" and oid not in (upstream, held)))
        if ids:
            wanted[rel] = (dst, held, ids)
    users = {}
    for rel, (_, _, ids) in wanted.items():
        for oid in ids:
            users.setdefault(oid, []).append(rel)
    for oid, body in _blobs(data_dir, sorted(users)):
        for rel in users[oid]:
            dst, held, ids = wanted[rel]
            # Both tips may have added the path, each with its own content, and the outbox may
            # hold a third: keep every version, extra ones as collision siblings, as sync would
            # upstream. The first tip's version takes the path when the outbox has none.
            dst.parent.mkdir(parents=True, exist_ok=True)
            if not rel.endswith(".json") and not _intact_bytes(dst.name, body):
                continue  # a damaged committed copy: never better than what the outbox has
            if held is None and oid == ids[0]:
                _install(dst, body)
                rescued += 1
                continue
            if not rel.endswith(".json"):
                if not _intact_blob(dst):
                    _install(dst, body)  # an interrupted write left a damaged copy
                    rescued += 1
                continue  # content-addressed blobs: one version is the right one
            sib, sib_body = _collision_sibling(rel, body)
            if not (outbox / sib).exists():
                _install(outbox / sib, sib_body)
                rescued += 1
            elif (outbox / sib).read_bytes() != sib_body:
                raise RuntimeError(f"archive collision at {rel}: outbox sibling "
                                   f"{pathlib.PurePosixPath(sib).name} already differs")
    if rescued:
        print(f"sync: rescued {rescued} unpushed file(s) into the outbox before reset",
              file=sys.stderr)


def _install(path, body):
    """Write `path` whole or not at all (rename from a temporary file beside it)."""
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f"{INSTALLING}{path.name}.")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(body)
        os.replace(tmp, path)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)


def _intact_blob(path):
    """Whether a content-addressed blob file holds what its name says (`blobs/<aa>/<sha>.gz`)."""
    try:
        return _intact_bytes(path.name, path.read_bytes())
    except OSError:
        return False


def _intact_bytes(name, body):
    """Whether `body` is what a content-addressed blob of this name must hold."""
    if not name.endswith(".gz") or len(name) != 64 + 3:
        return True  # not a content-addressed blob: nothing to check against
    try:
        return hashlib.sha256(gzip.decompress(body)).hexdigest() == name[:-3]
    except (OSError, EOFError, zlib.error, gzip.BadGzipFile):
        return False


def _collision_sibling(rel, body):
    """A record path already exists upstream with different content. Keep upstream's; preserve the
    outbox newcomer under a disc'd sibling with its primary key rewritten to match, so neither is
    lost and build_db keeps both rows. Unique-at-source ids make this a legacy-only backstop.
    Returns (sibling path, sibling bytes)."""
    text = body.decode()
    disc = hashlib.sha256(text.encode()).hexdigest()[:12]
    try:
        rec = json.loads(text)
    except Exception:
        rec = None
    if isinstance(rec, dict):
        for k in ("run_id", "round_id"):
            if rec.get(k):
                rec[k] = f"{rec[k]}-{disc}"
        text = json.dumps(rec, indent=1, sort_keys=True) + "\n"
    rel = pathlib.PurePosixPath(rel)
    return str(rel.with_name(f"{rel.stem}-{disc}{rel.suffix}")), text.encode()


def _drain(outbox, srcs):
    for src in srcs:
        if src.exists():
            src.unlink()
    for d in sorted({s.parent for s in srcs}, reverse=True):
        if d != outbox and d.is_dir() and not any(d.iterdir()):
            d.rmdir()


def _blob_id(body):
    """Git's blob id of these bytes."""
    return hashlib.sha1(b"blob %d\0" % len(body) + body).hexdigest()


def _blobs(data_dir, ids):
    """Yield `(id, bytes)` for these blob ids, in order, streamed from one `git cat-file --batch`:
    one body in memory at a time, however large the rescue."""
    if not ids:
        return
    process = subprocess.Popen(["git", "cat-file", "--batch"], cwd=data_dir, stdin=subprocess.PIPE,
                               stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                               pass_fds=tuple(_HELD))

    def feed():
        with contextlib.suppress(BrokenPipeError):
            process.stdin.write("".join(f"{i}\n" for i in ids).encode())
        with contextlib.suppress(BrokenPipeError):
            process.stdin.close()

    writer = threading.Thread(target=feed, daemon=True)
    writer.start()
    try:
        for oid in ids:
            header = process.stdout.readline().split()
            if len(header) != 3 or header[0].decode() != oid or header[1] != b"blob":
                raise RuntimeError(f"git cat-file could not read blob {oid}")
            body = process.stdout.read(int(header[2]))
            # Whole or not at all: a short read (Git died mid-object) must never be published.
            if process.stdout.read(1) != b"\n" or _blob_id(body) != oid:
                raise RuntimeError(f"git cat-file returned a damaged copy of blob {oid}")
            yield oid, body
    finally:
        process.stdout.close()
        process.kill()
        process.wait()
        writer.join()


def _existing(data_dir, base, rels, raw=False):
    """{rel: (object id, type)} for the paths that exist at `base` (one batched lookup).

    With `raw`, each entry of `rels` is already a full `<rev>:<path>` name."""
    if not rels:
        return {}
    names = rels if raw else [f"{base}:{rel}" for rel in rels]
    # Git splits these batches on "\n" alone (`-Z` needs Git 2.42; the worker image has 2.39), so
    # a name with a newline is refused and answers are split on "\n" only, never on the other line
    # breaks `str.splitlines` honours, which a record name may hold.
    if bad := [n for n in names if "\n" in n]:
        raise RuntimeError(f"archive paths cannot hold a newline: {bad[0]!r}")
    r = _git(["cat-file", "--batch-check=%(objectname) %(objecttype)"], data_dir,
             input="".join(f"{n}\n" for n in names))
    answers = r.stdout.split("\n")
    if answers[-1] == "":
        answers.pop()
    if len(answers) != len(names):
        raise RuntimeError("git cat-file answered the wrong number of names")
    found = {}
    for rel, name, line in zip(rels, names, answers):
        if line == f"{name} missing":
            continue
        parts = line.split(" ")
        if len(parts) != 2 or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", parts[0]):
            raise RuntimeError(f"git cat-file gave an unexpected answer for {name!r}")
        found[rel] = (parts[0], parts[1])
    return found


def _store(data_dir, paths):
    """Write the files at these absolute paths as blobs (one batch, raw bytes); their ids, in order."""
    if not paths:
        return []
    if bad := [p for p in paths if "\n" in str(p)]:
        raise RuntimeError(f"archive paths cannot hold a newline: {str(bad[0])!r}")
    r = _git(["hash-object", "-w", "--no-filters", "--stdin-paths"], data_dir,
             input="".join(f"{p}\n" for p in paths))
    ids = r.stdout.split()
    if len(ids) != len(paths):
        raise RuntimeError("git hash-object returned the wrong number of ids")
    return ids


def _store_bytes(data_dir, bodies):
    """Write these contents as blobs, through temporary files in the clone's Git directory."""
    if not bodies:
        return []
    with tempfile.TemporaryDirectory(dir=data_dir / ".git", prefix="archive-blobs-") as tmp:
        paths = []
        for i, body in enumerate(bodies):
            path = pathlib.Path(tmp) / str(i)
            path.write_bytes(body)
            paths.append(path)
        return _store(data_dir, paths)


def _tree(data_dir, base, additions):
    """The tree of `base` plus `additions` ({rel: blob id}), built in a private index."""
    fd, index = tempfile.mkstemp(dir=data_dir / ".git", prefix="archive-index-")
    os.close(fd)
    os.unlink(index)  # read-tree writes it; an empty file is not a valid index
    env_index = {"GIT_INDEX_FILE": index}
    try:
        def git(args, **kw):
            return _git(args, data_dir, env={**os.environ, **env_index}, **kw).stdout.strip()

        git(["read-tree", base])
        if additions:
            git(["update-index", "-z", "--add", "--index-info"],
                input="".join(f"100644 {sha}\t{rel}\0" for rel, sha in sorted(additions.items())))
        return git(["write-tree"])
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(index)
        with contextlib.suppress(FileNotFoundError):
            os.unlink(index + ".lock")


def _settle(data_dir, commit, checked_out):
    """Point local main at `commit`, and keep an existing working tree in step with it.

    Without `-f`, as before: a checkout holding someone's uncommitted changes to files it would
    replace makes the sync fail instead of losing them (the outbox keeps everything)."""
    if checked_out:
        _git(["checkout", "-q", "-B", "main", commit], data_dir)
    else:
        _git(["update-ref", "refs/heads/main", commit], data_dir)
        _git(["symbolic-ref", "HEAD", "refs/heads/main"], data_dir)


def sync(outbox, data_dir, remote="", retries=5):
    """Drain the outbox into a TauCetiData clone and push.

    Each attempt builds a commit on origin/main with Git plumbing (a private index read from
    origin/main, the outbox's new files added by blob id, write-tree, commit-tree) instead of
    checking files out and rebasing local commits. The outbox is the source of truth and records
    are write-if-absent, so the push is always a fast-forward and a transient conflict or a crash
    mid-operation can never wedge the clone. New clones have no working tree (`--no-checkout`);
    an older clone's tree is kept current (`_checked_out`). Returns the number of files landed."""
    outbox = pathlib.Path(outbox)
    # Absolute: Git runs inside the clone, and is handed paths of files made under it.
    data_dir = pathlib.Path(data_dir).absolute()
    url = remote or f"https://github.com/{DATA_REPO}"
    if not (data_dir / ".git").is_dir():
        data_dir.parent.mkdir(parents=True, exist_ok=True)
        r = subprocess.run(["git", "clone", "-q", "--no-checkout", url, str(data_dir)],
                           text=True, capture_output=True)
        if r.returncode != 0:
            raise RuntimeError(f"clone of {DATA_REPO} failed: {r.stderr[-500:]}")

    # The worker removes an old clone's working tree under this lock: it must never interleave with
    # an attempt that may check that tree out. The remote changes under it too, never mid-push.
    with open(data_dir / ".git" / SYNC_LOCK, "a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        _HELD.append(lock.fileno())
        try:
            if remote:
                _git(["remote", "set-url", "origin", remote], data_dir)
            return _sync_locked(outbox, data_dir, retries)
        finally:
            _HELD.remove(lock.fileno())


def _sync_locked(outbox, data_dir, retries):
    last = ""
    for _ in range(retries):
        checked_out = _checked_out(data_dir)
        if checked_out:
            _heal(data_dir)
        _git(["fetch", "-q", "origin", "main"], data_dir)
        base = _git(["rev-parse", "--verify", "refs/remotes/origin/main^{commit}"],
                    data_dir).stdout.strip()
        _rescue_unpushed(data_dir, outbox, base)
        _assert_no_lfs(data_dir, base)
        if not checked_out:
            # Commits go to local main; keep HEAD on it (the worker's attribution reads HEAD).
            _git(["symbolic-ref", "HEAD", "refs/heads/main"], data_dir)
        entries = []
        for p in sorted(outbox.rglob("*")):
            if p.name.startswith(INSTALLING):
                p.unlink(missing_ok=True)  # a rescue write a crash interrupted: never a record
            elif p.is_file():
                entries.append(p)
        rels = [src.relative_to(outbox).as_posix() for src in entries]
        # Hashed in place, so a long outage's backlog is never held in memory.
        ids = _store(data_dir, [src.absolute() for src in entries])
        upstream = _existing(data_dir, base, rels)
        additions, siblings = {}, {}
        for src, rel, sha in zip(entries, rels, ids):
            if rel not in upstream:
                additions[rel] = sha
            elif rel.endswith(".json") and upstream[rel] != (sha, "blob"):
                sib, sib_body = _collision_sibling(rel, src.read_bytes())
                siblings.setdefault(sib, (rel, sib_body))
        if siblings:
            present = _existing(data_dir, base, sorted(siblings))
            for sib, (oid, _) in present.items():
                if oid != _blob_id(siblings[sib][1]):
                    raise RuntimeError(f"archive collision at {siblings[sib][0]}: sibling "
                                       f"{pathlib.PurePosixPath(sib).name} already differs upstream")
            for sib in sorted(siblings):
                # Another outbox file at the sibling's own path must hold the same record.
                if sib in additions and additions[sib] != _blob_id(siblings[sib][1]):
                    raise RuntimeError(f"archive collision at {siblings[sib][0]}: outbox file "
                                       f"{pathlib.PurePosixPath(sib).name} already differs")
            fresh = [s for s in sorted(siblings) if s not in present and s not in additions]
            for sib, sha in zip(fresh, _store_bytes(data_dir, [siblings[s][1] for s in fresh])):
                additions[sib] = sha
                print(f"sync: collision at {pathlib.PurePosixPath(siblings[sib][0]).name}; "
                      f"preserved outbox copy as {pathlib.PurePosixPath(sib).name}", file=sys.stderr)
        tree = _tree(data_dir, base, additions) if additions else None
        if tree is None or tree == _git(["rev-parse", f"{base}^{{tree}}"], data_dir).stdout.strip():
            _settle(data_dir, base, checked_out)
            _drain(outbox, entries)  # everything already upstream
            return 0
        commit = _git(["-c", "user.name=tauceti-archive", "-c",
                       "user.email=tauceti-archive@users.noreply.github.com",
                       "commit-tree", tree, "-p", base, "-m",
                       f"archive: {len(entries)} file(s) from outbox"], data_dir).stdout.strip()
        # Local main (and an existing tree) first: a push that fails leaves the commit where the
        # rescue finds it. An
        # existing tree shows it before the push moves origin/main, so a reader that trusts a tree
        # whose HEAD matches origin/main never sees the old files.
        _settle(data_dir, commit, checked_out)
        push = _git(["push", "-q", "origin", f"{commit}:refs/heads/main"], data_dir, check=False)
        if push.returncode == 0:
            _drain(outbox, entries)
            return len(entries)
        last = push.stderr.strip()[-300:]
    raise RuntimeError(f"push to {DATA_REPO} failed after {retries} attempts; outbox kept for a "
                       f"later sync. last push error: {last or '(none)'}")


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("sync", help="drain <store>/outbox into a TauCetiData checkout and push")
    s.add_argument("--store", required=True)
    s.add_argument("--data-dir", required=True)
    s.add_argument("--remote", default="",
                   help="override the origin URL (e.g. a tokened https URL in CI)")
    a = ap.parse_args()
    outbox = pathlib.Path(a.store) / "outbox"
    if not outbox.is_dir():
        print("archive: no outbox; nothing to sync")
        return
    n = sync(outbox, a.data_dir, a.remote)
    print(f"archive: synced {n} file(s) to {DATA_REPO}")


if __name__ == "__main__":
    main()
