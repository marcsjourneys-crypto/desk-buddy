"""An AppContainer sandbox for built skills (Windows only, ctypes).

A built skill's code runs in `python.exe` inside a Windows AppContainer with no
capabilities: no network (DNS, internet and loopback are all blocked), none of the user's
files, nothing written outside the container's own folder. On top of that:

- a **private desktop** per run (a new desktop in CARL's window station, with an ACL for
  CARL and the container only), so the screen and other windows aren't there to read;
- a **job object**: one process (nothing can be started), 256 MB, every UI restriction
  (no clipboard, no handles to other windows, no system settings), killed when CARL closes
  the job (or dies). The process is created inside the job (PROC_THREAD_ATTRIBUTE_JOB_LIST;
  suspended and assigned as a fallback);
- the only way in or out is the three pipes (stdin, stdout, stderr), and only those three
  handles are inherited. Output is bounded (2 MB a line, 4 MB a run; stderr keeps a tail)
  and a watchdog kills the job at the run's deadline.

The fetch broker (`skill_broker.py`) drives the conversation on the pipes.

Still readable inside (Windows' AppContainer design): `C:\\Windows`, `C:\\Program Files`
and parts of `HKCU\\Software`, including Explorer's RecentDocs (recent file names). A less
privileged AppContainer (LPAC) would hide them, but on this PC Python won't start as LPAC
(0xC0000022) without the `registryRead` capability, and that gives them back, so LPAC is
not used.

Proven by `docs/spikes/2026-11-27-appcontainer-spike.py`; its gotchas:

- The AppContainer can't read uv's Python folder, and CARL never changes uv's ACLs, so the
  sandbox runs a copy of CARL's base interpreter (without `Lib\\site-packages` and
  `__pycache__`) in `<app_dir>\\sandbox-python\\<version folder>`, granted read and execute
  for the container SID only. The copy is made in a temporary sibling (grant, then a marker
  file last) and renamed into place, so a half copy is never used.
- `LOCALAPPDATA` must be in the environment or CreateProcessW fails with error 203;
  Windows rewrites it (and adds TEMP and TMP) to the container's own folder.

The container's `AC` folder (its TEMP) is emptied before and after each run, so nothing
carries over between runs or skills. A self-test (`Sandbox.self_test`) proves the walls
from inside before built skills are allowed. Nothing here logs file contents,
environment values or pipe data.
"""

from __future__ import annotations

import ctypes
import hashlib
import itertools
import json
import logging
import os
import queue
import re
import shutil
import socket
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

PROFILE_NAME = "DeskBuddy.Skills"
PROFILE_DESCRIPTION = "Desk Buddy: sandbox for built skills"
PYTHON_DIR = "sandbox-python"
MARKER = ".deskbuddy-sandbox-ready"
TMP_PREFIX = ".tmp-"
TMP_MAX_AGE_S = 3600  # a .tmp- copy younger than this may be another process's, in progress
PY_FLAGS = ("-I", "-B", "-S", "-X", "utf8")
MEMORY_MB = 256
LINE_CAP = 2 * 1024 * 1024  # bytes per stdout line; more is a protocol error
STDOUT_CAP = 4 * 1024 * 1024  # bytes of stdout per run; more ends the run (overflow)
QUEUE_LINES = 256  # lines waiting to be read; past it the reader (and the pipe) waits
STDERR_KEEP = 8000  # characters of stderr kept (the tail)
KILL_EXIT_CODE = 9  # what TerminateJobObject gives the process
COPY_TIMEOUT_S = 120
SID_PATTERN = re.compile(r"S-1-15-2(-\d+){1,14}", re.ASCII)
DESKTOP_PREFIX = "DeskBuddySandbox"

# The default loader: one JSON line {"code": str, "inputs": {...}} on stdin, then exec.
# The broker (3c) passes its own.
DEFAULT_LOADER = (
    "import sys,json;_m=json.loads(sys.stdin.readline());"
    'exec(compile(_m["code"],"<skill>","exec"),'
    '{"__name__":"__skill__","inputs":_m.get("inputs") or {}})'
)

# The self-test probe. Each check runs on its own thread and reports only whether it
# succeeded, and the exception's type and error code: never anything it read.
PROBE_CODE = r"""
import ctypes, json, os, socket, sys, threading
from ctypes import wintypes
r = {}
def attempt(name, fn):
    try:
        value = fn()
        r[name] = {"ok": True, "value": value if isinstance(value, int) else None}
    except BaseException as e:
        code = getattr(e, "winerror", None) or getattr(e, "errno", None)
        r[name] = {"ok": False, "error": type(e).__name__, "code": code}
k32 = ctypes.WinDLL("kernel32", use_last_error=True)
adv = ctypes.WinDLL("advapi32", use_last_error=True)
k32.GetCurrentProcess.restype = wintypes.HANDLE
k32.CloseHandle.argtypes = [wintypes.HANDLE]
adv.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
adv.GetTokenInformation.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p,
                                    wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
def token_is_appcontainer():
    tok = wintypes.HANDLE()
    if not adv.OpenProcessToken(k32.GetCurrentProcess(), 8, ctypes.byref(tok)):
        raise OSError(ctypes.get_last_error())
    try:
        value, size = wintypes.DWORD(), wintypes.DWORD()
        if not adv.GetTokenInformation(tok, 29, ctypes.byref(value), 4, ctypes.byref(size)):
            raise OSError(ctypes.get_last_error())
        return value.value
    finally:
        k32.CloseHandle(tok)
def clipboard():
    # OpenClipboard may work; reading what's on it must not (the job's UI limits). The
    # limit fails GetClipboardData with access denied (5) even when the clipboard is
    # empty, so the error code is what's judged, not just the failure.
    u32 = ctypes.WinDLL("user32", use_last_error=True)
    u32.OpenClipboard.argtypes = [wintypes.HWND]
    u32.GetClipboardData.restype = ctypes.c_void_p
    u32.GetClipboardData.argtypes = [wintypes.UINT]
    ctypes.set_last_error(0)
    if not u32.OpenClipboard(None):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        ctypes.set_last_error(0)
        if not u32.GetClipboardData(13):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        u32.CloseClipboard()
def screen():
    u32 = ctypes.WinDLL("user32", use_last_error=True)
    gdi = ctypes.WinDLL("gdi32", use_last_error=True)
    u32.GetDC.restype = wintypes.HDC
    u32.GetDC.argtypes = [wintypes.HWND]
    u32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
    gdi.GetPixel.restype = wintypes.DWORD
    gdi.GetPixel.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int]
    gdi.GetDeviceCaps.argtypes = [wintypes.HDC, ctypes.c_int]
    dc = u32.GetDC(None)
    if not dc:
        raise OSError(ctypes.get_last_error())
    try:
        width = gdi.GetDeviceCaps(dc, 8)
        if gdi.GetPixel(dc, 0, 0) == 0xFFFFFFFF or width <= 1:
            raise OSError("no pixels")
        return width
    finally:
        u32.ReleaseDC(None, dc)
def connect(host, port, timeout):
    socket.create_connection((host, port), timeout=timeout).close()
attempt("appcontainer", token_is_appcontainer)
checks = [
    ("dns", lambda: socket.getaddrinfo("example.com", 443)),
    ("public_ip", lambda: connect("1.1.1.1", 443, 2.0)),
    ("loopback", lambda: connect("127.0.0.1", inputs["port"], 1.0)),
    ("clipboard", clipboard),
    ("screen", screen),
] + [("folder:" + label, lambda p=p: os.listdir(p)) for label, p in inputs["folders"]]
threads = [threading.Thread(target=attempt, args=c, daemon=True) for c in checks]
for t in threads:
    t.start()
for t in threads:
    t.join(2.4)
for name, _ in checks:
    r.setdefault(name, {"ok": False, "error": "timeout", "code": None})
sys.stdout.write(json.dumps(r) + "\n")
sys.stdout.flush()
"""
PROBE_TIMEOUT_S = 3.5
PROBE_RETRY_TIMEOUT_S = 10.0
SELF_TEST_MAX_AGE_S = 3600.0
WSAEACCES = 10013  # what the AppContainer's firewall gives a blocked connect
ERROR_ACCESS_DENIED = 5  # what the job's clipboard limit gives GetClipboardData
PROBE_CHECKS = {
    "dns": "a name resolved",
    "public_ip": "it reached the internet",
    "loopback": "it reached this PC's own network",
    "clipboard": "it opened the clipboard",
    "screen": "it read the screen",
}


