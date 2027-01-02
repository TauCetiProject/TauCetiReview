#!/usr/bin/env python3
"""PreToolUse hook and kernel read-only sandbox launcher for `tauceti-review --reviewer agy`.

Imported directly by runner/reviewers.py AND staged into a private temp dir (never <cwd>) for
Antigravity's PreToolUse hook, matching `codex exec -s read-only` + `inherit=none`:
- Hook mode rewrites each `run_command` via PreToolUse `overwrite` to exec `--exec <root> -- <cmd>`.
- Launcher mode strips environment secrets, locks `<workspace>` read-only with no `$HOME`/`/etc/bubble`
  or `/proc` access (Linux Landlock / macOS Seatbelt), blocks all sockets and file metadata changes
  (seccomp-BPF / Seatbelt), closes inherited descriptors,
  and fails closed if OS sandboxing is unavailable.

The launcher may run on the system's own python3, so this file is standard library only and avoids
recent syntax and functions; the annotations below are postponed for the same reason.
"""

from __future__ import annotations

import ctypes
import errno
import json
import os
import platform
import shlex
import stat
import struct
import sys

_ALLOWED_TOOLS = frozenset({"read_file", "run_command"})
_READ_FILE_PATH_KEYS = ("Path", "path", "file_path", "AbsolutePath")
# A persistent or daemon terminal would outlive the wrapped command and take later input outside
# the launcher, and BypassSandbox asks agy to skip its own sandbox.
_RUN_COMMAND_FORBIDDEN_ARGS = ("BypassSandbox", "IsDaemon", "RunPersistent", "RequestedTerminalID")

# Linux Landlock & prctl constants (syscall numbers identical on x86_64 and aarch64).
_SYS_LANDLOCK_CREATE_RULESET = 444
_SYS_LANDLOCK_ADD_RULE = 445
_SYS_LANDLOCK_RESTRICT_SELF = 446
_PR_SET_NO_NEW_PRIVS = 38
_PR_SET_SECCOMP = 22
_SECCOMP_MODE_FILTER = 2

_LANDLOCK_CREATE_RULESET_VERSION = 1 << 0
_LANDLOCK_RULE_PATH_BENEATH = 1

_FS_EXECUTE = 1 << 0
_FS_WRITE_FILE = 1 << 1
_FS_READ_FILE = 1 << 2
_FS_READ_DIR = 1 << 3
_FS_ALL_V1 = (1 << 13) - 1
_FS_REFER = 1 << 13
_FS_TRUNCATE = 1 << 14
_FS_IOCTL_DEV = 1 << 15
_NET_BIND_TCP = 1 << 0
_NET_CONNECT_TCP = 1 << 1
_SCOPE_ABSTRACT_UNIX = 1 << 0
_SCOPE_SIGNAL = 1 << 1

# Seccomp classic BPF constants.
_BPF_LD, _BPF_W, _BPF_ABS = 0x00, 0x00, 0x20
_BPF_JMP, _BPF_JEQ, _BPF_JGE, _BPF_K = 0x05, 0x10, 0x30, 0x00
_BPF_RET = 0x06
_SECCOMP_RET_KILL_PROCESS = 0x80000000
_SECCOMP_RET_ERRNO = 0x00050000
_SECCOMP_RET_ALLOW = 0x7FFF0000

