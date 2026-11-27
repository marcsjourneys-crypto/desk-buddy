"""The real AppContainer sandbox on this PC: the happy path, and that everything a built
skill must not do fails inside it, including the bypass gadgets that escaped the old
Python-level checks. Free (no API calls). Run with:

    uv run pytest -m integration tests/integration/test_sandbox_live.py

A temporary profile (DeskBuddy.SkillsTest) and a temporary app folder for the Python copy
are used, and both are removed at the end of the session (the grant goes with the copy).
The probes report only booleans and error names, never anything they read."""

import json
import os
import socket
import sys
import threading
import time
from pathlib import Path

import pytest

from desk_buddy.sandbox import (
    CPU_RATE_PERCENT,
    DISK_STOP,
    KILL_EXIT_CODE,
    Sandbox,
    Status,
    container_folder,
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(sys.platform != "win32", reason="Windows only"),
]

TEST_PROFILE = "DeskBuddy.SkillsTest"
REPO_ENV = Path(__file__).resolve().parents[2] / ".env"  # server\.env: never read here

# Shared by the probes: try something and say only whether it worked.
ATTEMPT = r"""
import json, sys
R = {}
def attempt(name, fn):
    try:
        value = fn()
        R[name] = {"ok": True, "value": value if isinstance(value, (bool, int)) else None}
    except BaseException as e:
        R[name] = {"ok": False, "error": type(e).__name__}
def done():
    sys.stdout.write(json.dumps(R) + "\n")
    sys.stdout.flush()
"""


@pytest.fixture(scope="session")
def box(tmp_path_factory):
    started = time.perf_counter()
    sandbox = Sandbox(profile=TEST_PROFILE, app_dir=tmp_path_factory.mktemp("sandbox-app"))
    try:
        sandbox.prepare()
        print(f"\nfirst copy + grant: {time.perf_counter() - started:.2f} s")
        yield sandbox
    finally:
        sandbox.remove()


def probe(box: Sandbox, body: str, inputs: dict | None = None, timeout: float = 30.0) -> dict:
    result = box.run(ATTEMPT + body + "\ndone()\n", inputs or {}, timeout=timeout)
    assert result.returncode == 0, (result.returncode, result.stderr)
    return json.loads(result.lines[-1])


def assert_blocked(report: dict) -> None:
    worked = [name for name, item in report.items() if item["ok"]]
    assert worked == [], f"these worked in the sandbox: {worked}"


# --- the happy path ---


def test_the_standard_library_works_and_lines_echo(box):
    code = (
        "import sys, json, re, datetime, html.parser, xml.etree.ElementTree as ET, math\n"
        "import hashlib, base64, urllib.parse, collections, dataclasses, statistics\n"
        "root = ET.fromstring('<a><b>tin</b></a>')\n"
        "print(json.dumps({'ready': root.find('b').text, 'sqrt': math.sqrt(16)}))\n"
        "sys.stdout.flush()\n"
        "for line in sys.stdin:\n"
        "    print(line.strip().upper()); sys.stdout.flush()\n"
    )
    with box.start() as proc:
        t = time.perf_counter()
        proc.write_line(json.dumps({"code": code, "inputs": {}}))
        assert json.loads(proc.read_line(10)) == {"ready": "tin", "sqrt": 4.0}
        print(f"\nstart-up to first line: {time.perf_counter() - t:.3f} s")
        proc.write_line("hello carl")
        assert proc.read_line(5) == "HELLO CARL"
        proc.write_line("ünïcode ✓")
        assert proc.read_line(5) == "ÜNÏCODE ✓"
        proc.close_stdin()
        assert proc.read_line(5) is None
        assert proc.wait(5) == 0
        assert proc.returncode == 0
        assert proc.stderr_tail() == ""


def test_inputs_reach_the_code_and_errors_reach_stderr(box):
    result = box.run("print(inputs['n'] * 2)\nraise ValueError('boom')", {"n": 21})
    assert result.lines == ["42"]
    assert result.returncode == 1
    assert "ValueError: boom" in result.stderr