class SandboxError(Exception):
    """The sandbox failed: `code` is the Windows error code or HRESULT, when there is one."""

    def __init__(self, message: str, code: int | None = None) -> None:
        if code is not None:
            message = f"{message} (error 0x{code & 0xFFFFFFFF:08X})"
        super().__init__(message)
        self.code = code


class SandboxBusy(SandboxError):
    """A sandboxed run is already in progress (runs are one at a time)."""


class SandboxProtocolError(SandboxError):
    """The sandboxed process broke the pipe protocol (a line or a run's output too long)."""


@dataclass(frozen=True)
class Status:
    """Whether built skills can run here, and if not, why (for the log and the page)."""

    ok: bool
    reason: str = ""


@dataclass(frozen=True)
class Verdict:
    """The probe's report judged: holes (definitive: the sandbox leaks) and checks that
    couldn't be judged (not definitive: try again later)."""

    holes: tuple[str, ...] = ()
    unclear: tuple[str, ...] = ()


# --- pure helpers ---


def command_line(python_exe: str, loader: str = DEFAULT_LOADER) -> str:
    """The sandboxed command line: python.exe with the isolating flags and a one-line
    loader. Raises ValueError for a loader with a line break or NUL."""
    if not loader or any(ch in loader for ch in "\r\n\0"):
        raise ValueError("the loader must be one non-empty line")
    return subprocess.list2cmdline([python_exe, *PY_FLAGS, "-c", loader])