# Syscalls the sandboxed command may not make, per architecture. Sockets (and io_uring, which can
# open them) are denied so nothing in the sandbox reaches the network or a Unix socket. Landlock does
# not cover file metadata (chmod, chown, xattrs, timestamps) at any ABI, nor truncate(2) before ABI 3,
# so those are denied here too: otherwise a command could chmod or truncate a file it cannot open for
# writing, such as the read-write review store.
_DENIED_SYSCALLS = (
    "socket", "connect", "sendto", "sendmsg", "bind", "listen", "socketpair", "sendmmsg",
    "io_uring_setup",
    "truncate", "ftruncate",
    "chmod", "fchmod", "fchmodat", "fchmodat2",
    "chown", "fchown", "lchown", "fchownat",
    "setxattr", "lsetxattr", "fsetxattr", "removexattr", "lremovexattr", "fremovexattr",
    "setxattrat", "removexattrat",
    "utime", "utimes", "futimesat", "utimensat",
    "file_setattr",
    # System V IPC and the kernel keyring are shared with every process of the same user and lie
    # outside Landlock's filesystem rules.
    "shmget", "shmat", "shmctl", "shmdt", "msgget", "msgsnd", "msgrcv", "msgctl",
    "semget", "semop", "semctl", "semtimedop",
    "add_key", "request_key", "keyctl",
)
# Landlock scopes signals only from ABI 6 (Linux 6.12). Below that a sandboxed command could signal
# any process of the same user, such as other workers, so the signal syscalls are denied outright.
# fcntl commands that make the kernel send SIGIO (or a chosen signal) to another process when a
# descriptor becomes ready, which would bypass the signal syscall denial. Read tools never use them.
_DENIED_FCNTLS = (8, 10, 15)  # F_SETOWN, F_SETSIG, F_SETOWN_EX
_SIGNAL_SYSCALLS = ("kill", "tkill", "tgkill", "rt_sigqueueinfo", "rt_tgsigqueueinfo", "pidfd_send_signal")
# The only ioctl requests a sandboxed command may make: terminal and descriptor queries that
# ordinary read-only tools use (isatty, window size, bytes readable, close-on-exec, non-blocking).
# Everything else fails with ENOTTY, as it would on a descriptor that does not support it. A
# denylist cannot keep up: many filesystem ioctls (inode flags, attributes, reflinks, btrfs and
# fscrypt controls) need only a read-only descriptor, which Landlock grants on readable files.
# Values are from asm-generic/ioctls.h, which x86_64 and aarch64 share.
_ALLOWED_IOCTLS = (
    0x5401,  # TCGETS
    0x540F,  # TIOCGPGRP
    0x5413,  # TIOCGWINSZ
    0x541B,  # FIONREAD
    0x5421,  # FIONBIO
    0x5450,  # FIONCLEX
    0x5451,  # FIOCLEX
)
_SYSCALL_NUMBERS = {
    # From the kernel's asm/unistd_64.h.
    "x86_64": {
        "socket": 41, "connect": 42, "sendto": 44, "sendmsg": 46, "bind": 49, "listen": 50,
        "socketpair": 53, "sendmmsg": 307, "io_uring_setup": 425,
        "truncate": 76, "ftruncate": 77,
        "chmod": 90, "fchmod": 91, "fchmodat": 268, "fchmodat2": 452,
        "chown": 92, "fchown": 93, "lchown": 94, "fchownat": 260,
        "setxattr": 188, "lsetxattr": 189, "fsetxattr": 190,
        "removexattr": 197, "lremovexattr": 198, "fremovexattr": 199,
        "setxattrat": 463, "removexattrat": 466,
        "utime": 132, "utimes": 235, "futimesat": 261, "utimensat": 280,
        "file_setattr": 469, "ioctl": 16, "fcntl": 72, "prlimit64": 302,
        "shmget": 29, "shmat": 30, "shmctl": 31, "shmdt": 67, "msgget": 68, "msgsnd": 69, "msgrcv": 70,
        "msgctl": 71, "semget": 64, "semop": 65, "semctl": 66, "semtimedop": 220,
        "add_key": 248, "request_key": 249, "keyctl": 250,
        "kill": 62, "tkill": 200, "tgkill": 234, "rt_sigqueueinfo": 129, "rt_tgsigqueueinfo": 297,
        "pidfd_send_signal": 424,
    },
    # From asm-generic/unistd.h. aarch64 has no chmod, chown, lchown, utime, utimes or futimesat.
    "aarch64": {
        "socket": 198, "connect": 203, "sendto": 206, "sendmsg": 211, "bind": 200, "listen": 201,
        "socketpair": 199, "sendmmsg": 269, "io_uring_setup": 425,
        "truncate": 45, "ftruncate": 46,
        "fchmod": 52, "fchmodat": 53, "fchmodat2": 452,
        "fchown": 55, "fchownat": 54,
        "setxattr": 5, "lsetxattr": 6, "fsetxattr": 7,
        "removexattr": 14, "lremovexattr": 15, "fremovexattr": 16,
        "setxattrat": 463, "removexattrat": 466,
        "utimensat": 88,
        "file_setattr": 469, "ioctl": 29, "fcntl": 25, "prlimit64": 261,
        "shmget": 194, "shmat": 196, "shmctl": 195, "shmdt": 197, "msgget": 186, "msgsnd": 189,
        "msgrcv": 188, "msgctl": 187, "semget": 190, "semop": 193, "semctl": 191, "semtimedop": 192,
        "add_key": 217, "request_key": 218, "keyctl": 219,
        "kill": 129, "tkill": 130, "tgkill": 131, "rt_sigqueueinfo": 138, "rt_tgsigqueueinfo": 240,
        "pidfd_send_signal": 424,
    },
}
_SECCOMP_ARCH = {
    # (audit_arch, deny_x32_ge, denied syscall numbers)
    arch: (audit, x32, tuple(nums[name] for name in _DENIED_SYSCALLS if name in nums))
    for arch, audit, x32, nums in (
        ("x86_64", 0xC000003E, 0x40000000, _SYSCALL_NUMBERS["x86_64"]),
        ("aarch64", 0xC00000B7, None, _SYSCALL_NUMBERS["aarch64"]),
    )
}


