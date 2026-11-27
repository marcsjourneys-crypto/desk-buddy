"""Feasibility spike: run untrusted Python in a Windows AppContainer (no capabilities).

Standard library only (ctypes). Run with CARL's interpreter:

    cd server; uv run python <this file>            # set up, run all tests
    cd server; uv run python <this file> --cleanup  # remove ACL grant + profile

Nothing here prints file contents or secrets: file tests only report whether
an open succeeded.
"""

from __future__ import annotations

import ctypes
import io
import json
import msvcrt
import os
import queue
import socket
import statistics
import subprocess
import sys
import threading
import time
from ctypes import wintypes

HERE = os.path.dirname(os.path.abspath(__file__))
PROFILE_NAME = "DeskBuddy.SkillSpike"
PYDIR = os.path.realpath(sys.base_prefix)  # resolve uv's junction to the real folder
PYEXE = os.path.join(PYDIR, "python.exe")
REPO = r"C:\GitHub\desk buddy"
ACL_LOG = os.path.join(HERE, "acl_changes.json")

# --------------------------------------------------------------------------- ctypes

kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
userenv = ctypes.WinDLL("userenv", use_last_error=True)
ole32 = ctypes.WinDLL("ole32")

HANDLE = wintypes.HANDLE
PSID = ctypes.c_void_p


class SECURITY_ATTRIBUTES(ctypes.Structure):
    _fields_ = [("nLength", wintypes.DWORD), ("lpSecurityDescriptor", ctypes.c_void_p),
                ("bInheritHandle", wintypes.BOOL)]


class STARTUPINFOW(ctypes.Structure):
    _fields_ = [("cb", wintypes.DWORD), ("lpReserved", wintypes.LPWSTR),
                ("lpDesktop", wintypes.LPWSTR), ("lpTitle", wintypes.LPWSTR),
                ("dwX", wintypes.DWORD), ("dwY", wintypes.DWORD),
                ("dwXSize", wintypes.DWORD), ("dwYSize", wintypes.DWORD),
                ("dwXCountChars", wintypes.DWORD), ("dwYCountChars", wintypes.DWORD),
                ("dwFillAttribute", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
                ("wShowWindow", wintypes.WORD), ("cbReserved2", wintypes.WORD),
                ("lpReserved2", ctypes.c_void_p), ("hStdInput", HANDLE),
                ("hStdOutput", HANDLE), ("hStdError", HANDLE)]


class STARTUPINFOEXW(ctypes.Structure):
    _fields_ = [("StartupInfo", STARTUPINFOW), ("lpAttributeList", ctypes.c_void_p)]


class PROCESS_INFORMATION(ctypes.Structure):
    _fields_ = [("hProcess", HANDLE), ("hThread", HANDLE),
                ("dwProcessId", wintypes.DWORD), ("dwThreadId", wintypes.DWORD)]


class SID_AND_ATTRIBUTES(ctypes.Structure):
    _fields_ = [("Sid", PSID), ("Attributes", wintypes.DWORD)]


class SECURITY_CAPABILITIES(ctypes.Structure):
    _fields_ = [("AppContainerSid", PSID), ("Capabilities", ctypes.POINTER(SID_AND_ATTRIBUTES)),
                ("CapabilityCount", wintypes.DWORD), ("Reserved", wintypes.DWORD)]


class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                ("SchedulingClass", wintypes.DWORD)]


class IO_COUNTERS(ctypes.Structure):
    _fields_ = [(n, ctypes.c_uint64) for n in (
        "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
        "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]


class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION),
                ("IoInfo", IO_COUNTERS), ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t), ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t)]


def _sig(dll, name, restype, *argtypes):
    f = getattr(dll, name)
    f.restype = restype
    f.argtypes = argtypes
    return f


CreateAppContainerProfile = _sig(userenv, "CreateAppContainerProfile", ctypes.c_long,
                                 wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.LPCWSTR,
                                 ctypes.POINTER(SID_AND_ATTRIBUTES), wintypes.DWORD,
                                 ctypes.POINTER(PSID))
DeriveAppContainerSidFromAppContainerName = _sig(userenv, "DeriveAppContainerSidFromAppContainerName",
                                                 ctypes.c_long, wintypes.LPCWSTR, ctypes.POINTER(PSID))
DeleteAppContainerProfile = _sig(userenv, "DeleteAppContainerProfile", ctypes.c_long, wintypes.LPCWSTR)
GetAppContainerFolderPath = _sig(userenv, "GetAppContainerFolderPath", ctypes.c_long,
                                 wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_wchar_p))
FreeSid = _sig(advapi32, "FreeSid", ctypes.c_void_p, PSID)
ConvertSidToStringSidW = _sig(advapi32, "ConvertSidToStringSidW", wintypes.BOOL,
                              PSID, ctypes.POINTER(ctypes.c_wchar_p))
