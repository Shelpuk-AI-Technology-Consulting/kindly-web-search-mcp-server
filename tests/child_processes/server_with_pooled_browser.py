"""Child process that runs the real ``server.main`` with a pooled stand-in browser.

Driven by ``tests/test_browser_shutdown_signals.py``, which sends this process a
signal and looks at what is left.

``TRANSPORT [PROGRAM [ARG...]]``
    ``TRANSPORT`` is ``stdio`` or ``http``. With a ``PROGRAM``, it is launched
    through ``nodriver_worker._launch_chromium`` and put in slot 0 of the real
    pool, with a profile directory, as a request would have left it. Without
    one the server never creates a pool.

Everything production does on the way is real: ``server.main``, the transport's
own event loop (``anyio.run`` for stdio, uvicorn's ``Server`` for HTTP) and the
pool. Only the moment of seeding is hooked, because without an MCP client
nothing would ask the server for a page. ``READY <json>`` goes to standard error
from inside the serving loop.
"""

from __future__ import annotations

import contextlib
import json
import os
import signal
import sys
import tempfile
from collections.abc import AsyncIterator

import uvicorn

from kindly_web_search_mcp_server import server
from kindly_web_search_mcp_server.scrape import chromium_pool, nodriver_worker

#: The stand-in browser's command line, empty when the pool is to stay unborn.
STAND_IN: list[str] = []

#: How long this process may live. It holds its own stdin open, so nothing but a
#: signal ends it, and a test run that was itself killed sends none.
LINGER_SECONDS = 300


async def _seed_and_announce() -> None:
    """Put the stand-in browser in the pool, then write the readiness line"""
    payload: dict[str, object] = {}
    if STAND_IN:
        pool = await chromium_pool.get_chromium_pool()
        slot = pool.slots[0]
        slot.user_data_dir = tempfile.TemporaryDirectory(
            prefix="kindly-nodriver-pool-", ignore_cleanup_errors=True
        )
        slot.proc = await nodriver_worker._launch_chromium(STAND_IN[0], STAND_IN[1:])
        payload = {"browser_pid": slot.proc.pid, "profile_dir": slot.user_data_dir.name}
    sys.stderr.write("READY " + json.dumps(payload) + "\n")
    sys.stderr.flush()


@contextlib.asynccontextmanager
async def _seeding_lifespan(_server: object) -> AsyncIterator[dict[str, object]]:
    """Seed the pool as the stdio server starts

    The low-level MCP server enters its lifespan once, inside the serving loop
    and before it reads a message.

    Args:
        _server: The low-level server, unused.

    Yields:
        An empty lifespan context.
    """
    await _seed_and_announce()
    yield {}


def _hold_stdin_open() -> None:
    """Replace standard input with a pipe nobody writes to and nobody closes

    An MCP client holds the server's stdin open for as long as it runs, and the
    stdio transport blocks reading it. The harness spawns its children with
    stdin closed, which would end the server at once.
    """
    read_end, _write_end = os.pipe()
    os.dup2(read_end, 0)


def _reset_signal_dispositions() -> None:
    """Give the three stop signals the dispositions of a foreground launch

    An ignored signal is inherited, so a test run started in the background
    would hand this process an ignored ``SIGINT`` and the case would be about
    the shell that started pytest.
    """
    signal.signal(signal.SIGTERM, signal.SIG_DFL)
    signal.signal(signal.SIGHUP, signal.SIG_DFL)
    signal.signal(signal.SIGINT, signal.default_int_handler)


def main(argv: list[str]) -> None:
    """Serve on the named transport until a signal ends the process

    Args:
        argv: The arguments after the script name; see the module docstring.
    """
    STAND_IN.extend(argv[1:])
    _reset_signal_dispositions()
    signal.alarm(LINGER_SECONDS)
    if argv[0] == "stdio":
        _hold_stdin_open()
        server.mcp._mcp_server.lifespan = _seeding_lifespan
        server.main(["--stdio"])
        return

    # `startup` runs inside uvicorn's loop, after it has taken over SIGINT and SIGTERM.
    original_startup = uvicorn.Server.startup

    async def _startup(self: uvicorn.Server, sockets: list | None = None) -> None:
        """Start uvicorn as usual, then seed the pool

        Args:
            self: The uvicorn server.
            sockets: Passed through.
        """
        await original_startup(self, sockets=sockets)
        await _seed_and_announce()

    uvicorn.Server.startup = _startup  # type: ignore[method-assign]
    server.main(["--http", "--host", "127.0.0.1", "--port", "0"])


if __name__ == "__main__":
    main(sys.argv[1:])
