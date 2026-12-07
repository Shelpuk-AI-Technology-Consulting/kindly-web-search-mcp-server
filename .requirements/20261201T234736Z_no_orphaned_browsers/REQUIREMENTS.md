# No orphaned browsers

Design: `.system_design/SYSTEM_DESIGN.md` §1.7. This file is the task's
contract; the reasoning behind each choice lives there.

## As Is

- `scrape/nodriver_worker.py::_launch_chromium` starts Chromium with
  `asyncio.create_subprocess_exec(..., start_new_session=(os.name == "posix"))`.
  The browser leads its own session, so no signal sent to the server or to its
  process group reaches it.
- Two processes launch browsers through that function: the **server**
  (`chromium_pool.ChromiumSlot._start`, pooled browsers kept between requests)
  and the **worker** subprocess (`_fetch_html`, one browser per request when no
  pooled slot is available).
- The worker is spawned by `scrape/worker_runner.py::_run_worker_command`, in
  the server's process group, with nothing tying its life to the server's.
- The only cleanup at process end is `atexit` → `ChromiumPool.shutdown_sync`
  (`chromium_pool._register_shutdown`). `server.py`, `cli.py` and the pool
  install no signal handler.
- Measured on Linux against the real stdio server with stdin held open
  (mcp 1.30.0, anyio 4.16.0, CPython 3.13.7):
  - `SIGTERM` (and `SIGHUP`): the process dies at once, `atexit` does not run.
  - `SIGINT`: the process is still running after 8 s; a second `SIGINT` changes
    nothing. The exit handler is not reached while it hangs.
  - `SIGKILL` / OOM kill: nothing can run.
- In the HTTP transports uvicorn handles `SIGINT`/`SIGTERM` gracefully, restores
  the previous handlers and re-raises the signal. The previous `SIGTERM` action
  is the default one, so the process dies without running `atexit`.
- Result in production: 196 browsers with parent PID 1 across a fleet of Linux
  VMs, up to 44 days old; 24 GB of swap filled on one machine.

## To Be

