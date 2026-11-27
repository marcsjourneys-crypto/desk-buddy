"""The sandbox's pure parts: the command line, the environment, the version folder, the
copy filter, emptying folders without following links, and the status and self-test
caching with the Windows parts faked. The real sandbox: tests/integration/test_sandbox_live.py."""

import logging
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from desk_buddy import sandbox
from desk_buddy.sandbox import (
    DEFAULT_LOADER,
    MARKER,
    PROBE_CHECKS,
    PY_FLAGS,
    WSAEACCES,
    Sandbox,
    SandboxBusy,
    SandboxError,
    Status,
    Verdict,
    command_line,
    copy_ignore,
    desktop_sddl,
    empty_folder,
    env_block,
    grant_command,
    judge_probe,
    probe_failures,
    remove_tree,
    sandbox_env,
    version_folder_name,
)

FAKE_SID = "S-1-15-2-1111-2222-3333-4444-5555-6666-7777"
FOLDERS = ["the user's folder", "the server's folder"]
ALL_BLOCKED = {name: {"ok": False, "error": "OSError", "code": 5} for name in PROBE_CHECKS}
ALL_BLOCKED["public_ip"] = {"ok": False, "error": "PermissionError", "code": WSAEACCES}
ALL_BLOCKED["appcontainer"] = {"ok": True, "value": 1}
for _label in FOLDERS:
    ALL_BLOCKED[f"folder:{_label}"] = {"ok": False, "error": "PermissionError", "code": 5}

windows_only = pytest.mark.skipif(sys.platform != "win32", reason="Windows links")


# --- the command line and environment ---


def test_command_line_has_the_isolating_flags_and_the_loader_as_one_argument():
    cmd = command_line(r"C:\x y\python.exe", "import sys;print(1)")
    assert cmd.startswith('"C:\\x y\\python.exe" -I -B -S -X utf8 -c ')
    assert cmd.endswith('"import sys;print(1)"')
    assert PY_FLAGS == ("-I", "-B", "-S", "-X", "utf8")


def test_the_default_loader_is_one_line():
    assert "\n" not in DEFAULT_LOADER and "\r" not in DEFAULT_LOADER
    compile(DEFAULT_LOADER, "<loader>", "exec")  # valid Python
    assert '"' in command_line("python.exe")  # quoted: it has spaces


@pytest.mark.parametrize("loader", ["", "a\nb", "a\rb", "a\0b"])
def test_a_loader_with_line_breaks_or_nul_is_refused(loader):
    with pytest.raises(ValueError):
        command_line("python.exe", loader)


def test_the_environment_has_only_three_variables_and_no_secrets():
    environ = {
        "systemroot": r"D:\Win",
        "LocalAppData": r"C:\Users\u\AppData\Local",
        "COMSPEC": r"D:\Win\System32\cmd.exe",
        "ANTHROPIC_API_KEY": "sk-planted-secret",
        "PATH": r"C:\somewhere",
        "USERPROFILE": r"C:\Users\u",
    }
    env = sandbox_env(environ)
    assert env == {
        "SystemRoot": r"D:\Win",
        "LOCALAPPDATA": r"C:\Users\u\AppData\Local",
        "ComSpec": r"D:\Win\System32\cmd.exe",
    }
    assert "sk-planted-secret" not in env_block(env)


def test_the_environment_falls_back_when_variables_are_missing():
    env = sandbox_env({})
    assert env["SystemRoot"] == r"C:\Windows"
    assert env["ComSpec"] == os.path.join(r"C:\Windows", "System32", "cmd.exe")
    assert env["LOCALAPPDATA"]


def test_the_env_block_is_sorted_case_insensitively_and_double_nul_terminated():
    block = env_block({"b": "2", "A": "1", "C": "3"})
    assert block == "A=1\0b=2\0C=3\0\0"


@pytest.mark.parametrize("env", [{"A=B": "1"}, {"": "1"}, {"A": "x\0y"}, {"A\0": "1"}])
def test_a_bad_env_entry_is_refused(env):
    with pytest.raises(ValueError):
        env_block(env)


# --- the sandbox Python's folder ---


