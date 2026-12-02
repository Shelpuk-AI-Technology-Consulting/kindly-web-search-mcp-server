"""Tests that a browser, and a worker, die with the process that launched them.

``.system_design/SYSTEM_DESIGN.md`` §1.7 is the design. Production found 196
headless browsers running with parent PID 1; the half of the fix tested here is
the kernel's. On Linux a browser is started through ``scrape/parent_death.py``
as a wrapper, and the worker calls into the same module itself; either way the
process asks for ``SIGKILL`` when its parent dies.

**The cases that matter kill a real parent.** What is claimed is what the kernel
does to a second process after the first is gone, and a double cannot survive
its parent. They start ``tests/child_processes/browser_launcher.py``, which goes
through the production functions, kill it with ``SIGKILL``, and look for the
stand-in browser it started. They are marked ``subsystem`` and run on Linux
only: ``PR_SET_PDEATHSIG`` exists nowhere else, which is the documented limit.

**What is built and what is called first is asserted hermetically**, on every
platform it can be, because those are decisions and need no process.

**The darwin cases mirror the Linux ones for the watcher branch.** On macOS a
command is wrapped as on Linux and the wrapper's exec path resets
``SIGPIPE``/``SIGXFSZ`` the same way, and the kernel mechanism underneath is
grounded directly: ``EVFILT_PROC``/``NOTE_EXIT`` is accepted for a pid this
process does not own as a child, which is what the watcher arms on. The
worker chain runs there too: macOS has no parent-death signal for the worker
to ask for, so the chain case goes through the real worker ``main``, which
stands up the watcher that makes server → worker → browser hold. They are
marked ``darwin_only`` and skip on every other platform, as the Linux cases
do.

The stand-in browser is ``sleep``. It is not Python, so finding it under the
launched pid shows the wrapper really did ``exec`` and is not still the thing
running.
"""

from __future__ import annotations

import asyncio
import ctypes
import json
import os
import select
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from kindly_web_search_mcp_server.scrape import (
    nodriver_worker,
    parent_death,
    universal_html,
)
from tests.harness.anti_flake import (
    READINESS_TIMEOUT_SECONDS,
    REAP_TIMEOUT_SECONDS,
    kill_pid,
    pid_is_alive,
    spawned_child,
    wait_for_exec,
    wait_until_gone,
)

LAUNCHER = str(Path(__file__).resolve().parent / "child_processes" / "browser_launcher.py")

#: Where the children import the package from when it is not installed, which
#: is what ``tests/conftest.py`` does for this process.
SRC_DIR = str(Path(__file__).resolve().parents[1] / "src")

#: The stand-in browser. Longer than any case runs and bounded, so one a failing
#: case left behind ends on its own.
STAND_IN_SECONDS = "300"

#: A variable the launched process must still carry, to show the wrapper passed
#: the environment through.
MARKER_ENV = "KINDLY_TEST_PARENT_DEATH_MARKER"

linux_only = pytest.mark.skipif(
    sys.platform != "linux",
    reason="PR_SET_PDEATHSIG is a Linux kernel feature; elsewhere a hard kill "
    "still leaves the browser running (SYSTEM_DESIGN.md section 1.7, known limits).",
)

darwin_only = pytest.mark.skipif(
    sys.platform != "darwin",
    reason="kqueue EVFILT_PROC is a darwin-only kernel feature; the watcher "
    "branch under test exists nowhere else "
    "(no_orphaned_browsers_parent_death_darwin.md).",
)

posix_only = pytest.mark.skipif(
    sys.platform == "win32",
    reason="the wrapper exists on POSIX only; windows spawns the command "
    "unchanged (AC8.2), so it has no parent check to refuse with.",
)


def _child_env() -> dict[str, str]:
    """Build an environment in which a child can import the package

    Returns:
        This process's environment with the source tree first on ``PYTHONPATH``
        and :data:`MARKER_ENV` set.
    """
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(
        part for part in (SRC_DIR, env.get("PYTHONPATH", "")) if part
    )
    env[MARKER_ENV] = "present"
    return env


