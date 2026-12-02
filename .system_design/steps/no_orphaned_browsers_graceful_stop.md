---
id: no_orphaned_browsers_graceful_stop
depends_on: []
---

# A server told to stop closes its pooled browsers first (POSIX)

Design: `SYSTEM_DESIGN.md` §1.7, "Told to stop: `SIGTERM`, `SIGHUP`, `SIGINT`".
Requirements: `.requirements/20261201T234736Z_no_orphaned_browsers/REQUIREMENTS.md`
R1–R4.

Independent of `no_orphaned_browsers_parent_death`: either can ship alone. This
one covers a stop request on every POSIX platform; that one covers a hard kill
on Linux.

## Stage

1. `chromium_pool.close_browsers_on_termination` and the handler it installs,
   `_close_browsers_and_die`.
2. `server.main` serves inside it, for stdio and for the HTTP transports.

## Done when

- `tests/test_browser_shutdown_signals.py` passes on Linux: for each of
  `SIGTERM`, `SIGHUP`, `SIGINT` and each of stdio and HTTP, a process running
  the real `server.main` with a pooled stand-in browser dies of the signal, the
  stand-in was asked to close and is gone, and its profile directory is gone.
- Its hermetic cases pass on Windows and its real-process cases are skipped
  there.
- `tests/test_server_transport.py` still passes: it calls `server.main` in the
  test process, which must be left with the signal handlers it had.

## Implementation notes

- **The obvious handler was tried first and hangs.** A `SIGTERM` handler raising
  `SystemExit`, and Python's own `SIGINT` handling, both leave the real stdio
  server running for as long as its stdin stays open; a second `SIGTERM` then
  aborts the interpreter. §1.7 has the table. The handler therefore closes the
  pool itself and never returns to the event loop.
- **"The stand-in is gone" proves nothing on Linux once the kernel half is in.**
  A server that dies of a default-action `SIGTERM` takes its browser with it
  there. The cases assert on a `SIGTERM` the stand-in recorded, which only the
  server's own shutdown sends, and on the profile directory.
- **Mutation-checked on Linux.** With `server.main` serving outside the context
  manager and the kernel half active, all seven real-process cases fail: four
  with "never asked its pooled browser to close", two with the stdio `SIGINT`
  hang, one with HTTP ending 0 instead of by `SIGINT`.
- **Measured with a real browser** (Chrome for Testing 147, real pool, real
  `server.main` on stdio with stdin held open): for each signal the server was
  dead of that signal in 0.22 s, no browser process was left and the profile
  directory was removed, with the sandbox on and with `--no-sandbox`.
- **Measured as PID 1** (`unshare --pid --fork`, `SIGTERM` from outside the
  namespace): exit status 143 in 0.22 s on stdio and 0.37 s on HTTP, browser
  asked to close, profile directory removed.
