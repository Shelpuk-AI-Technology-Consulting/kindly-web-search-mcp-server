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
    POLL_SLICE_SECONDS,
    READINESS_TIMEOUT_SECONDS,
    REAP_TIMEOUT_SECONDS,
    kill_pid,
    pid_is_alive,
    spawned_child,
    wait_for_exec,
    wait_until_gone,
)

LAUNCHER = str(
    Path(__file__).resolve().parent / "child_processes" / "browser_launcher.py"
)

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
    reason="PR_SET_PDEATHSIG is a Linux kernel feature; darwin is covered by its "
    "own watcher (SYSTEM_DESIGN.md section 1.7; .system_design/steps/"
    "no_orphaned_browsers_parent_death_darwin.md); windows keeps the gap.",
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


def _group_members(pgid: int) -> list[tuple[int, int, str]]:
    """List a process group's members, on darwin

    Darwin has no ``/proc`` to walk, so a group is enumerated the one way it
    has: a ``ps`` whose selection is the group id. The read aims nothing, the
    same concession :func:`wait_for_exec` makes for a comm; and a ``ps`` that
    fails -- an empty group answers non-zero with nothing on stdout -- is read
    as no members, not as an error.

    Args:
        pgid: The process group to enumerate.

    Returns:
        Each member's pid, its parent's pid, and the program it is running.
    """
    completed = subprocess.run(
        ["ps", "-o", "pid=,ppid=,comm=", "-g", str(pgid)],
        capture_output=True,
        check=False,
        text=True,
    )
    members: list[tuple[int, int, str]] = []
    for line in completed.stdout.splitlines():
        fields = line.split()
        if len(fields) >= 3 and fields[0].isdecimal() and fields[1].isdecimal():
            members.append((int(fields[0]), int(fields[1]), " ".join(fields[2:])))
    return members


def _wait_until_no_python_in_group(
    pgid: int, *, timeout: float = REAP_TIMEOUT_SECONDS
) -> bool:
    """Wait, under a bound, for a group to hold no python-named member

    Bounded polling rather than one probe, for the reason
    :func:`wait_until_gone` is: a probe taken the instant a watcher was
    signalled cannot tell a live one from an exiting one.

    Args:
        pgid: The process group to watch.
        timeout: Seconds to wait before giving up.

    Returns:
        ``True`` once no member runs python, ``False`` if one still does at
        the deadline.
    """
    deadline = time.monotonic() + timeout
    while True:
        if not any("python" in comm for _, _, comm in _group_members(pgid)):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(POLL_SLICE_SECONDS)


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


@darwin_only
@pytest.mark.subsystem
def test_a_browser_is_killed_when_the_process_that_launched_it_is_killed_on_darwin() -> (
    None
):
    """Kill the launching process with SIGKILL and find its browser gone, on darwin

    The Linux kernel case's darwin counterpart, on the shape the pool gives a
    browser: one launching process, one wrapped command. macOS sends no
    parent-death signal, so what has to fire is the watcher the wrapper forked:
    it armed ``NOTE_EXIT`` on the launcher and strikes the browser's group --
    itself included, which the design calls intended and harmless.

    The wait past the ``exec`` is load-bearing, as on Linux: the launcher
    returns with the wrapper still a Python interpreter, and a ``SIGKILL`` in
    that window is caught by the wrapper's parent check rather than by the
    watcher, so the case would pass without ever exercising the kqueue.
    """
    argv = [sys.executable, LAUNCHER, "browser", _stand_in(), STAND_IN_SECONDS]
    with spawned_child(argv, readiness_marker=b"READY", env=_child_env()) as child:
        browser_pid = _ready_payload(child.ready_line)["browser_pid"]
        survivors = [browser_pid]
        try:
            wait_for_exec(browser_pid, lambda comm: comm.endswith("sleep"))

            kill_pid(child.proc.pid)

            assert wait_until_gone(browser_pid), (
                f"the browser stand-in {browser_pid} outlived the process that "
                "launched it: on darwin its watcher did not fire. That is an "
                "orphaned browser."
            )
            survivors.remove(browser_pid)
        finally:
            _kill_survivors(survivors)


