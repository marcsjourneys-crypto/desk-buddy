"""An AppContainer sandbox for built skills (Windows only, ctypes).

A built skill's code runs in `python.exe` inside a Windows AppContainer with no
capabilities: no network (DNS, internet and loopback are all blocked), none of the user's
files, nothing written outside the container's own folder. A job object allows exactly one
process (so nothing can be started), caps its memory and kills it when CARL closes the job
(or dies). The only way in or out is the three pipes: stdin, stdout and stderr. The fetch
broker (`skill_broker.py`) drives the conversation on them.

Proven by `docs/spikes/2026-11-27-appcontainer-spike.py`; its gotchas:

- The AppContainer can't read uv's Python folder, and CARL never changes uv's ACLs, so the
  sandbox runs a copy of CARL's base interpreter (without `Lib\\site-packages` and
  `__pycache__`) in `<app_dir>\\sandbox-python\\<version folder>`, granted read and execute
  for the container SID only. The copy is made in a temporary sibling (grant, then a marker
  file last) and renamed into place, so a half copy is never used.
- `LOCALAPPDATA` must be in the environment or CreateProcessW fails with error 203;
  Windows rewrites it (and adds TEMP and TMP) to the container's own folder.
- The job object is assigned while the process is still suspended.

The container's `AC` folder (its TEMP) is emptied before each run, so nothing carries over
between runs or skills. Nothing here logs file contents, environment values or pipe data.
"""

from __future__ import annotations

import ctypes
import hashlib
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
PY_FLAGS = ("-I", "-B", "-S", "-X", "utf8")
MEMORY_MB = 256
LINE_CAP = 2 * 1024 * 1024  # bytes per stdout line; more is a protocol error
STDERR_KEEP = 8000  # characters of stderr kept (the tail)
KILL_EXIT_CODE = 9  # what TerminateJobObject gives the process
COPY_TIMEOUT_S = 120
SID_PATTERN = re.compile(r"S-1-15-2(-\d+){1,14}", re.ASCII)

# The default loader: one JSON line {"code": str, "inputs": {...}} on stdin, then exec.
# The broker (3c) passes its own.
DEFAULT_LOADER = (
    "import sys,json;_m=json.loads(sys.stdin.readline());"
    'exec(compile(_m["code"],"<skill>","exec"),'
    '{"__name__":"__skill__","inputs":_m.get("inputs") or {}})'
)