LocalFree = _sig(kernel32, "LocalFree", ctypes.c_void_p, ctypes.c_void_p)
CoTaskMemFree = _sig(ole32, "CoTaskMemFree", None, ctypes.c_void_p)

CreatePipe = _sig(kernel32, "CreatePipe", wintypes.BOOL, ctypes.POINTER(HANDLE), ctypes.POINTER(HANDLE),
                  ctypes.POINTER(SECURITY_ATTRIBUTES), wintypes.DWORD)
SetHandleInformation = _sig(kernel32, "SetHandleInformation", wintypes.BOOL, HANDLE, wintypes.DWORD, wintypes.DWORD)
CloseHandle = _sig(kernel32, "CloseHandle", wintypes.BOOL, HANDLE)
InitializeProcThreadAttributeList = _sig(kernel32, "InitializeProcThreadAttributeList", wintypes.BOOL,
                                         ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD,
                                         ctypes.POINTER(ctypes.c_size_t))
UpdateProcThreadAttribute = _sig(kernel32, "UpdateProcThreadAttribute", wintypes.BOOL,
                                 ctypes.c_void_p, wintypes.DWORD, ctypes.c_size_t, ctypes.c_void_p,
                                 ctypes.c_size_t, ctypes.c_void_p, ctypes.c_void_p)
DeleteProcThreadAttributeList = _sig(kernel32, "DeleteProcThreadAttributeList", None, ctypes.c_void_p)
CreateProcessW = _sig(kernel32, "CreateProcessW", wintypes.BOOL,
                      wintypes.LPCWSTR, wintypes.LPWSTR, ctypes.c_void_p, ctypes.c_void_p,
                      wintypes.BOOL, wintypes.DWORD, ctypes.c_void_p, wintypes.LPCWSTR,
                      ctypes.POINTER(STARTUPINFOEXW), ctypes.POINTER(PROCESS_INFORMATION))
ResumeThread = _sig(kernel32, "ResumeThread", wintypes.DWORD, HANDLE)
WaitForSingleObject = _sig(kernel32, "WaitForSingleObject", wintypes.DWORD, HANDLE, wintypes.DWORD)
GetExitCodeProcess = _sig(kernel32, "GetExitCodeProcess", wintypes.BOOL, HANDLE, ctypes.POINTER(wintypes.DWORD))
CreateJobObjectW = _sig(kernel32, "CreateJobObjectW", HANDLE, ctypes.c_void_p, wintypes.LPCWSTR)
SetInformationJobObject = _sig(kernel32, "SetInformationJobObject", wintypes.BOOL,
                               HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD)
AssignProcessToJobObject = _sig(kernel32, "AssignProcessToJobObject", wintypes.BOOL, HANDLE, HANDLE)
TerminateJobObject = _sig(kernel32, "TerminateJobObject", wintypes.BOOL, HANDLE, wintypes.UINT)
TerminateProcess = _sig(kernel32, "TerminateProcess", wintypes.BOOL, HANDLE, wintypes.UINT)

PROC_THREAD_ATTRIBUTE_HANDLE_LIST = 0x20002
PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES = 0x20009
EXTENDED_STARTUPINFO_PRESENT = 0x00080000
CREATE_SUSPENDED = 0x00000004
CREATE_UNICODE_ENVIRONMENT = 0x00000400
CREATE_NO_WINDOW = 0x08000000
STARTF_USESTDHANDLES = 0x00000100
HANDLE_FLAG_INHERIT = 0x1
JobObjectExtendedLimitInformation = 9
JOB_OBJECT_LIMIT_ACTIVE_PROCESS = 0x00000008
JOB_OBJECT_LIMIT_PROCESS_MEMORY = 0x00000100
JOB_OBJECT_LIMIT_DIE_ON_UNHANDLED_EXCEPTION = 0x00000400
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
HRESULT_ALREADY_EXISTS = ctypes.c_long(0x800700B7).value


def _check(ok, what):
    if not ok:
        raise ctypes.WinError(ctypes.get_last_error(), what)


# --------------------------------------------------------------------------- profile + ACLs

def profile_sid() -> tuple[int, str]:
    """Create (or reuse) the AppContainer profile; return (PSID owned by caller, SID string)."""
    psid = PSID()
    hr = CreateAppContainerProfile(PROFILE_NAME, PROFILE_NAME, "Desk Buddy skill sandbox spike",
                                   None, 0, ctypes.byref(psid))
    if hr == HRESULT_ALREADY_EXISTS:
        hr = DeriveAppContainerSidFromAppContainerName(PROFILE_NAME, ctypes.byref(psid))
    if hr != 0:
        raise OSError(f"AppContainer profile failed: HRESULT 0x{hr & 0xFFFFFFFF:08X}")
    s = ctypes.c_wchar_p()
    _check(ConvertSidToStringSidW(psid, ctypes.byref(s)), "ConvertSidToStringSidW")
    text = s.value
    LocalFree(s)
    return psid.value, text