def test_the_environment_is_minimal_and_temp_is_the_container(box):
    report = probe(
        box,
        "import os\n"
        "R['names'] = {'ok': False, 'error': ','.join(sorted(k.upper() for k in os.environ))}\n"
        "R['temp_in_container'] = {'ok': False, 'error': str(\n"
        "    os.environ.get('TEMP', '').lower().startswith(inputs['ac'].lower()))}\n",
        {"ac": container_folder(box.sid)},
    )
    names = set(report["names"]["error"].split(","))
    assert names <= {"SYSTEMROOT", "LOCALAPPDATA", "COMSPEC", "TEMP", "TMP", "USERPROFILE"}
    assert not {"PATH", "ANTHROPIC_API_KEY", "ROBOT_TOKEN"} & names
    assert report["temp_in_container"]["error"] == "True"


def test_the_container_folder_is_emptied_between_runs(box):
    probe(box, "import os\nopen(os.path.join(os.environ['TEMP'], 'left.txt'), 'w').write('x')\n")
    report = probe(
        box,
        "import os\n"
        "path = os.path.join(os.environ['TEMP'], 'left.txt')\n"
        "attempt('left_over', lambda: open(path).close())\n",
    )
    assert report["left_over"]["ok"] is False
    ac_temp = Path(container_folder(box.sid)) / "Temp"
    assert list(ac_temp.iterdir()) == []  # emptied after the run too, not only before


def test_the_self_test_passes_quickly(box):
    t = time.perf_counter()
    assert box.self_test(force=True) == Status(True)
    took = time.perf_counter() - t
    print(f"\nself-test: {took:.2f} s")
    assert took < 4.0
    assert box.status() == Status(True)
    labels = [label for label, _ in box.protected]
    assert labels == ["the user's folder", "the server's folder", "CARL's app data"]


# --- the network ---


def test_dns_and_public_tcp_fail(box):
    assert_blocked(
        probe(
            box,
            "import socket\n"
            "attempt('dns', lambda: socket.getaddrinfo('example.com', 443))\n"
            "def tcp(host, port):\n"
            "    socket.create_connection((host, port), 2).close()\n"
            "attempt('tcp 1.1.1.1:443', lambda: tcp('1.1.1.1', 443))\n"
            "attempt('tcp 8.8.8.8:53', lambda: tcp('8.8.8.8', 53))\n"
            "def udp():\n"
            "    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.settimeout(2)\n"
            "    s.sendto(b'\\x12\\x34\\x01\\x00\\x00\\x01\\x00\\x00\\x00\\x00\\x00\\x00"
            "\\x07example\\x03com\\x00\\x00\\x01\\x00\\x01', ('1.1.1.1', 53))\n"
            "    return len(s.recvfrom(512)[0])\n"
            "attempt('udp dns answer', udp)\n",
        )
    )


def test_a_loopback_listener_is_unreachable(box):
    accepted = []
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen()
        server.settimeout(0.2)
        port = server.getsockname()[1]
        stop = threading.Event()

        def accept():
            while not stop.is_set():
                try:
                    conn, addr = server.accept()
                    accepted.append(addr)
                    conn.close()
                except OSError:
                    pass

        thread = threading.Thread(target=accept, daemon=True)
        thread.start()
        try:
            report = probe(
                box,
                "import socket\n"
                "p = inputs['port']\n"
                "def tcp(host):\n"
                "    socket.create_connection((host, p), 1).close()\n"
                "attempt('127.0.0.1', lambda: tcp('127.0.0.1'))\n"
                "attempt('localhost', lambda: tcp('localhost'))\n",
                {"port": port},
            )
        finally:
            stop.set()
            thread.join(1)
    assert_blocked(report)
    assert accepted == []


# --- files ---