def _stand_in() -> str:
    """Locate the program standing in for a browser

    Returns:
        The absolute path of ``sleep``.
    """
    path = shutil.which("sleep")
    assert path is not None, "these cases need a `sleep` executable"
    return path


def _ready_payload(ready_line: bytes) -> dict[str, int]:
    """Decode the JSON a child wrote after its readiness marker

    Args:
        ready_line: The line the handshake stopped on.

    Returns:
        The pids the child announced.
    """
    return json.loads(ready_line.split(b"READY", 1)[1])


def _process_name(pid: int) -> str:
    """Read the name of the program a pid is running

    Args:
        pid: The process to look at.

    Returns:
        The kernel's ``comm`` for it, or an empty string once it is gone.
    """
    try:
        return Path(f"/proc/{pid}/comm").read_text().strip()
    except OSError:
        return ""


def _wait_for_exec(pid: int, name: str) -> None:
    """Wait until a launched pid has become the program it was launched as

    The launcher returns as soon as the wrapper process exists. Until the
    wrapper has set the parent-death signal and replaced itself, the pid is
    still a Python interpreter, and a case that killed the parent then would be
    exercising the wrapper's start-up race instead of the kernel's signal.

    Args:
        pid: The launched process.
        name: The program name to wait for.
    """
    deadline = time.monotonic() + READINESS_TIMEOUT_SECONDS
    while _process_name(pid) != name:
        assert time.monotonic() < deadline, (
            f"pid {pid} never became {name!r}; it is {_process_name(pid)!r}."
        )
        time.sleep(0.01)


def _read_pid_file(path: Path) -> dict[str, int]:
    """Wait for the worker stand-in to record its pids, and read them

    Args:
        path: The file the worker writes once its browser is launched.

    Returns:
        The worker's pid and its browser's.
    """
    deadline = time.monotonic() + READINESS_TIMEOUT_SECONDS
    while not path.exists():
        assert time.monotonic() < deadline, f"the worker never wrote {path}."
        time.sleep(0.01)
    return json.loads(path.read_text(encoding="utf-8"))


def _kill_survivors(pids: list[int]) -> None:
    """Kill the stand-ins a case never saw die

    The harness reaps what it can still walk to from the child, and a stand-in
    that outlived the child is exactly what it no longer can. A pid the case
    has already seen gone is not in the list: by then it may be someone else's.

    Args:
        pids: The stand-ins not yet observed to have exited.
    """
    for pid in pids:
        kill_pid(pid)


@linux_only
@pytest.mark.subsystem
def test_a_browser_is_killed_when_the_process_that_launched_it_is_killed() -> None:
    """Kill the launching process with SIGKILL and find its browser gone

    This is the production leak, reproduced: before the fix the stand-in is
    reparented to init and runs on. Nothing in the dead process can have closed
    it, so only the kernel can make this pass.
    """
    argv = [sys.executable, LAUNCHER, "browser", _stand_in(), STAND_IN_SECONDS]
    with spawned_child(argv, readiness_marker=b"READY", env=_child_env()) as child:
        browser_pid = _ready_payload(child.ready_line)["browser_pid"]
        survivors = [browser_pid]
        try:
            _wait_for_exec(browser_pid, "sleep")

            kill_pid(child.proc.pid)

            assert wait_until_gone(browser_pid), (
                f"the browser stand-in {browser_pid} outlived the process that "
                "launched it. That is an orphaned browser."
            )
            survivors.remove(browser_pid)
        finally:
            _kill_survivors(survivors)


