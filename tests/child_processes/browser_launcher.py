"""Child process that launches a stand-in browser the way production does.

Driven by ``tests/test_parent_death.py``, which then kills this process and
looks at what is left. Every role goes through the production functions, because
what those hand the kernel is the thing under test:

``browser PROGRAM [ARG...]``
    Launch ``PROGRAM`` through ``nodriver_worker._launch_chromium``, as the
    server launches a pooled browser.

``worker PID_FILE PROGRAM [ARG...]``
    Run the real ``nodriver_worker.main`` with the part that drives a browser
    replaced by that same launch, as the worker launches a one-shot browser.
    Whatever ``main`` does before it gets there, it does for real.

``server PID_FILE PROGRAM [ARG...]``
    Run this script in its ``worker`` role through
    ``worker_runner._run_worker_command``, as the server runs a worker, naming
    its own pid in the worker's environment as the server does.

Each role writes ``READY <json>`` on standard error once it has started what it
was asked to, and then waits to be killed.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys

from kindly_web_search_mcp_server.scrape import (
    nodriver_worker,
    parent_death,
    worker_runner,
)

#: How long a role waits to be killed. Bounded, so a helper a failing test left
#: behind ends on its own.
LINGER_SECONDS = 300.0


def _announce(payload: dict[str, object]) -> None:
    """Write the readiness line the test's handshake waits for

    Args:
        payload: What the test needs to know about this process, as JSON.
    """
    sys.stderr.write("READY " + json.dumps(payload) + "\n")
    sys.stderr.flush()


def _record(pid_file: str, payload: dict[str, object]) -> None:
    """Write the pids to a file, for a caller that cannot read standard error

    Written under another name first, so a reader never sees half a file.

    Args:
        pid_file: The file to create.
        payload: What to record, as JSON.
    """
    with open(pid_file + ".tmp", "w", encoding="utf-8") as handle:
        json.dump(payload, handle)
    os.replace(pid_file + ".tmp", pid_file)


async def _launch_browser(pid_file: str | None, program: str, args: list[str]) -> None:
    """Launch the stand-in browser, report its pid, and wait

    Args:
        pid_file: Where to also record the pids, or ``None``.
        program: The executable standing in for a browser.
        args: Its arguments.
    """
    proc = await nodriver_worker._launch_chromium(program, args)
    payload: dict[str, object] = {"worker_pid": os.getpid(), "browser_pid": proc.pid}
    if pid_file is not None:
        _record(pid_file, payload)
    _announce(payload)
    await asyncio.sleep(LINGER_SECONDS)


def _run_as_worker(pid_file: str, program: str, args: list[str]) -> None:
    """Run the real worker entry point, launching the stand-in where it would fetch

    Args:
        pid_file: Where the worker records its own pid and its browser's.
        program: The executable standing in for a browser.
        args: Its arguments.
    """

    async def _fetch_stand_in(_args: argparse.Namespace) -> int:
        """Stand in for ``nodriver_worker._main_async``

        Args:
            _args: The worker's parsed command line, unused.

        Returns:
            The worker's exit code.
        """
        await _launch_browser(pid_file, program, args)
        return 0

    nodriver_worker._main_async = _fetch_stand_in
    sys.argv = [sys.argv[0], "--url", "about:blank", "--user-agent", "stand-in"]
    nodriver_worker.main()


async def _run_server(pid_file: str, program: str, args: list[str]) -> None:
    """Run the ``worker`` role through the production runner

    Args:
        pid_file: Where the worker records its own pid and its browser's.
        program: The executable standing in for a browser.
        args: Its arguments.
    """
    _announce({"server_pid": os.getpid()})
    await worker_runner._run_worker_command(
        [sys.executable, __file__, "worker", pid_file, program, *args],
        env={**os.environ, parent_death.PARENT_PID_ENV: str(os.getpid())},
        default_timeout_seconds=LINGER_SECONDS,
        diagnostics=None,
    )


def main(argv: list[str]) -> None:
    """Run the role named on the command line

    Args:
        argv: The arguments after the script name; see the module docstring.
    """
    role, rest = argv[0], argv[1:]
    if role == "server":
        asyncio.run(_run_server(rest[0], rest[1], rest[2:]))
    elif role == "worker":
        _run_as_worker(rest[0], rest[1], rest[2:])
    else:
        asyncio.run(_launch_browser(None, rest[0], rest[1:]))


if __name__ == "__main__":
    main(sys.argv[1:])
