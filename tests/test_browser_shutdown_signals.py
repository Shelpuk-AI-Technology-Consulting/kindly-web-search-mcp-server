"""Tests that a server told to stop closes its pooled browsers first.

``.system_design/SYSTEM_DESIGN.md`` §1.7 is the design. A pooled browser leads a
session of its own, so a signal that ends the server does not reach it, and
``atexit`` — the only cleanup there was — does not run for a process a signal
killed. ``chromium_pool.close_browsers_on_termination`` puts a handler on
``SIGTERM``, ``SIGHUP`` and ``SIGINT`` while the server serves.

**The cases that matter signal a real server.** They start
``tests/child_processes/server_with_pooled_browser.py``, which runs the real
``server.main`` on the real transport with a stand-in browser in the real pool,
send it a signal, and look for the stand-in. A handler that only *looked*
installed would pass anything hermetic; whether the process actually ends, with
its stdin still held open and the event loop still running, is the half of this
that failed when it was first tried the obvious way. They are marked
``subsystem`` and need POSIX signals, so they are skipped on Windows.

**The stand-in browser records being asked to close.** On Linux the kernel
kills a browser whose server died (``tests/test_parent_death.py``), so "the
stand-in is gone" would pass with no handler at all. The kernel only ever sends
``SIGKILL``; the server's own shutdown sends ``SIGTERM`` first, and the stand-in
writes a file when it receives one. That is the one timing assumption here: the
stand-in has the fifth of a second ``terminate_sync`` leaves between ``SIGTERM``
and ``SIGKILL`` to run a trap that forks nothing. The profile directory is
asserted as well, and that one depends on no timing at all.

**Which signals get a handler, and when it is taken off again, is asserted in
this process**, hermetically: that is a decision, and it leaves the test process
as it found it.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import signal
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from kindly_web_search_mcp_server.scrape import chromium_pool
from tests.harness.anti_flake import (
    READINESS_TIMEOUT_SECONDS,
    CapturedChild,
    kill_pid,
    spawned_child,
    wait_until_gone,
)

SERVER = str(
    Path(__file__).resolve().parent / "child_processes" / "server_with_pooled_browser.py"
)

#: Where the child imports the package from when it is not installed, which is
#: what ``tests/conftest.py`` does for this process.
SRC_DIR = str(Path(__file__).resolve().parents[1] / "src")

#: The stand-in browser, as a shell script whose ``$0`` is a path to mark. It
#: writes ``<path>.ready`` once it can record a ``SIGTERM`` and ``<path>.term``
#: when it gets one, both with a builtin so that no fork delays them. It waits in
#: one-second sleeps and for five minutes at most, so one a failing case left
#: behind ends on its own.
STAND_IN_SCRIPT = (
    "trap ': > \"$0.term\"; exit 0' TERM; "
    ': > "$0.ready"; '
    "i=0; while [ $i -lt 300 ]; do sleep 1 & wait $!; i=$((i+1)); done"
)

#: Ceiling on a signalled server ending. Closing one browser takes a fifth of a
#: second; a server still running after this is one that is not going to stop.
STOP_TIMEOUT_SECONDS = 15.0

#: Names, not numbers: ``SIGHUP`` does not exist on Windows, and the cases must
#: still be collected there to be reported as skipped.
STOP_SIGNALS = ("SIGTERM", "SIGHUP", "SIGINT")

posix_only = pytest.mark.skipif(
    os.name != "posix",
    reason="a stop on Windows is TerminateProcess, which reaches no handler "
    "(SYSTEM_DESIGN.md section 1.7, known limits).",
)


def _child_env() -> dict[str, str]:
    """Build an environment in which the child can import the package

    Returns:
        This process's environment with the source tree first on ``PYTHONPATH``.
    """
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(
        part for part in (SRC_DIR, env.get("PYTHONPATH", "")) if part
    )
    return env


def _wait_for_file(path: Path) -> None:
    """Wait, under a bound, for a file a child is about to create

    Args:
        path: The file to wait for.
    """
    deadline = time.monotonic() + READINESS_TIMEOUT_SECONDS
    while not path.exists():
        assert time.monotonic() < deadline, f"{path} never appeared."
        time.sleep(0.01)


@contextlib.contextmanager
def _serving(
    transport: str, stand_in: Path | None
) -> Iterator[tuple[CapturedChild, dict[str, Any]]]:
    """Run the real server in a child and wait until it is serving

    Args:
        transport: ``stdio`` or ``http``.
        stand_in: The path the stand-in browser marks, or ``None`` for a server
            that never creates a pool.

    Yields:
        The child, and what it announced: the stand-in's pid and profile
        directory, or nothing when it has no pool.
    """
    argv = [sys.executable, SERVER, transport]
    if stand_in is not None:
        shell = shutil.which("sh")
        assert shell is not None, "these cases need a POSIX shell"
        argv += [shell, "-c", STAND_IN_SCRIPT, str(stand_in)]
    with spawned_child(argv, readiness_marker=b"READY", env=_child_env()) as child:
        yield child, json.loads(child.ready_line.split(b"READY", 1)[1])


@posix_only
@pytest.mark.subsystem
@pytest.mark.slow
@pytest.mark.parametrize("transport", ["stdio", "http"])
@pytest.mark.parametrize("signal_name", STOP_SIGNALS)
def test_a_stop_signal_closes_the_pooled_browser_and_ends_the_server(
    transport: str, signal_name: str, tmp_path: Path
) -> None:
    """Signal a serving server and find its pooled browser closed and it gone

    Before the fix ``SIGTERM`` and ``SIGHUP`` end the server and leave the
    browser running, and ``SIGINT`` on stdio ends nothing at all: the unwind
    waits for a read of stdin that never returns.

    The server must also die *of the signal*. An exit code would tell a
    supervisor it chose to stop.

    Args:
        transport: The transport the server serves on.
        signal_name: The signal sent to it.
        tmp_path: Per-test directory for the stand-in's marker files.
    """
    signum = getattr(signal, signal_name)
    stand_in = tmp_path / "browser"
    with _serving(transport, stand_in) as (child, ready):
        browser_pid = ready["browser_pid"]
        profile_dir = Path(ready["profile_dir"])
        survivors = [browser_pid]
        try:
            _wait_for_file(stand_in.with_suffix(".ready"))
            assert profile_dir.is_dir()

            os.kill(child.proc.pid, signum)
            returncode = child.wait_for_exit(STOP_TIMEOUT_SECONDS)

            assert stand_in.with_suffix(".term").exists(), (
                f"a server stopped with {signal_name} never asked its pooled "
                "browser to close. If the stand-in is gone anyway, the kernel "
                "killed it, which happens on Linux only."
            )
            assert wait_until_gone(browser_pid), (
                f"the pooled browser stand-in {browser_pid} outlived a server "
                f"stopped with {signal_name}. That is an orphaned browser."
            )
            survivors.remove(browser_pid)
            assert not profile_dir.exists(), (
                f"{profile_dir} was left behind by a server stopped with "
                f"{signal_name}."
            )
            assert returncode == -signum, (
                f"the server ended with {returncode}, not of {signal_name}."
            )
        finally:
            # Only a stand-in never seen gone: a pid seen gone may be someone else's.
            for pid in survivors:
                kill_pid(pid)
            shutil.rmtree(profile_dir, ignore_errors=True)


@posix_only
@pytest.mark.subsystem
@pytest.mark.slow
def test_a_stop_signal_ends_a_server_that_never_started_a_browser() -> None:
    """Signal a server with no pool and find it gone, promptly and of the signal

    ``SIGINT`` on stdio, because that is the combination that hangs when the
    signal is left to unwind the event loop.
    """
    with _serving("stdio", None) as (child, _ready):
        os.kill(child.proc.pid, signal.SIGINT)

        assert child.wait_for_exit(STOP_TIMEOUT_SECONDS) == -signal.SIGINT


@pytest.fixture
def foreground_dispositions() -> Iterator[None]:
    """Give the three stop signals the dispositions of a foreground launch

    An ignored signal is inherited, so a test run started in the background
    would otherwise decide what these cases see. Whatever was there is put
    back afterwards.

    Yields:
        Nothing; the dispositions are the fixture.
    """
    wanted = {
        signal.SIGTERM: signal.SIG_DFL,
        signal.SIGHUP: signal.SIG_DFL,
        signal.SIGINT: signal.default_int_handler,
    }
    previous = {signum: signal.signal(signum, handler) for signum, handler in wanted.items()}
    try:
        yield
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)


def _handlers() -> dict[str, object]:
    """Read the current handler of each stop signal this platform has

    Returns:
        The handlers, by signal name.
    """
    return {
        name: signal.getsignal(getattr(signal, name))
        for name in STOP_SIGNALS
        if hasattr(signal, name)
    }


@posix_only
def test_the_stop_signals_are_handled_only_while_serving(
    foreground_dispositions: None,
) -> None:
    """Install the handler on entry and put the previous ones back on exit

    ``server.main`` is also called inside other processes — this suite does it —
    and a handler left behind would end that process on its next Ctrl-C.

    Args:
        foreground_dispositions: fixture giving the signals their defaults.
    """
    before = _handlers()

    with chromium_pool.close_browsers_on_termination():
        during = _handlers()

    assert during == dict.fromkeys(STOP_SIGNALS, chromium_pool._close_browsers_and_die)
    assert _handlers() == before


@posix_only
def test_an_ignored_stop_signal_stays_ignored(foreground_dispositions: None) -> None:
    """Leave a signal alone when something asked for it to be ignored

    ``nohup`` and a shell starting a background job both hand the server an
    ignored signal on purpose. Handling it would end a server that was told to
    survive it.

    Args:
        foreground_dispositions: fixture restoring the dispositions afterwards.
    """
    signal.signal(signal.SIGHUP, signal.SIG_IGN)

    with chromium_pool.close_browsers_on_termination():
        during = _handlers()

    assert during["SIGHUP"] is signal.SIG_IGN
    assert during["SIGTERM"] is chromium_pool._close_browsers_and_die
    assert signal.getsignal(signal.SIGHUP) is signal.SIG_IGN


@posix_only
def test_a_handler_somebody_else_installed_is_left_alone(
    foreground_dispositions: None,
) -> None:
    """Replace a default disposition only, never another handler

    A process embedding the server may handle ``SIGTERM`` itself; taking the
    signal from it would end it in a way it did not choose.

    Args:
        foreground_dispositions: fixture restoring the dispositions afterwards.
    """

    def theirs(signum: int, frame: object) -> None:
        """Stand in for an embedding application's own handler

        Args:
            signum: The signal, unused.
            frame: The interrupted frame, unused.
        """

    signal.signal(signal.SIGTERM, theirs)

    with chromium_pool.close_browsers_on_termination():
        during = _handlers()

    assert during["SIGTERM"] is theirs
    assert during["SIGINT"] is chromium_pool._close_browsers_and_die


@posix_only
def test_nothing_is_installed_off_the_main_thread(foreground_dispositions: None) -> None:
    """Serve from another thread without raising and without handlers

    ``signal.signal`` raises ``ValueError`` anywhere but the main thread, so
    without this a caller embedding the server in a thread would no longer
    start at all.

    Args:
        foreground_dispositions: fixture giving the signals their defaults.
    """
    before = _handlers()
    seen: list[object] = []

    def serve() -> None:
        """Enter the context manager on this thread and record what it did"""
        try:
            with chromium_pool.close_browsers_on_termination():
                seen.append(_handlers())
        except BaseException as exc:  # noqa: BLE001 - reported by the assertion
            seen.append(exc)

    thread = threading.Thread(target=serve)
    thread.start()
    thread.join()

    assert seen == [before]


@pytest.mark.skipif(os.name == "posix", reason="asserts the Windows no-op")
def test_nothing_is_installed_on_windows() -> None:
    """Leave every handler as it was on a platform with no stop signal to catch"""
    before = _handlers()

    with chromium_pool.close_browsers_on_termination():
        during = _handlers()

    assert during == before


class _RecordingPool:
    """Stand-in for the pool that records, or fails, its shutdown

    Attributes:
        calls: The log every double in a case appends to, in call order.
        error: Raised by :meth:`shutdown_sync` instead of returning, when set.
    """

    def __init__(self, calls: list[Any], error: Exception | None = None) -> None:
        """Remember where to record and whether to fail

        Args:
            calls: The shared call log.
            error: What the shutdown raises, or ``None`` for one that succeeds.
        """
        self.calls = calls
        self.error = error

    def shutdown_sync(self) -> None:
        """Record the shutdown, then fail if this double was told to"""
        self.calls.append("shutdown_sync")
        if self.error is not None:
            raise self.error


@pytest.fixture
def handler_calls(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """Double everything the handler does to the process, and log it

    ``signal.raise_signal`` *returns* here, which is what it does for PID 1 of
    a container: the kernel ignores a signal whose action is the default one.

    Args:
        monkeypatch: pytest's patcher.

    Returns:
        The call log, in order.
    """
    calls: list[Any] = []
    monkeypatch.setattr(
        signal, "signal", lambda signum, action: calls.append(("signal", signum, action))
    )
    monkeypatch.setattr(
        signal, "raise_signal", lambda signum: calls.append(("raise_signal", signum))
    )
    monkeypatch.setattr(os, "_exit", lambda status: calls.append(("_exit", status)))
    return calls


@posix_only
def test_the_handler_closes_the_pool_then_ends_the_process_even_as_pid_1(
    monkeypatch: pytest.MonkeyPatch, handler_calls: list[Any]
) -> None:
    """Ignore further signals, close the pool, raise the signal, then exit

    The published container image runs the server as PID 1, where raising the
    signal again does nothing. Without the exit that follows, the handler would
    return into a server that has closed its browsers and ignores every signal.

    Args:
        monkeypatch: pytest's patcher.
        handler_calls: fixture logging what the handler did.
    """
    monkeypatch.setattr(chromium_pool, "_POOL", _RecordingPool(handler_calls))

    chromium_pool._close_browsers_and_die(signal.SIGTERM, None)

    assert handler_calls == [
        ("signal", signal.SIGTERM, signal.SIG_IGN),
        ("signal", signal.SIGHUP, signal.SIG_IGN),
        ("signal", signal.SIGINT, signal.SIG_IGN),
        "shutdown_sync",
        ("signal", signal.SIGTERM, signal.SIG_DFL),
        ("raise_signal", signal.SIGTERM),
        ("_exit", 128 + signal.SIGTERM),
    ]


@posix_only
def test_the_handler_ends_the_process_even_when_closing_the_pool_fails(
    monkeypatch: pytest.MonkeyPatch, handler_calls: list[Any]
) -> None:
    """End the process although the shutdown raised

    A handler that let the exception out would return into the event loop with
    the three signals ignored: a server nothing short of ``SIGKILL`` can stop.

    Args:
        monkeypatch: pytest's patcher.
        handler_calls: fixture logging what the handler did.
    """
    failure = RuntimeError("the pool could not be closed")
    monkeypatch.setattr(chromium_pool, "_POOL", _RecordingPool(handler_calls, error=failure))

    with pytest.raises(RuntimeError):
        chromium_pool._close_browsers_and_die(signal.SIGHUP, None)

    assert handler_calls[-3:] == [
        ("signal", signal.SIGHUP, signal.SIG_DFL),
        ("raise_signal", signal.SIGHUP),
        ("_exit", 128 + signal.SIGHUP),
    ]