@linux_only
@pytest.mark.subsystem
def test_killing_the_server_takes_its_worker_and_the_workers_browser_with_it(
    tmp_path: Path,
) -> None:
    """Kill the server with SIGKILL and find the worker and its browser gone

    The chain production has when no pooled slot is free: the server runs a
    worker, the worker launches a browser. The worker is not signalled by
    anything in the dead server, and the browser's parent is the worker, so
    each link needs the kernel separately.

    Args:
        tmp_path: Per-test directory for the worker's pid file.
    """
    pid_file = tmp_path / "pids.json"
    argv = [sys.executable, LAUNCHER, "server", str(pid_file), _stand_in(), STAND_IN_SECONDS]
    with spawned_child(argv, readiness_marker=b"READY", env=_child_env()) as child:
        pids = _read_pid_file(pid_file)
        survivors = [pids["browser_pid"], pids["worker_pid"]]
        try:
            _wait_for_exec(pids["browser_pid"], "sleep")

            kill_pid(child.proc.pid)

            assert wait_until_gone(pids["worker_pid"]), (
                f"the worker {pids['worker_pid']} outlived its server. Nothing "
                "bounds a worker but the server's timeout."
            )
            survivors.remove(pids["worker_pid"])
            assert wait_until_gone(pids["browser_pid"]), (
                f"the browser stand-in {pids['browser_pid']} outlived the "
                "worker that launched it."
            )
            survivors.remove(pids["browser_pid"])
        finally:
            _kill_survivors(survivors)


@darwin_only
@pytest.mark.subsystem
def test_killing_the_server_takes_its_worker_and_the_workers_browser_with_it_on_darwin(
    tmp_path: Path,
) -> None:
    """Kill the server with SIGKILL and find the worker and its browser gone, on darwin

    The Linux chain case's darwin counterpart. macOS sends a worker no
    parent-death signal, so the link that kills the worker is the watcher the
    real ``main`` stands up when ``KINDLY_NODRIVER_PARENT_PID`` names the
    server, and the link that kills the browser is the wrapper's forked
    watcher, which sees the worker die next. The worker is killed at its pid
    alone: it leads no group of its own, so a group kill there would reach
    every sibling sharing its server's group.

    Args:
        tmp_path: Per-test directory for the worker's pid file.
    """
    pid_file = tmp_path / "pids.json"
    argv = [
        sys.executable,
        LAUNCHER,
        "server",
        str(pid_file),
        _stand_in(),
        STAND_IN_SECONDS,
    ]
    with spawned_child(argv, readiness_marker=b"READY", env=_child_env()) as child:
        pids = _read_pid_file(pid_file)
        survivors = [pids["browser_pid"], pids["worker_pid"]]
        try:
            # Darwin's `ps -o comm=` names the program as it was exec'd, the
            # full path the wrapper handed `execvp`, so the expectation is a
            # predicate here where the Linux `/proc` read waits for the bare
            # name.
            wait_for_exec(pids["browser_pid"], lambda comm: comm.endswith("sleep"))

            kill_pid(child.proc.pid)

            assert wait_until_gone(pids["worker_pid"]), (
                f"the worker {pids['worker_pid']} outlived its server: on "
                "darwin its watcher did not fire."
            )
            survivors.remove(pids["worker_pid"])
            assert wait_until_gone(pids["browser_pid"]), (
                f"the browser stand-in {pids['browser_pid']} outlived the "
                "worker that launched it: its watcher did not fire."
            )
            survivors.remove(pids["browser_pid"])
        finally:
            _kill_survivors(survivors)