def test_the_version_folder_name_is_safe_and_changes_with_the_interpreter():
    base = r"C:\Users\u\AppData\Roaming\uv\python\cpython-3.12.16-windows-x86_64-none"
    name = version_folder_name(base, "3.12.16 (main)")
    assert name.startswith("cpython-3.12.16-windows-x86_64-none-")
    assert name == version_folder_name(base, "3.12.16 (main)")
    assert name != version_folder_name(base, "3.12.17 (main)")
    assert name != version_folder_name(base + "x", "3.12.16 (main)")
    weird = version_folder_name(r"C:\py\..\ev il<>|name", "3.13")
    assert all(ch.isalnum() or ch in "._-" for ch in weird)


def _fake_python(root: Path) -> Path:
    (root / "Lib" / "site-packages" / "pip").mkdir(parents=True)
    (root / "Lib" / "site-packages" / "pip" / "x.py").write_text("x")
    (root / "Lib" / "json" / "__pycache__").mkdir(parents=True)
    (root / "Lib" / "json" / "__init__.py").write_text("j")
    (root / "Lib" / "json" / "__pycache__" / "j.pyc").write_bytes(b"pyc")
    (root / "Lib" / "foo" / "site-packages").mkdir(parents=True)  # not the top one
    (root / "Lib" / "foo" / "site-packages" / "y.py").write_text("y")
    (root / "__pycache__").mkdir()
    (root / "DLLs").mkdir()
    (root / "DLLs" / "_socket.pyd").write_bytes(b"pyd")
    (root / "python.exe").write_bytes(b"exe")
    return root


def test_the_copy_skips_site_packages_and_pycache(tmp_path):
    src = _fake_python(tmp_path / "py")
    dest = tmp_path / "copy"
    shutil.copytree(src, dest, ignore=copy_ignore(str(src)))
    assert (dest / "python.exe").is_file()
    assert (dest / "Lib" / "json" / "__init__.py").is_file()
    assert (dest / "DLLs" / "_socket.pyd").is_file()
    assert not (dest / "Lib" / "site-packages").exists()
    assert not (dest / "Lib" / "json" / "__pycache__").exists()
    assert not (dest / "__pycache__").exists()
    assert (dest / "Lib" / "foo" / "site-packages" / "y.py").is_file()


def _junction(link: Path, target: Path) -> bool:
    """A directory junction made with cmd's mklink (an argument list); False if it can't."""
    if sys.platform != "win32":
        return False
    cmd = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "cmd.exe")
    done = subprocess.run(
        [cmd, "/c", "mklink", "/J", str(link), str(target)], capture_output=True, check=False
    )
    return done.returncode == 0 and os.path.lexists(link)


@windows_only
def test_the_copy_skips_links(tmp_path):
    src = _fake_python(tmp_path / "py")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("s")
    if not _junction(src / "Lib" / "linked", outside):
        pytest.skip("couldn't make a junction")
    dest = tmp_path / "copy"
    shutil.copytree(src, dest, ignore=copy_ignore(str(src)))
    assert not os.path.lexists(dest / "Lib" / "linked")


# --- emptying folders without following links ---


def _tree(root: Path) -> None:
    (root / "Temp" / "deep").mkdir(parents=True)
    (root / "Temp" / "deep" / "a.txt").write_text("a")
    (root / "Temp" / "b.txt").write_text("b")
    (root / "INetCache").mkdir()
    (root / "top.txt").write_text("t")
    ro = root / "Temp" / "readonly.txt"
    ro.write_text("r")
    os.chmod(ro, 0o444)


def test_empty_folder_keeps_the_top_subfolders_empty(tmp_path):
    ac = tmp_path / "AC"
    _tree(ac)
    assert empty_folder(ac) == 0
    assert sorted(p.name for p in ac.iterdir()) == ["INetCache", "Temp"]
    assert list((ac / "Temp").iterdir()) == []


def test_remove_tree_removes_everything(tmp_path):
    ac = tmp_path / "AC"
    _tree(ac)
    assert remove_tree(ac) == 0
    assert not ac.exists()
    assert remove_tree(ac) == 0  # already gone