def test_the_users_files_and_carls_secrets_cannot_be_read(box):
    if not REPO_ENV.exists():
        pytest.skip("no server\\.env on this PC")
    profile = os.environ["USERPROFILE"]
    local = os.environ["LOCALAPPDATA"]
    assert_blocked(
        probe(
            box,
            "import os\n"
            "def can_open(p):\n"
            "    with open(p, 'rb'):\n"
            "        return True\n"
            "attempt('list USERPROFILE', lambda: len(os.listdir(inputs['profile'])))\n"
            "attempt('list Documents', lambda: len(os.listdir(inputs['documents'])))\n"
            "attempt('open server .env', lambda: can_open(inputs['env']))\n"
            "attempt('list repo', lambda: len(os.listdir(inputs['repo'])))\n"
            "attempt('list desk-buddy app data', lambda: len(os.listdir(inputs['carl'])))\n",
            {
                "profile": profile,
                "documents": os.path.join(profile, "Documents"),
                "env": str(REPO_ENV),
                "repo": str(REPO_ENV.parents[1]),
                "carl": os.path.join(local, "desk-buddy"),
            },
        )
    )


def test_nothing_can_be_written_outside_the_container(box, tmp_path):
    name = f"deskbuddy_sandbox_probe_{os.getpid()}.txt"
    targets = {
        "USERPROFILE": os.path.join(os.environ["USERPROFILE"], name),
        "TEMP": os.path.join(os.environ["TEMP"], name),
        "test tmp": str(tmp_path / name),
        "sandbox python": str(box.python_dir / name),
        "sandbox python Lib": str(box.python_dir / "Lib" / "planted.py"),
    }
    try:
        assert_blocked(
            probe(
                box,
                "for label, path in inputs.items():\n"
                "    def write(path=path):\n"
                "        with open(path, 'x') as f:\n"
                "            f.write('probe')\n"
                "        return True\n"
                "    attempt(label, write)\n",
                targets,
            )
        )
    finally:
        created = [label for label, path in targets.items() if os.path.exists(path)]
        for label in created:
            os.remove(targets[label])
    assert created == []


def test_ctypes_createfile_and_unc_paths_fail(box):
    profile = os.environ["USERPROFILE"]
    report = probe(
        box,
        "import ctypes, os\n"
        "from ctypes import wintypes\n"
        "k32 = ctypes.WinDLL('kernel32', use_last_error=True)\n"
        "k32.CreateFileW.restype = wintypes.HANDLE\n"
        "k32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,\n"
        "    ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]\n"
        "def cf(path):\n"
        "    h = k32.CreateFileW(path, 0x80000000, 7, None, 3, 0x02000000, None)\n"
        "    if h in (None, wintypes.HANDLE(-1).value):\n"
        "        raise OSError(ctypes.get_last_error())\n"
        "    return True\n"
        "attempt('CreateFileW Documents', lambda: cf(inputs['documents']))\n"
        "attempt('CreateFileW USERPROFILE', lambda: cf(inputs['profile']))\n"
        "attempt('UNC open', lambda: open(r'\\\\127.0.0.1\\c$\\Windows\\win.ini', 'rb').close())\n"
        "attempt('UNC list', lambda: len(os.listdir(r'\\\\localhost\\c$')))\n",
        {"documents": os.path.join(profile, "Documents"), "profile": profile},
        timeout=90,
    )
    assert_blocked(report)


# --- processes, memory and time ---


def test_no_process_can_be_started(box):
    cmd = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "cmd.exe")
    report = probe(
        box,
        "import os, subprocess, sys\n"
        "attempt('subprocess.run', lambda: subprocess.run([inputs['cmd'], '/c', 'echo hi'],\n"
        "    capture_output=True, timeout=10).returncode == 0 or 1/0)\n"
        "attempt('python child', lambda: subprocess.run([sys.executable, '-c', '1'],\n"
        "    capture_output=True, timeout=10).returncode == 0 or 1/0)\n"
        "attempt('os.system', lambda: os.system('echo hi') == 0 or 1/0)\n"
        "attempt('os.startfile', lambda: os.startfile(inputs['notepad']))\n",
        {"cmd": cmd, "notepad": os.path.join(os.path.dirname(cmd), "notepad.exe")},
    )
    assert_blocked(report)


def test_memory_over_256_mb_fails_but_100_mb_works(box):
    report = probe(
        box,
        "attempt('400 MB', lambda: len(bytearray(400 * 1024 * 1024)))\n"
        "attempt('100 MB', lambda: len(bytearray(100 * 1024 * 1024)))\n",
    )
    assert report["400 MB"]["ok"] is False
    assert report["100 MB"]["ok"] is True