class _SockFprog(ctypes.Structure):
    _fields_ = [("len", ctypes.c_ushort), ("filter", ctypes.c_void_p)]


def _inside_workspace(raw_path: object, real_root: str) -> tuple[bool, str]:
    if not isinstance(raw_path, str) or not raw_path or "\x00" in raw_path:
        return False, "empty or invalid path"
    if raw_path.startswith("~"):
        return False, f"home-relative path is outside workspace: {raw_path!r}"
    try:
        candidate = raw_path if os.path.isabs(raw_path) else os.path.join(real_root, raw_path)
        resolved = os.path.realpath(candidate)
        if os.path.commonpath([resolved, real_root]) != real_root:
            return False, f"path escapes workspace: {raw_path!r}"
    except (OSError, ValueError) as e:
        return False, f"unresolvable path {raw_path!r}: {e}"
    return True, resolved


def launcher_argv(python: str, launcher: str, real_root: str, cmd: str) -> list[str]:
    """The argv that runs `cmd` in the sandbox. `-I` keeps PYTHON* variables and the user's
    site-packages out of the launcher."""
    return [python, "-I", launcher, "--exec", real_root, "--", cmd]


def decide(
    payload: object,
    workspace_root: str,
    *,
    launcher_path: str | None = None,
    python: str | None = None,
) -> tuple[bool, str, dict | None]:
    """Return `(allowed, reason, overwrite)` for one Antigravity `PreToolUse` payload. `python` is the
    interpreter that runs the launcher (default: this one)."""
    if not isinstance(payload, dict):
        return False, "invalid PreToolUse payload", None
    tool_call = payload.get("toolCall")
    if not isinstance(tool_call, dict):
        return False, "missing toolCall in PreToolUse payload", None
    name = tool_call.get("name")
    args = tool_call.get("args")
    if args is None:
        args = {}
    if not isinstance(args, dict):
        return False, "invalid toolCall.args", None
    if name not in _ALLOWED_TOOLS:
        return False, f"tool {name!r} is disabled in read-only review mode", None

    real_root = os.path.realpath(workspace_root)
    if name == "read_file":
        # Check every path argument the tool might honour, not just the first one present, so a call
        # that names a workspace file under one key and a secret under another is refused.
        present = [k for k in _READ_FILE_PATH_KEYS if k in args]
        if not present:
            return False, "read_file call names no path", None
        for key in present:
            ok, reason = _inside_workspace(args[key], real_root)
            if not ok:
                return False, reason, None
        return True, "", None

    for key in _RUN_COMMAND_FORBIDDEN_ARGS:
        if args.get(key):
            return False, f"{key} is forbidden in read-only review mode", None
    cmd = args.get("CommandLine")
    if not isinstance(cmd, str) or not cmd.strip() or "\x00" in cmd:
        return False, "empty or invalid CommandLine", None

    launcher = os.path.realpath(launcher_path or __file__)
    wrapped = shlex.join(launcher_argv(python or sys.executable, launcher, real_root, cmd))
    return True, "", {"CommandLine": wrapped}