@linux_only
@pytest.mark.subsystem
def test_a_launched_browser_is_the_program_asked_for_in_its_own_group() -> None:
    """Find nothing of the wrapper left in a process it launched

    Everything that addresses a browser does it through the pid the launcher
    returned and the group that pid leads (``killpg(proc.pid)``), so the wrapper
    has to become the browser, not start it. The two signals are checked because
    Python ignores them at start-up and an ignored signal survives ``exec``:
    left alone, every browser would run with dispositions a direct spawn never
    gave it. The stand-in also has to still be running, or a setting that killed
    it at once would pass for one that works.
    """
    argv = [sys.executable, LAUNCHER, "browser", _stand_in(), STAND_IN_SECONDS]
    with spawned_child(argv, readiness_marker=b"READY", env=_child_env()) as child:
        browser_pid = _ready_payload(child.ready_line)["browser_pid"]
        _wait_for_exec(browser_pid, "sleep")

        status = Path(f"/proc/{browser_pid}/status").read_text()
        fields = dict(line.split(":\t", 1) for line in status.splitlines())
        assert int(fields["PPid"]) == child.proc.pid
        assert os.getpgid(browser_pid) == browser_pid
        assert os.getsid(browser_pid) == browser_pid
        ignored = int(fields["SigIgn"], 16)
        for signum in (signal.SIGPIPE, signal.SIGXFSZ):
            assert not ignored & (1 << (signum - 1)), (
                f"the stand-in ignores {signum.name}, which it inherited "
                "from the Python wrapper rather than from the spawn."
            )
        environ = Path(f"/proc/{browser_pid}/environ").read_bytes().split(b"\0")
        assert f"{MARKER_ENV}=present".encode() in environ
        assert pid_is_alive(browser_pid)


@posix_only
@pytest.mark.subsystem
def test_the_wrapper_does_not_run_the_command_for_a_parent_that_is_gone(
    tmp_path: Path,
) -> None:
    """Refuse to start a command whose expected parent is not the real one

    This is the race in ``PR_SET_PDEATHSIG``: a parent that died before the
    setting was made sends no signal, ever, and the new process would run on
    as the orphan the setting exists to prevent. The wrapper cannot see the
    death, only that its parent is no longer the pid it was told. The control
    run, with the true parent, is what shows the refusal is about the pid.

    Args:
        tmp_path: Per-test directory for the file the command would create.
    """
    marker = tmp_path / "ran"
    touch = shutil.which("touch")
    assert touch is not None, "this case needs a `touch` executable"

    def run_wrapper(expected_parent_pid: int) -> int:
        """Start the wrapper as production does, with a chosen parent pid

        Args:
            expected_parent_pid: The pid the wrapper is told its parent has.

        Returns:
            The wrapper's exit code.
        """
        wrapped = parent_death._wrap_command([touch, str(marker)])
        wrapped[wrapped.index(str(os.getpid()))] = str(expected_parent_pid)
        return subprocess.run(wrapped, check=False, timeout=REAP_TIMEOUT_SECONDS).returncode

    assert run_wrapper(os.getppid()) != 0
    assert not marker.exists(), "the command ran for a parent that was not its own."

    assert run_wrapper(os.getpid()) == 0
    assert marker.exists(), "the control did not run, so the refusal above proves nothing."


@pytest.mark.parametrize("platform", ["darwin", "win32"])
def test_off_linux_a_command_is_spawned_exactly_as_before(
    monkeypatch: pytest.MonkeyPatch, platform: str
) -> None:
    """Wrap on darwin as Linux is wrapped, and leave win32 untouched

    Darwin gains the watcher, so its command goes through the wrapper exactly
    as Linux's does: the wrapper prepends itself and this process's pid, and
    the argv rides after them. Win32 has no parent-death mechanism; what must
    not happen there is a platform that gains nothing paying for an extra
    interpreter per browser, or failing on a flag it was never tested with.

    Args:
        monkeypatch: pytest's patcher.
        platform: The ``sys.platform`` value to stand in.
    """
    monkeypatch.setattr(sys, "platform", platform)
    command = ["/opt/chrome", "--headless=new"]

    if platform == "win32":
        assert parent_death._wrap_command(command) == [
            "/opt/chrome",
            "--headless=new",
        ]
    else:
        monkeypatch.setattr(shutil, "which", lambda name: name)

        wrapped = parent_death._wrap_command(command)

        assert wrapped == [
            sys.executable,
            "-P",
            "-S",
            parent_death.__file__,
            str(os.getpid()),
            "/opt/chrome",
            "--headless=new",
        ]
        assert Path(parent_death.__file__).is_absolute()