- A server told to stop with `SIGTERM`, `SIGHUP` or `SIGINT` closes every pooled
  browser, removes their profile directories (best effort; §1.7 "Known
  limits"), and then dies of that signal.
- On Linux, a browser whose launching process dies in any way — including
  `SIGKILL` and the OOM killer — is killed by the kernel. The worker is tied to
  the server the same way, so server → worker → browser is closed as a chain.
- macOS and Windows behave as today for a hard kill. That is a documented
  limitation, not a defect to fix here.
- Nothing else changes: no sweep of existing orphans, the idle close stays off
  by default, the browser's own arguments and the pool's behaviour are
  untouched.

## Requirements

**R1 — Graceful stop closes the pool.** While the server is serving, on POSIX,
`SIGTERM`, `SIGHUP` and `SIGINT` each close every browser the pool holds
(slots and browsers still being retired) and remove their profile directories
before the process ends. The removal is best effort, as it already was at
interpreter exit: under load it can lose a race with the dying browser.
*Scope, stated so it is not read as more:* this is the
pool. A one-shot fetch in flight is not closed by the handler; §1.7 "Known
limits" says what happens to it on each platform.

**R2 — The process still ends, and of the signal.** After R1 the process
terminates by the signal it received (as PID 1, where the kernel ignores that,
with exit status `128 + signal`). Once the handler runs it does not wait for the
event loop, for in-flight requests or for stdin, and takes about 0.2 s per
browser. Over HTTP uvicorn receives `SIGINT` and `SIGTERM` first and the handler
runs after its graceful shutdown, which this change does not bound.

**R3 — Handlers are scoped and polite.** They are in force only while
`server.main` is serving and are removed afterwards. Only a default disposition
is replaced: `SIG_DFL`, or for `SIGINT` Python's `signal.default_int_handler`.
A signal that is ignored, or handled by someone else, is left alone. Off the
main thread and on Windows nothing is installed.

**R4 — Works with both transports.** stdio (`anyio.run`) and the HTTP transports
(uvicorn, which captures `SIGINT`/`SIGTERM` itself and re-raises them).

**R5 — A browser dies with the process that launched it (Linux, macOS).** On Linux, every Chromium started through `_launch_chromium` — pooled and one-shot — is sent `SIGKILL` by the kernel when its launching process dies, however it dies. On macOS, which has no parent-death signal, every Chromium started through `_launch_chromium` is killed when its launching process dies, by the watcher's `SIGKILL` to its process group (the §1.7 finding that killing the browser process alone suffices was measured on Linux, Chrome for Testing 147; darwin does not rely on it — the group kill reaches the helpers regardless of their own exit behaviour). *Except*, on Linux only, a browser whose launcher does not `exec` it directly or passes through a set-id or capability-bearing binary (snap); §1.7 "Known limits". The exception has no darwin counterpart: it exists because the kernel clears the setting across those chains, and a kqueue watcher has no equivalent clearing rule.

**R6 — The worker dies with the server (Linux, macOS).** On Linux the nodriver worker is sent `SIGKILL` by the kernel when the server that spawned it dies. On macOS the worker is killed when the server that spawned it dies, by the watcher it spawns, at its pid alone; the browser's own watcher then closes the browser, completing the same chain. A worker started by hand is unaffected.

**R7 — The parent-death setting has no race.** A child whose parent died before
the setting took effect exits instead of running. The setting is made first and
the parent checked second.

**R8 — The launch is otherwise unchanged.** Same pid, same session and process group leadership, same environment, same signal dispositions as a direct spawn — on macOS as on Linux, the wrapper's exec path resets `SIGPIPE` and `SIGXFSZ`, so the dispositions stay a direct spawn's; a missing executable still raises `FileNotFoundError` at the spawn. On Windows the spawned command line is exactly what it was; on macOS the wrapper prepends itself and the launching pid, as on Linux. Failing to make the setting never prevents the process from running. One error reads differently: an executable that cannot be run although it is marked executable (wrong architecture) used to fail at the spawn and now shows as a browser that exited early.

**R9 — Documented.** `SYSTEM_DESIGN.md` §1.7; the browser-reuse notes in
`README.md` (Troubleshooting); "Process and port lifecycle" in
`.github/review/rules/scrape-browser.md`. Each names the macOS/Windows and snap
limits.

## Acceptance Criteria

**R1**
- AC1.1 A process running the real `server.main` with a pooled stand-in browser
  (launched through the real `_launch_chromium`, held by the real pool) receives
  the signal; afterwards the stand-in has recorded a `SIGTERM` — the server
  asked it to close; the kernel only ever kills — is not running, and its
  profile directory does not exist. For each of `SIGTERM`, `SIGHUP`, `SIGINT`.
- AC1.2 With no pool created the handler still ends the process (R2).
- AC1.3 Browsers still being retired are reached: already held by
  `tests/test_chromium_pool_idle_close.py::test_shutdown_sync_reaches_a_browser_still_being_closed`,
  since the handler calls `shutdown_sync` and nothing else.

**R2**
- AC2.1 In AC1.1 the server process has exited within 15 s and its return code
  is `-signal`.
- AC2.2 Holds with the stdio transport's stdin held open and never written to.
- AC2.3 With `signal.raise_signal` doubled to return, as it does for PID 1, the
  handler's calls are, in order: ignore the three signals, `shutdown_sync`,
  restore the default action, raise the signal, `os._exit(128 + signal)`.
- AC2.4 The same ending happens when `shutdown_sync` raises.

**R3**
- AC3.1 Inside `close_browsers_on_termination()` the three signals are handled
  by `_close_browsers_and_die`; after it exits their previous handlers are back.
- AC3.2 A signal set to `SIG_IGN` beforehand is still `SIG_IGN` inside.
- AC3.3 A handler somebody else installed is still installed inside.
- AC3.4 Entered from a non-main thread it installs nothing and raises nothing.
- AC3.5 On Windows it installs nothing.

**R4**
- AC4.1 AC1.1 and AC2.1 hold for `--stdio` and for `--http` served by the real
  uvicorn `Server`.

**R5**
- AC5.1 A parent launches a stand-in through the real `_launch_chromium` and is
  then killed with `SIGKILL`; the stand-in, which is `sleep` and no longer the
  Python wrapper, is gone within the test's bound.
- AC5.2 `_launch_chromium` spawns `_wrap_command([executable, *args])`.

**R6**
- AC6.1 A parent runs a worker through the real `_run_worker_command` with its
  pid named in the worker's environment. The worker is the real
  `nodriver_worker.main` with only the page fetch replaced, by a launch of a
  stand-in browser through the real `_launch_chromium`. The parent is killed
  with `SIGKILL`; worker and browser are both gone.
- AC6.2 `fetch_html_via_nodriver` hands the worker an environment in which
  `KINDLY_NODRIVER_PARENT_PID` is the server's pid.
- AC6.3 `nodriver_worker.main` calls `_die_with_parent_from_env` before it reads
  its command line.
- AC6.4 `_die_with_parent_from_env` does nothing when the variable is absent
  or is not a pid.

**R7**
- AC7.1 The wrapper started with an expected parent pid that is not its parent
  exits non-zero and does not run the command; with the true pid it runs it.
- AC7.2 The wrapper's calls are, in order: `prctl(PR_SET_PDEATHSIG, SIGKILL)`,
  `getppid`, the two signal resets, `execvp`.

**R8**
- AC8.1 A stand-in launched through `_launch_chromium` on Linux, once it has
  become `sleep`: its parent is the launcher, it leads its own process group
  and its own session, `SIGPIPE` and `SIGXFSZ` are at their default action, and
  a variable from the launcher's environment is in its environment.
- AC8.2 `_wrap_command` returns the command unchanged on `win32`, and on `darwin` the wrapped command `[sys.executable, "-P", "-S", <parent_death.py>, <own pid>, *command]` — the shape AC8.4 states for Linux.
- AC8.3 On Linux and macOS `_wrap_command` raises `FileNotFoundError` naming an
  executable that does not exist, and `PermissionError` naming one that exists
  and cannot be executed.
- AC8.4 On Linux the wrapped command is
  `[sys.executable, "-P", "-S", <parent_death.py>, <own pid>, *command]`.
- AC8.5 When `prctl` raises, `_die_with_parent` returns normally.
- AC8.6 Off Linux `_die_with_parent` returns without checking the parent.
- AC8.7 Where `parent_death.py` is not a file on disk, `_wrap_command` returns
  the command unchanged.
- AC8.8 `parent_death` defines no public function: run as a script it `exec`s
  its argv, and nothing outside this package's spawn sites may come to call it.

**R9**
- AC9.1 The three documents named in R9 are changed in the same change.

## Testing Plan

Real processes, because every claim here is about what the kernel and a second
process do; a double cannot show a browser surviving its parent. Stand-ins are
`sleep` and a shell script, never a real browser: the suite's `chromium` lane is
empty and this change does not open it.

| Test module | Cases | Marker | Runs on |
|---|---|---|---|
| `tests/test_parent_death.py` | AC5.2, AC6.2, AC6.3, AC6.4, AC8.2, AC8.3, AC8.4, AC8.6, AC8.7, AC8.8 | none (hermetic) | everywhere |
| `tests/test_parent_death.py` | AC7.2, AC8.5, the exit of AC7.1 with doubles | none (hermetic) | Linux (`SIGKILL` is not defined on Windows) |
| `tests/test_parent_death.py` | AC5.1, AC6.1, AC7.1, AC8.1 | `subsystem` | Linux; macOS runs the darwin watcher counterparts of AC5.1, AC6.1 and AC8.1; skipped on Windows |
| `tests/test_browser_shutdown_signals.py` | AC2.3, AC2.4, AC3.1–AC3.4 | none (hermetic) | POSIX (in CI: Linux only) |
| `tests/test_browser_shutdown_signals.py` | AC3.5 | none (hermetic) | Windows |
| `tests/test_browser_shutdown_signals.py` | AC1.1, AC1.2, AC2.1, AC2.2, AC4.1 (transport × signal) | `subsystem`, `slow` | POSIX (in CI: Linux only); skipped on Windows |

- **Reproduce first, in this order.** AC5.1 and AC6.1 are red against
  `origin/main` (the stand-in, and the worker, survive). AC1.1 is red against
  `origin/main` and **stays red with the kernel half in place**: on Linux the
  kernel then removes the stand-in, which is why AC1.1 asserts on the `SIGTERM`
  the stand-in recorded and on the profile directory, neither of which the
  kernel half produces.
- Child helpers live in `tests/child_processes/` and are spawned through
  `tests/harness/anti_flake.spawned_child` (readiness handshake, captured
  output, tree reap). A stand-in a case has not seen exit is also killed in the
  case's own `finally`, because the failure being tested is exactly a process
  the harness's tree walk can no longer reach. One it has seen exit is not: by
  then the pid may belong to something else. Every helper and stand-in also ends
  on its own after five minutes.
- Liveness is `anti_flake.wait_until_gone`, which reads `/proc` and so does not
  mistake a zombie for a running process.
- A case never signals before its stand-in is ready for it: the parent-death
  cases wait until the launched pid has become `sleep`, and the stop-signal
  cases wait for the file the shell stand-in writes once its trap is set.
- The stdio helper keeps its own stdin open on a pipe it never writes to, which
  is the condition the unwind hangs under (AC2.2).
- Manual, once, not in the suite, with a real Chrome on Linux: both halves
  against the real pool, and the PID 1 path in a PID namespace. §1.7 quotes the
  results.
- The collection floor in `.github/workflows/tests-broad.yml` is re-read from
  `tests/test_ci_collection_floors.py` after the new cases exist.

## Implementation Plan

Each step is one small change with its own check.

1. **`scrape/parent_death.py`: `_wrap_command`.** Pure command construction.
   *Test:* AC8.2, AC8.3, AC8.4 (hermetic).
2. **`scrape/parent_death.py`: `_die_with_parent` and the script entry point
   `_main`.** *Test:* AC7.2, AC8.5, AC8.6 (hermetic), AC7.1 (Linux, real
   process).
3. **`_launch_chromium` spawns the wrapped command.**
   *Test:* AC5.2 (hermetic), then AC5.1 and AC8.1 (Linux) — AC5.1 is the
   reproduction and is red before this step.
4. **The worker ties itself to the server:** `_die_with_parent_from_env`, the
   call at the top of `nodriver_worker.main`, and the variable set in
   `fetch_html_via_nodriver`. *Test:* AC6.2, AC6.3, AC6.4 (hermetic), then AC6.1
   (Linux) — red before this step.
5. **`chromium_pool.close_browsers_on_termination` and
   `_close_browsers_and_die`.** *Test:* AC2.3, AC2.4, AC3.1–AC3.5 (hermetic).
6. **`server.main` serves inside it.** *Test:* AC1.1, AC1.2, AC2.1, AC2.2,
   AC4.1 — red before this step. Re-run `tests/test_server_transport.py`.
7. **Documents:** README, `.github/review/rules/scrape-browser.md`.
8. **Guards:** the collection floor, lint, the targeted suites on Windows and on
   Linux.