def _clean_exec_env() -> dict[str, str]:
    if sys.platform == "darwin":
        default_path = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
    else:
        default_path = "/usr/local/bin:/usr/bin:/bin"
        if os.path.isdir("/run/current-system/sw/bin"):
            default_path += ":/run/current-system/sw/bin"
    return {
        "PATH": default_path,
        "LC_ALL": "C.UTF-8",
        "TERM": "dumb",
        "NO_COLOR": "1",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
    }


def _apply_linux_landlock(libc: ctypes.CDLL, real_root: str) -> int:
    """Restrict this process with Landlock and return the kernel's Landlock ABI version."""
    abi = libc.syscall(_SYS_LANDLOCK_CREATE_RULESET, None, 0, _LANDLOCK_CREATE_RULESET_VERSION)
    if abi < 1:
        raise RuntimeError(f"Landlock unavailable (abi={abi}, errno={ctypes.get_errno()})")
    if abi < 3:
        # Before ABI 3 (Linux 6.2) Landlock does not restrict truncation, and open(O_TRUNC) on a
        # read-only rule empties any file the user may write, so there is no read-only sandbox.
        raise RuntimeError(f"Landlock ABI {abi} cannot restrict truncation; Linux 6.2 or later is required")

    fs_all = _FS_ALL_V1
    if abi >= 2:
        fs_all |= _FS_REFER
    if abi >= 3:
        fs_all |= _FS_TRUNCATE
    if abi >= 5:
        fs_all |= _FS_IOCTL_DEV
    net_all = (_NET_BIND_TCP | _NET_CONNECT_TCP) if abi >= 4 else 0
    scope_all = (_SCOPE_ABSTRACT_UNIX | _SCOPE_SIGNAL) if abi >= 6 else 0

    if abi < 4:
        attr_bytes = struct.pack("<Q", fs_all)
    elif abi < 6:
        attr_bytes = struct.pack("<QQ", fs_all, net_all)
    else:
        attr_bytes = struct.pack("<QQQ", fs_all, net_all, scope_all)
    attr_buf = ctypes.create_string_buffer(attr_bytes)

    rs_fd = libc.syscall(_SYS_LANDLOCK_CREATE_RULESET, attr_buf, ctypes.c_size_t(len(attr_bytes)), 0)
    if rs_fd < 0:
        raise RuntimeError(f"landlock_create_ruleset failed (errno={ctypes.get_errno()})")

    ro_dir = _FS_READ_FILE | _FS_READ_DIR | _FS_EXECUTE
    ro_file = _FS_READ_FILE | _FS_EXECUTE
    ro_dev = _FS_READ_FILE
    dev_null_access = _FS_READ_FILE | _FS_WRITE_FILE | (_FS_TRUNCATE if abi >= 3 else 0)

    def add_path(path: str, access_dir: int, access_file: int) -> None:
        if not os.path.exists(path):
            return
        fd = os.open(path, os.O_PATH | os.O_CLOEXEC)
        try:
            mode = os.fstat(fd).st_mode
            access = access_dir if stat.S_ISDIR(mode) else access_file
            pb = ctypes.create_string_buffer(struct.pack("<Qi", access, fd))
            rc = libc.syscall(_SYS_LANDLOCK_ADD_RULE, rs_fd, _LANDLOCK_RULE_PATH_BENEATH, pb, 0)
            if rc != 0:
                raise RuntimeError(f"landlock_add_rule({path!r}) failed (errno={ctypes.get_errno()})")
        finally:
            os.close(fd)

    try:
        # Workspace + toolchain binaries/libs only. Omit $HOME, /etc/bubble, /etc/profile.d, and /proc.
        add_path(real_root, ro_dir, ro_file)
        # /nix/store holds every binary and library on NixOS hosts; it is world-readable by design.
        for p in ("/usr", "/bin", "/sbin", "/lib", "/lib64", "/lib32", "/nix/store"):
            add_path(p, ro_dir, ro_file)
        for p in (
            "/etc/ld.so.cache",
            "/etc/ld.so.preload",
            "/etc/ld.so.conf",
            "/etc/ld.so.conf.d",
            "/etc/alternatives",
            "/etc/localtime",
            "/etc/magic",
            "/etc/magic.mime",
        ):
            add_path(p, ro_dir, ro_file)
        for p in ("/dev/zero", "/dev/urandom", "/dev/full"):
            add_path(p, ro_dev, ro_dev)
        if os.path.exists("/dev/null"):
            st = os.lstat("/dev/null")
            if not stat.S_ISCHR(st.st_mode):
                raise RuntimeError("/dev/null is not a character device")
            add_path("/dev/null", dev_null_access, dev_null_access)

        if libc.syscall(_SYS_LANDLOCK_RESTRICT_SELF, rs_fd, 0) != 0:
            raise RuntimeError(f"landlock_restrict_self failed (errno={ctypes.get_errno()})")
    finally:
        os.close(rs_fd)
    return abi


