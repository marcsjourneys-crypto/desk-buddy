"""The sandbox's pure parts: the command line, the environment, the version folder, the
copy filter, emptying folders without following links, and the status and self-test
caching with the Windows parts faked. The real sandbox: tests/integration/test_sandbox_live.py."""

import logging
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from desk_buddy import sandbox
from desk_buddy.sandbox import (
    DEFAULT_LOADER,
    MARKER,
    PROBE_CHECKS,
    PY_FLAGS,
    Sandbox,
    SandboxError,
    Status,
    command_line,
    copy_ignore,
    empty_folder,
    env_block,
    grant_command,
    probe_failures,
    remove_tree,
    sandbox_env,
    version_folder_name,
)

FAKE_SID = "S-1-15-2-1111-2222-3333-4444-5555-6666-7777"
ALL_BLOCKED = {name: {"ok": False, "error": "OSError", "code": 5} for name in PROBE_CHECKS}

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


def test_probe_failures_names_every_hole_and_counts_missing_checks():
    assert probe_failures(ALL_BLOCKED) == []
    report = dict(ALL_BLOCKED, dns={"ok": True}, user_folder="garbage")
    assert probe_failures(report) == ["a name resolved", "it listed the user's folder"]
    assert probe_failures({}) == list(PROBE_CHECKS.values())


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
    (root / ".tmp-left-over-1").mkdir()

    def no_copy(*args, **kwargs):
        raise AssertionError("copied again")

    monkeypatch.setattr(shutil, "copytree", no_copy)
    box = Sandbox(profile="T", app_dir=tmp_path / "app", base_prefix=str(base))
    box.prepare()
    assert sorted(p.name for p in root.iterdir()) == [box.python_dir.name]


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


class ProbedSandbox(Sandbox):
    """Set-up faked, the probe returns a canned report (or raises)."""

    def __init__(self, report, **kwargs):
        super().__init__(profile="T", app_dir=Path("unused"), **kwargs)
        self.report = report
        self.probes = 0
        self.prepares = 0

    def prepare(self):
        self.prepares += 1

    def _run_probe(self):
        self.probes += 1
        if isinstance(self.report, Exception):
            raise self.report
        return self.report


def test_the_self_test_runs_once_and_is_cached(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    box = ProbedSandbox(ALL_BLOCKED)
    assert box.status() == Status(True)
    assert box.status() == Status(True)
    assert box.self_test() == Status(True)
    assert box.probes == 1


def test_a_hole_makes_the_sandbox_unavailable_with_a_warning(monkeypatch, caplog):
    monkeypatch.setattr(sys, "platform", "win32")
    box = ProbedSandbox(dict(ALL_BLOCKED, loopback={"ok": True}))
    with caplog.at_level(logging.WARNING, logger="desk_buddy.sandbox"):
        status = box.status()
        box.status()
    assert status == Status(
        False, "the sandbox isn't working on this PC: it reached this PC's own network"
    )
    assert box.probes == 1
    assert len([r for r in caplog.records if r.levelno == logging.WARNING]) == 1


def test_a_probe_that_cannot_run_makes_it_unavailable(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    box = ProbedSandbox(SandboxError("CreateProcessW failed", 5))
    status = box.status()
    assert not status.ok and "CreateProcessW failed" in status.reason


def test_status_never_raises(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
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