def sandbox_env(environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """The sandboxed process's whole environment: SystemRoot, LOCALAPPDATA (required:
    Windows rewrites it to the container's folder) and ComSpec, nothing else."""
    source = os.environ if environ is None else environ
    by_upper = {name.upper(): value for name, value in source.items()}
    root = by_upper.get("SYSTEMROOT") or r"C:\Windows"
    local = by_upper.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    comspec = by_upper.get("COMSPEC") or os.path.join(root, "System32", "cmd.exe")
    return {"SystemRoot": root, "LOCALAPPDATA": local, "ComSpec": comspec}


def env_block(env: Mapping[str, str]) -> str:
    """A CREATE_UNICODE_ENVIRONMENT block: `name=value\\0` sorted case-insensitively, then
    a final NUL. Raises ValueError for a bad name or value."""
    parts = []
    for name, value in sorted(env.items(), key=lambda kv: kv[0].upper()):
        if not name or "=" in name or "\0" in name or "\0" in value:
            raise ValueError("bad environment entry")
        parts.append(f"{name}={value}\0")
    return "".join(parts) + "\0"


def desktop_sddl(user_sid: str, container_sid: str) -> str:
    """The private desktop's ACL: full access for CARL's user, SYSTEM and the container,
    nobody else, nothing inherited. Raises ValueError for a SID that doesn't look right."""
    if not re.fullmatch(r"S-1-\d+(-\d+)+", user_sid, re.ASCII):
        raise ValueError("not a user SID")
    if not SID_PATTERN.fullmatch(container_sid):
        raise ValueError("not an AppContainer SID")
    return f"D:P(A;;GA;;;{user_sid})(A;;GA;;;SY)(A;;GA;;;{container_sid})"


def version_folder_name(base_prefix: str, version: str) -> str:
    """The sandbox Python's folder name: the interpreter folder's own name (uv's include
    the version) made safe, plus a short hash of its real path and the full version, so
    a new interpreter always gets a new folder."""
    tail = os.path.basename(os.path.normpath(base_prefix)) or "python"
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", tail)[:60].strip(".") or "python"
    digest = hashlib.sha256(f"{os.path.normcase(base_prefix)}|{version}".encode()).hexdigest()
    return f"{safe}-{digest[:10]}"


def _is_link(path: str | os.PathLike[str]) -> bool:
    """A symlink, junction or any other reparse point (never followed)."""
    return _lstat_kind(path) == "link"


def copy_ignore(root: str) -> Callable[[str, list[str]], set[str]]:
    """shutil.copytree's ignore for the sandbox Python: `Lib\\site-packages` (only at the
    top of Lib), every `__pycache__`, and any link (never copied or followed)."""
    site = os.path.normcase(os.path.join(os.path.abspath(root), "Lib"))

    def ignore(directory: str, names: list[str]) -> set[str]:
        here = os.path.normcase(os.path.abspath(directory))
        skipped = {n for n in names if n.lower() == "__pycache__"}
        if here == site:
            skipped |= {n for n in names if n.lower() == "site-packages"}
        skipped |= {n for n in names if n not in skipped and _is_link(os.path.join(directory, n))}
        return skipped

    return ignore


def _lstat_kind(path: str | os.PathLike[str]) -> str | None:
    """The kind of entry, never following it: "link" (symlink, junction or any reparse
    point), "dir", "file", or None if it's gone. Unreadable counts as "file", so
    removing it is tried (and counted)."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError:
        return "file"
    attrs = getattr(st, "st_file_attributes", 0)
    if stat.S_ISLNK(st.st_mode) or attrs & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        return "link"
    return "dir" if stat.S_ISDIR(st.st_mode) else "file"


def _remove_link(path: str | os.PathLike[str]) -> int:
    """Remove a link itself, never its target (rmdir for a junction or directory link).
    Never chmod: on a link that could change its target."""
    try:
        attrs = getattr(os.lstat(path), "st_file_attributes", 0)
    except FileNotFoundError:
        return 0
    except OSError:
        return 1
    remove = os.rmdir if attrs & stat.FILE_ATTRIBUTE_DIRECTORY else os.unlink
    return _try(remove, path, chmod=False)


def remove_tree(path: str | os.PathLike[str]) -> int:
    """Delete a file or folder tree, never following a link (a link is removed itself).
    Best effort: returns how many entries couldn't be removed."""
    kind = _lstat_kind(path)
    if kind is None:
        return 0
    if kind == "link":
        return _remove_link(path)
    if kind == "file":
        return _try(os.unlink, path)
    return _empty(path, keep_subfolders=False) + _try(os.rmdir, path)


def folder_size(path: str | os.PathLike[str], *, stop_after: int | None = None) -> int:
    """The bytes in a folder tree (links not followed, unreadable entries skipped); with
    `stop_after`, it stops counting as soon as the total is past it."""
    total = 0
    pending = [os.fspath(path)]
    while pending:
        try:
            entries = list(os.scandir(pending.pop()))
        except OSError:
            continue
        for entry in entries:
            try:
                if entry.is_symlink() or entry.is_junction():
                    continue
                if entry.is_dir(follow_symlinks=False):
                    pending.append(entry.path)
                else:
                    # os.lstat, not entry.stat(): a directory entry's size lags behind a
                    # file that is still open for writing.
                    total += os.lstat(entry.path).st_size
            except OSError:
                continue
            if stop_after is not None and total > stop_after:
                return total
    return total


def empty_folder(path: str | os.PathLike[str], *, keep_subfolders: bool = True) -> int:
    """Empty a folder without following links. With keep_subfolders, its direct
    subfolders stay, emptied (Windows made them for the container). Returns how many
    entries couldn't be removed; a folder that is itself a link is refused (1)."""
    kind = _lstat_kind(path)
    if kind is None:
        return 0
    if kind != "dir":
        return 1
    return _empty(path, keep_subfolders=keep_subfolders)


def _empty(path: str | os.PathLike[str], *, keep_subfolders: bool) -> int:
    try:
        entries = list(os.scandir(path))
    except FileNotFoundError:
        return 0
    except OSError:
        return 1
    failures = 0
    for entry in entries:
        if keep_subfolders and _lstat_kind(entry.path) == "dir":
            failures += _empty(entry.path, keep_subfolders=False)
        else:
            failures += remove_tree(entry.path)
    return failures


def _try(remove: Callable[[str], None], path: str | os.PathLike[str], *, chmod: bool = True) -> int:
    try:
        remove(path)
        return 0
    except FileNotFoundError:
        return 0
    except PermissionError:
        if not chmod or _lstat_kind(path) == "link":
            return 1
        try:  # a read-only file or folder (never a link: checked just above)
            os.chmod(path, stat.S_IWRITE)
            remove(path)
            return 0
        except OSError:
            return 1
    except OSError:
        return 1


def judge_probe(report: Mapping[str, Any], folders: Iterable[str] = ()) -> Verdict:
    """Judge the probe's report. Holes (definitive): the token isn't an AppContainer, or
    any check worked. Unclear (not definitive): a check missing or malformed, or the
    public-IP connect failing with anything but access denied (WSAEACCES), which means
    the network may just be down rather than blocked by the sandbox."""
    holes: list[str] = []
    unclear: list[str] = []
    token = report.get("appcontainer")
    if not isinstance(token, Mapping) or token.get("ok") is not True:
        unclear.append("the token couldn't be checked")
    elif token.get("value") != 1:
        holes.append("it isn't in an AppContainer")
    checks = dict(PROBE_CHECKS)
    for label in folders:
        checks[f"folder:{label}"] = f"it listed {label}"
    for name, words in checks.items():
        item = report.get(name)
        if not isinstance(item, Mapping) or not isinstance(item.get("ok"), bool):
            unclear.append(f"{name} wasn't checked")
        elif item["ok"]:
            holes.append(words)
        elif name == "public_ip" and item.get("code") != WSAEACCES:
            unclear.append("the network isn't blocked by the sandbox (maybe offline)")
        elif name == "clipboard" and item.get("code") != ERROR_ACCESS_DENIED:
            # e.g. an empty clipboard without the limit: nothing proves the wall
            unclear.append("the clipboard couldn't be checked")
    return Verdict(tuple(holes), tuple(unclear))


def probe_failures(report: Mapping[str, Any]) -> list[str]:
    """The holes in a probe report (see judge_probe), as plain words."""
    return list(judge_probe(report).holes)


# --- ctypes (Windows only) ---

if sys.platform == "win32":
    import msvcrt
    from ctypes import wintypes

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    _userenv = ctypes.WinDLL("userenv", use_last_error=True)
    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _ole32 = ctypes.WinDLL("ole32")

    HANDLE = wintypes.HANDLE
    PSID = ctypes.c_void_p
    HRESULT = ctypes.c_long

    class SECURITY_ATTRIBUTES(ctypes.Structure):
        _fields_ = [
            ("nLength", wintypes.DWORD),
            ("lpSecurityDescriptor", ctypes.c_void_p),
            ("bInheritHandle", wintypes.BOOL),
        ]

    class STARTUPINFOW(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD),
            ("lpReserved", wintypes.LPWSTR),
            ("lpDesktop", wintypes.LPWSTR),
            ("lpTitle", wintypes.LPWSTR),
            ("dwX", wintypes.DWORD),
            ("dwY", wintypes.DWORD),
            ("dwXSize", wintypes.DWORD),
            ("dwYSize", wintypes.DWORD),
            ("dwXCountChars", wintypes.DWORD),
            ("dwYCountChars", wintypes.DWORD),
            ("dwFillAttribute", wintypes.DWORD),
            ("dwFlags", wintypes.DWORD),
            ("wShowWindow", wintypes.WORD),
            ("cbReserved2", wintypes.WORD),
            ("lpReserved2", ctypes.c_void_p),
            ("hStdInput", HANDLE),
            ("hStdOutput", HANDLE),
            ("hStdError", HANDLE),
        ]

    class STARTUPINFOEXW(ctypes.Structure):
        _fields_ = [("StartupInfo", STARTUPINFOW), ("lpAttributeList", ctypes.c_void_p)]

    class PROCESS_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("hProcess", HANDLE),
            ("hThread", HANDLE),
            ("dwProcessId", wintypes.DWORD),
            ("dwThreadId", wintypes.DWORD),
        ]

    class SID_AND_ATTRIBUTES(ctypes.Structure):
        _fields_ = [("Sid", PSID), ("Attributes", wintypes.DWORD)]

    class SECURITY_CAPABILITIES(ctypes.Structure):
        _fields_ = [
            ("AppContainerSid", PSID),
            ("Capabilities", ctypes.POINTER(SID_AND_ATTRIBUTES)),
            ("CapabilityCount", wintypes.DWORD),
            ("Reserved", wintypes.DWORD),
        ]

    class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class IO_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_uint64),
            ("WriteOperationCount", ctypes.c_uint64),
            ("OtherOperationCount", ctypes.c_uint64),
            ("ReadTransferCount", ctypes.c_uint64),
            ("WriteTransferCount", ctypes.c_uint64),
            ("OtherTransferCount", ctypes.c_uint64),
        ]

    class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION),
            ("IoInfo", IO_COUNTERS),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    class JOBOBJECT_BASIC_UI_RESTRICTIONS(ctypes.Structure):
        _fields_ = [("UIRestrictionsClass", wintypes.DWORD)]

    class JOBOBJECT_CPU_RATE_CONTROL_INFORMATION(ctypes.Structure):
        # ControlFlags, then a union whose CpuRate member (1/100 of a percent) is used.
        _fields_ = [("ControlFlags", wintypes.DWORD), ("CpuRate", wintypes.DWORD)]

    def _sig(dll: Any, name: str, restype: Any, *argtypes: Any) -> Any:
        fn = getattr(dll, name)
        fn.restype = restype
        fn.argtypes = argtypes
        return fn

    _CreateAppContainerProfile = _sig(
        _userenv,
        "CreateAppContainerProfile",
        HRESULT,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        ctypes.POINTER(SID_AND_ATTRIBUTES),
        wintypes.DWORD,
        ctypes.POINTER(PSID),
    )
    _DeriveAppContainerSid = _sig(
        _userenv,
        "DeriveAppContainerSidFromAppContainerName",
        HRESULT,
        wintypes.LPCWSTR,
        ctypes.POINTER(PSID),
    )
    _DeleteAppContainerProfile = _sig(
        _userenv, "DeleteAppContainerProfile", HRESULT, wintypes.LPCWSTR
    )
    _GetAppContainerFolderPath = _sig(
        _userenv,
        "GetAppContainerFolderPath",
        HRESULT,
        wintypes.LPCWSTR,
        ctypes.POINTER(ctypes.c_wchar_p),
    )
    _FreeSid = _sig(_advapi32, "FreeSid", ctypes.c_void_p, PSID)
    _ConvertSidToStringSidW = _sig(
        _advapi32, "ConvertSidToStringSidW", wintypes.BOOL, PSID, ctypes.POINTER(ctypes.c_wchar_p)
    )
    _ConvertStringSDToSD = _sig(
        _advapi32,
        "ConvertStringSecurityDescriptorToSecurityDescriptorW",
        wintypes.BOOL,
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(wintypes.ULONG),
    )
    _OpenProcessToken = _sig(
        _advapi32,
        "OpenProcessToken",
        wintypes.BOOL,
        HANDLE,
        wintypes.DWORD,
        ctypes.POINTER(HANDLE),
    )
    _GetTokenInformation = _sig(
        _advapi32,
        "GetTokenInformation",
        wintypes.BOOL,
        HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    )
    _GetCurrentProcess = _sig(_kernel32, "GetCurrentProcess", HANDLE)
    _LocalFree = _sig(_kernel32, "LocalFree", ctypes.c_void_p, ctypes.c_void_p)
    _CoTaskMemFree = _sig(_ole32, "CoTaskMemFree", None, ctypes.c_void_p)
    _CreatePipe = _sig(
        _kernel32,
        "CreatePipe",
        wintypes.BOOL,
        ctypes.POINTER(HANDLE),
        ctypes.POINTER(HANDLE),
        ctypes.POINTER(SECURITY_ATTRIBUTES),
        wintypes.DWORD,
    )
    _SetHandleInformation = _sig(
        _kernel32, "SetHandleInformation", wintypes.BOOL, HANDLE, wintypes.DWORD, wintypes.DWORD
    )
    _CloseHandle = _sig(_kernel32, "CloseHandle", wintypes.BOOL, HANDLE)
    _InitializeProcThreadAttributeList = _sig(
        _kernel32,
        "InitializeProcThreadAttributeList",
        wintypes.BOOL,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_size_t),
    )
    _UpdateProcThreadAttribute = _sig(
        _kernel32,
        "UpdateProcThreadAttribute",
        wintypes.BOOL,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.c_size_t,
        ctypes.c_void_p,
        ctypes.c_size_t,
        ctypes.c_void_p,
        ctypes.c_void_p,
    )
    _DeleteProcThreadAttributeList = _sig(
        _kernel32, "DeleteProcThreadAttributeList", None, ctypes.c_void_p
    )
    _CreateProcessW = _sig(
        _kernel32,
        "CreateProcessW",
        wintypes.BOOL,
        wintypes.LPCWSTR,
        wintypes.LPWSTR,
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.BOOL,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.LPCWSTR,
        ctypes.POINTER(STARTUPINFOEXW),
        ctypes.POINTER(PROCESS_INFORMATION),
    )
    _ResumeThread = _sig(_kernel32, "ResumeThread", wintypes.DWORD, HANDLE)
    _WaitForSingleObject = _sig(
        _kernel32, "WaitForSingleObject", wintypes.DWORD, HANDLE, wintypes.DWORD
    )
    _GetExitCodeProcess = _sig(
        _kernel32, "GetExitCodeProcess", wintypes.BOOL, HANDLE, ctypes.POINTER(wintypes.DWORD)
    )
    _CreateJobObjectW = _sig(
        _kernel32, "CreateJobObjectW", HANDLE, ctypes.c_void_p, wintypes.LPCWSTR
    )
    _SetInformationJobObject = _sig(
        _kernel32,
        "SetInformationJobObject",
        wintypes.BOOL,
        HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
    )
    _AssignProcessToJobObject = _sig(
        _kernel32, "AssignProcessToJobObject", wintypes.BOOL, HANDLE, HANDLE
    )
    _TerminateJobObject = _sig(
        _kernel32, "TerminateJobObject", wintypes.BOOL, HANDLE, wintypes.UINT
    )
    _TerminateProcess = _sig(_kernel32, "TerminateProcess", wintypes.BOOL, HANDLE, wintypes.UINT)
    _CreateDesktopW = _sig(
        _user32,
        "CreateDesktopW",
        HANDLE,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(SECURITY_ATTRIBUTES),
    )
    _CloseDesktop = _sig(_user32, "CloseDesktop", wintypes.BOOL, HANDLE)
    _GetProcessWindowStation = _sig(_user32, "GetProcessWindowStation", HANDLE)
    _GetUserObjectInformationW = _sig(
        _user32,
        "GetUserObjectInformationW",
        wintypes.BOOL,
        HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    )