def _bpf(code: int, jt: int, jf: int, k: int) -> bytes:
    return struct.pack("@HBBI", code, jt, jf, k)


def _seccomp_program(mach: str, *, deny_signals: bool = False) -> list[bytes]:
    """The classic-BPF filter for `mach`: kill foreign ABIs, EPERM the denied syscalls, and allow only
    the listed ioctls."""
    audit_arch, x32_ge, deny_nrs = _SECCOMP_ARCH[mach]
    if deny_signals:
        deny_nrs = (*deny_nrs, *(_SYSCALL_NUMBERS[mach][name] for name in _SIGNAL_SYSCALLS))
    ioctl_nr = _SYSCALL_NUMBERS[mach]["ioctl"]
    # Instructions as (code, true_label, false_label, k); a label is a name or None (fall through).
    insns: list[tuple[int, str | None, str | None, int]] = []
    labels: dict[str, int] = {}

    def emit(code, k=0, jt=None, jf=None):
        insns.append((code, jt, jf, k))

    def label(name):
        labels[name] = len(insns)

    # seccomp_data: nr (u32) at 0, arch (u32) at 4, ip (u64) at 8, args[6] (u64 each) from 16.
    emit(_BPF_LD | _BPF_W | _BPF_ABS, 4)
    emit(_BPF_JMP | _BPF_JEQ | _BPF_K, audit_arch, jf="kill")
    emit(_BPF_LD | _BPF_W | _BPF_ABS, 0)
    if x32_ge is not None:
        # x32 syscalls (0x40000000 and up) would slip past every number below.
        emit(_BPF_JMP | _BPF_JGE | _BPF_K, x32_ge, jt="kill")
    for nr in deny_nrs:
        emit(_BPF_JMP | _BPF_JEQ | _BPF_K, nr, jt="deny")
    emit(_BPF_JMP | _BPF_JEQ | _BPF_K, ioctl_nr, jt="ioctl")
    emit(_BPF_JMP | _BPF_JEQ | _BPF_K, _SYSCALL_NUMBERS[mach]["fcntl"], jt="fcntl")
    emit(_BPF_JMP | _BPF_JEQ | _BPF_K, _SYSCALL_NUMBERS[mach]["prlimit64"], jt="prlimit")
    emit(_BPF_RET | _BPF_K, _SECCOMP_RET_ALLOW)
    label("prlimit")
    # prlimit64 on another process could lower its CPU limit and so have the kernel kill it.
    # glibc's getrlimit and setrlimit call it with pid 0 (this process), which stays allowed.
    emit(_BPF_LD | _BPF_W | _BPF_ABS, 16)
    emit(_BPF_JMP | _BPF_JEQ | _BPF_K, 0, jf="deny")
    emit(_BPF_LD | _BPF_W | _BPF_ABS, 20)
    emit(_BPF_JMP | _BPF_JEQ | _BPF_K, 0, jf="deny")
    emit(_BPF_RET | _BPF_K, _SECCOMP_RET_ALLOW)
    label("fcntl")
    emit(_BPF_LD | _BPF_W | _BPF_ABS, 16 + 8 * 1)
    for cmd in _DENIED_FCNTLS:
        emit(_BPF_JMP | _BPF_JEQ | _BPF_K, cmd, jt="deny")
    emit(_BPF_RET | _BPF_K, _SECCOMP_RET_ALLOW)
    label("ioctl")
    # The request is an unsigned int, so its low 32 bits (little-endian) are the whole value.
    emit(_BPF_LD | _BPF_W | _BPF_ABS, 16 + 8 * 1)
    for req in _ALLOWED_IOCTLS:
        emit(_BPF_JMP | _BPF_JEQ | _BPF_K, req, jt="allow")
    emit(_BPF_RET | _BPF_K, _SECCOMP_RET_ERRNO | errno.ENOTTY)
    label("allow")
    emit(_BPF_RET | _BPF_K, _SECCOMP_RET_ALLOW)
    label("deny")
    emit(_BPF_RET | _BPF_K, _SECCOMP_RET_ERRNO | errno.EPERM)
    label("kill")
    emit(_BPF_RET | _BPF_K, _SECCOMP_RET_KILL_PROCESS)

    prog = []
    for i, (code, jt, jf, k) in enumerate(insns):
        off_t = 0 if jt is None else labels[jt] - i - 1
        off_f = 0 if jf is None else labels[jf] - i - 1
        if not (0 <= off_t <= 255 and 0 <= off_f <= 255):
            raise RuntimeError("seccomp jump out of range")
        prog.append(_bpf(code, off_t, off_f, k))
    return prog


