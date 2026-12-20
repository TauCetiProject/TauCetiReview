"""Shared read-only snapshots of reviewed repository trees, linked into each workspace.

Every review used to check out the whole PR head (tens of thousands of files) and
delete it again at the end. On a host running many reviews an hour, that is
millions of inode allocations and frees and tens of gigabytes written per hour.

Instead, a host keeps a few immutable checkouts of recent merge bases, each with
the `git ls-tree -r -l` listing it was checked out from. A review hard-links every
file whose path, mode and blob id in the PR head equal the snapshot's, and checks
out only the remaining paths from Git. Link targets are read-only (0444/0555) and
never edited in place, so a workspace link always has the content of its blob.

Git's checkout of a blob depends on the blob and on the path's attributes. Sharing
therefore requires the head and the snapshot to have identical `.gitattributes`
files (normally none); otherwise the review checks out the whole head as before.

Concurrency follows source_cache: per-snapshot flocks, nonblocking; readers hold
SH while linking, publishers and collectors EX. A published tree is never changed;
collection removes snapshots older than a day except the newest. A link survives
its snapshot's collection, so a review never depends on the snapshot afterwards.
"""
import concurrent.futures
import contextlib
import contextvars
import errno
import json
import os
from pathlib import Path
import shutil
import stat
import sys
import time
import uuid

try:
    from . import source_cache
    from .source_tree import LINK_FALLBACK
except ImportError:
    import source_cache
    from source_tree import LINK_FALLBACK

NAMESPACE = "tree-snapshots-v1"
PUBLICATION_AGE = source_cache.PUBLICATION_AGE
PIN = source_cache.PIN
OWNER = dict(version=1, uid=getattr(os, "getuid", lambda: None)(), kind="git-tree")
FILE_MODES = (b"100644", b"100755")
# Publish a fresh snapshot of the merge base when the best one would leave more
# than this many of the head's files to a private checkout.
REPUBLISH_MIN = 500
REPUBLISH_FRACTION = 0.05
# Snapshots a review compares, and the most kept after their first ten minutes.
CANDIDATES = 4
KEEP = 8
YOUNG = 600


class Unshared(Exception):
    """Sharing is unavailable for this review; check out the whole head privately."""


def _notice(message):
    print(f"tauceti-review: shared review tree unavailable: {message}", file=sys.stderr)


def _root(directory, *, create=False):
    if not directory or not source_cache._supported():
        return None
    if not Path(directory).is_absolute():
        raise ValueError("tree snapshot path must be absolute")
    root = Path(directory) / NAMESPACE
    if create:
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
    elif not root.exists():
        return None
    source_cache._directory(root)
    if root.stat().st_mode & 0o022:
        raise ValueError("tree snapshots must not be writable by other users")
    return root


def parse_listing(raw):
    """`git ls-tree -r -z -l` output as {path: (mode, type, oid, size)}, paths as bytes."""
    entries = {}
    for record in raw.split(b"\0"):
        if not record:
            continue
        meta, _, path = record.partition(b"\t")
        mode, kind, oid, size = meta.split()
        entries[path] = (mode, kind, oid, size)
    return entries


def _attributes(listing):
    return {path: value for path, value in listing.items()
            if path == b".gitattributes" or path.endswith(b"/.gitattributes")}


def _ready(entry, pin):
    marker = entry / "ready.json"
    return (not marker.is_symlink() and json.loads(marker.read_text()) == dict(OWNER, revision=pin)
            and not (entry / "listing.z").is_symlink() and (entry / "listing.z").is_file()
            and not (entry / "source").is_symlink() and (entry / "source").is_dir())


def _owned(entry, pin):
    source_cache._directory(entry)
    return _interrupted(entry.name, pin) or _ready(entry, pin)


def _interrupted(name, pin):
    """A staging generation or trash of `pin`, owned by whoever holds its EX lock."""
    return name == pin + ".trash" or name.startswith(pin + ".staging-")


def _remove(entry):
    for directory, _, _ in os.walk(entry):
        os.chmod(directory, 0o700)
    shutil.rmtree(entry)


def _published(root):
    """Ready snapshot names, newest publication first."""
    found = []
    for entry in root.iterdir():
        if PIN.fullmatch(entry.name):
            try:
                found.append((entry.lstat().st_mtime, entry.name))
            except FileNotFoundError:
                continue
    return [name for _, name in sorted(found, reverse=True)]