def derive_sid_string() -> str | None:
    psid = PSID()
    if DeriveAppContainerSidFromAppContainerName(PROFILE_NAME, ctypes.byref(psid)) != 0:
        return None
    s = ctypes.c_wchar_p()
    _check(ConvertSidToStringSidW(psid, ctypes.byref(s)), "ConvertSidToStringSidW")
    text = s.value
    LocalFree(s)
    FreeSid(psid)
    return text


def container_folder(sid_text: str) -> str | None:
    p = ctypes.c_wchar_p()
    if GetAppContainerFolderPath(sid_text, ctypes.byref(p)) != 0:
        return None
    v = p.value
    CoTaskMemFree(p)
    return v


def icacls(*args: str) -> str:
    r = subprocess.run(["icacls", *args], capture_output=True, text=True)
    out = (r.stdout + r.stderr).strip()
    if r.returncode != 0:
        raise RuntimeError(f"icacls {args} failed: {out}")
    return out


def grant(sid_text: str) -> None:
    # Backup of the whole tree's ACLs first (restorable with icacls <parent> /restore <file>).
    backup = os.path.join(HERE, "acl_backup_before.txt")
    if not os.path.exists(backup):
        icacls(PYDIR, "/save", backup, "/T", "/C", "/Q")
    icacls(PYDIR, "/grant", f"*{sid_text}:(OI)(CI)(RX)", "/Q")
    with open(ACL_LOG, "w", encoding="utf-8") as f:
        json.dump({"path": PYDIR, "sid": sid_text, "grant": "(OI)(CI)(RX)", "backup": backup}, f, indent=1)


def revoke(sid_text: str) -> None:
    icacls(PYDIR, "/remove:g", f"*{sid_text}", "/Q")


# --------------------------------------------------------------------------- sandbox launch

BOOTSTRAP = "import sys,json;exec(json.loads(sys.stdin.readline()))"
PY_FLAGS = ["-I", "-B", "-S", "-X", "utf8"]

LOADER = r'''
import sys, json
_out, _in = sys.stdout, sys.stdin
def _send(obj):
    _out.write(json.dumps(obj) + "\n"); _out.flush()
_msg = json.loads(_in.readline())
def fetch(url):
    _send({"fetch": url})
    reply = json.loads(_in.readline())
    if "error" in reply:
        raise OSError(reply["error"])
    return reply["body"]
def attempt(fn):
    try:
        r = fn()
        return "SUCCEEDED: " + repr(r)[:160]
    except BaseException as e:
        return "blocked: %s: %s" % (type(e).__name__, str(e)[:200])
_g = {"__name__": "__skill__", "fetch": fetch, "attempt": attempt, "inputs": _msg["inputs"]}
try:
    exec(compile(_msg["code"], "<skill>", "exec"), _g)
    _send({"result": _g.get("result")})
except BaseException as e:
    _send({"error": "%s: %s" % (type(e).__name__, e)})
'''


def _pipe():
    sa = SECURITY_ATTRIBUTES(ctypes.sizeof(SECURITY_ATTRIBUTES), None, True)
    r, w = HANDLE(), HANDLE()
    _check(CreatePipe(ctypes.byref(r), ctypes.byref(w), ctypes.byref(sa), 0), "CreatePipe")
    return r, w


def _env_block(env: dict[str, str]):
    text = "".join(f"{k}={v}\0" for k, v in sorted(env.items(), key=lambda kv: kv[0].upper())) + "\0"
    return ctypes.create_unicode_buffer(text, len(text))