def _apply_linux_seccomp(libc: ctypes.CDLL, *, deny_signals: bool = False) -> None:
    mach = platform.machine().lower()
    if mach not in _SECCOMP_ARCH:
        raise RuntimeError(f"unsupported architecture for seccomp sandbox: {mach!r}")
    prog = _seccomp_program(mach, deny_signals=deny_signals)
    buf = ctypes.create_string_buffer(b"".join(prog))
    fprog = _SockFprog(len(prog), ctypes.addressof(buf))
    if libc.prctl(_PR_SET_SECCOMP, _SECCOMP_MODE_FILTER, ctypes.byref(fprog), 0, 0) != 0:
        raise RuntimeError(f"PR_SET_SECCOMP failed (errno={ctypes.get_errno()})")


def _darwin_seatbelt_profile(real_root: str) -> str:
    if any(ord(c) < 32 or c in ('"', "\\") for c in real_root):
        raise ValueError(f"unsafe workspace path for Seatbelt profile: {real_root!r}")
    ro_subpaths = [
        real_root,
        "/usr",
        "/bin",
        "/sbin",
        "/System",
        "/Library/Apple",
        "/opt/homebrew",
        "/usr/local",
    ]
    subpath_rules = " ".join(f'(subpath "{p}")' for p in ro_subpaths if os.path.exists(p))
    return (
        "(version 1)"
        "(deny default)"
        "(allow process-exec process-fork signal (target self))"
        "(allow sysctl-read)"
        "(allow file-read-metadata)"
        f"(allow file-read* {subpath_rules} "
        '(literal "/dev/null") (literal "/dev/zero") (literal "/dev/urandom"))'
        '(allow file-write* (literal "/dev/null"))'
    )