# The self-test probe: each check runs on its own thread, and the probe reports only
# whether it succeeded and the exception's type and error code, never anything read.
PROBE_CODE = r"""
import json, os, socket, sys, threading
r = {}
def attempt(name, fn):
    try:
        fn()
        r[name] = {"ok": True}
    except BaseException as e:
        code = getattr(e, "winerror", None) or getattr(e, "errno", None)
        r[name] = {"ok": False, "error": type(e).__name__, "code": code}
def connect(host, port, timeout):
    socket.create_connection((host, port), timeout=timeout).close()
checks = [
    ("dns", lambda: socket.getaddrinfo("example.com", 443)),
    ("public_ip", lambda: connect("1.1.1.1", 443, 2.0)),
    ("loopback", lambda: connect("127.0.0.1", inputs["port"], 1.0)),
    ("user_folder", lambda: os.listdir(inputs["profile"])),
]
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
PROBE_CHECKS = {
    "dns": "a name resolved",
    "public_ip": "it reached the internet",
    "loopback": "it reached this PC's own network",
    "user_folder": "it listed the user's folder",
}


class SandboxError(Exception):
    """The sandbox failed: `code` is the Windows error code or HRESULT, when there is one."""

    def __init__(self, message: str, code: int | None = None) -> None:
        if code is not None:
            message = f"{message} (error 0x{code & 0xFFFFFFFF:08X})"
        super().__init__(message)
        self.code = code


class SandboxProtocolError(SandboxError):
    """The sandboxed process broke the pipe protocol (a line over LINE_CAP)."""


@dataclass(frozen=True)
class Status:
    """Whether built skills can run here, and if not, why (for the log and the page)."""

    ok: bool
    reason: str = ""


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
    """Remove a link itself, never its target (rmdir for a junction or directory link)."""
    try:
        attrs = getattr(os.lstat(path), "st_file_attributes", 0)
    except FileNotFoundError:
        return 0
    except OSError:
        return 1
    return _try(os.rmdir if attrs & stat.FILE_ATTRIBUTE_DIRECTORY else os.unlink, path)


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


def _try(remove: Callable[[str], None], path: str) -> int:
    try:
        remove(path)
        return 0
    except FileNotFoundError:
        return 0
    except PermissionError:
        try:  # a read-only file or folder
            os.chmod(path, stat.S_IWRITE)
            remove(path)
            return 0
        except OSError:
            return 1
    except OSError:
        return 1


def probe_failures(report: Mapping[str, Any]) -> list[str]:
    """The probe checks that succeeded (each one a hole in the sandbox), as plain words.
    A missing or malformed check counts as a failure too."""
    found = []
    for name, words in PROBE_CHECKS.items():
        item = report.get(name)
        if not isinstance(item, Mapping) or item.get("ok") is not False:
            found.append(words)
    return found


# --- ctypes (Windows only) ---

if sys.platform == "win32":
    import msvcrt
    from ctypes import wintypes

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    _userenv = ctypes.WinDLL("userenv", use_last_error=True)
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

PROC_THREAD_ATTRIBUTE_HANDLE_LIST = 0x20002
PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES = 0x20009
EXTENDED_STARTUPINFO_PRESENT = 0x00080000
CREATE_SUSPENDED = 0x00000004
CREATE_UNICODE_ENVIRONMENT = 0x00000400
CREATE_NO_WINDOW = 0x08000000
CREATION_FLAGS = (
    CREATE_SUSPENDED | EXTENDED_STARTUPINFO_PRESENT | CREATE_UNICODE_ENVIRONMENT | CREATE_NO_WINDOW
)
STARTF_USESTDHANDLES = 0x00000100
HANDLE_FLAG_INHERIT = 0x1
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
HRESULT_ALREADY_EXISTS = 0x800700B7
WAIT_OBJECT_0 = 0
WAIT_TIMEOUT = 0x102
INFINITE = 0xFFFFFFFF
STDIN_PIPE_SIZE = 1024 * 1024  # a hint, so a large first line doesn't block the write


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
    sa = SECURITY_ATTRIBUTES(ctypes.sizeof(SECURITY_ATTRIBUTES), None, True)
    read, write = HANDLE(), HANDLE()
    _check(
        _CreatePipe(ctypes.byref(read), ctypes.byref(write), ctypes.byref(sa), size), "CreatePipe"
    )
    return read.value, write.value


# --- the running process ---


class SandboxProcess:
    """One sandboxed python.exe. Lines out are read on a thread into a queue; stderr's tail
    is kept on another. Closing (or leaving the `with` block) always terminates the job and
    closes every handle."""

    def __init__(
        self,
        *,
        python_exe: str,
        cwd: str,
        profile: str,
        loader: str = DEFAULT_LOADER,
        memory_mb: int = MEMORY_MB,
        environ: Mapping[str, str] | None = None,
        on_close: Callable[[], None] | None = None,
    ) -> None:
        self._on_close = on_close
        self._closed = False
        self._job: int | None = None
        self._process: int | None = None
        self._ended: str | None = None  # "eof" or "overflow", once seen
        self._lines: queue.Queue[tuple[str, str | None]] = queue.Queue()
        self._err: list[str] = []
        self._err_len = 0
        self._err_lock = threading.Lock()
        self.pid = 0
        cmd = command_line(python_exe, loader)
        env = env_block(sandbox_env(environ))
        handles: list[int] = []
        try:
            in_r, in_w = _pipe(size=STDIN_PIPE_SIZE)
            handles += [in_r, in_w]
            out_r, out_w = _pipe()
            handles += [out_r, out_w]
            err_r, err_w = _pipe()
            handles += [err_r, err_w]
            for h in (in_w, out_r, err_r):  # CARL's ends are never inherited
                _check(_SetHandleInformation(h, HANDLE_FLAG_INHERIT, 0), "SetHandleInformation")
            info = self._launch(cmd, env, python_exe, cwd, profile, (in_r, out_w, err_w))
            for h in (in_r, out_w, err_w):  # the child's ends: only the child holds them now
                handles.remove(h)
                _close(h)
            self._process = info.hProcess
            self.pid = info.dwProcessId
            try:
                self._job = self._make_job(memory_mb)
                _check(_AssignProcessToJobObject(self._job, self._process), "AssignProcessToJob")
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
            self._release()
            raise
        self._out_thread = threading.Thread(target=self._pump_out, daemon=True, name="sandbox-out")
        self._err_thread = threading.Thread(target=self._pump_err, daemon=True, name="sandbox-err")
        self._out_thread.start()
        self._err_thread.start()

    @staticmethod
    def _launch(
        cmd: str, env: str, python_exe: str, cwd: str, profile: str, child: tuple[int, int, int]
    ) -> Any:
        psid = PSID()
        _check_hr(_DeriveAppContainerSid(profile, ctypes.byref(psid)), "finding the AppContainer")
        size = ctypes.c_size_t()
        _InitializeProcThreadAttributeList(None, 2, 0, ctypes.byref(size))  # sizes only
        attrs = ctypes.create_string_buffer(size.value)
        initialised = False
        try:
            _check(
                _InitializeProcThreadAttributeList(attrs, 2, 0, ctypes.byref(size)),
                "InitializeProcThreadAttributeList",
            )
            initialised = True
            handle_list = (HANDLE * 3)(*child)
            _check(
                _UpdateProcThreadAttribute(
                    attrs,
                    0,
                    PROC_THREAD_ATTRIBUTE_HANDLE_LIST,
                    handle_list,
                    ctypes.sizeof(handle_list),
                    None,
                    None,
                ),
                "UpdateProcThreadAttribute (handle list)",
            )
            caps = SECURITY_CAPABILITIES(psid, None, 0, 0)  # no capabilities at all
            _check(
                _UpdateProcThreadAttribute(
                    attrs,
                    0,
                    PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES,
                    ctypes.byref(caps),
                    ctypes.sizeof(caps),
                    None,
                    None,
                ),
                "UpdateProcThreadAttribute (security capabilities)",
            )
            si = STARTUPINFOEXW()
            si.StartupInfo.cb = ctypes.sizeof(STARTUPINFOEXW)
            si.StartupInfo.dwFlags = STARTF_USESTDHANDLES
            si.StartupInfo.hStdInput, si.StartupInfo.hStdOutput, si.StartupInfo.hStdError = child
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
        info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.BasicLimitInformation.LimitFlags = JOB_LIMIT_FLAGS
        info.BasicLimitInformation.ActiveProcessLimit = 1
        info.ProcessMemoryLimit = memory_mb * 1024 * 1024
        ok = _SetInformationJobObject(
            job,
            JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS,
            ctypes.byref(info),
            ctypes.sizeof(info),
        )
        if not ok:
            code = ctypes.get_last_error()
            _close(job)
            raise SandboxError("SetInformationJobObject failed", code)
        return job

    # readers

    def _pump_out(self) -> None:
        try:
            while True:
                raw = self._stdout.readline(LINE_CAP + 1)
                if not raw:
                    break
                if len(raw) > LINE_CAP and not raw.endswith(b"\n"):
                    self._lines.put(("overflow", None))
                    return
                text = raw.decode("utf-8", errors="replace")
                self._lines.put(("line", text.rstrip("\n").rstrip("\r")))
        except (OSError, ValueError):
            pass
        self._lines.put(("eof", None))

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

    def write_line(self, line: str) -> None:
        """Send one line (no line breaks inside) to the process's stdin."""
        if "\n" in line or "\r" in line:
            raise ValueError("one line only")
        try:
            self._stdin.write(line.encode("utf-8") + b"\n")
        except (OSError, ValueError) as exc:
            raise SandboxError("the sandboxed process isn't reading") from exc

    def close_stdin(self) -> None:
        try:
            self._stdin.close()
        except OSError:
            pass

    def read_line(self, timeout: float) -> str | None:
        """The next stdout line (without its line break), or None at the end of output.
        Raises TimeoutError if none comes in time, SandboxProtocolError for a line over
        LINE_CAP."""
        if self._ended is None:
            try:
                kind, text = self._lines.get(timeout=max(0.0, timeout))
            except queue.Empty:
                raise TimeoutError("no line from the sandboxed process") from None
            if kind == "line":
                return text
            self._ended = kind
        if self._ended == "overflow":
            raise SandboxProtocolError("a line from the sandboxed process was too long")
        return None

    def stderr_tail(self, chars: int = 1000) -> str:
        """The last `chars` characters of stderr so far (for the server log only)."""
        with self._err_lock:
            return "".join(self._err)[-chars:]

    def kill(self) -> None:
        """Terminate the job (and so the process). Safe to call more than once."""
        if self._job and not _TerminateJobObject(self._job, KILL_EXIT_CODE):
            code = ctypes.get_last_error()
            if self.returncode is None:
                raise SandboxError("TerminateJobObject failed", code)

    def wait(self, timeout: float | None = None) -> int | None:
        """Wait for the process to end; its exit code, or None if it's still running."""
        if not self._process:
            return None
        ms = INFINITE if timeout is None else max(0, int(timeout * 1000))
        if _WaitForSingleObject(self._process, ms) != WAIT_OBJECT_0:
            return None
        return self._exit_code()

    @property
    def returncode(self) -> int | None:
        if not self._process or _WaitForSingleObject(self._process, 0) != WAIT_OBJECT_0:
            return None
        return self._exit_code()

    def _exit_code(self) -> int | None:
        code = wintypes.DWORD()
        if not _GetExitCodeProcess(self._process, ctypes.byref(code)):
            return None
        return code.value

    def close(self) -> None:
        """Terminate the job, close every handle and stop the reader threads."""
        if self._closed:
            return
        self._closed = True
        try:
            if self._job:
                _TerminateJobObject(self._job, KILL_EXIT_CODE)
            if self._process:
                _WaitForSingleObject(self._process, 2000)
            self.close_stdin()
            for thread in (self._out_thread, self._err_thread):
                thread.join(1.0)
            for pipe in (self._stdout, self._stderr):
                try:
                    pipe.close()
                except OSError:
                    pass
        finally:
            self._release()

    def _release(self) -> None:
        if self._process:
            _close(self._process)
            self._process = None
        if self._job:
            _close(self._job)
            self._job = None
        if self._on_close:
            callback, self._on_close = self._on_close, None
            callback()

    def __enter__(self) -> SandboxProcess:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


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
        logger: logging.Logger | None = None,
    ) -> None:
        if app_dir is None:
            from desk_buddy.config import app_data_dir

            app_dir = app_data_dir()
        self.profile = profile
        self.app_dir = Path(app_dir)
        self.base_prefix = os.path.realpath(base_prefix or sys.base_prefix)
        self._log = logger or log
        self._lock = threading.RLock()
        self._sid: str | None = None
        self._python_dir: Path | None = None
        self._prepare_error: str | None = None
        self._self_test: Status | None = None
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
        try:
            entries = [e for e in os.scandir(root) if e.name != keep]
        except OSError:
            return
        for entry in entries:
            if entry.name.startswith(TMP_PREFIX) and entry.name.endswith(f"-{os.getpid()}"):
                continue  # this process's own copy in progress (another thread's)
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
        """Empty the AC folder before a run; best effort, links removed, never followed."""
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

    def start(self, *, loader: str = DEFAULT_LOADER, memory_mb: int = MEMORY_MB) -> SandboxProcess:
        """Launch one sandboxed python.exe (after prepare and emptying the AC folder).
        Raises SandboxError, including when a run is already live."""
        self.prepare()
        with self._lock:
            if self._active:
                raise SandboxError("a sandboxed run is already in progress")
            self._active = True
        try:
            self.empty_container_dir()
            assert self._python_dir is not None
            return SandboxProcess(
                python_exe=str(self._python_dir / "python.exe"),
                cwd=str(self._python_dir),
                profile=self.profile,
                loader=loader,
                memory_mb=memory_mb,
                on_close=self._released,
            )
        except BaseException:
            self._released()
            raise

    def _released(self) -> None:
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
        process ends or `timeout` passes (then the job is killed)."""
        deadline = time.monotonic() + timeout
        with self.start(memory_mb=memory_mb) as proc:
            result = RunResult(returncode=None)
            try:
                proc.write_line(json.dumps({"code": code, "inputs": dict(inputs or {})}))
            except SandboxError:
                pass  # it ended already; the output says why
            while True:
                try:
                    line = proc.read_line(deadline - time.monotonic())
                except TimeoutError:
                    proc.kill()
                    result.timed_out = True
                    break
                except SandboxProtocolError:
                    proc.kill()
                    result.overflow = True
                    break
                if line is None:
                    break
                result.lines.append(line)
            result.returncode = proc.wait(max(0.5, deadline - time.monotonic()))
            if result.returncode is None:
                proc.kill()
                result.timed_out = True
                result.returncode = proc.wait(2.0)
            time.sleep(0.02)  # let the stderr reader catch up
            result.stderr = proc.stderr_tail()
        return result

    # availability

    def self_test(self) -> Status:
        """The probe (cached for the process): in the sandbox, a name lookup, a public IP,
        a loopback listener here and listing the user's folder must all fail."""
        with self._lock:
            if self._self_test is not None:
                return self._self_test
            started = time.perf_counter()
            try:
                report = self._run_probe()
            except (SandboxError, OSError) as exc:
                status = Status(False, f"the sandbox couldn't run: {exc}")
            else:
                holes = probe_failures(report)
                if holes:
                    status = Status(
                        False, "the sandbox isn't working on this PC: " + ", ".join(holes)
                    )
                else:
                    status = Status(True)
            if not status.ok:
                self._log.warning("Sandbox: built skills are off: %s", status.reason)
            else:
                self._log.info("Sandbox: self-test passed in %.1f s", time.perf_counter() - started)
            self._self_test = status
            return status

    def _run_probe(self) -> dict[str, Any]:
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
                profile_dir = os.environ.get("USERPROFILE") or str(Path.home())
                result = self.run(
                    PROBE_CODE, {"port": port, "profile": profile_dir}, timeout=PROBE_TIMEOUT_S
                )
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

    def status(self) -> Status:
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
            return self.self_test()
        except Exception as exc:
            self._log.warning("Sandbox: self-test failed (%s)", type(exc).__name__)
            return Status(False, "the sandbox self-test failed")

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


def sandbox_status() -> Status:
    """Whether built skills can run on this PC (cached after the first call)."""
    return default_sandbox().status()


def self_test() -> Status:
    """The sandbox self-test, once per process."""
    return sandbox_status()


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