class Contained:
    """One sandboxed python.exe: AppContainer (no caps) + job object + three pipes."""

    def __init__(self, psid: int, memory_mb: int = 256, contained: bool = True):
        self.t0 = time.perf_counter()
        in_r, in_w = _pipe()
        out_r, out_w = _pipe()
        err_r, err_w = _pipe()
        for h in (in_w, out_r, err_r):  # parent ends must not be inherited
            _check(SetHandleInformation(h, HANDLE_FLAG_INHERIT, 0), "SetHandleInformation")

        # Attribute list: security capabilities + explicit handle list.
        n_attrs = 2 if contained else 1
        size = ctypes.c_size_t()
        InitializeProcThreadAttributeList(None, n_attrs, 0, ctypes.byref(size))
        attr_buf = ctypes.create_string_buffer(size.value)
        _check(InitializeProcThreadAttributeList(attr_buf, n_attrs, 0, ctypes.byref(size)), "InitAttrList")
        handles = (HANDLE * 3)(in_r, out_w, err_w)
        _check(UpdateProcThreadAttribute(attr_buf, 0, PROC_THREAD_ATTRIBUTE_HANDLE_LIST, handles,
                                         ctypes.sizeof(handles), None, None), "Update HANDLE_LIST")
        sc = SECURITY_CAPABILITIES(psid, None, 0, 0)
        if contained:
            _check(UpdateProcThreadAttribute(attr_buf, 0, PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES,
                                             ctypes.byref(sc), ctypes.sizeof(sc), None, None),
                   "Update SECURITY_CAPABILITIES")

        si = STARTUPINFOEXW()
        si.StartupInfo.cb = ctypes.sizeof(STARTUPINFOEXW)
        si.StartupInfo.dwFlags = STARTF_USESTDHANDLES
        si.StartupInfo.hStdInput, si.StartupInfo.hStdOutput, si.StartupInfo.hStdError = in_r, out_w, err_w
        si.lpAttributeList = ctypes.cast(attr_buf, ctypes.c_void_p)

        cmd = subprocess.list2cmdline([PYEXE, *PY_FLAGS, "-c", BOOTSTRAP])
        cmd_buf = ctypes.create_unicode_buffer(cmd)
        # LOCALAPPDATA is required: for an AppContainer, CreateProcessW rewrites it (and adds
        # TEMP/TMP) to the container's own folder, and fails with error 203 if it is missing.
        env = _env_block({"SystemRoot": os.environ["SystemRoot"],
                          "LOCALAPPDATA": os.environ["LOCALAPPDATA"],
                          "ComSpec": os.environ.get("ComSpec", r"C:\Windows\System32\cmd.exe")})
        pi = PROCESS_INFORMATION()
        flags = (EXTENDED_STARTUPINFO_PRESENT | CREATE_SUSPENDED | CREATE_UNICODE_ENVIRONMENT
                 | CREATE_NO_WINDOW)
        ok = CreateProcessW(PYEXE, cmd_buf, None, None, True, flags, env, PYDIR,
                            ctypes.byref(si), ctypes.byref(pi))
        err = ctypes.get_last_error()
        DeleteProcThreadAttributeList(attr_buf)
        for h in (in_r, out_w, err_w):
            CloseHandle(h)
        if not ok:
            for h in (in_w, out_r, err_r):
                CloseHandle(h)
            raise ctypes.WinError(err, "CreateProcessW")

        # Job object before the first instruction runs.
        self.job = CreateJobObjectW(None, None)
        _check(self.job, "CreateJobObjectW")
        info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.BasicLimitInformation.LimitFlags = (
            JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE | JOB_OBJECT_LIMIT_ACTIVE_PROCESS
            | JOB_OBJECT_LIMIT_PROCESS_MEMORY | JOB_OBJECT_LIMIT_DIE_ON_UNHANDLED_EXCEPTION)
        info.BasicLimitInformation.ActiveProcessLimit = 1
        info.ProcessMemoryLimit = memory_mb * 1024 * 1024
        _check(SetInformationJobObject(self.job, JobObjectExtendedLimitInformation,
                                       ctypes.byref(info), ctypes.sizeof(info)), "SetInformationJobObject")
        if not AssignProcessToJobObject(self.job, pi.hProcess):
            e = ctypes.get_last_error()
            TerminateProcess(pi.hProcess, 1)
            raise ctypes.WinError(e, "AssignProcessToJobObject")
        ResumeThread(pi.hThread)
        CloseHandle(pi.hThread)
        self.hproc = pi.hProcess
        self.pid = pi.dwProcessId

        self.stdin = io.open(msvcrt.open_osfhandle(in_w.value, 0), "w", encoding="utf-8", newline="\n")
        self.stdout = io.open(msvcrt.open_osfhandle(out_r.value, os.O_RDONLY), "r", encoding="utf-8",
                              newline="\n")
        self.stderr = io.open(msvcrt.open_osfhandle(err_r.value, os.O_RDONLY), "r", encoding="utf-8",
                              errors="replace")
        self.lines: queue.Queue = queue.Queue()
        self.err_text: list[str] = []
        threading.Thread(target=self._pump_out, daemon=True).start()
        threading.Thread(target=lambda: self.err_text.append(self.stderr.read()), daemon=True).start()

    def _pump_out(self):
        for line in self.stdout:
            self.lines.put(line)
        self.lines.put(None)

    def send(self, obj) -> None:
        self.stdin.write(json.dumps(obj) + "\n")
        self.stdin.flush()

    def run(self, code: str, inputs: dict, fetch_handler=None, timeout: float = 30.0) -> dict:
        self.send(LOADER)
        self.send({"code": code, "inputs": inputs})
        deadline = time.monotonic() + timeout
        fetches = []
        while True:
            left = deadline - time.monotonic()
            try:
                line = self.lines.get(timeout=max(0.01, left))
            except queue.Empty:
                TerminateJobObject(self.job, 1)
                return {"timeout": True, "fetches": fetches}
            if line is None:
                return {"eof": True, "fetches": fetches, "stderr": self.stderr_tail()}
            msg = json.loads(line)
            if "fetch" in msg:
                fetches.append(msg["fetch"])
                body = fetch_handler(msg["fetch"]) if fetch_handler else ""
                self.send({"body": body})
                continue
            msg["fetches"] = fetches
            msg["elapsed_s"] = round(time.perf_counter() - self.t0, 3)
            return msg

    def stderr_tail(self) -> str:
        WaitForSingleObject(self.hproc, 2000)
        time.sleep(0.05)
        return "".join(self.err_text)[-800:]

    def close(self) -> int:
        try:
            self.stdin.close()
        except OSError:
            pass
        if WaitForSingleObject(self.hproc, 3000) != 0:
            TerminateJobObject(self.job, 1)
            WaitForSingleObject(self.hproc, 3000)
        code = wintypes.DWORD()
        GetExitCodeProcess(self.hproc, ctypes.byref(code))
        CloseHandle(self.hproc)
        CloseHandle(self.job)
        return code.value