@windows_only
def test_a_junction_inside_is_removed_but_never_followed(tmp_path):
    ac = tmp_path / "AC"
    _tree(ac)
    outside = tmp_path / "outside"
    (outside / "sub").mkdir(parents=True)
    (outside / "keep.txt").write_text("k")
    (outside / "sub" / "keep2.txt").write_text("k")
    if not _junction(ac / "Temp" / "escape", outside) or not _junction(ac / "top", outside):
        pytest.skip("couldn't make a junction")
    assert empty_folder(ac) == 0
    assert not os.path.lexists(ac / "Temp" / "escape")
    assert not os.path.lexists(ac / "top")
    assert (outside / "keep.txt").read_text() == "k"
    assert (outside / "sub" / "keep2.txt").read_text() == "k"


@windows_only
def test_a_folder_that_is_itself_a_link_is_never_emptied(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("k")
    link = tmp_path / "AC"
    if not _junction(link, outside):
        pytest.skip("couldn't make a junction")
    assert empty_folder(link) == 1
    assert (outside / "keep.txt").exists()
    assert remove_tree(link) == 0  # removes the link only
    assert not os.path.lexists(link)
    assert (outside / "keep.txt").exists()


# --- the grant and the probe report ---


def test_the_grant_is_an_argument_list_with_icacls_full_path():
    cmd = grant_command(r"C:\app\sandbox-python\x", FAKE_SID)
    root = os.environ.get("SystemRoot") or r"C:\Windows"
    assert cmd == [
        os.path.join(root, "System32", "icacls.exe"),
        r"C:\app\sandbox-python\x",
        "/grant",
        f"*{FAKE_SID}:(OI)(CI)(RX)",
        "/Q",
    ]


@pytest.mark.parametrize("sid", ["S-1-1-0", "S-1-5-32-545", "S-1-15-2-1 & calc", "", "*S-1-15-2-1"])
def test_the_grant_refuses_anything_but_an_appcontainer_sid(sid):
    with pytest.raises(ValueError):
        grant_command(r"C:\x", sid)


def test_the_desktop_acl_names_only_carl_system_and_the_container():
    sddl = desktop_sddl("S-1-12-1-111-222-333-444", FAKE_SID)
    assert sddl == f"D:P(A;;GA;;;S-1-12-1-111-222-333-444)(A;;GA;;;SY)(A;;GA;;;{FAKE_SID})"
    with pytest.raises(ValueError):
        desktop_sddl("WD", FAKE_SID)  # Everyone
    with pytest.raises(ValueError):
        desktop_sddl("S-1-5-21-1", "S-1-1-0")


# --- judging the probe ---


def test_a_clean_report_has_no_holes_and_nothing_unclear():
    assert judge_probe(ALL_BLOCKED, FOLDERS) == Verdict()
    assert probe_failures(ALL_BLOCKED) == []


def test_every_check_that_worked_is_a_hole():
    report = dict(
        ALL_BLOCKED,
        dns={"ok": True},
        clipboard={"ok": True},
        screen={"ok": True, "value": 1920},
        **{"folder:the server's folder": {"ok": True}},
    )
    verdict = judge_probe(report, FOLDERS)
    assert verdict.holes == (
        "a name resolved",
        "it opened the clipboard",
        "it read the screen",
        "it listed the server's folder",
    )


def test_a_token_that_isnt_an_appcontainer_is_a_hole():
    report = dict(ALL_BLOCKED, appcontainer={"ok": True, "value": 0})
    assert judge_probe(report).holes == ("it isn't in an AppContainer",)


def test_a_network_error_other_than_access_denied_is_unclear_not_a_pass():
    report = dict(ALL_BLOCKED, public_ip={"ok": False, "error": "TimeoutError", "code": None})
    verdict = judge_probe(report)
    assert verdict.holes == ()
    assert verdict.unclear == ("the network isn't blocked by the sandbox (maybe offline)",)
    unreachable = dict(ALL_BLOCKED, public_ip={"ok": False, "error": "OSError", "code": 10051})
    assert judge_probe(unreachable).unclear


def test_missing_or_malformed_checks_are_unclear():
    report = {k: v for k, v in ALL_BLOCKED.items() if k != "screen"}
    report["dns"] = "garbage"
    report["appcontainer"] = {"ok": False, "error": "OSError"}
    verdict = judge_probe(report, FOLDERS)
    assert verdict.holes == ()
    assert verdict.unclear == (
        "the token couldn't be checked",
        "dns wasn't checked",
        "screen wasn't checked",
    )
    assert judge_probe(ALL_BLOCKED, ["somewhere else"]).unclear == (
        "folder:somewhere else wasn't checked",
    )


# --- set-up, status and the self-test, with Windows faked ---


@pytest.fixture
def fake_windows(monkeypatch):
    calls = {"profile": 0, "grant": []}

    def create_profile(name):
        calls["profile"] += 1
        return FAKE_SID

    def grant(folder, sid):
        calls["grant"].append((Path(folder).name, sid))

    monkeypatch.setattr(sandbox, "create_profile", create_profile)
    monkeypatch.setattr(sandbox, "grant", grant)
    monkeypatch.setattr(sys, "platform", "win32")
    return calls


def test_prepare_copies_grants_and_marks_once(tmp_path, fake_windows):
    base = _fake_python(tmp_path / "py")
    box = Sandbox(profile="T", app_dir=tmp_path / "app", base_prefix=str(base))
    box.prepare()
    box.prepare()
    folder = box.python_dir
    assert folder is not None and folder.parent == tmp_path / "app" / "sandbox-python"
    assert (folder / MARKER).read_text() == FAKE_SID
    assert not (folder / "Lib" / "site-packages").exists()
    assert fake_windows["profile"] == 1
    assert len(fake_windows["grant"]) == 1
    assert fake_windows["grant"][0][0].startswith(".tmp-")  # granted before the rename
    assert sorted(p.name for p in folder.parent.iterdir()) == [folder.name]


def test_a_ready_copy_is_reused_and_old_versions_are_removed(tmp_path, fake_windows, monkeypatch):
    base = _fake_python(tmp_path / "py")
    root = tmp_path / "app" / "sandbox-python"
    Sandbox(profile="T", app_dir=tmp_path / "app", base_prefix=str(base)).prepare()
    (root / "cpython-3.11-old").mkdir()
    (root / "cpython-3.11-old" / "python.exe").write_text("old")
    (root / ".tmp-stale-1").mkdir()
    hour_ago = time.time() - 2 * 3600
    os.utime(root / ".tmp-stale-1", (hour_ago, hour_ago))
    (root / ".tmp-in-progress-2").mkdir()  # another process's copy, just started

    def no_copy(*args, **kwargs):
        raise AssertionError("copied again")

    monkeypatch.setattr(shutil, "copytree", no_copy)
    box = Sandbox(profile="T", app_dir=tmp_path / "app", base_prefix=str(base))
    box.prepare()
    assert sorted(p.name for p in root.iterdir()) == sorted(
        [box.python_dir.name, ".tmp-in-progress-2"]
    )


def test_a_half_copy_without_the_marker_is_made_again(tmp_path, fake_windows):
    base = _fake_python(tmp_path / "py")
    box = Sandbox(profile="T", app_dir=tmp_path / "app", base_prefix=str(base))
    name = version_folder_name(box.base_prefix, sys.version)
    half = tmp_path / "app" / "sandbox-python" / name
    (half / "Lib").mkdir(parents=True)
    (half / "python.exe").write_text("half")
    box.prepare()
    assert (half / MARKER).read_text() == FAKE_SID
    assert (half / "Lib" / "json" / "__init__.py").is_file()


def test_a_failed_copy_leaves_nothing_behind_and_is_remembered(tmp_path, fake_windows, monkeypatch):
    base = _fake_python(tmp_path / "py")

    def failing_grant(folder, sid):
        raise SandboxError("icacls failed (exit 5)")

    monkeypatch.setattr(sandbox, "grant", failing_grant)
    box = Sandbox(profile="T", app_dir=tmp_path / "app", base_prefix=str(base))
    with pytest.raises(SandboxError):
        box.prepare()
    assert list((tmp_path / "app" / "sandbox-python").iterdir()) == []
    with pytest.raises(SandboxError, match="icacls"):
        box.prepare()
    assert fake_windows["profile"] == 1  # not retried
    status = box.status()
    assert not status.ok and "icacls failed" in status.reason


def test_the_self_test_lists_the_plans_folders_by_default(tmp_path):
    from desk_buddy.config import DEFAULT_ENV_PATH, app_data_dir

    box = Sandbox(profile="T", app_dir=tmp_path)
    paths = dict(box.protected)
    assert paths["the server's folder"] == str(Path(DEFAULT_ENV_PATH).parent)
    assert paths["CARL's app data"] == str(app_data_dir())
    assert "the user's folder" in paths


class ProbedSandbox(Sandbox):
    """Set-up faked; the probe returns canned reports in turn (or raises)."""

    def __init__(self, *reports, **kwargs):
        super().__init__(profile="T", app_dir=Path("unused"), protected=[], **kwargs)
        self.reports = list(reports)
        self.timeouts = []

    @property
    def probes(self):
        return len(self.timeouts)

    def prepare(self):
        pass

    def _run_probe(self, timeout=sandbox.PROBE_TIMEOUT_S):
        self.timeouts.append(timeout)
        report = self.reports[min(len(self.timeouts), len(self.reports)) - 1]
        if isinstance(report, Exception):
            raise report
        return report


@pytest.fixture
def on_windows(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")


def test_a_pass_is_cached_for_an_hour(on_windows, monkeypatch):
    box = ProbedSandbox(ALL_BLOCKED)
    assert box.status() == Status(True)
    assert box.status() == Status(True)
    assert box.self_test() == Status(True)
    assert box.probes == 1
    now = time.monotonic()
    monkeypatch.setattr(time, "monotonic", lambda: now + 3601)
    assert box.self_test() == Status(True)
    assert box.probes == 2


def test_force_runs_it_again(on_windows):
    box = ProbedSandbox(ALL_BLOCKED)
    box.self_test()
    box.self_test(force=True)
    box.status(force=True)
    assert box.probes == 3


def test_a_hole_is_definitive_cached_and_warned_once(on_windows, caplog):
    box = ProbedSandbox(dict(ALL_BLOCKED, loopback={"ok": True}))
    with caplog.at_level(logging.WARNING, logger="desk_buddy.sandbox"):
        status = box.status()
        box.status()
    assert status == Status(
        False, "the sandbox isn't working on this PC: it reached this PC's own network"
    )
    assert box.probes == 1
    assert len([r for r in caplog.records if r.levelno == logging.WARNING]) == 1


def test_an_error_is_retried_with_a_longer_timeout_and_not_cached(on_windows):
    box = ProbedSandbox(SandboxError("the probe gave no report (timed out)"), ALL_BLOCKED)
    assert box.self_test() == Status(True)
    assert box.timeouts == [sandbox.PROBE_TIMEOUT_S, sandbox.PROBE_RETRY_TIMEOUT_S]

    failing = ProbedSandbox(SandboxError("CreateProcessW failed", 5))
    status = failing.status()
    assert not status.ok and "CreateProcessW failed" in status.reason
    assert failing.probes == 2
    failing.status()
    assert failing.probes == 4  # not cached: tried again


def test_an_unclear_network_is_not_cached_and_says_so(on_windows):
    offline = dict(ALL_BLOCKED, public_ip={"ok": False, "error": "TimeoutError", "code": None})
    box = ProbedSandbox(offline)
    status = box.self_test()
    assert status == Status(
        False,
        "the sandbox couldn't be checked: the network isn't blocked by the sandbox (maybe offline)",
    )
    assert box.probes == 2
    box.reports = [ALL_BLOCKED]
    assert box.self_test() == Status(True)


def test_busy_is_not_cached(on_windows):
    box = ProbedSandbox(ALL_BLOCKED)
    box._active = True
    assert box.self_test() == Status(False, "the sandbox is busy")
    assert box.probes == 0
    box._active = False
    box.reports = [SandboxBusy("a sandboxed run is already in progress")]
    assert box.self_test() == Status(False, "the sandbox is busy")
    assert box.probes == 1
    box.reports = [ALL_BLOCKED]
    assert box.self_test() == Status(True)


def test_status_never_raises(on_windows):
    box = ProbedSandbox(RuntimeError("boom"))
    assert box.status() == Status(False, "the sandbox self-test failed")

    class BadPrepare(ProbedSandbox):
        def prepare(self):
            raise RuntimeError("boom")

    assert BadPrepare(ALL_BLOCKED).status() == Status(False, "the sandbox couldn't be set up")


def test_not_windows_is_unavailable(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    box = ProbedSandbox(ALL_BLOCKED)
    assert box.status() == Status(False, "built skills need Windows")
    assert box.probes == 0


def test_sandbox_error_carries_the_windows_code():
    err = SandboxError("CreateProcessW failed", 5)
    assert err.code == 5
    assert str(err) == "CreateProcessW failed (error 0x00000005)"
    hr = SandboxError("profile", -2147024713)  # 0x800700B7 as a signed HRESULT
    assert "0x800700B7" in str(hr)


# --- cleanup never touches a link's target ---


def test_cleanup_never_chmods_a_link(tmp_path, monkeypatch):
    target = tmp_path / "outside.txt"
    target.write_text("k")
    os.chmod(target, 0o444)
    link = tmp_path / "link.txt"
    try:
        os.symlink(target, link)
    except OSError:
        pytest.skip("can't make a symlink here")
    real_unlink = os.unlink

    def refuse(path, *args, **kwargs):
        if Path(path) == link:
            raise PermissionError("denied")
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(os, "unlink", refuse)
    assert remove_tree(link) == 1
    assert not os.access(target, os.W_OK)  # still read-only: never chmod-ed through the link


# --- review fixes: the clipboard verdict, CPU and disk limits, the watchdog ---


@pytest.mark.parametrize("code", [None, 0, 1168, 6])
def test_a_clipboard_failure_without_access_denied_is_unclear(code):
    report = dict(ALL_BLOCKED, clipboard={"ok": False, "error": "OSError", "code": code})
    verdict = judge_probe(report, FOLDERS)
    assert verdict.holes == () and verdict.unclear == ("the clipboard couldn't be checked",)


def test_the_clipboard_blocked_with_access_denied_passes():
    report = dict(ALL_BLOCKED, clipboard={"ok": False, "error": "OSError", "code": 5})
    assert judge_probe(report, FOLDERS) == Verdict()


def test_the_probe_reports_the_clipboard_error_code():
    assert "ctypes.WinError(ctypes.get_last_error())" in sandbox.PROBE_CODE


def test_below_normal_priority_and_a_cpu_cap():
    assert sandbox.CREATION_FLAGS & sandbox.BELOW_NORMAL_PRIORITY_CLASS
    assert sandbox.CPU_RATE_PERCENT == 50


def test_folder_size_counts_and_stops_early(tmp_path):
    (tmp_path / "a").write_bytes(b"x" * 1000)
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "b").write_bytes(b"y" * 500)
    assert sandbox.folder_size(tmp_path) == 1500
    assert sandbox.folder_size(tmp_path, stop_after=100) > 100
    assert sandbox.folder_size(tmp_path / "missing") == 0


def bare_process(**attrs):
    """A SandboxProcess without a real process, for the watchdog."""
    proc = sandbox.SandboxProcess.__new__(sandbox.SandboxProcess)
    proc._closed = False
    proc._stopped = None
    proc._watch_stop = __import__("threading").Event()
    proc._disk_dir = None
    proc._disk_cap = sandbox.DISK_CAP_BYTES
    proc.__dict__.update(attrs)
    return proc


def test_the_watchdog_kills_at_the_deadline_quietly(caplog):
    kills = []

    proc = bare_process()

    def failing_kill(why):
        kills.append(why)
        raise sandbox.SandboxError("TerminateJobObject failed", 5)

    proc._kill_for = failing_kill
    proc._watch(time.monotonic() + 0.05)  # returns; nothing escapes the thread
    assert kills == ["timed out"]
    assert "TerminateJobObject failed" in caplog.text


def test_the_watchdog_kills_past_the_disk_cap(tmp_path):
    kills = []
    proc = bare_process(_disk_dir=tmp_path, _disk_cap=1000)
    proc._kill_for = kills.append
    (tmp_path / "big").write_bytes(b"z" * 2000)
    started = time.monotonic()
    proc._watch(time.monotonic() + 10)
    assert kills == [sandbox.DISK_STOP] and time.monotonic() - started < 2


def test_the_watchdog_stops_when_the_run_closes(tmp_path):
    kills = []
    proc = bare_process(_disk_dir=tmp_path)
    proc._kill_for = kills.append
    proc._watch_stop.set()
    proc._watch(time.monotonic() + 10)
    assert kills == []