def _enter_new_session() -> None:
    """Make this process the leader of a new session, forking first if it already leads a process
    group (setsid(2) refuses a group leader). The parent only waits and passes on the exit status."""
    if os.getsid(0) == os.getpid():
        return
    if os.getpgrp() == os.getpid():
        pid = os.fork()
        if pid:
            _, status = os.waitpid(pid, 0)
            os._exit(os.WEXITSTATUS(status) if os.WIFEXITED(status) else 128 + os.WTERMSIG(status))
    os.setsid()


def _exec_sandboxed(workspace_root: str, cmd: str) -> int:
    real_root = os.path.realpath(workspace_root)
    if not os.path.isdir(real_root):
        print(f"agy_review_guard: invalid workspace root {workspace_root!r}", file=sys.stderr)
        return 126
    clean_env = _clean_exec_env()
    # Descriptors agy left open (a socket, a writable file) would carry access the sandbox denies.
    os.closerange(3, os.sysconf("SC_OPEN_MAX") if hasattr(os, "sysconf") else 1024)

    if sys.platform.startswith("linux"):
        try:
            libc = ctypes.CDLL("libc.so.6", use_errno=True)
            libc.syscall.restype = ctypes.c_long
            if libc.prctl(_PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0:
                raise RuntimeError(f"PR_SET_NO_NEW_PRIVS failed (errno={ctypes.get_errno()})")
            # A session of its own, so job-control signals (SIGHUP, SIGCONT to orphaned groups)
            # that the kernel sends when the command exits stay inside the sandbox.
            _enter_new_session()
            abi = _apply_linux_landlock(libc, real_root)
            _apply_linux_seccomp(libc, deny_signals=abi < 6)
        except Exception as e:
            print(f"agy_review_guard: kernel read-only sandbox unavailable: {e}", file=sys.stderr)
            return 126
        os.chdir(real_root)
        os.execvpe("/bin/sh", ["/bin/sh", "-c", cmd], clean_env)

    if sys.platform == "darwin":
        if not os.path.isfile("/usr/bin/sandbox-exec"):
            print("agy_review_guard: /usr/bin/sandbox-exec unavailable", file=sys.stderr)
            return 126
        try:
            profile = _darwin_seatbelt_profile(real_root)
        except Exception as e:
            print(f"agy_review_guard: Seatbelt profile error: {e}", file=sys.stderr)
            return 126
        os.chdir(real_root)
        os.execvpe("/usr/bin/sandbox-exec", ["/usr/bin/sandbox-exec", "-p", profile, "/bin/sh", "-c", cmd], clean_env)

    print(f"agy_review_guard: unsupported platform {sys.platform!r}", file=sys.stderr)
    return 126


def main() -> int:
    if len(sys.argv) >= 5 and sys.argv[1] == "--exec" and sys.argv[3] == "--":
        return _exec_sandboxed(sys.argv[2], sys.argv[4])

    if len(sys.argv) < 2:
        print(json.dumps({"decision": "deny", "reason": "missing workspace root argument"}))
        return 0
    try:
        payload = json.load(sys.stdin)
    except Exception as e:
        print(json.dumps({"decision": "deny", "reason": f"malformed PreToolUse JSON: {e}"}))
        return 0
    launcher = sys.argv[2] if len(sys.argv) > 2 else os.path.realpath(__file__)
    python = sys.argv[3] if len(sys.argv) > 3 else None
    ok, reason, overwrite = decide(payload, sys.argv[1], launcher_path=launcher, python=python)
    if ok:
        resp: dict[str, object] = {"decision": "allow"}
        if overwrite:
            resp["overwrite"] = overwrite
        print(json.dumps(resp))
    else:
        print(json.dumps({"decision": "deny", "reason": reason}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