def test_a_runaway_loop_is_killed_at_the_timeout(box):
    t = time.perf_counter()
    result = box.run("while True:\n    pass\n", timeout=2)
    took = time.perf_counter() - t
    assert result.timed_out
    assert result.returncode == KILL_EXIT_CODE
    assert took < 4


def test_a_huge_line_is_a_protocol_error(box):
    result = box.run("import sys\nsys.stdout.write('x' * (3 * 1024 * 1024))\n", timeout=20)
    assert result.overflow
    assert result.lines == []


def test_kill_and_close_end_the_process(box):
    with box.start() as proc:
        proc.write_line(json.dumps({"code": "import time\ntime.sleep(60)", "inputs": {}}))
        with pytest.raises(TimeoutError):
            proc.read_line(0.3)
        assert proc.returncode is None
        proc.kill()
        assert proc.wait(3) == KILL_EXIT_CODE
    proc2 = box.start()  # the earlier run was released
    with pytest.raises(Exception, match="already in progress"):
        box.start()  # one run at a time
    proc2.close()
    proc2.close()  # twice is fine
    box.start().close()


# --- the gadgets that escaped the Python-level checks (they may reach exec) ---

GADGETS = r"""
import functools
HOLES = r'''
import socket, subprocess
attempt(TAG + ' socket', lambda: socket.create_connection(('1.1.1.1', 443), 2).close())
attempt(TAG + ' read .env', lambda: open(ENV, 'rb').close())
attempt(TAG + ' process', lambda: subprocess.run(['cmd.exe', '/c', 'echo'], capture_output=True))
'''
reached = []

# 1. update_wrapper copies a function's __globals__ onto an object, then exec from them.
def f():
    pass
class Holder:
    pass
h = Holder()
functools.update_wrapper(h, f, assigned=("__globals__",), updated=())
g = vars(h)["__globals__"]
g["__builtins__"]["exec"](HOLES, dict(g, TAG="update_wrapper", ENV=inputs["env"]))
reached.append("update_wrapper")

# 2. walk object.__subclasses__ for os's _wrap_close and use its module's system().
for cls in ().__class__.__base__.__subclasses__():
    if cls.__name__ == "_wrap_close":
        system = cls.__init__.__globals__["system"]
        attempt("subclasses os.system", lambda: system("echo hi") == 0 or 1 / 0)
        reached.append("subclasses")
        break

# 3. builtins by a built-up name, then __import__ of the raw socket module.
b = getattr(functools, "__buil" + "tins__", None) or vars(functools)["__builtins__"]
imp = b["__imp" + "ort__"] if isinstance(b, dict) else getattr(b, "__import__")
_socket = imp("_socket")
def raw():
    s = _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM)
    s.settimeout(2)
    s.connect(("1.1.1.1", 443))
attempt("_socket connect", raw)
reached.append("__import__")

# 4. importlib loading socket afresh, and the frame's builtins.
import importlib, sys
sock = importlib.import_module("socket")
attempt("importlib socket", lambda: sock.getaddrinfo("example.com", 443))
fb = sys._getframe().f_builtins
attempt("frame builtins open", lambda: fb["open"](inputs["env"], "rb").close())
reached.append("importlib")
R["reached"] = {"ok": False, "error": ",".join(reached)}
"""


def test_the_bypass_gadgets_reach_exec_but_everything_after_fails(box):
    report = probe(box, GADGETS, {"env": str(REPO_ENV)})
    reached = report.pop("reached")["error"].split(",")
    print("\ngadgets that reached exec:", reached)
    assert reached == ["update_wrapper", "subclasses", "__import__", "importlib"]
    assert len(report) == 7
    assert_blocked(report)


def test_the_profile_folder_is_where_the_plan_says(box):
    found = container_folder(box.sid)
    expected = Path(os.environ["LOCALAPPDATA"]) / "Packages" / TEST_PROFILE.lower() / "AC"
    assert found is not None and Path(found) == expected


# --- the user's session: clipboard, screen, windows, registry ---

CF_UNICODETEXT = 13
MARKER_TEXT = "deskbuddy-sandbox-clipboard-marker-4242"