def plan(head_listing, snapshot_listing):
    """Split the head's paths into ones a snapshot can share and ones Git must write."""
    if _attributes(head_listing) != _attributes(snapshot_listing):
        return None
    shared, private = [], []
    for path, value in head_listing.items():
        if value[0] in FILE_MODES and snapshot_listing.get(path) == value:
            shared.append((path, value[3]))
        else:
            private.append(path)
    return shared, private


def _sync_tree(top):
    files, directories = [], []
    for directory, _, names in os.walk(top, topdown=False):
        files.extend(os.path.join(directory, name) for name in names)
        directories.append(directory)

    def sync(path):
        if os.path.islink(path):
            return
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    # Concurrent fsyncs let the filesystem batch its log writes; publication is rare.
    with concurrent.futures.ThreadPoolExecutor(16) as pool:
        list(pool.map(sync, files))
        list(pool.map(sync, directories))


def publish(directory, commit, checkout):
    """Publish `commit`'s tree once. `checkout(destination)` writes it; returns the listing.

    Best effort: a busy or existing snapshot is left alone, and errors are reported
    and swallowed, because the review can always check out its head privately.
    """
    try:
        root = _root(directory, create=True)
        if root is None or not PIN.fullmatch(commit):
            return False
        with source_cache._lock(root, commit, write=True) as lock, _inherited(lock):
            entry = root / commit
            if entry.exists():
                return _ready(entry, commit)
            # Git children inherit the EX lock (_inherited), so holding it means no
            # earlier publisher's checkout can still be writing into its staging.
            for old in root.iterdir():
                if _interrupted(old.name, commit):
                    source_cache._directory(old)
                    _remove(old)
            # A fresh name per attempt, so nothing addressed to an earlier attempt lands here.
            stage = root / (commit + ".staging-" + uuid.uuid4().hex)
            stage.mkdir(mode=0o700)
            try:
                listing = checkout(stage / "source")
                (stage / "listing.z").write_bytes(listing)
                (stage / "ready.json").write_text(json.dumps(dict(OWNER, revision=commit)))
                for path, (mode, _, _, size) in parse_listing(listing).items():
                    if mode not in FILE_MODES:
                        continue
                    item = stage / "source" / os.fsdecode(path)
                    info = item.lstat()
                    if not stat.S_ISREG(info.st_mode) or info.st_size != int(size):
                        raise ValueError("snapshot checkout is incomplete")
                for top, dirs, files in os.walk(stage, topdown=False):
                    for name in files:
                        item = os.path.join(top, name)
                        if not os.path.islink(item):
                            os.chmod(item, 0o555 if os.stat(item).st_mode & 0o111 else 0o444)
                    os.chmod(top, 0o555)
                _sync_tree(stage)
                stage.rename(entry)
                source_cache._sync(root)
                return True
            finally:
                if stage.exists():
                    _remove(stage)
    except BlockingIOError:
        return False
    except (OSError, ValueError, RuntimeError) as error:
        _notice(error)
        return False


def _lock_passing():
    """TauCetiTools' git_inputs if its Git launcher passes held locks to Git, else None."""
    try:
        from tauceti_tools import git_inputs
    except ImportError:
        return None
    held = getattr(git_inputs, "_HELD_LOCKS", None)
    return git_inputs if isinstance(held, contextvars.ContextVar) else None


@contextlib.contextmanager
def _inherited(lock):
    """Pass the publication lock to Git children, so it outlives a killed publisher's Git.

    A TauCetiTools without held-lock passing cannot give that guarantee: do not publish."""
    git_inputs = _lock_passing()
    if git_inputs is None:
        raise RuntimeError("this TauCetiTools cannot pass the publication lock to Git")
    token = git_inputs._HELD_LOCKS.set((*git_inputs._HELD_LOCKS.get(), lock))
    try:
        yield
    finally:
        git_inputs._HELD_LOCKS.reset(token)


def link(snapshot, shared, destination):
    """Hard-link each shared (path, size) from `snapshot`'s tree into `destination`.

    Each target must still be a read-only regular file of its blob's size: a cheap
    check that the published file has not been changed, before it is shared again."""
    made = set()
    source = snapshot / "source"
    for path, size in shared:
        name = os.fsdecode(path)
        parent = os.path.dirname(name)
        if parent and parent not in made:
            os.makedirs(os.path.join(destination, parent), exist_ok=True)
            made.add(parent)
        target = os.path.join(source, name)
        info = os.lstat(target)
        if not (stat.S_ISREG(info.st_mode) and not info.st_mode & 0o222 and info.st_size == int(size)):
            raise ValueError(f"tree snapshot file is no longer its published blob: {name}")
        try:
            os.link(target, os.path.join(destination, name), follow_symlinks=False)
        except OSError as error:
            if error.errno in LINK_FALLBACK:
                raise Unshared(f"cannot link into the workspace ({errno.errorcode.get(error.errno)})") from error
            raise