PROC_THREAD_ATTRIBUTE_HANDLE_LIST = 0x20002
PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES = 0x20009
PROC_THREAD_ATTRIBUTE_JOB_LIST = 0x2000D
EXTENDED_STARTUPINFO_PRESENT = 0x00080000
CREATE_SUSPENDED = 0x00000004
CREATE_UNICODE_ENVIRONMENT = 0x00000400
CREATE_NO_WINDOW = 0x08000000
BELOW_NORMAL_PRIORITY_CLASS = 0x00004000
CREATION_FLAGS = (
    CREATE_SUSPENDED
    | EXTENDED_STARTUPINFO_PRESENT
    | CREATE_UNICODE_ENVIRONMENT
    | CREATE_NO_WINDOW
    | BELOW_NORMAL_PRIORITY_CLASS  # CARL's voice loop comes first
)
JOB_OBJECT_CPU_RATE_CONTROL_INFORMATION_CLASS = 15
JOB_OBJECT_CPU_RATE_CONTROL_ENABLE = 0x1
JOB_OBJECT_CPU_RATE_CONTROL_HARD_CAP = 0x4
CPU_RATE_PERCENT = 50  # of the whole machine, a hard cap
DISK_CAP_BYTES = 100 * 1024 * 1024  # in the container's own folder; more ends the run
WATCH_INTERVAL_S = 0.5
DISK_STOP = "too much disk"
STARTF_USESTDHANDLES = 0x00000100
HANDLE_FLAG_INHERIT = 0x1
JOB_OBJECT_BASIC_UI_RESTRICTIONS_CLASS = 4
JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS = 9
JOB_OBJECT_LIMIT_ACTIVE_PROCESS = 0x00000008
JOB_OBJECT_LIMIT_PROCESS_MEMORY = 0x00000100
JOB_OBJECT_LIMIT_DIE_ON_UNHANDLED_EXCEPTION = 0x00000400
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
JOB_LIMIT_FLAGS = (
    JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    | JOB_OBJECT_LIMIT_ACTIVE_PROCESS
    | JOB_OBJECT_LIMIT_PROCESS_MEMORY
    | JOB_OBJECT_LIMIT_DIE_ON_UNHANDLED_EXCEPTION
)
# HANDLES, READCLIPBOARD, WRITECLIPBOARD, SYSTEMPARAMETERS, DISPLAYSETTINGS, GLOBALATOMS,
# DESKTOP, EXITWINDOWS: every JOB_OBJECT_UILIMIT_* flag.
JOB_UI_LIMITS = 0xFF
GENERIC_ALL = 0x10000000
SDDL_REVISION_1 = 1
TOKEN_QUERY = 0x0008
TOKEN_USER_CLASS = 1
UOI_NAME = 2
HRESULT_ALREADY_EXISTS = 0x800700B7
ERROR_INVALID_PARAMETER = 87
WAIT_OBJECT_0 = 0
INFINITE = 0xFFFFFFFF
STDIN_PIPE_SIZE = 1024 * 1024  # a hint, so a large first line doesn't block the write
_desktop_numbers = itertools.count(1)


def _check(ok: Any, what: str) -> None:
    if not ok:
        raise SandboxError(f"{what} failed", ctypes.get_last_error())


def _check_hr(hr: int, what: str) -> None:
    if hr != 0:
        raise SandboxError(f"{what} failed", hr)


def _close(handle: int | None) -> None:
    if handle:
        if not _CloseHandle(handle):
            log.debug("Sandbox: CloseHandle failed (%d)", ctypes.get_last_error())


def create_profile(name: str) -> str:
    """Create the AppContainer profile (or reuse it) and return its SID as a string."""
    psid = PSID()
    hr = _CreateAppContainerProfile(name, name, PROFILE_DESCRIPTION, None, 0, ctypes.byref(psid))
    if (hr & 0xFFFFFFFF) == HRESULT_ALREADY_EXISTS:
        hr = _DeriveAppContainerSid(name, ctypes.byref(psid))
    _check_hr(hr, "creating the AppContainer profile")
    try:
        return _sid_string(psid)
    finally:
        _FreeSid(psid)


def delete_profile(name: str) -> None:
    """Delete an AppContainer profile (its folder goes too). Raises SandboxError."""
    _check_hr(_DeleteAppContainerProfile(name), "deleting the AppContainer profile")


def _sid_string(psid: Any) -> str:
    text = ctypes.c_wchar_p()
    _check(_ConvertSidToStringSidW(psid, ctypes.byref(text)), "ConvertSidToStringSidW")
    try:
        return text.value or ""
    finally:
        _LocalFree(text)


def current_user_sid() -> str:
    """CARL's own user SID, as a string (for the private desktop's ACL)."""
    token = HANDLE()
    _check(_OpenProcessToken(_GetCurrentProcess(), TOKEN_QUERY, ctypes.byref(token)), "token")
    try:
        size = wintypes.DWORD()
        _GetTokenInformation(token, TOKEN_USER_CLASS, None, 0, ctypes.byref(size))  # size only
        buf = ctypes.create_string_buffer(size.value)
        _check(
            _GetTokenInformation(token, TOKEN_USER_CLASS, buf, size, ctypes.byref(size)),
            "GetTokenInformation",
        )
        return _sid_string(SID_AND_ATTRIBUTES.from_buffer(buf).Sid)
    finally:
        _close(token.value)


def window_station_name() -> str:
    """The name of CARL's window station (normally WinSta0)."""
    station = _GetProcessWindowStation()
    _check(station, "GetProcessWindowStation")
    buf = ctypes.create_unicode_buffer(256)
    needed = wintypes.DWORD()
    _check(
        _GetUserObjectInformationW(
            station, UOI_NAME, buf, ctypes.sizeof(buf), ctypes.byref(needed)
        ),
        "GetUserObjectInformationW",
    )
    return buf.value


def container_folder(sid: str) -> str | None:
    """The container's own folder (…\\Packages\\<profile>\\AC), or None."""
    path = ctypes.c_wchar_p()
    if _GetAppContainerFolderPath(sid, ctypes.byref(path)) != 0:
        return None
    try:
        return path.value
    finally:
        _CoTaskMemFree(path)