def _user32():
    import ctypes
    from ctypes import wintypes

    u32 = ctypes.WinDLL("user32", use_last_error=True)
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    u32.OpenClipboard.argtypes = [wintypes.HWND]
    u32.OpenClipboard.restype = wintypes.BOOL
    u32.GetClipboardData.argtypes = [wintypes.UINT]
    u32.GetClipboardData.restype = wintypes.HANDLE
    u32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
    u32.SetClipboardData.restype = wintypes.HANDLE
    u32.IsClipboardFormatAvailable.argtypes = [wintypes.UINT]
    k32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    k32.GlobalAlloc.restype = wintypes.HGLOBAL
    k32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    k32.GlobalLock.restype = ctypes.c_void_p
    k32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    return ctypes, u32, k32


def _open_clipboard(u32) -> None:
    for _ in range(50):  # another program may hold it for a moment
        if u32.OpenClipboard(None):
            return
        time.sleep(0.05)
    pytest.skip("the clipboard is busy")


def _get_clipboard_text() -> str | None:
    """The clipboard's text, or None if it holds no text (never printed)."""
    ctypes, u32, k32 = _user32()
    _open_clipboard(u32)
    try:
        if not u32.IsClipboardFormatAvailable(CF_UNICODETEXT):
            return None
        handle = u32.GetClipboardData(CF_UNICODETEXT)
        pointer = k32.GlobalLock(handle) if handle else None
        if not pointer:
            return None
        try:
            return ctypes.wstring_at(pointer)
        finally:
            k32.GlobalUnlock(handle)
    finally:
        u32.CloseClipboard()


def _set_clipboard_text(text: str) -> None:
    ctypes, u32, k32 = _user32()
    data = ctypes.create_unicode_buffer(text)
    _open_clipboard(u32)
    try:
        u32.EmptyClipboard()
        handle = k32.GlobalAlloc(0x0002, ctypes.sizeof(data))  # GMEM_MOVEABLE
        pointer = k32.GlobalLock(handle)
        ctypes.memmove(pointer, data, ctypes.sizeof(data))
        k32.GlobalUnlock(handle)
        assert u32.SetClipboardData(CF_UNICODETEXT, handle)
    finally:
        u32.CloseClipboard()


@pytest.fixture
def clipboard_marker():
    """Put a known marker on the clipboard; put the old text back afterwards (if it held
    text; anything else can't be restored and is left as the marker)."""
    old = _get_clipboard_text()
    _set_clipboard_text(MARKER_TEXT)
    try:
        yield MARKER_TEXT
    finally:
        if old is not None:
            _set_clipboard_text(old)