def test_on_linux_a_command_is_spawned_through_the_wrapper(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Build the wrapper's command line: interpreter, flags, script, parent pid, command

    Every element is load-bearing. ``-P`` keeps ``scrape/types.py`` from
    shadowing the standard library in the wrapper; the script is addressed by
    path because the pool launches from the server, whose package the child may
    not be able to import; and the pid is this process's, because it is the one
    the wrapper compares its parent against.

    Args:
        monkeypatch: pytest's patcher.
    """
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(shutil, "which", lambda name: name)

    wrapped = parent_death._wrap_command(["/opt/chrome", "--headless=new"])

    assert wrapped == [
        sys.executable,
        "-P",
        "-S",
        parent_death.__file__,
        str(os.getpid()),
        "/opt/chrome",
        "--headless=new",
    ]
    assert Path(parent_death.__file__).is_absolute()


@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_a_missing_executable_still_fails_at_the_spawn(
    platform: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Raise ``FileNotFoundError`` naming the executable, as a direct spawn does

    The wrapper is a Python interpreter and always starts. Without this check a
    mistyped ``KINDLY_BROWSER_EXECUTABLE_PATH`` would stop being "no such file"
    and become a browser that exited early, with the path nowhere in the error.
    The raise lives in code both wrapper platforms share, so both are run.

    Args:
        platform: The wrapper platform the raise path is checked on.
        monkeypatch: pytest's patcher.
    """
    monkeypatch.setattr(sys, "platform", platform)

    with pytest.raises(FileNotFoundError) as raised:
        parent_death._wrap_command(["/no/such/chrome", "--headless=new"])

    assert raised.value.filename == "/no/such/chrome"


@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_an_executable_that_cannot_be_run_still_fails_at_the_spawn(
    platform: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Raise ``PermissionError`` for a path that exists and is not executable

    A directory is used because it is unrunnable on every platform, whatever
    the file system makes of permission bits. The raise lives in code both
    wrapper platforms share, so both are run.

    Args:
        platform: The wrapper platform the raise path is checked on.
        monkeypatch: pytest's patcher.
        tmp_path: Per-test directory standing in for the unrunnable path.
    """
    monkeypatch.setattr(sys, "platform", platform)

    with pytest.raises(PermissionError) as raised:
        parent_death._wrap_command([str(tmp_path), "--headless=new"])

    assert raised.value.filename == str(tmp_path)


def test_a_zipped_install_spawns_the_command_unwrapped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Return the command untouched when this file is not a file on disk

    The wrapper is run by path. Imported from a zip there is no such path, and
    a wrapped launch would be an interpreter failing to open its script: no
    browser at all, where an unwrapped one is merely unprotected.

    Args:
        monkeypatch: pytest's patcher.
    """
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(parent_death, "__file__", "/app.pyz/scrape/parent_death.py")

    command = ["/opt/chrome", "--headless=new"]

    assert parent_death._wrap_command(command) == ["/opt/chrome", "--headless=new"]


class _RecordingLibc:
    """Stand-in for the C library that records, or refuses, the ``prctl`` call

    Attributes:
        calls: The log every double in a case appends to, in call order.
        error: Raised by :meth:`prctl` instead of returning, when set.
    """

    def __init__(self, calls: list[tuple[Any, ...]], error: Exception | None = None) -> None:
        """Remember where to record and whether to fail

        Args:
            calls: The shared call log.
            error: What ``prctl`` raises, or ``None`` for a call that succeeds.
        """
        self.calls = calls
        self.error = error

    def prctl(self, option: int, value: ctypes.c_ulong) -> int:
        """Record the call, then fail if this double was told to

        Args:
            option: The ``prctl`` operation.
            value: Its argument.

        Returns:
            Zero, as a successful call does.
        """
        self.calls.append(("prctl", option, value.value))
        if self.error is not None:
            raise self.error
        return 0


@linux_only
def test_the_wrapper_asks_for_sigkill_checks_its_parent_then_becomes_the_command(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Set the signal, then check the parent, then hand over: in that order

    The real-process cases show the browser dies; only this one shows *which*
    signal was asked for. ``SIGTERM`` would pass those too, against a stand-in
    that does not ignore it, and a hung browser does.

    The order is the race's whole answer. Checked first, a parent that died
    between the check and the setting is missed by both.

    Args:
        monkeypatch: pytest's patcher.
    """
    calls: list[tuple[Any, ...]] = []

    def getppid() -> int:
        """Record the check and answer with the expected parent

        Returns:
            The pid the wrapper was told to expect.
        """
        calls.append(("getppid",))
        return 4242

    monkeypatch.setattr(ctypes, "CDLL", lambda name: _RecordingLibc(calls))
    monkeypatch.setattr(os, "getppid", getppid)
    monkeypatch.setattr(
        signal, "signal", lambda signum, action: calls.append(("signal", signum, action))
    )
    monkeypatch.setattr(os, "execvp", lambda file, argv: calls.append(("execvp", file, argv)))

    parent_death._main(["4242", "/opt/chrome", "--headless=new"])

    assert calls == [
        ("prctl", 1, signal.SIGKILL),
        ("getppid",),
        ("signal", signal.SIGPIPE, signal.SIG_DFL),
        ("signal", signal.SIGXFSZ, signal.SIG_DFL),
        ("execvp", "/opt/chrome", ["/opt/chrome", "--headless=new"]),
    ]


@darwin_only
def test_on_darwin_the_wrapper_resets_the_ignored_signals_then_becomes_the_command(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Put SIGPIPE and SIGXFSZ back to their default action, then hand over

    Python ignores both at start-up on macOS too, and an ignored signal stays
    ignored across ``exec``: left alone, every browser on darwin would run with
    dispositions a direct spawn never gave it. The darwin exec path extends the
    resets the Linux wrapper performs, and the order is the claim: both resets
    happen before the command takes over -- there is no after an ``exec``.

    Args:
        monkeypatch: pytest's patcher.
    """
    calls: list[tuple[Any, ...]] = []
    monkeypatch.setattr(sys, "platform", "darwin")
    # Doubles, not assertions: the liveness check the wrapper makes before it
    # forks must find the expected parent alive here, and the fork is doubled
    # so the case stays hermetic -- a nonzero pid takes the parent's path.
    monkeypatch.setattr(os, "getppid", lambda: 4242)
    monkeypatch.setattr(os, "kill", lambda pid, signum: None)
    monkeypatch.setattr(os, "fork", lambda: 424242)
    monkeypatch.setattr(os, "waitpid", lambda pid, options: (424242, 0))
    monkeypatch.setattr(
        signal,
        "signal",
        lambda signum, action: calls.append(("signal", signum, action)),
    )
    monkeypatch.setattr(
        os, "execvp", lambda file, argv: calls.append(("execvp", file, argv))
    )

    parent_death._main(["4242", "/opt/chrome", "--headless=new"])

    assert ("signal", signal.SIGPIPE, signal.SIG_DFL) in calls
    assert ("signal", signal.SIGXFSZ, signal.SIG_DFL) in calls
    assert calls[-1] == ("execvp", "/opt/chrome", ["/opt/chrome", "--headless=new"])


@darwin_only
@pytest.mark.subsystem
def test_note_exit_is_accepted_for_a_process_that_is_not_a_child() -> None:
    """Arm NOTE_EXIT on a pid this process does not own as a child

    The darwin watcher arms ``EVFILT_PROC``/``NOTE_EXIT`` on the pid of the
    process that launched it, which is an ancestor or an uncle and never its
    child. If the kernel refused the filter there, every browser would fall
    back to polling and only the wake-up latency would say so, so the
    registration itself is the claim: the call returning is the same success
    the watcher's arming step tests for, and a refusal raises exactly where
    the poll fallback begins. The stand-in is orphaned on purpose -- an
    ``sh`` starts it and exits, leaving it launchd's child -- because a pid
    this process spawned is not the pid the filter has to work for. What the
    event does when the process dies is the real-process cases' business.

    This grounds the kernel mechanism and runs nothing from the module under
    test.
    """
    sh = shutil.which("sh")
    assert sh is not None, "this case needs an `sh` executable"

    # A non-interactive shell signals no background job on exit, so the
    # stand-in outlives it and is reparented before the filter is armed. The
    # redirects are what let this run return: without them the backgrounded
    # stand-in inherits the captured pipes and holds them open past the timeout.
    orphaned = subprocess.run(
        [sh, "-c", f"{_stand_in()} {STAND_IN_SECONDS} >/dev/null 2>&1 & echo $!"],
        capture_output=True,
        check=True,
        text=True,
        timeout=REAP_TIMEOUT_SECONDS,
    )
    pid = int(orphaned.stdout.strip())
    assert pid_is_alive(pid), "the stand-in died before the filter could be armed."

    kqueue = select.kqueue()
    try:
        change = select.kevent(
            pid, select.KQ_FILTER_PROC, select.KQ_EV_ADD, select.KQ_NOTE_EXIT
        )
        kqueue.control([change], 0, 0)
    finally:
        kqueue.close()
        kill_pid(pid)

    assert wait_until_gone(pid), "the orphaned stand-in survived its kill."


@linux_only
def test_a_process_whose_parent_is_already_gone_exits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exit when the parent is not the expected one, having still set the signal

    Args:
        monkeypatch: pytest's patcher.
    """
    calls: list[tuple[Any, ...]] = []
    monkeypatch.setattr(ctypes, "CDLL", lambda name: _RecordingLibc(calls))
    monkeypatch.setattr(os, "getppid", lambda: 1)

    with pytest.raises(SystemExit) as raised:
        parent_death._die_with_parent(4242)

    assert raised.value.code == 1
    assert calls == [("prctl", 1, signal.SIGKILL)]


@linux_only
def test_a_refused_prctl_does_not_stop_the_process_from_running(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Carry on unprotected when the parent-death signal cannot be set

    A sandbox that forbids ``prctl`` must cost the protection, not the browser:
    unprotected is how every browser ran before, and it still fetches pages.

    Args:
        monkeypatch: pytest's patcher.
    """
    calls: list[tuple[Any, ...]] = []
    refused = OSError("prctl is not permitted here")
    monkeypatch.setattr(ctypes, "CDLL", lambda name: _RecordingLibc(calls, error=refused))
    monkeypatch.setattr(os, "getppid", lambda: 4242)

    parent_death._die_with_parent(4242)

    assert calls == [("prctl", 1, signal.SIGKILL)]


def test_off_linux_nothing_is_asked_of_the_kernel(monkeypatch: pytest.MonkeyPatch) -> None:
    """Return at once on a platform with no parent-death signal

    The worker calls this on every platform, and the parent pid it is handed
    must not end a healthy worker where the check means nothing.

    Args:
        monkeypatch: pytest's patcher.
    """
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(os, "getppid", lambda: 1)

    parent_death._die_with_parent(4242)


def test_the_worker_spawns_no_watcher_where_the_script_is_not_a_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Skip the watcher spawn where ``parent_death.py`` is not a file on disk

    The browser's wrapper refuses to wrap such an install -- the zipped-install
    rule of ``_wrap_command`` -- and the worker's spawned watcher honours the
    same rule: in a zipped install the spawn would start an interpreter that
    cannot open its script, which dies at once and silently, leaving a
    watcher that "was spawned" and protects nothing, failing differently from
    the wrapper's explicit unwrapped return.

    Args:
        monkeypatch: pytest's patcher.
    """
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(parent_death, "__file__", "/app.pyz/scrape/parent_death.py")
    monkeypatch.setattr(nodriver_worker, "_PARENT_WATCHER", None)
    monkeypatch.setenv(parent_death.PARENT_PID_ENV, str(os.getpid()))

    nodriver_worker._spawn_parent_watcher()

    assert nodriver_worker._PARENT_WATCHER is None


def test_the_worker_ties_itself_to_the_parent_named_in_its_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Read the parent's pid from the environment, and do nothing without one

    A worker started by hand has no server to die with.

    Args:
        monkeypatch: pytest's patcher.
    """
    seen: list[int] = []
    monkeypatch.setattr(parent_death, "_die_with_parent", seen.append)

    monkeypatch.delenv(parent_death.PARENT_PID_ENV, raising=False)
    parent_death._die_with_parent_from_env()
    monkeypatch.setenv(parent_death.PARENT_PID_ENV, "not-a-pid")
    parent_death._die_with_parent_from_env()
    assert seen == []

    monkeypatch.setenv(parent_death.PARENT_PID_ENV, "4242")
    parent_death._die_with_parent_from_env()
    assert seen == [4242]


def test_the_worker_ties_itself_to_its_server_before_anything_else(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Make the call first in ``main``, ahead of even reading the command line

    Everything after it can hang or fail, and a worker that hangs before it has
    made the call is one the server's death does not reach.

    Args:
        monkeypatch: pytest's patcher.
    """

    class Tied(Exception):
        """Raised by the double, to stop ``main`` where the call is made"""

    def tie() -> None:
        """Stand in for the call and stop

        Raises:
            Tied: Always.
        """
        raise Tied

    monkeypatch.setattr(nodriver_worker, "_die_with_parent_from_env", tie)
    # Arguments `main` would reject: reaching the parser would exit instead.
    monkeypatch.setattr(sys, "argv", ["nodriver_worker"])

    with pytest.raises(Tied):
        nodriver_worker.main()


async def test_the_server_names_its_pid_in_the_workers_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Hand the worker an environment naming this process as its parent

    The worker can only tell a live parent from a dead one by comparing against
    a pid it was told, and this is where it is told.

    Args:
        monkeypatch: pytest's patcher.
    """
    monkeypatch.setenv("KINDLY_NODRIVER_REUSE_BROWSER", "0")
    run = AsyncMock(return_value="<html></html>")

    with patch.object(universal_html, "_run_worker_command", run):
        await universal_html.fetch_html_via_nodriver("https://example.com/")

    assert run.call_args.kwargs["env"][parent_death.PARENT_PID_ENV] == str(os.getpid())


async def test_launch_chromium_spawns_the_wrapped_command(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Hand the spawn whatever ``_wrap_command`` returned for the browser's argv

    Both browser launch paths, pooled and one-shot, go through this function,
    so this is the one place the wrapping can be lost for either.

    Args:
        monkeypatch: pytest's patcher.
    """
    spawned: dict[str, Any] = {}

    async def fake_spawn(*argv: str, **kwargs: Any) -> str:
        """Record the spawn instead of starting a process

        Args:
            *argv: The command line.
            **kwargs: The spawn options.

        Returns:
            A token standing in for the process.
        """
        spawned["argv"] = argv
        spawned["kwargs"] = kwargs
        return "process"

    monkeypatch.setattr(nodriver_worker, "_wrap_command", lambda command: ["WRAPPED", *command])
    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_spawn)

    result = await nodriver_worker._launch_chromium("/opt/chrome", ["--headless=new"])

    assert result == "process"
    assert spawned["argv"] == ("WRAPPED", "/opt/chrome", "--headless=new")
    assert spawned["kwargs"]["start_new_session"] is (os.name == "posix")


def test_the_module_exposes_no_public_function() -> None:
    """Keep every function in ``parent_death`` module-private

    Run as a script the module ``exec``s whatever argv it is given. That is
    what a spawn wrapper is for, and it is why nothing here may become an entry
    point somebody else calls: the same rule
    ``.github/review/rules/scrape-browser.md`` holds the loader and the runner
    to, for a command line whose url is attacker-influenced.
    """
    public = [
        name
        for name, value in vars(parent_death).items()
        if callable(value)
        and getattr(value, "__module__", None) == parent_death.__name__
        and not name.startswith("_")
    ]

    assert public == []