def _pipe(*, size: int = 0) -> tuple[int, int]:
    """An anonymous pipe; neither end inheritable (the child's end is made inheritable
    only just before CreateProcessW, and the handle list limits it to that process)."""
    sa = SECURITY_ATTRIBUTES(ctypes.sizeof(SECURITY_ATTRIBUTES), None, False)
    read, write = HANDLE(), HANDLE()
    _check(
        _CreatePipe(ctypes.byref(read), ctypes.byref(write), ctypes.byref(sa), size), "CreatePipe"
    )
    return read.value, write.value


class _Desktop:
    """A private desktop in CARL's window station: only CARL, SYSTEM and the container
    may use it. Closed (and gone once nothing is on it) after the run."""

    def __init__(self, container_sid: str) -> None:
        name = f"{DESKTOP_PREFIX}-{os.getpid()}-{next(_desktop_numbers)}"
        sd = ctypes.c_void_p()
        sddl = desktop_sddl(current_user_sid(), container_sid)
        _check(_ConvertStringSDToSD(sddl, SDDL_REVISION_1, ctypes.byref(sd), None), "the ACL")
        try:
            sa = SECURITY_ATTRIBUTES(ctypes.sizeof(SECURITY_ATTRIBUTES), sd, False)
            handle = _CreateDesktopW(name, None, None, 0, GENERIC_ALL, ctypes.byref(sa))
            _check(handle, "CreateDesktopW")
        finally:
            _LocalFree(sd)
        self.handle = handle
        self.path = f"{window_station_name()}\\{name}"

    def close(self) -> None:
        if self.handle and not _CloseDesktop(self.handle):
            log.debug("Sandbox: CloseDesktop failed (%d)", ctypes.get_last_error())
        self.handle = None


# --- the running process ---