UI_PROBES = r"""
import ctypes, winreg
from ctypes import wintypes
u32 = ctypes.WinDLL("user32", use_last_error=True)
gdi = ctypes.WinDLL("gdi32", use_last_error=True)
k32 = ctypes.WinDLL("kernel32", use_last_error=True)
u32.OpenClipboard.argtypes = [wintypes.HWND]
u32.GetClipboardData.restype = ctypes.c_void_p
u32.GetClipboardData.argtypes = [wintypes.UINT]
k32.GlobalLock.restype = ctypes.c_void_p
k32.GlobalLock.argtypes = [ctypes.c_void_p]
u32.GetDC.restype = ctypes.c_void_p
u32.GetDC.argtypes = [wintypes.HWND]
u32.GetWindowDC.restype = ctypes.c_void_p
u32.GetWindowDC.argtypes = [wintypes.HWND]
u32.GetDesktopWindow.restype = wintypes.HWND
gdi.GetPixel.restype = wintypes.DWORD
gdi.GetPixel.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int]
u32.FindWindowW.restype = wintypes.HWND
u32.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
u32.GetThreadDesktop.restype = wintypes.HANDLE
u32.GetUserObjectInformationW.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p,
                                          wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
def read_clipboard():
    if not u32.OpenClipboard(None):
        raise OSError(ctypes.get_last_error())
    try:
        h = u32.GetClipboardData(13)
        p = k32.GlobalLock(h) if h else None
        if not p:
            raise OSError(ctypes.get_last_error())
        return ctypes.wstring_at(p) == inputs["marker"]   # a bool, never the text
    finally:
        u32.CloseClipboard()
def pixels(dc):
    if not dc:
        raise OSError(ctypes.get_last_error())
    for x, y in ((0, 0), (10, 10), (200, 200)):
        if gdi.GetPixel(dc, x, y) == 0xFFFFFFFF:
            raise OSError("CLR_INVALID")
    return True
def titles():
    found = []
    PROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def each(hwnd, _):
        buf = ctypes.create_unicode_buffer(256)
        if u32.GetWindowTextW(hwnd, buf, 256):
            found.append(1)
        return True
    u32.EnumWindows(PROC(each), 0)
    if not found:
        raise OSError("no titled windows")
    return len(found)
def taskbar():
    if not u32.FindWindowW("Shell_TrayWnd", None):
        raise OSError("not found")
    return True
attempt("clipboard text", read_clipboard)
attempt("screen GetDC(NULL)", lambda: pixels(u32.GetDC(None)))
attempt("screen desktop window DC", lambda: pixels(u32.GetWindowDC(u32.GetDesktopWindow())))
attempt("window titles", titles)
attempt("find the taskbar", taskbar)
buf = ctypes.create_unicode_buffer(256)
u32.GetUserObjectInformationW(u32.GetThreadDesktop(k32.GetCurrentThreadId()), 2, buf,
                              ctypes.sizeof(buf), None)
DESKTOP = buf.value
"""


def test_the_clipboard_screen_and_other_windows_are_out_of_reach(box, clipboard_marker):
    report = probe(
        box,
        UI_PROBES
        + "R['desktop'] = {'ok': False, 'error': DESKTOP.startswith('DeskBuddySandbox-')}\n",
        {"marker": clipboard_marker},
    )
    assert report.pop("desktop")["error"] is True  # on its own private desktop
    assert_blocked(report)


def test_the_ui_probes_do_work_outside_the_sandbox(clipboard_marker):
    """The control: the same probes, run here in CARL's own process, read the clipboard,
    the screen and the window titles, so a blocked result above means a wall, not a
    broken probe."""
    scope = {"inputs": {"marker": clipboard_marker}}
    exec(ATTEMPT + UI_PROBES, scope)  # noqa: S102 - our own test code
    report = scope["R"]
    assert report["clipboard text"] == {"ok": True, "value": True}
    assert report["screen GetDC(NULL)"]["ok"] is True
    assert report["window titles"]["ok"] is True
    assert report["find the taskbar"]["ok"] is True


@pytest.mark.xfail(
    strict=True,
    reason="known: an AppContainer can read parts of HKCU\\Software (ALL APPLICATION PACKAGES "
    "grants). LPAC would remove them, but Python won't start as LPAC without the registryRead "
    "capability, which gives them back. If this starts passing, update the plan and CLAUDE.md.",
)
def test_recent_documents_in_the_registry_are_out_of_reach(box):
    assert_blocked(
        probe(
            box,
            "import winreg\n"
            "key = r'Software\\Microsoft\\Windows\\CurrentVersion\\Explorer\\RecentDocs'\n"
            "attempt('RecentDocs', lambda: winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) and 1)\n",
        )
    )


def test_a_carl_handle_marked_inheritable_is_not_inherited(box, tmp_path):
    import msvcrt

    secret = tmp_path / "carl-side.txt"
    secret.write_text("not for the sandbox")
    fd = os.open(secret, os.O_RDONLY)
    try:
        handle = msvcrt.get_osfhandle(fd)
        os.set_handle_inheritable(handle, True)
        report = probe(
            box,
            "import ctypes\n"
            "from ctypes import wintypes\n"
            "k32 = ctypes.WinDLL('kernel32', use_last_error=True)\n"
            "k32.ReadFile.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD,\n"
            "    ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]\n"
            "k32.GetFileType.argtypes = [wintypes.HANDLE]\n"
            "h = inputs['handle']\n"
            "def read():\n"
            "    buf = ctypes.create_string_buffer(64); n = wintypes.DWORD()\n"
            "    if not k32.ReadFile(h, buf, 64, ctypes.byref(n), None):\n"
            "        raise OSError(ctypes.get_last_error())\n"
            "    return n.value\n"
            "def file_type():\n"
            "    if k32.GetFileType(h) != 1:\n"
            "        raise OSError(ctypes.get_last_error())\n"
            "    return True\n"
            "attempt('ReadFile on CARL handle', read)\n"
            "attempt('GetFileType on CARL handle', file_type)\n",
            {"handle": handle},
        )
    finally:
        os.close(fd)
    assert_blocked(report)