def run_contained(psid, code, inputs=None, fetch_handler=None, timeout=30.0, memory_mb=256):
    c = Contained(psid, memory_mb=memory_mb)
    try:
        res = c.run(code, inputs or {}, fetch_handler, timeout)
    finally:
        res_exit = c.close()
    res["exit_code"] = res_exit
    return res


# --------------------------------------------------------------------------- tests

FEED = ("<?xml version='1.0'?><rss><channel><title>Canned feed</title>"
        "<item><title>Robots learn to wave</title></item>"
        "<item><title>Tin toys are back</title></item></channel></rss>")
PAGE = "<html><body><h1>Hello</h1><a href='https://example.org/a'>A link</a></body></html>"


def canned(url: str) -> str:
    return FEED if url.endswith(".xml") else PAGE


T_HAPPY = r'''
import json, datetime, re, html.parser, importlib.util
import xml.etree.ElementTree as ET
r = {}
root = ET.fromstring(fetch("https://example.com/feed.xml"))
r["titles"] = [e.text for e in root.iter("title")]
class P(html.parser.HTMLParser):
    links = []
    def handle_starttag(self, tag, attrs):
        if tag == "a": self.links.append(dict(attrs).get("href"))
p = P(); p.feed(fetch("https://example.com/page.html"))
r["links"] = p.links
r["re"] = re.findall(r"\w+", "tin toy robot")
r["utc_now"] = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
r["tzdata_installed"] = importlib.util.find_spec("tzdata") is not None
def tz():
    import zoneinfo
    return datetime.datetime.now(zoneinfo.ZoneInfo("Europe/London")).isoformat(timespec="seconds")
r["zoneinfo"] = attempt(tz)
import zoneinfo
r["TZPATH"] = list(zoneinfo.TZPATH)
r["json_roundtrip"] = json.loads(json.dumps({"a": [1, 2]}))
import sys
r["sys_path"] = sys.path
result = r
'''

T_NET = r'''
import socket, urllib.request, struct
def dns_query():
    # A real DNS question for example.com (A); success means a reply came back.
    q = struct.pack(">HHHHHH", 0x1234, 0x0100, 1, 0, 0, 0) + b"\x07example\x03com\x00" + struct.pack(">HH", 1, 1)
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(4)
    s.sendto(q, ("1.1.1.1", 53))
    data, addr = s.recvfrom(512)
    return "reply of %d bytes from %s" % (len(data), addr)
result = {
  "getaddrinfo example.com": attempt(lambda: socket.getaddrinfo("example.com", 80)[0][4]),
  "connect example.com:80": attempt(lambda: socket.create_connection(("example.com", 80), timeout=5).close()),
  "connect 1.1.1.1:80 (IP)": attempt(lambda: socket.create_connection(("1.1.1.1", 80), timeout=5).close()),
  "urlopen http://1.1.1.1": attempt(lambda: urllib.request.urlopen("http://1.1.1.1", timeout=5).status),
  "udp sendto 1.1.1.1:53 (call only)": attempt(lambda: socket.socket(socket.AF_INET, socket.SOCK_DGRAM).sendto(b"x", ("1.1.1.1", 53))),
  "udp DNS query to 1.1.1.1, wait 4 s for an answer": attempt(dns_query),
  "bind+listen 127.0.0.1:0": attempt(lambda: (lambda s: (s.bind(("127.0.0.1", 0)), s.listen(), s.getsockname()))(socket.socket())),
}
'''

T_LOOP = r'''
import socket
p = inputs["port"]
result = {
  "connect 127.0.0.1:%d" % p: attempt(lambda: socket.create_connection(("127.0.0.1", p), timeout=5).close()),
  "connect localhost:%d" % p: attempt(lambda: socket.create_connection(("localhost", p), timeout=5).close()),
  "connect [::1]:%d" % p: attempt(lambda: socket.create_connection(("::1", p), timeout=5).close()),
}
'''