@darwin_only
@pytest.mark.subsystem
def test_a_browsers_watcher_is_gone_when_the_browser_exits_normally_on_darwin() -> None:
    """SIGTERM the browser itself and find its watcher gone with it

    The group kill is the half of the watcher the other cases see; this is the
    design's other, load-bearing half: the watcher's lifetime is its protected
    process's lifetime on every path, so a graceful close -- what the pool's
    own stop sends -- must leave no watcher behind in a dead-and-maybe-reused
    group, where a later launcher death would find one ready to fire at it.

    After the ``exec`` the watcher is not a pid anything announced. It is the
    wrapper's fork child, alive in the browser's own group: the launch made
    the wrapper a group leader and the fork keeps its child in that group. So
    the group is where the watcher is looked for, and the check that a python
    is there first, parented to the pid the ``exec`` kept, is what stops this
    case passing vacuously against a launch that ran unwrapped and forked
    nothing.
    """
    argv = [sys.executable, LAUNCHER, "browser", _stand_in(), STAND_IN_SECONDS]
    with spawned_child(argv, readiness_marker=b"READY", env=_child_env()) as child:
        browser_pid = _ready_payload(child.ready_line)["browser_pid"]
        survivors = [browser_pid]
        try:
            wait_for_exec(browser_pid, lambda comm: comm.endswith("sleep"))

            pgid = os.getpgid(browser_pid)
            watchers = {
                (pid, parent)
                for pid, parent, comm in _group_members(pgid)
                if "python" in comm
            }
            assert watchers, (
                f"no watcher of the browser {browser_pid} was ever in its "
                f"group {pgid}: the launch ran unwrapped, so the watcher "
                "checked below never existed and the case proves nothing."
            )
            assert {parent for _, parent in watchers} == {browser_pid}, (
                f"the python in the browser's group is not the wrapper's fork "
                f"child: {watchers}."
            )

            os.kill(browser_pid, signal.SIGTERM)
            assert wait_until_gone(browser_pid), (
                f"the stand-in {browser_pid} survived its SIGTERM, so whatever "
                "the watcher check below says is about nothing: no browser "
                "exited."
            )
            survivors.remove(browser_pid)

            assert _wait_until_no_python_in_group(pgid), (
                f"the browser {browser_pid} exited normally and a watcher "
                f"stayed in its group {pgid}: the watcher's lifetime is to be "
                "its protected process's, on every path, not only the ones "
                "that end in a group kill."
            )
        finally:
            _kill_survivors(survivors)