def materialize(directory, head_listing, merge_base, destination, *, checkout_paths, publish_base):
    """Fill the empty `destination` with the head's tree, sharing what a snapshot has.

    `checkout_paths(paths)` writes the head's version of the listed paths into
    `destination`; `publish_base()` publishes the merge base's snapshot. Raises
    Unshared when sharing is impossible, after which the caller must empty
    `destination` and check out the whole head. Returns (linked, checked out).
    """
    try:
        root = _root(directory)
        best = _best(root, head_listing, merge_base) if root is not None else None
        limit = max(REPUBLISH_MIN, REPUBLISH_FRACTION * len(head_listing))
        if best is None or len(best[2]) > limit and best[0] != merge_base:
            publish_base()
            root = _root(directory)
            best = _best(root, head_listing, merge_base) if root is not None else None
        if best is None:
            raise Unshared("no published tree matches the head")
        name, shared, private = best
        try:
            with source_cache._lock(root, name):
                entry = root / name
                if not _ready(entry, name):
                    raise Unshared("the chosen tree was collected")
                link(entry, shared, destination)
        except (BlockingIOError, FileNotFoundError) as error:
            raise Unshared("the chosen tree is busy") from error
        if private:
            checkout_paths(private)
        return len(shared), len(private)
    except (ValueError, OSError) as error:
        raise Unshared(str(error)) from error
    finally:
        try:
            for problem in collect(directory)["errors"]:
                _notice(problem)
        except (OSError, ValueError) as error:
            _notice(error)


def _best(root, head_listing, merge_base):
    """(name, shared, private) for the candidate leaving Git the fewest paths, or None.

    Candidates are the merge base's snapshot and the newest few others: comparing a
    listing costs a read and a dictionary pass, so a few are cheap, and an older PR's
    merge base published recently does not hide a closer snapshot of current main.
    """
    names = _published(root)
    if merge_base in names:
        names.remove(merge_base)
        names.insert(0, merge_base)
    best = None
    for name in names[:CANDIDATES]:
        try:
            split = plan(head_listing, parse_listing((root / name / "listing.z").read_bytes()))
        except (OSError, ValueError):
            continue
        if split is not None and (best is None or len(split[1]) < len(best[2])):
            best = (name, *split)
    return best


def collect(directory, *, now=None, dry=False):
    """Remove unleased snapshots over a day old or beyond the newest KEEP, and old staging.

    The newest snapshot is always kept, however old, so an idle host still shares
    its next review's files."""
    result = dict(removed=[], protected=[], errors=[])
    try:
        root = _root(directory)
    except (OSError, ValueError) as error:
        result["errors"].append(str(error))
        return result
    if root is None:
        return result
    now = time.time() if now is None else now
    try:
        published = _published(root)
        entries = list(root.iterdir())
    except OSError as error:
        result["errors"].append(str(error))
        return result
    for entry in entries:
        pin, _, suffix = entry.name.partition(".")
        if (not PIN.fullmatch(pin) or not (suffix in ("", "trash") or suffix.startswith("staging-"))
                or entry.name in published[:1]):
            continue
        try:
            age = now - entry.lstat().st_mtime
            surplus = entry.name in published[KEEP:] and age > YOUNG
            if age <= PUBLICATION_AGE and not surplus:
                continue
            with source_cache._lock(root, pin, write=True, create=not dry):
                if not _owned(entry, pin):
                    raise ValueError(f"unrecognized tree snapshot: {entry}")
                if not dry:
                    trash = root / (pin + ".trash")
                    if entry != trash:
                        if trash.exists():
                            _remove(trash)
                        entry.rename(trash)
                        source_cache._sync(root)
                    _remove(trash)
                result["removed"].append(str(entry))
        except FileNotFoundError:
            continue
        except BlockingIOError:
            result["protected"].append(str(entry))
        except (OSError, ValueError) as error:
            result["errors"].append(str(error))
    return result