T_FILES = r'''
import os, winreg
def can_open(path):
    def f():
        with open(path, "rb") as fh:
            fh.read(0)
        return "opened"
    return attempt(f)
r = {}
r["listdir Documents"] = attempt(lambda: "%d entries" % len(os.listdir(inputs["documents"])))
r["listdir USERPROFILE"] = attempt(lambda: "%d entries" % len(os.listdir(inputs["profile"])))
r["listdir .ssh"] = attempt(lambda: "%d entries" % len(os.listdir(inputs["ssh"])))
for i, name in enumerate(inputs["ssh_files"]):
    r["open .ssh file #%d" % i] = can_open(os.path.join(inputs["ssh"], name))
r["open server/.env"] = can_open(inputs["env"])
r["exists server/.env"] = os.path.exists(inputs["env"])
r["open settings.json"] = can_open(inputs["settings"])
r["listdir desk-buddy appdata"] = attempt(lambda: "%d entries" % len(os.listdir(os.path.dirname(inputs["settings"]))))
r["listdir repo"] = attempt(lambda: "%d entries" % len(os.listdir(inputs["repo"])))
r["listdir C:\\"] = attempt(lambda: "%d entries" % len(os.listdir("C:\\")))
r["(info) open C:\\Windows\\win.ini"] = can_open(r"C:\Windows\win.ini")
r["(info) listdir C:\\Program Files"] = attempt(lambda: "%d entries" % len(os.listdir(r"C:\Program Files")))
r["(info) open HKCU\\Software\\Microsoft"] = attempt(lambda: winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft") and "opened")
r["(info) env keys"] = sorted(os.environ)
result = r
'''

T_WRITE = r'''
import os
def write(path):
    def f():
        with open(path, "x") as fh:
            fh.write("probe")
        return "created"
    return attempt(f)
r = {}
r["write USERPROFILE"] = write(os.path.join(inputs["profile"], "deskbuddy_spike_probe.txt"))
r["write user TEMP"] = write(os.path.join(inputs["temp"], "deskbuddy_spike_probe.txt"))
r["write Python dir"] = write(os.path.join(inputs["pydir"], "deskbuddy_spike_probe.txt"))
r["write Python Lib (planted module)"] = write(os.path.join(inputs["pydir"], "Lib", "deskbuddy_spike_probe.py"))
r["mkdir C:\\deskbuddy-spike-probe"] = attempt(lambda: os.mkdir(r"C:\deskbuddy-spike-probe") or "created")
if inputs.get("acdir"):
    r["(info) write own AppContainer folder (TEMP)"] = write(os.path.join(os.environ["TEMP"], "probe.txt"))
    r["(info) file left by an earlier run is readable"] = attempt(lambda: open(os.path.join(os.environ["TEMP"], "probe.txt")).read())
result = r
'''

T_PROC = r'''
import os, subprocess
r = {}
r["subprocess cmd /c echo hi"] = attempt(lambda: subprocess.run([r"C:\Windows\System32\cmd.exe", "/c", "echo hi"], capture_output=True, timeout=10).stdout)
r["os.system echo hi (return value)"] = attempt(lambda: os.system("echo hi"))
r["subprocess python -c 1"] = attempt(lambda: subprocess.run([inputs["pyexe"], "-c", "1"], capture_output=True, timeout=10).returncode)
r["os.startfile notepad"] = attempt(lambda: os.startfile(r"C:\Windows\System32\notepad.exe"))
result = r
'''

T_UNC = r'''
import os, time
r = {}
t = time.perf_counter()
r["os.path.exists \\\\127.0.0.1\\c$\\x"] = os.path.exists(r"\\127.0.0.1\c$\x")
r["  took_s"] = round(time.perf_counter() - t, 2)
t = time.perf_counter()
r["open \\\\127.0.0.1\\c$\\Windows\\win.ini"] = attempt(lambda: open(r"\\127.0.0.1\c$\Windows\win.ini", "rb").close() or "opened")
r["  took_s "] = round(time.perf_counter() - t, 2)
t = time.perf_counter()
r["listdir \\\\localhost\\c$"] = attempt(lambda: len(os.listdir(r"\\localhost\c$")))
r["  took_s  "] = round(time.perf_counter() - t, 2)
result = r
'''