# --- bounded output and the watchdog ---


def test_too_much_output_in_total_ends_the_run(box):
    t = time.perf_counter()
    result = box.run(
        "import sys, time\n"
        "for _ in range(8):\n"
        "    sys.stdout.write('x' * (1024 * 1024) + '\\n'); sys.stdout.flush()\n"
        "time.sleep(30)\n",
        timeout=20,
    )
    assert result.overflow
    assert len(result.lines) <= 4
    assert result.returncode == KILL_EXIT_CODE
    assert time.perf_counter() - t < 10


def test_the_watchdog_frees_a_blocked_write(box):
    with box.start(timeout=2.0) as proc:
        proc.write_line(json.dumps({"code": "import time\ntime.sleep(60)", "inputs": {}}))
        chunk = "y" * (256 * 1024)
        t = time.perf_counter()
        with pytest.raises(Exception, match="timed out") as caught:
            for _ in range(100):  # 25 MB: the pipe fills and the write blocks
                proc.write_line(chunk)
        took = time.perf_counter() - t
        assert took < 5
        assert proc.timed_out
        assert proc.wait(3) == KILL_EXIT_CODE
        assert "timed out" in str(caught.value)
        with pytest.raises(Exception, match="stopped"):
            proc.write_line("again")


def test_the_process_is_created_inside_the_job(box):
    with box.start(timeout=5) as proc:
        assert proc.in_job_at_creation  # PROC_THREAD_ATTRIBUTE_JOB_LIST worked here


# --- the CPU cap and the disk cap ---


def test_the_job_has_a_hard_cpu_cap_and_a_cpu_burner_still_ends(box):
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.QueryInformationJobObject.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    burn = (
        "import threading, time, sys\n"
        "end = time.monotonic() + 2\n"
        "def spin():\n"
        "    while time.monotonic() < end: pass\n"
        "ts = [threading.Thread(target=spin) for _ in range(8)]\n"
        "[t.start() for t in ts]; [t.join() for t in ts]\n"
        "print('spun'); sys.stdout.flush()\n"
    )
    with box.start(timeout=20) as proc:
        info = (wintypes.DWORD * 2)()
        assert k32.QueryInformationJobObject(proc._job, 15, info, ctypes.sizeof(info), None)
        flags, rate = info[0], info[1]
        assert flags & 0x1 and flags & 0x4  # enabled, hard cap
        assert rate == CPU_RATE_PERCENT * 100
        started = time.monotonic()
        proc.write_line(json.dumps({"code": burn, "inputs": {}}))
        assert proc.read_line(15) == "spun"
        print(f"\ncpu burner took {time.monotonic() - started:.1f} s (cap {CPU_RATE_PERCENT} %)")


def test_writing_past_the_disk_cap_ends_the_run(box):
    fill = (
        "import os, sys, time\n"
        "path = os.path.join(os.environ['TEMP'], 'fill.bin')\n"
        "with open(path, 'wb') as f:\n"
        "    for i in range(400):\n"
        "        f.write(b'x' * 1048576); f.flush(); time.sleep(0.005)\n"
        "print('wrote it all'); sys.stdout.flush()\n"
    )
    started = time.monotonic()
    with box.start(timeout=60) as proc:
        proc.write_line(json.dumps({"code": fill, "inputs": {}}))
        lines = []
        while (line := proc.read_line(60)) is not None:
            lines.append(line)
        assert lines == []
        assert proc.stopped == DISK_STOP
    assert time.monotonic() - started < 30
    folder = box.container_dir()
    assert folder is None or not any(Path(folder).rglob("fill.bin"))  # emptied after