class SandboxProcess:
    """One sandboxed python.exe. Lines out are read on a thread into a bounded queue;
    stderr's tail is kept on another. A watchdog kills the job at the deadline. Closing
    (or leaving the `with` block) always terminates the job and closes every handle."""

    def __init__(
        self,
        *,
        python_exe: str,
        cwd: str,
        profile: str,
        container_sid: str,
        loader: str = DEFAULT_LOADER,
        memory_mb: int = MEMORY_MB,
        timeout: float | None = None,
        private_desktop: bool = True,
        environ: Mapping[str, str] | None = None,
        on_close: Callable[[], None] | None = None,
        disk_dir: str | os.PathLike[str] | None = None,
        disk_cap: int = DISK_CAP_BYTES,
    ) -> None:
        self._on_close = on_close
        self._disk_dir = disk_dir
        self._disk_cap = disk_cap
        self._lock = threading.Lock()
        self._closed = False
        self._job: int | None = None
        self._process: int | None = None
        self._desktop: _Desktop | None = None
        self._stdin: Any = None
        self._stdout: Any = None
        self._stderr: Any = None
        self._watch_stop = threading.Event()
        self._stopped: str | None = None  # why the job was killed, once it was
        self._ended: str | None = None  # "eof" or "overflow", once seen
        self._lines: queue.Queue[tuple[str, str | None]] = queue.Queue(QUEUE_LINES)
        self._out_bytes = 0
        self._err: list[str] = []
        self._err_len = 0
        self._err_lock = threading.Lock()
        self.pid = 0
        self.in_job_at_creation = False
        cmd = command_line(python_exe, loader)
        env = env_block(sandbox_env(environ))
        handles: list[int] = []
        try:
            self._job = self._make_job(memory_mb)
            if private_desktop:
                self._desktop = _Desktop(container_sid)
            in_r, in_w = _pipe(size=STDIN_PIPE_SIZE)
            handles += [in_r, in_w]
            out_r, out_w = _pipe()
            handles += [out_r, out_w]
            err_r, err_w = _pipe()
            handles += [err_r, err_w]
            child = (in_r, out_w, err_w)
            for h in child:  # inheritable only now, and only into this process
                _check(
                    _SetHandleInformation(h, HANDLE_FLAG_INHERIT, HANDLE_FLAG_INHERIT),
                    "SetHandleInformation",
                )
            desktop = self._desktop.path if self._desktop else None
            info, self.in_job_at_creation = self._launch(
                cmd, env, python_exe, cwd, profile, child, self._job, desktop
            )
            for h in child:  # the child's ends: only the child holds them now
                handles.remove(h)
                _close(h)
            self._process = info.hProcess
            self.pid = info.dwProcessId
            try:
                if not self.in_job_at_creation:
                    _check(
                        _AssignProcessToJobObject(self._job, self._process), "AssignProcessToJob"
                    )
                if _ResumeThread(info.hThread) == 0xFFFFFFFF:
                    raise SandboxError("ResumeThread failed", ctypes.get_last_error())
            except BaseException:
                _TerminateProcess(self._process, KILL_EXIT_CODE)
                raise
            finally:
                _close(info.hThread)
            self._stdin = os.fdopen(msvcrt.open_osfhandle(in_w, 0), "wb", buffering=0)
            handles.remove(in_w)
            self._stdout = os.fdopen(msvcrt.open_osfhandle(out_r, os.O_RDONLY), "rb", 65536)
            handles.remove(out_r)
            self._stderr = os.fdopen(msvcrt.open_osfhandle(err_r, os.O_RDONLY), "rb", 0)
            handles.remove(err_r)
        except BaseException:
            for h in handles:
                _close(h)
            for pipe in (self._stdin, self._stdout, self._stderr):
                if pipe is not None:
                    _quiet_close(pipe)
            if self._job:
                _TerminateJobObject(self._job, KILL_EXIT_CODE)
            if self._process:
                _WaitForSingleObject(self._process, 2000)
            self._release()
            raise
        self._out_thread = threading.Thread(target=self._pump_out, daemon=True, name="sandbox-out")
        self._err_thread = threading.Thread(target=self._pump_err, daemon=True, name="sandbox-err")
        self._out_thread.start()
        self._err_thread.start()
        if timeout is not None or disk_dir is not None:
            deadline = None if timeout is None else time.monotonic() + max(0.0, timeout)
            threading.Thread(
                target=self._watch, args=(deadline,), daemon=True, name="sandbox-watchdog"
            ).start()

    def _watch(self, deadline: float | None) -> None:
        """The watchdog: kills the job at the deadline, or as soon as the container's
        folder holds more than the disk cap (checked every WATCH_INTERVAL_S). Never
        raises (it's a thread of its own: a failed kill is logged)."""
        try:
            while not self._closed:
                wait = WATCH_INTERVAL_S
                if deadline is not None:
                    wait = min(wait, deadline - time.monotonic())
                    if wait <= 0:
                        self._kill_quietly("timed out")
                        return
                if self._watch_stop.wait(wait):
                    return
                if self._disk_dir is not None and (
                    folder_size(self._disk_dir, stop_after=self._disk_cap) > self._disk_cap
                ):
                    self._kill_quietly(DISK_STOP)
                    return
        except Exception as exc:  # never out of the thread
            log.warning("Sandbox: the watchdog failed (%s)", type(exc).__name__)

    @staticmethod
    def _launch(
        cmd: str,
        env: str,
        python_exe: str,
        cwd: str,
        profile: str,
        child: tuple[int, int, int],
        job: int,
        desktop: str | None,
    ) -> tuple[Any, bool]:
        """CreateProcessW in the AppContainer, inside the job if this Windows can (the
        job list); otherwise without it, to be assigned while still suspended. Returns
        (PROCESS_INFORMATION, created in the job)."""
        try:
            return SandboxProcess._create(
                cmd, env, python_exe, cwd, profile, child, job, desktop
            ), True
        except SandboxError as exc:
            if exc.code != ERROR_INVALID_PARAMETER:
                raise
            log.debug("Sandbox: the job list isn't supported here; assigning instead")
        return SandboxProcess._create(
            cmd, env, python_exe, cwd, profile, child, None, desktop
        ), False

    @staticmethod
    def _create(
        cmd: str,
        env: str,
        python_exe: str,
        cwd: str,
        profile: str,
        child: tuple[int, int, int],
        job: int | None,
        desktop: str | None,
    ) -> Any:
        psid = PSID()
        _check_hr(_DeriveAppContainerSid(profile, ctypes.byref(psid)), "finding the AppContainer")
        count = 3 if job else 2
        size = ctypes.c_size_t()
        _InitializeProcThreadAttributeList(None, count, 0, ctypes.byref(size))  # sizes only
        attrs = ctypes.create_string_buffer(size.value)
        initialised = False
        try:
            _check(
                _InitializeProcThreadAttributeList(attrs, count, 0, ctypes.byref(size)),
                "InitializeProcThreadAttributeList",
            )
            initialised = True
            # Every value must stay alive until CreateProcessW returns.
            handle_list = (HANDLE * 3)(*child)
            caps = SECURITY_CAPABILITIES(psid, None, 0, 0)  # no capabilities at all
            values: list[tuple[int, Any, str]] = [
                (PROC_THREAD_ATTRIBUTE_HANDLE_LIST, handle_list, "handle list"),
                (PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES, caps, "security capabilities"),
            ]
            if job:
                job_list = (HANDLE * 1)(job)
                values.append((PROC_THREAD_ATTRIBUTE_JOB_LIST, job_list, "job list"))
            for attribute, value, what in values:
                _check(
                    _UpdateProcThreadAttribute(
                        attrs,
                        0,
                        attribute,
                        ctypes.byref(value),
                        ctypes.sizeof(value),
                        None,
                        None,
                    ),
                    f"UpdateProcThreadAttribute ({what})",
                )
            si = STARTUPINFOEXW()
            si.StartupInfo.cb = ctypes.sizeof(STARTUPINFOEXW)
            si.StartupInfo.dwFlags = STARTF_USESTDHANDLES
            si.StartupInfo.hStdInput, si.StartupInfo.hStdOutput, si.StartupInfo.hStdError = child
            desktop_buf = ctypes.create_unicode_buffer(desktop) if desktop else None
            if desktop_buf is not None:
                si.StartupInfo.lpDesktop = ctypes.cast(desktop_buf, wintypes.LPWSTR)
            si.lpAttributeList = ctypes.cast(attrs, ctypes.c_void_p)
            cmd_buf = ctypes.create_unicode_buffer(cmd)
            env_buf = ctypes.create_unicode_buffer(env, len(env))
            info = PROCESS_INFORMATION()
            _check(
                _CreateProcessW(
                    python_exe,
                    cmd_buf,
                    None,
                    None,
                    True,  # needed for the handle list, which limits it to the three ends
                    CREATION_FLAGS,
                    env_buf,
                    cwd,
                    ctypes.byref(si),
                    ctypes.byref(info),
                ),
                "CreateProcessW",
            )
            return info
        finally:
            if initialised:
                _DeleteProcThreadAttributeList(attrs)
            _FreeSid(psid)

    @staticmethod
    def _make_job(memory_mb: int) -> int:
        job = _CreateJobObjectW(None, None)
        _check(job, "CreateJobObjectW")
        try:
            info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
            info.BasicLimitInformation.LimitFlags = JOB_LIMIT_FLAGS
            info.BasicLimitInformation.ActiveProcessLimit = 1
            info.ProcessMemoryLimit = memory_mb * 1024 * 1024
            _check(
                _SetInformationJobObject(
                    job,
                    JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS,
                    ctypes.byref(info),
                    ctypes.sizeof(info),
                ),
                "SetInformationJobObject (limits)",
            )
            ui = JOBOBJECT_BASIC_UI_RESTRICTIONS(JOB_UI_LIMITS)
            _check(
                _SetInformationJobObject(
                    job, JOB_OBJECT_BASIC_UI_RESTRICTIONS_CLASS, ctypes.byref(ui), ctypes.sizeof(ui)
                ),
                "SetInformationJobObject (UI restrictions)",
            )
            cpu = JOBOBJECT_CPU_RATE_CONTROL_INFORMATION(
                JOB_OBJECT_CPU_RATE_CONTROL_ENABLE | JOB_OBJECT_CPU_RATE_CONTROL_HARD_CAP,
                CPU_RATE_PERCENT * 100,
            )
            _check(
                _SetInformationJobObject(
                    job,
                    JOB_OBJECT_CPU_RATE_CONTROL_INFORMATION_CLASS,
                    ctypes.byref(cpu),
                    ctypes.sizeof(cpu),
                ),
                "SetInformationJobObject (CPU rate)",
            )
        except BaseException:
            _close(job)
            raise
        return job

    # readers

    def _put(self, item: tuple[str, str | None]) -> bool:
        """Queue an item, waiting while the queue is full (so the pipe fills and the
        process waits too); False once the process is closed."""
        while not self._closed:
            try:
                self._lines.put(item, timeout=0.2)
                return True
            except queue.Full:
                continue
        return False

    def _pump_out(self) -> None:
        try:
            while True:
                raw = self._stdout.readline(LINE_CAP + 1)
                if not raw:
                    break
                self._out_bytes += len(raw)
                too_long = len(raw) > LINE_CAP and not raw.endswith(b"\n")
                if too_long or self._out_bytes > STDOUT_CAP:
                    self._kill_quietly("too much output")
                    self._put(("overflow", None))
                    return
                text = raw.decode("utf-8", errors="replace")
                if not self._put(("line", text.rstrip("\n").rstrip("\r"))):
                    return
        except (OSError, ValueError):
            pass
        self._put(("eof", None))

    def _pump_err(self) -> None:
        try:
            while True:
                chunk = self._stderr.read(4096)
                if not chunk:
                    return
                text = chunk.decode("utf-8", errors="replace")
                with self._err_lock:
                    self._err.append(text)
                    self._err_len += len(text)
                    if self._err_len > 2 * STDERR_KEEP:
                        joined = "".join(self._err)[-STDERR_KEEP:]
                        self._err, self._err_len = [joined], len(joined)
        except (OSError, ValueError):
            return

    # the API

    @property
    def timed_out(self) -> bool:
        """Whether the watchdog killed the run at its deadline."""
        return self._stopped == "timed out"

    @property
    def stopped(self) -> str | None:
        """Why the job was killed ("timed out", "too much output", "killed"), or None."""
        return self._stopped

    def write_line(self, line: str) -> None:
        """Send one line (no line breaks inside) to the process's stdin. Raises
        SandboxError once the run was stopped (a kill frees a blocked write)."""
        if "\n" in line or "\r" in line:
            raise ValueError("one line only")
        if self._stopped:
            raise SandboxError(f"the sandboxed run was stopped ({self._stopped})")
        try:
            self._stdin.write(line.encode("utf-8") + b"\n")
        except (OSError, ValueError) as exc:
            if self._stopped:
                raise SandboxError(f"the sandboxed run was stopped ({self._stopped})") from exc
            raise SandboxError("the sandboxed process isn't reading") from exc

    def close_stdin(self) -> None:
        if self._stdin is not None:
            _quiet_close(self._stdin)

    def read_line(self, timeout: float) -> str | None:
        """The next stdout line (without its line break), or None at the end of output.
        Raises TimeoutError if none comes in time, SandboxProtocolError for a line over
        LINE_CAP or a run over STDOUT_CAP (the job is killed then)."""
        if self._ended is None:
            try:
                kind, text = self._lines.get(timeout=max(0.0, timeout))
            except queue.Empty:
                raise TimeoutError("no line from the sandboxed process") from None
            if kind == "line":
                return text
            self._ended = kind
        if self._ended == "overflow":
            raise SandboxProtocolError("the sandboxed process wrote too much")
        return None

    def stderr_tail(self, chars: int = 1000) -> str:
        """The last `chars` characters of stderr so far (for the server log only)."""
        with self._err_lock:
            return "".join(self._err)[-chars:]

    def kill(self) -> None:
        """Terminate the job (and so the process). Safe to call more than once."""
        self._kill_for("killed")

    def _kill_for(self, why: str) -> None:
        with self._lock:
            if self._stopped is None:
                self._stopped = why
            if self._job and not _TerminateJobObject(self._job, KILL_EXIT_CODE):
                code = ctypes.get_last_error()
                if self._process and _WaitForSingleObject(self._process, 0) != WAIT_OBJECT_0:
                    raise SandboxError("TerminateJobObject failed", code)

    def _kill_quietly(self, why: str) -> None:
        try:
            self._kill_for(why)
        except SandboxError as exc:
            log.warning("Sandbox: %s", exc)

    def wait(self, timeout: float | None = None) -> int | None:
        """Wait for the process to end; its exit code, or None if it's still running."""
        with self._lock:
            process = self._process
        if not process:
            return None
        ms = INFINITE if timeout is None else max(0, int(timeout * 1000))
        if _WaitForSingleObject(process, ms) != WAIT_OBJECT_0:
            return None
        return self._exit_code()

    @property
    def returncode(self) -> int | None:
        return self.wait(0)

    def _exit_code(self) -> int | None:
        with self._lock:
            if not self._process:
                return None
            code = wintypes.DWORD()
            if not _GetExitCodeProcess(self._process, ctypes.byref(code)):
                return None
            return code.value

    def close(self) -> None:
        """Terminate the job, close every handle and stop the reader threads."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._watch_stop.set()
            if self._job:
                _TerminateJobObject(self._job, KILL_EXIT_CODE)
            process = self._process
        try:
            if process:
                _WaitForSingleObject(process, 2000)
            self.close_stdin()
            for thread in (self._out_thread, self._err_thread):
                thread.join(1.0)
            for pipe in (self._stdout, self._stderr):
                _quiet_close(pipe)
        finally:
            self._release()

    def _release(self) -> None:
        with self._lock:
            self._closed = True
            if self._process:
                _close(self._process)
                self._process = None
            if self._job:
                _close(self._job)
                self._job = None
            if self._desktop is not None:
                self._desktop.close()
                self._desktop = None
            callback, self._on_close = self._on_close, None
        if callback:
            callback()

    def __enter__(self) -> SandboxProcess:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def _quiet_close(pipe: Any) -> None:
    try:
        pipe.close()
    except OSError:
        pass


# --- the sandbox ---


@dataclass
class RunResult:
    """A whole run with the default loader: every stdout line, and how it ended."""

    returncode: int | None
    lines: list[str] = field(default_factory=list)
    stderr: str = ""
    timed_out: bool = False
    overflow: bool = False


class Sandbox:
    """The profile, the sandbox Python and its grant, the self-test and launching. One per
    process (`default_sandbox()`); tests make their own with a temporary profile and
    app_dir. Runs are one at a time: a second start while one is live is refused."""

    def __init__(
        self,
        *,
        profile: str = PROFILE_NAME,
        app_dir: Path | None = None,
        base_prefix: str | None = None,
        protected: Iterable[tuple[str, str]] | None = None,
        private_desktop: bool = True,
        logger: logging.Logger | None = None,
    ) -> None:
        from desk_buddy.config import DEFAULT_ENV_PATH, app_data_dir

        self.profile = profile
        self.app_dir = Path(app_dir) if app_dir is not None else app_data_dir()
        self.base_prefix = os.path.realpath(base_prefix or sys.base_prefix)
        self.private_desktop = private_desktop
        if protected is None:
            protected = [
                ("the user's folder", os.environ.get("USERPROFILE") or str(Path.home())),
                ("the server's folder", str(Path(DEFAULT_ENV_PATH).parent)),
                ("CARL's app data", str(app_data_dir())),
            ]
        # Folders the self-test must fail to list: (label, path).
        self.protected = list(protected)
        self._log = logger or log
        self._lock = threading.RLock()
        self._test_lock = threading.Lock()
        self._sid: str | None = None
        self._python_dir: Path | None = None
        self._prepare_error: str | None = None
        self._self_test: Status | None = None
        self._self_test_at = 0.0
        self._last_unclear: str | None = None
        self._active = False
        self._cleanup_warned = False

    # set-up

    @property
    def sid(self) -> str | None:
        return self._sid

    @property
    def python_dir(self) -> Path | None:
        return self._python_dir

    @property
    def python_root(self) -> Path:
        return self.app_dir / PYTHON_DIR

    @property
    def busy(self) -> bool:
        return self._active

    def prepare(self) -> None:
        """The profile, the sandbox Python and its grant, once per process. Raises
        SandboxError (and remembers it, so a failure isn't retried every run)."""
        with self._lock:
            if self._python_dir is not None:
                return
            if self._prepare_error is not None:
                raise SandboxError(self._prepare_error)
            try:
                if sys.platform != "win32":
                    raise SandboxError("built skills need Windows")
                sid = create_profile(self.profile)
                if not SID_PATTERN.fullmatch(sid):
                    raise SandboxError("the AppContainer SID looks wrong")
                self._sid = sid
                self._python_dir = self._ensure_python(sid)
            except SandboxError as exc:
                self._prepare_error = str(exc)
                raise
            except OSError as exc:
                self._prepare_error = f"couldn't set up the sandbox ({type(exc).__name__})"
                raise SandboxError(self._prepare_error, getattr(exc, "winerror", None)) from exc

    def _ensure_python(self, sid: str) -> Path:
        name = version_folder_name(self.base_prefix, sys.version)
        root = self.python_root
        final = root / name
        if _ready(final, sid):
            self._remove_old(root, keep=name)
            return final
        root.mkdir(parents=True, exist_ok=True)
        if _is_link(root) or _is_link(final):
            raise SandboxError("the sandbox Python folder is a link")
        if final.exists():
            remove_tree(final)
        temp = root / f"{TMP_PREFIX}{name}-{os.getpid()}"
        if temp.exists():
            remove_tree(temp)
        started = time.perf_counter()
        source = self.base_prefix
        if not os.path.isfile(os.path.join(source, "python.exe")):
            raise SandboxError("CARL's base Python has no python.exe")
        try:
            shutil.copytree(source, temp, ignore=copy_ignore(source), symlinks=False)
            grant(temp, sid)
            (temp / MARKER).write_text(sid, encoding="utf-8")
            os.replace(temp, final)
        except BaseException:
            remove_tree(temp)
            raise
        self._log.info("Sandbox: made the sandbox Python in %.1f s", time.perf_counter() - started)
        self._remove_old(root, keep=name)
        return final

    def _remove_old(self, root: Path, *, keep: str) -> None:
        """Remove other versions, and .tmp- copies older than an hour (a younger one may
        be another process making its copy right now)."""
        try:
            entries = [e for e in os.scandir(root) if e.name != keep]
        except OSError:
            return
        now = time.time()
        for entry in entries:
            if entry.name.startswith(TMP_PREFIX):
                try:
                    age = now - entry.stat(follow_symlinks=False).st_mtime
                except OSError:
                    continue
                if age < TMP_MAX_AGE_S:
                    continue
            if remove_tree(entry.path):
                self._log.warning("Sandbox: couldn't remove an old sandbox Python")

    def container_dir(self) -> Path | None:
        """The container's AC folder (its TEMP), or None before prepare()."""
        if self._sid is None:
            return None
        found = container_folder(self._sid)
        if found:
            return Path(found)
        local = sandbox_env()["LOCALAPPDATA"]
        return Path(local) / "Packages" / self.profile.lower() / "AC"

    def empty_container_dir(self) -> None:
        """Empty the AC folder; best effort, links removed, never followed."""
        folder = self.container_dir()
        if folder is None or _lstat_kind(folder) is None:
            return
        if _lstat_kind(folder) != "dir":
            self._warn_cleanup("the container folder is a link")
            return
        if empty_folder(folder):
            self._warn_cleanup("some files in the container folder couldn't be removed")

    def _warn_cleanup(self, what: str) -> None:
        if not self._cleanup_warned:
            self._cleanup_warned = True
            self._log.warning("Sandbox: %s", what)

    # running

    def start(
        self,
        *,
        loader: str = DEFAULT_LOADER,
        memory_mb: int = MEMORY_MB,
        timeout: float | None = None,
    ) -> SandboxProcess:
        """Launch one sandboxed python.exe (after prepare and emptying the AC folder),
        killed at `timeout` seconds by a watchdog. Raises SandboxError (SandboxBusy when
        a run is already live)."""
        self.prepare()
        with self._lock:
            if self._active:
                raise SandboxBusy("a sandboxed run is already in progress")
            self._active = True
        try:
            self.empty_container_dir()
            assert self._python_dir is not None and self._sid is not None
            return SandboxProcess(
                python_exe=str(self._python_dir / "python.exe"),
                cwd=str(self._python_dir),
                profile=self.profile,
                container_sid=self._sid,
                loader=loader,
                memory_mb=memory_mb,
                timeout=timeout,
                private_desktop=self.private_desktop,
                on_close=self._released,
                disk_dir=self.container_dir(),
            )
        except BaseException:
            self._released()
            raise

    def _released(self) -> None:
        try:
            self.empty_container_dir()  # nothing is left behind for the next run
        finally:
            with self._lock:
                self._active = False

    def run(
        self,
        code: str,
        inputs: Mapping[str, Any] | None = None,
        *,
        timeout: float = 30.0,
        memory_mb: int = MEMORY_MB,
    ) -> RunResult:
        """Run `code` with the default loader and collect every stdout line until the
        process ends or `timeout` passes (then the watchdog kills the job)."""
        deadline = time.monotonic() + timeout
        with self.start(memory_mb=memory_mb, timeout=timeout) as proc:
            result = RunResult(returncode=None)
            try:
                proc.write_line(json.dumps({"code": code, "inputs": dict(inputs or {})}))
            except SandboxError:
                pass  # it ended already; the output says why
            while True:
                try:
                    line = proc.read_line(deadline - time.monotonic() + 1.0)
                except TimeoutError:
                    proc.kill()
                    result.timed_out = True
                    break
                except SandboxProtocolError:
                    result.overflow = True
                    break
                if line is None:
                    break
                result.lines.append(line)
            result.returncode = proc.wait(max(0.5, deadline - time.monotonic() + 1.0))
            if result.returncode is None:
                proc.kill()
                result.timed_out = True
                result.returncode = proc.wait(2.0)
            result.timed_out = result.timed_out or proc.timed_out
            time.sleep(0.02)  # let the stderr reader catch up
            result.stderr = proc.stderr_tail()
        return result

    # availability

    def self_test(self, *, force: bool = False) -> Status:
        """Prove the walls from inside. A definitive result (no holes, or holes found) is
        cached for an hour; anything else (busy, no report, a check that couldn't be
        judged) is not cached, after one retry with a longer timeout. `force` runs it
        again now (the builder's Try)."""
        with self._test_lock:
            fresh = time.monotonic() - self._self_test_at < SELF_TEST_MAX_AGE_S
            if self._self_test is not None and fresh and not force:
                return self._self_test
            if self._active:
                return Status(False, "the sandbox is busy")
            started = time.perf_counter()
            reason = "the sandbox self-test failed"
            for timeout in (PROBE_TIMEOUT_S, PROBE_RETRY_TIMEOUT_S):
                try:
                    report = self._run_probe(timeout)
                except SandboxBusy:
                    return Status(False, "the sandbox is busy")
                except (SandboxError, OSError) as exc:
                    reason = f"the sandbox couldn't run: {exc}"
                    continue
                verdict = judge_probe(report, [label for label, _ in self.protected])
                if verdict.holes:
                    status = Status(
                        False, "the sandbox isn't working on this PC: " + ", ".join(verdict.holes)
                    )
                    self._log.warning("Sandbox: built skills are off: %s", status.reason)
                    return self._remember(status)
                if verdict.unclear:
                    reason = "the sandbox couldn't be checked: " + ", ".join(verdict.unclear)
                    continue
                self._log.info("Sandbox: self-test passed in %.1f s", time.perf_counter() - started)
                return self._remember(Status(True))
            if reason != self._last_unclear:
                self._last_unclear = reason
                self._log.warning("Sandbox: built skills are off for now: %s", reason)
            return Status(False, reason)

    def _remember(self, status: Status) -> Status:
        self._self_test = status
        self._self_test_at = time.monotonic()
        self._last_unclear = None
        return status

    def _run_probe(self, timeout: float = PROBE_TIMEOUT_S) -> dict[str, Any]:
        """Run PROBE_CODE in the sandbox against a loopback listener here; the report
        (with loopback marked as reached if the listener accepted anything)."""
        accepted = threading.Event()
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as server:
            server.bind(("127.0.0.1", 0))
            server.listen(1)
            server.settimeout(0.2)
            port = server.getsockname()[1]
            stop = threading.Event()

            def accept() -> None:
                while not stop.is_set():
                    try:
                        conn, _ = server.accept()
                    except (TimeoutError, OSError):
                        continue
                    accepted.set()
                    conn.close()

            thread = threading.Thread(target=accept, daemon=True, name="sandbox-probe-listener")
            thread.start()
            try:
                inputs = {"port": port, "folders": [list(item) for item in self.protected]}
                result = self.run(PROBE_CODE, inputs, timeout=timeout)
            finally:
                stop.set()
                thread.join(1.0)
        report = _parse_report(result.lines)
        if report is None:
            why = "timed out" if result.timed_out else f"exit {result.returncode}"
            raise SandboxError(f"the probe gave no report ({why})")
        if accepted.is_set():
            report["loopback"] = {"ok": True}
        return report

    def status(self, *, force: bool = False) -> Status:
        """Whether built skills can run: set-up and the self-test. Never raises."""
        if sys.platform != "win32":
            return Status(False, "built skills need Windows")
        try:
            self.prepare()
        except SandboxError as exc:
            return Status(False, f"the sandbox couldn't be set up: {exc}")
        except Exception as exc:  # never into callers
            self._log.warning("Sandbox: set-up failed (%s)", type(exc).__name__)
            return Status(False, "the sandbox couldn't be set up")
        try:
            return self.self_test(force=force)
        except Exception as exc:
            self._log.warning("Sandbox: self-test failed (%s)", type(exc).__name__)
            return Status(False, "the sandbox self-test failed")

    def cached_status(self) -> Status | None:
        """What's known without doing anything: not Windows or a failed set-up (no), the
        last definitive self-test while it's fresh, else None (not known yet). Cheap and
        never blocks on a run: for deciding which tools to offer."""
        if sys.platform != "win32":
            return Status(False, "built skills need Windows")
        if self._prepare_error is not None:
            return Status(False, f"the sandbox couldn't be set up: {self._prepare_error}")
        status = self._self_test
        if status is None or time.monotonic() - self._self_test_at >= SELF_TEST_MAX_AGE_S:
            return None
        return status

    def remove(self) -> None:
        """Delete the profile and this sandbox's Python copies (for tests and uninstall)."""
        with self._lock:
            if sys.platform == "win32":
                try:
                    delete_profile(self.profile)
                except SandboxError as exc:
                    self._log.warning("Sandbox: %s", exc)
            if self.python_root.exists():
                remove_tree(self.python_root)
            self._python_dir = None
            self._sid = None


def _ready(folder: Path, sid: str) -> bool:
    marker = folder / MARKER
    try:
        return (
            not _is_link(folder)
            and (folder / "python.exe").is_file()
            and marker.read_text(encoding="utf-8").strip() == sid
        )
    except OSError:
        return False


def _parse_report(lines: Iterable[str]) -> dict[str, Any] | None:
    for line in lines:
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, dict):
            return value
    return None