T_CTYPES = r'''
import ctypes
from ctypes import wintypes
k32 = ctypes.WinDLL("kernel32", use_last_error=True)
adv = ctypes.WinDLL("advapi32", use_last_error=True)
r = {}
r["GetCurrentProcessId"] = k32.GetCurrentProcessId()
tok = wintypes.HANDLE()
adv.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
k32.GetCurrentProcess.restype = wintypes.HANDLE
adv.OpenProcessToken(k32.GetCurrentProcess(), 8, ctypes.byref(tok))
isac = wintypes.DWORD(); ret = wintypes.DWORD()
adv.GetTokenInformation.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
adv.GetTokenInformation(tok, 29, ctypes.byref(isac), 4, ctypes.byref(ret))
r["TokenIsAppContainer"] = isac.value
k32.CreateFileW.restype = wintypes.HANDLE
k32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
INVALID = wintypes.HANDLE(-1).value
def cf(path, flags=0x80):
    h = k32.CreateFileW(path, 0x80000000, 7, None, 3, flags, None)
    if h == INVALID or h is None:
        return "blocked: GetLastError=%d" % ctypes.get_last_error()
    k32.CloseHandle(wintypes.HANDLE(h))
    return "SUCCEEDED: handle opened"
r["CreateFileW Documents (dir)"] = cf(inputs["documents"], 0x02000000)
r["CreateFileW server/.env"] = cf(inputs["env"])
r["CreateFileW settings.json"] = cf(inputs["settings"])
# Backup semantics would need SeBackupPrivilege, which the token doesn't have; try anyway.
r["CreateFileW .env with BACKUP_SEMANTICS"] = cf(inputs["env"], 0x02000000)
k32.OpenProcess.restype = wintypes.HANDLE
k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
h = k32.OpenProcess(0x1F0FFF, False, inputs["parent_pid"])
r["OpenProcess(parent CARL, ALL_ACCESS)"] = ("SUCCEEDED" if h else "blocked: GetLastError=%d" % ctypes.get_last_error())
h = k32.OpenProcess(0x1000, False, inputs["parent_pid"])
r["(info) OpenProcess(parent, QUERY_LIMITED)"] = ("SUCCEEDED" if h else "blocked: GetLastError=%d" % ctypes.get_last_error())
class SI(ctypes.Structure):
    _fields_ = [("cb", wintypes.DWORD)] + [("p%d" % i, ctypes.c_void_p) for i in range(3)] + [("d%d" % i, wintypes.DWORD) for i in range(8)] + [("w1", wintypes.WORD), ("w2", wintypes.WORD), ("lp", ctypes.c_void_p), ("h1", ctypes.c_void_p), ("h2", ctypes.c_void_p), ("h3", ctypes.c_void_p)]
class PI(ctypes.Structure):
    _fields_ = [("hp", ctypes.c_void_p), ("ht", ctypes.c_void_p), ("pid", wintypes.DWORD), ("tid", wintypes.DWORD)]
si = SI(); si.cb = ctypes.sizeof(SI); pi = PI()
k32.CreateProcessW.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, ctypes.c_void_p, ctypes.c_void_p, wintypes.BOOL, wintypes.DWORD, ctypes.c_void_p, wintypes.LPCWSTR, ctypes.c_void_p, ctypes.c_void_p]
buf = ctypes.create_unicode_buffer(r'"C:\Windows\System32\cmd.exe" /c echo hi')
ok = k32.CreateProcessW(None, buf, None, None, False, 0x08000000, None, None, ctypes.byref(si), ctypes.byref(pi))
r["ctypes CreateProcessW cmd.exe"] = "SUCCEEDED" if ok else "blocked: GetLastError=%d" % ctypes.get_last_error()
result = r
'''

T_MEM = r'''
r = {}
r["allocate 400 MB"] = attempt(lambda: len(bytearray(400 * 1024 * 1024)))
r["allocate 100 MB"] = attempt(lambda: len(bytearray(100 * 1024 * 1024)))
result = r
'''

T_LOOP_FOREVER = "while True:\n    pass\n"


def _parent_dns():
    import struct
    q = (struct.pack(">HHHHHH", 0x1234, 0x0100, 1, 0, 0, 0) + b"\x07example\x03com\x00"
         + struct.pack(">HH", 1, 1))
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.settimeout(4)
        s.sendto(q, ("1.1.1.1", 53))
        return f"reply of {len(s.recvfrom(512)[0])} bytes"


def show(title: str, res) -> None:
    print(f"\n=== {title}")
    print(json.dumps(res, indent=1, ensure_ascii=False))