@darwin_only
@pytest.mark.subsystem
def test_a_launcher_that_is_an_unreaped_zombie_still_pulls_the_trigger_on_darwin() -> (
    None
):
    """Treat a refused launcher filter as the death it is

    kqueue refuses to arm ``NOTE_EXIT`` on a process that is already a zombie
    (``ESRCH``), and ``kill(pid, 0)`` reads a zombie alive, so every probe the
    watcher has is blind to that corpse. One shared changelist turned a
    single corpse into a refused registration for both filters and a watcher
    left polling a launcher it can never see die: a browser orphaned in the
    very window the watcher exists to close, silently unprotected. The
    arming this case pins -- one filter per registration, the launcher's
    ``ESRCH`` firing the kill under the same guard as an event -- is what
    closes it, against a real corpse.

    The launcher is a process that has exited and not been reaped, and the
    case checks its ``Z`` state before starting the watcher, which is what
    keeps the case honest: with the shared-changelist arming this watcher
    polls until something reaps the corpse, and nothing here ever will.
    """
    launcher = subprocess.Popen(["true"])
    try:
        deadline = time.monotonic() + 5.0
        state = ""
        while time.monotonic() < deadline:
            state = subprocess.run(
                ["ps", "-o", "state=", "-p", str(launcher.pid)],
                capture_output=True,
                text=True,
                check=False,
            ).stdout.strip()
            if state.startswith("Z"):
                break
            time.sleep(POLL_SLICE_SECONDS)
        assert state.startswith("Z"), (
            f"the launcher {launcher.pid} never became a zombie (state "
            f"{state!r}): the precondition is gone and the case proves "
            "nothing."
        )

        guard = subprocess.Popen(
            [_stand_in(), STAND_IN_SECONDS],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        try:
            watcher = subprocess.Popen(
                [
                    sys.executable,
                    "-P",
                    "-S",
                    parent_death.__file__,
                    "--watch",
                    str(launcher.pid),
                    "--guard",
                    str(guard.pid),
                    "--kill",
                    str(guard.pid),
                    "--kill-group",
                    str(guard.pid),
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            try:
                # Reap-based, not probe-based: a live pid that died and was
                # recycled would read alive to kill(pid, 0), and this is the
                # one case in the suite where that confusion is the finding.
                try:
                    guard.wait(timeout=REAP_TIMEOUT_SECONDS)
                except subprocess.TimeoutExpired:
                    guard_died = False
                else:
                    guard_died = True
                assert guard_died, (
                    f"the stand-in {guard.pid} outlived an unreaped launcher "
                    f"{launcher.pid}: the watcher took a corpse for a live "
                    "launcher and polls it forever. That is an orphaned "
                    "browser."
                )
            finally:
                # Belt-and-braces: the watcher should already have exited
                # with its kill. A terminated one is not an error.
                if watcher.poll() is None:
                    watcher.terminate()
        finally:
            if pid_is_alive(guard.pid):
                kill_pid(guard.pid)
    finally:
        launcher.wait()


@darwin_only
@pytest.mark.subsystem
def test_a_launched_browser_is_the_program_asked_for_in_its_own_group_on_darwin(
    tmp_path: Path,
) -> None:
    """Find nothing of the wrapper left in a process it launched, on darwin

    The Linux case's counterpart, probed where there is no ``/proc``:
    ``ps`` answers for the parent, ``os.getpgid`` and ``os.getsid`` for the
    group and the session. The dispositions are proven by their action -- the
    stand-in is struck with ``SIGPIPE``, then a second launch with
    ``SIGXFSZ`` -- because Python ignores both at start-up and an ignored
    disposition survives ``exec``: a wrapper that skipped the reset leaves a
    stand-in that shrugs the signal off, and the case fails.

    The environment has no external probe for a ``sleep``: ``ps -E`` shows an
    interpreter's environment and not a C binary's. So the third launch's
    stand-in is an interpreter of its own, reporting the environment the
    ``exec`` handed it -- what the Linux case reads out of ``/proc``.

    Args:
        tmp_path: Per-test directory for the witness's report.
    """
    argv = [sys.executable, LAUNCHER, "browser", _stand_in(), STAND_IN_SECONDS]
    with spawned_child(argv, readiness_marker=b"READY", env=_child_env()) as child:
        browser_pid = _ready_payload(child.ready_line)["browser_pid"]
        survivors = [browser_pid]
        try:
            wait_for_exec(browser_pid, lambda comm: comm.endswith("sleep"))

            def ps_field(field: str) -> str:
                """Read one field of the stand-in's ``ps`` line

                Args:
                    field: The ``ps`` keyword, such as ``ppid``.

                Returns:
                    The field's value, stripped.
                """
                out = subprocess.run(
                    ["ps", "-o", f"{field}=", "-p", str(browser_pid)],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                assert out.returncode == 0, (
                    f"the stand-in {browser_pid} is gone before its `ps` "
                    f"probe ({field}): nothing below would be about a live "
                    "browser."
                )
                return out.stdout.strip()

            assert ps_field("ppid") == str(child.proc.pid), (
                "the launched process's parent is not the launcher: the "
                "wrapper started the command instead of becoming it."
            )
            assert os.getpgid(browser_pid) == browser_pid, (
                "the launched process does not lead its own process group."
            )
            assert os.getsid(browser_pid) == browser_pid, (
                "the launched process does not lead its own session."
            )
            assert pid_is_alive(browser_pid)

            os.kill(browser_pid, signal.SIGPIPE)
            assert wait_until_gone(browser_pid), (
                f"the stand-in {browser_pid} survived SIGPIPE: it runs with "
                "the wrapper's ignored disposition instead of the default "
                "action a direct spawn gives."
            )
            survivors.remove(browser_pid)
        finally:
            _kill_survivors(survivors)

    # The first strike consumed its process, so the second signal launches
    # its own stand-in.
    with spawned_child(argv, readiness_marker=b"READY", env=_child_env()) as child:
        browser_pid = _ready_payload(child.ready_line)["browser_pid"]
        survivors = [browser_pid]
        try:
            wait_for_exec(browser_pid, lambda comm: comm.endswith("sleep"))

            os.kill(browser_pid, signal.SIGXFSZ)
            assert wait_until_gone(browser_pid), (
                f"the stand-in {browser_pid} survived SIGXFSZ: it runs with "
                "the wrapper's ignored disposition instead of the default "
                "action a direct spawn gives."
            )
            survivors.remove(browser_pid)
        finally:
            _kill_survivors(survivors)

    witness_report = tmp_path / "witness_env"
    witness_code = (
        "import os, sys, time\n"
        "with open(sys.argv[1], 'w') as handle:\n"
        f"    handle.write(os.environ.get('{MARKER_ENV}', 'ABSENT'))\n"
        "time.sleep(30)\n"
    )
    witness_argv = [
        sys.executable,
        LAUNCHER,
        "browser",
        sys.executable,
        "-c",
        witness_code,
        str(witness_report),
    ]
    with spawned_child(
        witness_argv, readiness_marker=b"READY", env=_child_env()
    ) as child:
        witness_pid = _ready_payload(child.ready_line)["browser_pid"]
        survivors = [witness_pid]
        try:
            # The report file can only be written by the process the wrapper
            # became, so its existence is the wait past the ``exec``.
            deadline = time.monotonic() + READINESS_TIMEOUT_SECONDS
            while not witness_report.exists() and time.monotonic() < deadline:
                time.sleep(POLL_SLICE_SECONDS)
            assert witness_report.exists(), (
                f"the witness {witness_pid} never reported: the case would "
                "assert on nothing."
            )
            assert witness_report.read_text() == "present", (
                "the launcher's environment did not reach the launched "
                "process through the wrapper's exec."
            )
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
        return subprocess.run(
            wrapped, check=False, timeout=REAP_TIMEOUT_SECONDS
        ).returncode

    assert run_wrapper(os.getppid()) != 0
    assert not marker.exists(), "the command ran for a parent that was not its own."

    assert run_wrapper(os.getpid()) == 0
    assert marker.exists(), (
        "the control did not run, so the refusal above proves nothing."
    )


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

    def __init__(
        self, calls: list[tuple[Any, ...]], error: Exception | None = None
    ) -> None:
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
        signal,
        "signal",
        lambda signum, action: calls.append(("signal", signum, action)),
    )
    monkeypatch.setattr(
        os, "execvp", lambda file, argv: calls.append(("execvp", file, argv))
    )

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
    monkeypatch.setattr(
        ctypes, "CDLL", lambda name: _RecordingLibc(calls, error=refused)
    )
    monkeypatch.setattr(os, "getppid", lambda: 4242)

    parent_death._die_with_parent(4242)

    assert calls == [("prctl", 1, signal.SIGKILL)]


def test_off_linux_nothing_is_asked_of_the_kernel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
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

    monkeypatch.setattr(
        nodriver_worker, "_wrap_command", lambda command: ["WRAPPED", *command]
    )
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