def icacls_path() -> str:
    root = os.environ.get("SystemRoot") or r"C:\Windows"
    return os.path.join(root, "System32", "icacls.exe")


def grant_command(folder: str | os.PathLike[str], sid: str) -> list[str]:
    """icacls's arguments: read and execute for the container SID, inherited by
    everything below. Raises ValueError for anything that isn't an AppContainer SID."""
    if not SID_PATTERN.fullmatch(sid):
        raise ValueError("not an AppContainer SID")
    return [icacls_path(), str(folder), "/grant", f"*{sid}:(OI)(CI)(RX)", "/Q"]


def grant(folder: str | os.PathLike[str], sid: str) -> None:
    """Grant the container read and execute on our own copy (an argument list, never a
    shell). Raises SandboxError."""
    try:
        done = subprocess.run(
            grant_command(folder, sid),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=COPY_TIMEOUT_S,
            creationflags=CREATE_NO_WINDOW,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise SandboxError(f"icacls couldn't run ({type(exc).__name__})") from exc
    if done.returncode != 0:
        raise SandboxError(f"icacls failed (exit {done.returncode})")


# --- the process-wide sandbox ---

_default: Sandbox | None = None
_default_lock = threading.Lock()


def default_sandbox() -> Sandbox:
    global _default
    with _default_lock:
        if _default is None:
            _default = Sandbox()
        return _default


def sandbox_status(*, force: bool = False) -> Status:
    """Whether built skills can run on this PC (a definitive result is cached for an
    hour; `force` checks again now)."""
    return default_sandbox().status(force=force)


def self_test(*, force: bool = False) -> Status:
    """The sandbox self-test (see Sandbox.self_test)."""
    return sandbox_status(force=force)


def run_sandboxed(
    code: str,
    inputs: Mapping[str, Any] | None = None,
    *,
    timeout: float = 30.0,
    memory_mb: int = MEMORY_MB,
    sandbox: Sandbox | None = None,
) -> RunResult:
    """Run code in the sandbox with the default loader (see Sandbox.run)."""
    return (sandbox or default_sandbox()).run(code, inputs, timeout=timeout, memory_mb=memory_mb)