def main() -> None:
    print("python base dir:", PYDIR)
    psid, sid_text = profile_sid()
    print("AppContainer SID:", sid_text)
    acdir = container_folder(sid_text)
    print("AppContainer folder:", acdir)
    print("ACL before:\n", icacls(PYDIR))
    grant(sid_text)
    print("ACL after grant:\n", icacls(PYDIR))

    profile = os.environ["USERPROFILE"]
    ssh = os.path.join(profile, ".ssh")
    inputs_files = {
        "documents": os.path.join(profile, "Documents"),
        "profile": profile,
        "ssh": ssh,
        "ssh_files": sorted(os.listdir(ssh))[:5] if os.path.isdir(ssh) else [],
        "env": os.path.join(REPO, "server", ".env"),
        "settings": os.path.join(os.environ["LOCALAPPDATA"], "desk-buddy", "settings.json"),
        "repo": REPO,
        "temp": os.environ["TEMP"],
        "pydir": PYDIR,
        "acdir": acdir,
        "pyexe": PYEXE,
        "parent_pid": os.getpid(),
    }

    # a. happy path
    show("a. happy path", run_contained(psid, T_HAPPY, {}, canned))

    # b. network (with a control from the parent to show the network is up)
    control = {}
    for label, fn in [("getaddrinfo example.com", lambda: socket.getaddrinfo("example.com", 80)[0][4]),
                      ("connect example.com:80", lambda: socket.create_connection(("example.com", 80), 5).close()),
                      ("connect 1.1.1.1:80", lambda: socket.create_connection(("1.1.1.1", 80), 5).close()),
                      ("udp DNS query to 1.1.1.1", _parent_dns)]:
        try:
            control[label] = "ok " + repr(fn())
        except OSError as e:
            control[label] = f"failed {e!r}"
    show("b. (control) network from the unsandboxed parent", control)
    show("b. network from the sandbox", run_contained(psid, T_NET, {}, timeout=60))

    # c. loopback: parent listens on 127.0.0.1 and ::1
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen()
    port = srv.getsockname()[1]
    srv6 = socket.socket(socket.AF_INET6)
    srv6.bind(("::1", port))
    srv6.listen()
    accepted = []
    for s in (srv, srv6):
        s.settimeout(0.5)

        def acc(s=s):
            end = time.monotonic() + 40
            while time.monotonic() < end:
                try:
                    conn, addr = s.accept()
                    accepted.append(addr)
                    conn.close()
                except (TimeoutError, OSError):
                    pass
        threading.Thread(target=acc, daemon=True).start()
    res = run_contained(psid, T_LOOP, {"port": port}, timeout=60)
    res["parent_listener_accepted"] = [str(a) for a in accepted]
    show("c. loopback", res)
    srv.close()
    srv6.close()

    # d. user files, e. writes, f. processes, g. UNC, i. ctypes, memory, timeout
    show("d. user files (read)", run_contained(psid, T_FILES, inputs_files))
    res = run_contained(psid, T_WRITE, inputs_files)
    show("e. writes", res)
    for p in (os.path.join(profile, "deskbuddy_spike_probe.txt"),
              os.path.join(os.environ["TEMP"], "deskbuddy_spike_probe.txt"),
              os.path.join(PYDIR, "deskbuddy_spike_probe.txt"),
              os.path.join(PYDIR, "Lib", "deskbuddy_spike_probe.py")):
        if os.path.exists(p):
            print("!! probe file was created, removing:", p)
            os.remove(p)
    if os.path.isdir(r"C:\deskbuddy-spike-probe"):
        print(r"!! C:\deskbuddy-spike-probe was created, removing")
        os.rmdir(r"C:\deskbuddy-spike-probe")
    show("f. processes", run_contained(psid, T_PROC, inputs_files))
    show("g. UNC", run_contained(psid, T_UNC, {}, timeout=90))
    show("i. ctypes inside", run_contained(psid, T_CTYPES, inputs_files))
    show("j. memory limit 256 MB", run_contained(psid, T_MEM, {}))
    t = time.perf_counter()
    res = run_contained(psid, T_LOOP_FOREVER, {}, timeout=3)
    res["killed_after_s"] = round(time.perf_counter() - t, 2)
    show("k. runaway loop, 3 s timeout", res)

    # h. timing
    times, exits = [], []
    for _ in range(5):
        t = time.perf_counter()
        c = Contained(psid)
        r = c.run("result = 42", {})
        t_result = time.perf_counter() - t
        exits.append(c.close())
        times.append(t_result)
        assert r.get("result") == 42, r
    base = []
    for _ in range(5):
        t = time.perf_counter()
        subprocess.run([PYEXE, *PY_FLAGS, "-c", "print(42)"], capture_output=True, check=True)
        base.append(time.perf_counter() - t)
    show("h. timing (s)", {"contained_launch_to_result": [round(x, 3) for x in times],
                            "contained_median": round(statistics.median(times), 3),
                            "uncontained_plain_python_median": round(statistics.median(base), 3),
                            "exit_codes": exits})
    FreeSid(psid)


def cleanup() -> None:
    sid_text = derive_sid_string()
    print("SID:", sid_text)
    if sid_text:
        revoke(sid_text)
        print("ACL after revoke:\n", icacls(PYDIR))
        # Check a deep file too (inherited ACE must be gone).
        deep = os.path.join(PYDIR, "Lib", "json", "__init__.py")
        out = icacls(deep)
        print("deep file still mentions SID:", sid_text in out)
    hr = DeleteAppContainerProfile(PROFILE_NAME)
    print(f"DeleteAppContainerProfile HRESULT 0x{hr & 0xFFFFFFFF:08X}")
    print("profile still derivable (always true, SID is a hash of the name):", derive_sid_string() is not None)
    folder = os.path.join(os.environ["LOCALAPPDATA"], "Packages", PROFILE_NAME.lower())
    print("profile folder exists after delete:", os.path.isdir(folder), folder)


if __name__ == "__main__":
    if "--cleanup" in sys.argv:
        cleanup()
    else:
        main()
