"""Review input trees: shared read-only files by hard link, else private copies.

A tree whose root directory and file both grant no write permission is treated as
an immutable publication (the host's roadmap snapshot, the exact Mathlib source
cache, which publish every directory 0555 and file 0444/0555): such a file is
hard-linked into the workspace, so a review costs
directory entries instead of new inodes and data writes. Every other file is
copied, sharing extents through reflinks where the filesystem supports them, and
made writable for its private owner as before. A hard link is the same inode as
the shared file, so nothing here ever changes the mode or contents of a linked
file; reviewers reach the workspace only through read-only tools and sandboxes
(Codex's read-only sandbox mounts the filesystem read-only, refusing chmod too).
"""
import errno
import os
import shutil
import stat
import sys

# A link that fails for these reasons is retried as a copy: another filesystem or
# mount (EXDEV, as for a container bind mount), a filesystem without hard links,
# protected_hardlinks refusing another user's file, or the inode's link limit.
LINK_FALLBACK = frozenset({errno.EXDEV, errno.EPERM, errno.EACCES, errno.EMLINK,
                           errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENOSYS})


def copy_file(src, dst):
    cloned = False
    if sys.platform == "linux" and stat.S_ISREG(os.stat(src).st_mode):
        import fcntl
        try:
            with open(src, "rb") as incoming, open(dst, "wb") as outgoing:
                fcntl.ioctl(outgoing.fileno(), 0x40049409, incoming.fileno())  # Linux FICLONE
            cloned = True
        except OSError:
            pass
    if not cloned:
        shutil.copyfile(src, dst)
    # Metadata errors stay visible; they must not trigger a second data copy into
    # a destination whose immutable source mode may already have been restored.
    try:
        shutil.copystat(src, dst)
    finally:
        os.chmod(dst, stat.S_IMODE(os.stat(dst).st_mode) | stat.S_IWUSR)
    return dst


def read_only(info):
    """A regular file nobody may write through its mode: safe to share by hard link."""
    return stat.S_ISREG(info.st_mode) and not info.st_mode & 0o222


class Linker:
    """A copytree copy function that links read-only files and copies the rest.

    After the first link refused for a filesystem reason, the rest of the tree is
    copied without retrying: the source and destination are on different mounts.
    """

    def __init__(self):
        self.linked = self.copied = 0
        self.linking = hasattr(os, "link")

    def __call__(self, src, dst):
        if self.linking and read_only(os.lstat(src)):
            try:
                os.link(src, dst, follow_symlinks=False)
                self.linked += 1
                return dst
            except OSError as error:
                if error.errno not in LINK_FALLBACK:
                    raise
                if error.errno != errno.EMLINK:
                    self.linking = False
        self.copied += 1
        return copy_file(src, dst)


def repair_directories(dst):
    # copytree restores directory modes as it finishes each child. Repair partial
    # copies too, so normal cleanup and a private-fetch retry can remove them.
    # Directories are always private to the workspace; files may be shared links,
    # whose modes are never changed here.
    for directory, _, _ in os.walk(dst):
        os.chmod(directory, stat.S_IMODE(os.stat(directory).st_mode) | stat.S_IRWXU)


def copy_tree(src, dst, *, ignore_extra=(), share=True):
    """Stage `src` at `dst`: read-only files by hard link when `share` and `src` itself is
    read-only (a published tree, not someone's working checkout), others copied."""
    share = share and not os.stat(src).st_mode & 0o222
    os.makedirs(dst)  # Refuse existing destinations before touching their permissions.
    try:
        shutil.copytree(src, dst, dirs_exist_ok=True, symlinks=True,
                        copy_function=Linker() if share else copy_file,
                        ignore=shutil.ignore_patterns(".git", *ignore_extra))
    finally:
        repair_directories(dst)
