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

from desk_buddy.sandbox import KILL_EXIT_CODE, Sandbox, Status, container_folder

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


def test_the_self_test_passes_quickly(box):
    t = time.perf_counter()
    assert box.self_test() == Status(True)
    took = time.perf_counter() - t
    print(f"\nself-test: {took:.2f} s")
    assert took < 4.0
    assert box.status() == Status(True)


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
