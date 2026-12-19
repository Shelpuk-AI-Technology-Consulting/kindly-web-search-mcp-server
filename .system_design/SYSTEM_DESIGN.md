# System design — kindly-web-search-mcp-server

**Scope of this document today: the pooled-browser lifecycle, and how the project
is distributed.** It is deliberately partial. `.system_design/` already holds the test suite's design
(`TEST_SUITE.md`) and its plan; this file is the home for *production* design,
seeded with the one area that had none and needed it — the contract by which the
parent process, the Chromium pool and the nodriver worker share a long-lived
browser. Extend it as work reaches other areas; do not treat an absent section as
a statement that an area is simple.

---

## 1. Pooled browser lifecycle

### 1.1 The parties

Browser reuse (`KINDLY_NODRIVER_REUSE_BROWSER`, on unless explicitly disabled)
keeps Chromium alive between `get_content` calls instead of paying a cold start
per request. Four components share that browser, and each holds an obligation the
others depend on:

| Component | File | Obligation |
|---|---|---|
| Parent fetch | `scrape/universal_html.py` (`fetch_html_via_nodriver`) | Acquire a slot, spawn the worker, restart the slot on a failure that indicates a poisoned browser, release the slot exactly once |
| Pool | `scrape/chromium_pool.py` (`ChromiumPool`, `ChromiumSlot`) | Launch Chromium, hand out one slot at a time, probe liveness before reuse, terminate on request, close a browser left idle when configured, handing out a running browser before an empty slot while it is (§1.6), and close every browser when the process is told to stop (§1.7) |
| Worker | `scrape/nodriver_worker.py` (`_fetch_html`, reuse branch) | Connect to the slot's DevTools endpoint, obtain a page target, navigate, extract, and leave the browser as it found it |
| Chromium | — | Outlive its last tab, and refuse a tab with no window to put it in |

The worker runs in a **child process**; everything it knows about the slot
arrives as command-line arguments (`--remote-host`, `--remote-port`,
`--reuse-browser`, `--user-data-dir`). It never starts or stops the pooled
browser: `_cleanup(stop_browser=False)` is the reuse path's exit.

### 1.2 Obtaining a page target

`_ensure_reuse_page` (nested in `_fetch_html`) reuses the pooled browser's first
page target when there is one, and creates one otherwise. Both halves are live:

- **Reuse.** The ordinary first request in a session finds the tab Chromium
  opened at launch.
- **Create.** Every request after the first, because `_cleanup` closes the tab
  it navigated and that was the browser's only page target.

**Why creation goes through `browser.send`:** `nodriver.Browser` subclasses
`Connection`, and nodriver's own `Browser.get()` sends its `create_target` that
way. `Browser.connection` is *not* a usable seam — `Browser.__init__` assigns
`self.connection: Connection = None` and nothing in the package ever reassigns
it, so `browser.connection.send(...)` raises `AttributeError` on every call.
Verified by reading nodriver 0.50.3. **That is the only version it is verified
against.** `pyproject.toml` allows `>=0.50,<1`, and that `<1` bound protects
nothing here: it was assumed rather than tested, and a pre-1.0 library is free
to change this between 0.50.3 and 0.99. Any such release could reintroduce a
live `connection` attribute or change how `Browser.get()` sends, and nothing
would notice until a pooled fetch failed —
`tests/test_worker_pooled_target.py` doubles the browser, so it cannot see a
library change either. **Re-read `Browser.get()` when bumping nodriver.**

**Why `new_window=True`:** the create branch is reachable only when there are no
page targets, and Chromium closes a window when its last tab closes. A
`Target.createTarget` with `newWindow=false` then has no window to put the tab in
and is refused with `Failed to open new tab - no browser is open`. Asking for a
window costs nothing when one exists and is the only form that works when none
does, so it is unconditional rather than probed — a probe would add a CDP
round-trip and a second path to guard the one state the branch already knows it
is in.

**It constrains no binary — checked, because the protocol reference reads as if
it did.** The CDP docs mark `newWindow` "not supported by headless shell", and
the browser binary is operator-selected (`KINDLY_BROWSER_EXECUTABLE_PATH`,
`BROWSER_EXECUTABLE_PATH`, `CHROME_BIN`, `CHROME_PATH`), so a headless-shell
binary looked like a way to make every pooled request fail. It is not:
*unsupported* there means the windowing semantics are not honoured — the shell
has no windows and hands back a tab either way — **not** that the call errors.
Measured, see §1.3. `new_window=True` is accepted by every binary measured and is
the only value that works on full Chrome, so there is nothing to guard and no
fallback path to maintain.

`enable_begin_frame_control=True` is kept on the call because nodriver's own
`Browser.get()` sends it, and removing it changes nothing: measured, every
`newWindow` outcome is identical with and without it. The protocol reference
marks it headless-shell-only, so it has no consumer here; it stays only to keep
the call identical to the library's, and removing it would be safe.

### 1.3 Chromium behaviours this design rests on

None of these is in this repository's code, so none can be asserted with the
browser doubled. Measured on Chrome 153 under `--headless=new` on Windows
(2026-09-16) and reported on snap Chromium 152.0.7977.64 on Linux in issue #96:

1. Closing the last page target leaves the browser **process alive** and its
   DevTools HTTP endpoint answering.
2. `Target.createTarget` with `newWindow=false` and no window open is refused
   with `Failed to open new tab - no browser is open`.
3. `newWindow=true` is accepted in that state and leaves no window behind across
   repeated create-and-close cycles.
4. A window created this way has the **same viewport** as a tab created inside an
   existing window — outer 1920x1080, inner 1904x985, from the pool's
   `--window-size=1920,1080`, with no `width`/`height` passed to
   `Target.createTarget`. A negative result, recorded because making a dead
   branch live invites exactly this question: requests 2+ render as request 1 does.
5. **`chrome-headless-shell` accepts `newWindow=true`**, despite the protocol
   reference marking it unsupported there. Measured per binary, in the
   zero-page-target state, with and without `enable_begin_frame_control` (which
   changed no outcome):

   | Binary | `newWindow=true` | `newWindow=false` |
   |---|---|---|
   | `chrome-headless-shell` 145.0.7632.6 | accepted | accepted |
   | same, plus `--headless=new` | accepted | accepted |
   | Chrome 153.0.8010.36, `--headless=new` | accepted | **refused** |

   So `true` is accepted everywhere measured and is the only value that works on
   full Chrome. This is what retired the "the pooled path requires full Chrome"
   claim an earlier draft of §1.2 carried.

(1) is what makes the pool's health probe insufficient on its own: `ChromiumSlot.
ensure_started` probes `/json/version`, which answers for a browser with no
tabs, so a windowless slot is handed out as healthy. That is *correct* given (3)
— the worker can always make itself a window — but it is the reason the create
branch must work rather than being a rarely-taken fallback. Should a future
Chromium exit on last-tab-close instead, the probe sees `proc.returncode is not
None` and relaunches silently, and reuse again degrades to a cold start per
request with no error anywhere. A `chromium`-lane test asserting browser-pid
stability across two pooled fetches is the check that would catch it;
`TEST_SUITE.md` §9 carries that gap.

### 1.4 Failure handling, and what the string list really covers

The parent decides whether a worker failure poisoned the browser by matching a
fixed list of substrings against the exception's whole `__cause__`/`__context__`
chain (`_pool_error_requires_restart`). On a match it terminates the slot,
releases it, re-acquires and re-runs the worker exactly once.

**The worker's own wording is not load-bearing, and it is worth knowing why
not.** The worker is a *subprocess*: `_run_worker_command` turns any nonzero exit
into `RuntimeError(f"nodriver worker failed (exit={rc}): {stderr_tail}")`, and
`"nodriver worker failed"` is the first pattern in the list. So every worker-side
failure matches on the wrapper alone, whatever the worker said. The
message-specific patterns — `"failed to create pooled target"`, `"no browser is
open"`, `"failed to open new tab"` — are **defence in depth**, covering the same
strings arriving by some other route. Renaming a worker message therefore
degrades diagnosis, not recovery.

What *does* escape the list is a failure with **no message**. See the gap below.

**A killed worker is handled by type, not by message.** `_run_worker_command`
kills the whole process tree on a timeout and on a cancellation, and re-raises.
A killed worker never ran `_fetch_html`'s `_cleanup`, so the pooled browser still
holds the page it was navigating — the slot is dirty *by construction*, and no
message says so: `TimeoutError` carries an empty string, and `CancelledError`
derives from `BaseException` and never reaches the classifier at all.

So `fetch_html_via_nodriver` records the kill where it happens —
`_run_worker_noting_kills`, which wraps **both** worker runs, the first and the
restart path's retry — and its `finally` terminates the slot before releasing it.
`ChromiumSlot.terminate` clears `proc`, and `ensure_started` relaunches a slot
whose `proc` is `None`, so the next acquirer gets a clean browser. Three details
are load-bearing:

- **Terminate before release.** Released first, the queue can hand the dirty
  browser to a waiting caller before the terminate lands.
- **The terminate is suppressed.** It runs in a `finally`, where a raise would
  replace the timeout the caller needs to see; the release still happens, because
  a dropped slot is one the pool never gets back.
- **The request is not retried.** The budget that expired is the caller's.
  Re-running the worker under a fresh `total_timeout_seconds` would turn one hung
  fetch into two. Recovery here is for the *next* request, which is all it needs
  to be — so the timeout is deliberately **not** added to
  `_pool_error_requires_restart`, whose match implies a retry.

The recovery is invisible in the result, so it emits `pool.slot_recycled`. That
is the only signal an operator has; a silent relaunch reads as slowness, which is
how the issue-#96 defect survived.

### 1.5 What reuse deliberately does not isolate

`.github/review/rules/scrape-browser.md` already states that a reused browser
carries state. Precisely: closing the tab discards **that document** and its
timers and in-flight requests; cookies, storage and service-worker registrations
live in the slot's profile directory and survive every request the slot serves,
until the slot's browser is terminated (§1.4, §1.6). With the idle close on,
sequential traffic is served by one browser (§1.6), whose timer every release
re-arms, so a profile in steady use is never closed for being idle: its state
reaches every request until the worker fails, traffic pauses for longer than the
timeout, or the process restarts.
A new window is not a new profile. `Target.createBrowserContext` is the lever if
per-request isolation is ever wanted, and nothing uses it today.

### 1.6 Closing an idle browser

`KINDLY_NODRIVER_BROWSER_IDLE_TIMEOUT_SECONDS` bounds how long a released slot
keeps its browser. It is off unless set: the pool exists to avoid cold starts,
and only the operator knows when a browser's memory is worth more than the next
request's latency.

`ChromiumPool.release` arms an asyncio timer on the slot and `acquire` disarms
it. When it fires, `_close_idle` detaches the browser and its profile directory
from the slot and terminates them in a background task. The slot stays in the
queue with `proc` set to `None`, and `ensure_started` relaunches it on its next
acquire, exactly as after §1.4's recycle. These details are load-bearing:

- **Disarm as soon as `acquire` has the slot.** From that point a request holds
  it, so the disarm comes before anything else `acquire` awaits. Placed after
  the health probe, it would leave the timer free to fire during the probe's
  await and close the browser the request is about to use.
- **Detach, then terminate.** Awaiting `slot.terminate()` from the timer would
  keep `slot.proc` pointing at the browser until it has exited — after a
  SIGTERM, a grace period and, failing that, a SIGKILL. An acquire in that
  window would probe it, might find it still answering, and be handed a browser
  that is about to die. Detached first, any acquire finds no browser and
  launches a fresh one in a fresh profile directory. The old browser holds its
  DevTools port until it exits, so with a `KINDLY_NODRIVER_PORT_RANGE` no wider
  than the pool, an acquire landing in that window can fail to pick a port; it
  then returns `None`, as for any other failed launch.
- **The detached browser stays reachable from both teardown paths.** It is no
  longer in `slots`, so `ChromiumPool.retiring` holds it until its terminate
  completes, and `shutdown` and `shutdown_sync` walk it too. A terminate that
  was *cancelled* stays there: asyncio's runner cancels every pending task when
  the event loop shuts down, before `atexit` runs `shutdown_sync`, and dropping
  it would leave that browser to nobody.
- **A browser that exited on its own is not an idle one.** The timer is not
  armed for it, and a timer that finds one leaves it for `ensure_started` to
  relaunch as it would without this setting, so the next request is not told a
  crash was an idle close.
- **With the idle close on, a running browser is handed out before an empty
  slot, the most recently released first** (`_WarmFirstQueue`). A timer per
  slot only trims a pool whose spare slots go untouched. First in, first out
  rotates through every slot, so each sits idle for the pool size times the
  gap between requests. Reproduced once with the doubles from
  `tests/test_chromium_pool_idle_close.py` (a pool of 2, a 0.3 s timeout and
  one request every 0.2 s): every request paid a cold start. The tests there
  pin the order, not that timing. And the slot at
  the head, released longest ago, is the first to be closed, so it is handed
  out while a warm browser waits behind it. Plain last in, first out fixes
  both but fails the restart path (`fetch_html_via_nodriver` terminates a
  stale slot, releases it and acquires again at once): it would hand back the
  slot just emptied and cold-start it while a warm browser waited. So an empty
  slot, or one whose browser has exited, is passed over while any running
  browser is queued; among empty slots the oldest goes first, so a fresh pool
  still starts at slot 0. Waiting requests are unaffected: `asyncio.Queue`
  wakes the requests that had to wait in arrival order, whatever `_get`
  returns, exactly as under first in, first out.

  **With the idle close off, the order stays first in, first out.** Nothing
  closes a queued browser then, so the order only decides which warm browser
  serves a request; changing it would alter every pool of more than one slot,
  including those that never set the timeout. The cost of warm-first, which
  only operators who set the timeout take on, is §1.5's state concentrating:
  under sequential traffic one profile serves every request.

A timer per release rather than a periodic sweep, because a sweep would wake the
event loop for as long as the server runs, mostly to find nothing, and would need
its own start and stop around the pool. A `call_later` handle costs nothing until
it fires, and a cancelled one never does.

The idle close makes a cold start inside `acquire` routine, which is what
exposes a cancellation there. A caller's deadline can land while `acquire` is
probing or launching the slot's browser; the caller never received the slot, so
its own `finally` cannot return it, and a pool of one would be wedged for the
rest of the process. So when `ensure_started` raises anything, `acquire` hands
whatever the slot holds to the same background terminate and puts the slot back
on the queue, and awaits nothing in between: an await there would be one more
place for the cancellation to land, which is how a failed launch whose terminate
was interrupted used to lose the slot too. An interrupted probe costs the warm
browser, because nothing can tell whether it would have passed.

The close is invisible until the next request pays for it, so that request's
diagnostics carry `pool.slot_idle_closed`. It is reported there and not when the
timer fires, because the request that released the slot has finished by then,
and its diagnostics with it.

### 1.7 Ending: no browser outlives the process that started it

**The defect this section exists for.** Found on a fleet of Linux VMs: 196
headless Chromium browsers started by this server and still running with parent
PID 1, the oldest 44 days old. On one VM they filled 24 GB of swap and froze it.

Every one of them had lost its parent without being closed. Chromium is started
with `start_new_session` so that one `killpg` reaches its renderers
(`_terminate_process`), and the same choice means nothing that ends the server
reaches the browser: not a terminal hangup, not a signal sent to the server's
process group. The only cleanup was `atexit`, and Python does not run exit
handlers "when the program is killed by a signal not handled by Python" (the
`atexit` documentation). Measured on the real stdio server: `SIGTERM` ended it
at once and the exit handler never ran.

Three ways a launching process ends, and what closes its browser in each:

| The launching process... | What closes the browser | Where |
|---|---|---|
| returns normally (stdin closed, serving finished) | `atexit` runs `ChromiumPool.shutdown_sync`, as before | everywhere |
| receives `SIGTERM`, `SIGHUP` or `SIGINT` | a signal handler runs `shutdown_sync`, then the process dies of that signal | POSIX |
| is killed outright (`SIGKILL`, the OOM killer, a crash) | the kernel sends the browser `SIGKILL`, and the worker too — on macOS, a watcher does | Linux; macOS |

#### Told to stop: `SIGTERM`, `SIGHUP`, `SIGINT`

`server.main` serves inside `chromium_pool.close_browsers_on_termination()`. While
it is in force the three signals run `_close_browsers_and_die`, which does its
work synchronously and **never returns**:

1. ignores the three signals, so a second one cannot re-enter a half-finished
   shutdown;
2. runs `shutdown_sync` on the pool, if one was ever created. That reaches
   every slot and every browser still being retired (§1.6);
3. restores the signal's default action and raises it again with
   `signal.raise_signal`, so the process dies *of the signal* and its parent
   sees the true cause. `raise_signal` and not `os.kill(os.getpid(), ...)`: it
   is delivered to this thread before it returns, so step 4 cannot win a race;
4. calls `os._exit(128 + signal)`. Reached only by PID 1 of a container, where
   the kernel ignores a signal whose action is the default one.

Steps 3 and 4 sit in a `finally`, so a shutdown that raised still ends the
process. The handler writes nothing: no log line, no diagnostics, nothing on
stdout, which in stdio mode is the protocol stream.

**How long it takes.** `terminate_sync` sends the browser `SIGTERM`, waits
0.2 s and sends `SIGKILL`, one browser after another. The pool holds at most 10
slots, so the bound is about 2 s plus 0.2 s per browser being retired, and
0.2 s for the default pool of one.

**Why the handler does not ask the event loop to unwind**, which is what
`sys.exit()` in a handler or the default `KeyboardInterrupt` would do, and what
`atexit` would then finish. Measured against the real stdio server with its
stdin held open, as an MCP client holds it (mcp 1.30.0, anyio 4.16.0, CPython
3.13.7, Linux):

| Signal and handling | Result |
|---|---|
| `SIGTERM`, default action | dead at once, `atexit` not run: the leak |
| `SIGINT`, Python's default handler | still running after 8 s; a second `SIGINT` changes nothing |
| `SIGTERM`, handler raising `SystemExit` | still running after 8 s; a second one aborts the interpreter (`SIGABRT`) |

The stdio transport reads stdin in a worker thread (`anyio.wrap_file`, so
`to_thread.run_sync`), and such a read cannot be cancelled. Unwinding cancels
every task and then waits for that thread, which waits for a line the client is
not going to send. So an orderly unwind is not available on the transport most
users run, and a stop that hangs ends in the `SIGKILL` this section is about.
`loop.add_signal_handler` has the same problem and needs the loop, which FastMCP
and uvicorn create internally.

**Why `SIGINT` is included**, although Python handles it: the second row. The
asyncio runner replaces the `SIGINT` handler only when it is still Python's
default one, so ours stays in force under `anyio.run`.

**Only a default disposition is replaced**: `SIG_DFL`, or for `SIGINT` Python's
own `signal.default_int_handler`. A signal that is ignored when the server
starts stays ignored: `nohup`, or a shell that started the server in the
background, asked for that. A handler somebody else installed is left alone.

**uvicorn (the HTTP transports) goes first, then this.** While it serves,
uvicorn replaces the `SIGINT` and `SIGTERM` handlers with its own, waits for
open connections to finish, puts the previous handlers back and raises the
captured signal again (`Server.capture_signals`, read in uvicorn 0.55.0). The
previous handler is now ours, so the pool is closed after uvicorn's graceful
shutdown. Before this change the re-raise met the default action and the pooled
browser leaked. uvicorn does not capture `SIGHUP`; ours handles it directly.

**`atexit` never runs on this path**, because the process dies of a signal or in
`os._exit`, so nothing is shut down twice. `shutdown_sync` is idempotent in any
case: a slot it has emptied is skipped.

**The handlers are removed when serving returns**, so a caller that runs
`server.main` in its own process — the tests do — is left as it was. They are
not installed off the main thread, where `signal.signal` raises, nor on Windows,
where a stop request is `TerminateProcess` and reaches no handler. Ctrl-C there
keeps the `KeyboardInterrupt` path it had.

**Two visible changes in how the server ends**, both deliberate:

- Over HTTP, Ctrl-C used to end the server with exit status 0, because uvicorn
  swallowed the `KeyboardInterrupt` its re-raise produced. It now ends of
  `SIGINT`, as it already did of `SIGTERM`.
- As PID 1 of a container (the published image's `ENTRYPOINT`), `docker stop`
  over HTTP used to exit 0: uvicorn's re-raise was ignored, serving returned and
  `atexit` closed the pool. It now exits 143. Over stdio the same container used
  to ignore `SIGTERM` altogether until Docker killed it, and now stops at once.
  Measured as PID 1 of a PID namespace (`unshare --pid --fork`, `SIGTERM` sent
  from outside it), not in the published image: exit status 143 after 0.22 s on
  stdio and 0.37 s on HTTP, the browser asked to close, its directory removed.

**Measured with a real browser**: the real `server.main` on stdio with stdin
held open, the real pool, Chrome for Testing 147, once with `--no-sandbox` (the
default) and once with the sandbox on. For each of the three signals the server
was dead of that signal in 0.22 s, none of the browser's 10 to 12 processes was
left, and the profile directory was gone.

#### Killed: the kernel closes the browser (Linux, macOS)

Nothing in a process runs when it is killed with `SIGKILL`, so this half is the
kernel's: `prctl(PR_SET_PDEATHSIG, SIGKILL)` asks for a signal when the parent
dies. The setting is cleared in the child of a `fork`, so it cannot be inherited
from the server; each process has to make the call itself, after it exists.
`scrape/parent_death.py` holds both ways of doing that.

**A browser is started through a wrapper.** `nodriver_worker._launch_chromium`
— every browser, pooled (launched by the server) and one-shot (launched by the
worker) — spawns

```
python -P -S parent_death.py <pid of the launching process> <browser> <args...>
```

The wrapper makes the call, exits if its parent is no longer the expected one,
restores the two signal dispositions Python changed at start-up, and `exec`s the
browser. The process keeps its pid and its session, so everything that addresses
a browser by `killpg(proc.pid)` is unaffected. The wrapper writes nothing: its
argv can carry a proxy's credentials.

**The worker makes the call itself**, as the first statement of
`nodriver_worker.main`. `fetch_html_via_nodriver` names the server's pid in the
worker's environment (`KINDLY_NODRIVER_PARENT_PID`), and a worker started by
hand, with no such variable or with something other than a pid in it, is left
alone. The worker is included because the
server is its only watchdog: the timeout that bounds a worker is enforced by its
parent, and a worker whose server is gone answers to nobody. It also closes the
chain: the server dies, the worker is killed, the worker's browser is killed.

**Why the worker is not started through the wrapper too.**
`_run_worker_command` documents that it executes the command it is handed
exactly as given and builds none of its own, and `scrape-browser.md` holds it to
that. The worker is our own Python and can make the call with no wrapper, no
second interpreter start per fetch and no change to that contract.

Two other processes are spawned and deliberately left out: the browser's
`--version` probe (`_detect_chrome_version`) and the pipe probe
(`_run_pipe_probe`). Both are short-lived and bounded by their own timeouts.

The facts this rests on, from `PR_SET_PDEATHSIG(2const)` unless stated:

- **The "parent" is the thread that created the process, not the process.** Both
  spawns run on the event loop's thread, which is the main thread in the server
  (`anyio.run`, `uvicorn.run`) and in the worker (`asyncio.run`), and asyncio
  calls `subprocess.Popen` synchronously on that thread
  (`_UnixSubprocessTransport._start`). The main thread ends when the process
  does. **Do not move a launch into an executor thread**: the browser would be
  killed when that thread ended. A caller that runs the whole server on a thread
  of its own gets the same thing at the right moment: its browsers are killed
  when that thread, and so the serving, ends.
- **It survives `execve`, except into a set-user-ID, set-group-ID or
  capability-bearing binary, and it is cleared when the process changes its
  effective or filesystem uid or gid.** The browser binary is none of these and
  does none of these. Chromium's setuid sandbox helper is executed for its
  *child* processes, not for the browser process that holds the setting.
- **The race.** If the parent died before `prctl` ran, no signal is ever sent.
  The child is told the launching pid and exits when `getppid()` differs. The
  check comes *after* the call: the other way round, a parent dying between the
  two is missed by both.
- **Killing only the browser process is enough.** Measured on Linux with Chrome
  for Testing 147 and Google Chrome 147, with the sandbox on and with
  `--no-sandbox`: `SIGKILL` to the browser process alone, and every one of its
  10 to 16 processes was gone within half a second. The same held end to end:
  the real server killed with `SIGKILL`, its pooled browser gone within half a
  second.
- **A launcher script is fine as long as it `exec`s the browser.** Google
  Chrome's does (measured, above). Debian's `/usr/bin/chromium`, which the
  published image runs, ends in `exec $LIBDIR/$APPNAME ...` (read in the
  package source; not measured in the image).

**Why a wrapper and not `preexec_fn`.** The `subprocess` documentation: "The
*preexec_fn* parameter is NOT SAFE to use in the presence of threads in your
application. The child process could deadlock before exec is called." The
server always has other threads (the stdin reader above, for one). A deadlocked
child there is a copy of the server that never becomes a browser, with the event
loop blocked in `Popen` waiting for it. The wrapper runs no Python between
`fork` and `exec` in the server. It costs one interpreter start per browser
launch: measured 13 ms median, the same as a bare `python -S -c 0` on that
machine, against a browser cold start of hundreds.

**Why `python -P -S <path>`.** `-P` keeps `scrape/` off `sys.path`: a script's
own directory goes first otherwise, and `scrape/types.py` would shadow the
standard library's `types`. `-S` skips `site`, which the wrapper does not need
and which doubles its start-up (25 ms against 13). Not `-I`, which would also
ignore `PYTHONHOME`
and so fail in an install that needs it, where the worker, started without that
flag, works. By path and not with `-m`, because the pool launches from the
server process, which may be running from a source tree the child cannot import.

**Why `SIGKILL`.** The process that would have escalated from `SIGTERM` is the
one that died.

**Setting it is best effort; failing to must not cost the browser.** A sandbox
that forbids `prctl`, or a Python built without `ctypes`, leaves the process
unprotected, which is how every process ran before, and it still fetches pages.
So the call's result is not checked and an exception from it is suppressed.
`ctypes` is imported only on Linux and only at that call.

**A missing executable still fails as before.** The wrapper would start even
with nothing to `exec`, turning "no such file" into a browser that exited early
with no name in the error. `_wrap_command` raises what the unwrapped spawn would
have: `FileNotFoundError` for a path that does not exist, `PermissionError` for
one that exists and is not executable. One case does read differently: a file
that is executable but cannot be run (wrong architecture) now shows as "Chromium
exited early", where the spawn used to raise.

**An install with no file on disk launches unwrapped.** The wrapper is run by
path, and a package imported from a zip has none. `_wrap_command` then returns
the command as it is: unprotected, and working.

**On macOS the kernel's job is done by a watcher.** macOS has no parent-death signal, so on darwin the wrapper — the same `python -P -S` script, run by path, stdlib-only — forks a watcher before it `exec`s the browser, and the process keeps its pid, its session and its process group, so `killpg(proc.pid)` and every pid-addressing caller are unaffected. The watcher registers `EVFILT_PROC`/`NOTE_EXIT` filters on two pids of one kqueue: the launcher's, whose death pulls the trigger, and the browser's own, whose exit by any path — a graceful close, a finished fetch, a crash — ends the watcher, so no later launcher death finds it ready to fire at a dead-and-maybe-reused group. It arms before it checks anything, because kqueue reports nothing for a death that happened before it; it probes each pid once after arming, the counterpart of the parent check after `prctl`, which is what catches a death inside the arming window that no event will ever report; and from then on it trusts the event, never re-checking the launcher's pid, where a reused pid would succeed and suppress a warranted kill. The kill is `SIGKILL` to the browser's process group: the finding above, that killing the browser process alone suffices, was measured on Linux and is not relied on here — the group reaches the helpers whatever their own exit behaviour.

Where the kernel refuses the filter, the watcher degrades to probing `os.kill(pid, 0)` every 50 ms — the protection stays, only the wake-up latency grows — and that fallback is also what frees the watcher from the macOS version: no release check is made against OS versions. The fork runs in the wrapper, a fresh single-threaded interpreter, and nowhere else, which is the same discipline that rejected `preexec_fn` above.

The worker is tied to the server the same way, without a wrapper: with `KINDLY_NODRIVER_PARENT_PID` set, `nodriver_worker.main` spawns one watcher subprocess — a fresh interpreter, not a fork of its threaded self — watching the server's pid and killing the worker's pid alone, never a group, because the worker shares the server's process group; the browser's watcher, seeing the worker die, closes the browser. Server → worker → browser, as on Linux, each hop aimed at exactly one pid.

Measured on Darwin 25: killing a launcher with `SIGKILL` reaped the browser in 8–15 ms in the live-probe cases, the kernel-event cases stable at the same outcome (`tests/test_parent_death.py` holds the repeatable cases); the server → worker → browser chain case completes in 0.48–0.51 s of wall — spawn-heavy test-harness time, not the reap metric. The reap metric itself, measured end to end with real Chrome and the real pool against the real `server.main`, in both sandbox modes, three runs each: 0.0703–0.0769 s from `SIGKILL` to the last browser process gone — worst case inside the 0.5 s bound by ~6.5×. Two limits are stated rather than claimed away: the arming window between a spawn and its watcher's registration is bounded by the probes, not closed; and the guard leaves a check-then-act residual — the protected process exiting between the guard's observation and the `killpg`, with the group id reused inside that window — which is wider than Linux's, where the kernel delivers the signal to the process itself. As on Linux, a hard kill still leaves the profile directory behind. The full design, its alternatives and its measurements are in `.system_design/steps/no_orphaned_browsers_parent_death_darwin.md`.

#### Known limits

- **Windows: a hard kill still leaves the browser running.** A stop request there is `TerminateProcess`, which nothing can catch. macOS's half of this limit is gone: the graceful half covers it by construction, and the kernel-mechanism gap is closed there by the watcher (see the darwin step document).
- **A browser whose launcher does not `exec` it directly, or passes through a
  set-id or capability-bearing binary, is not protected against a hard kill.**
  snap-packaged Chromium is the known case: `snap run` executes `snap-confine`,
  which carries file capabilities (seen on Ubuntu 22.04) or the setuid bit, and
  the kernel clears the setting there. Not measured end to end; it follows from
  the rule above.
- **A hard kill leaves the profile directory behind**, because the process that
  would have removed it is gone.
- **Over HTTP, a stop waits for uvicorn first, without limit.** uvicorn owns
  `SIGINT` and `SIGTERM` while it serves and waits for open connections; a
  client holding a stream open holds the stop. A second `SIGINT` forces uvicorn
  out; `SIGTERM` has no such escape. That is how the HTTP transports already
  behaved. If a supervisor then sends `SIGKILL`, the kernel half covers Linux and the watcher covers macOS. `timeout_graceful_shutdown` would bound it; it is not set, because it changes HTTP shutdown for every user.
- **A one-shot fetch in flight when the server is told to stop is not closed by the handler.** On Linux the kernel kills that worker and its browser the moment the server dies. On macOS the watcher chain does the same: the worker's own watcher kills the worker at the server's death, and the browser's watcher, seeing the worker die, closes the browser. On both, the profile directory the server made for that fetch (`kindly-nodriver-*`) stays, because the `finally` that removes it never runs.
- **Narrow windows the handler cannot see**: a browser whose process exists but
  is not yet recorded on its slot, and a signal that arrives after serving has
  returned but before `atexit` has run. Linux is covered by the kernel in both.
- **Under load the profile directory can survive a graceful stop.** It is
  removed 0.2 s after the browser is told to close, with removal errors ignored,
  while the browser's children may still be writing. No process is left.
- **Browsers orphaned before this change are not cleaned up.** A sweep at
  startup would have to tell an orphan from the browser of another server
  running under the same user.

#### Rejected

- **A sweep of old orphans at startup, and turning the idle close on by
  default.** Both treat the symptom, and the second changes latency for every
  user (§1.6).
- **A watchdog process holding a pipe from the parent**, killing the browser's group when the pipe closes. Portable to macOS, at the price of one more long-lived process per browser. Not chosen; it is the way to lift the macOS limit if that is ever wanted. The macOS limit has since been lifted without it, by a kqueue watcher (see `.system_design/steps/no_orphaned_browsers_parent_death_darwin.md`).
- **A registry of live workers for the handler to signal.** It would let a graceful stop end a one-shot fetch in flight. On macOS it cannot reach that worker's browser, which leads its own session and cannot be enumerated without `/proc`, so killing the worker there would orphan the browser the worker would otherwise have closed itself. On darwin the browser-watcher chain has since removed that orphan (see `.system_design/steps/no_orphaned_browsers_parent_death_darwin.md`).

---

## 2. Distribution: the published container image

### 2.1 What the repository actually ships

The project publishes **two** artifacts from one source tree, and they version
independently:

| Artifact | Where it comes from | How a user pins it |
|---|---|---|
| Python package | `pyproject.toml` `version`, installed via `uvx` / pip | the version string |
| Container image | `.github/workflows/docker-publish.yml` → `ghcr.io/<owner>/<repo>` | the image **digest** |

They are tied together deliberately but loosely: the image carries a
`:<package version>` tag read from `pyproject.toml` at build time, so a reader can
tell which package version an image contains. The tie is a *label*, not a
guarantee of immutability — see §2.3.

### 2.2 Why the image is built for two architectures

`README.md` documents `docker run` as a supported way to run the server, so the
image has to work on the machines readers actually have. Publishing only
`linux/amd64` does not degrade on ARM, it **fails**: Docker refuses to pull an
image with no entry for the host architecture. Forcing it with
`--platform linux/amd64` runs the headless Chromium this image exists to carry
under emulation, which is the one thing the image must do well.

`linux/amd64` and `linux/arm64` cover servers, PCs, Apple Silicon Macs and ARM
cloud instances. The list is short on purpose: each platform is another emulated
build leg, and an architecture only works where both the base image and Debian's
`chromium` exist for it.

**One emulated job rather than one native job per architecture.** Free
`ubuntu-24.04-arm` runners exist, so the faster shape is available — but it costs
three jobs, digests passed between them, a second runner label in the recorded
ceilings, and a pull-request path with more than one cache scope. Measured cost of
the simple shape: **5m26s** for both architectures on a cold cache. That is the
number to revisit the trade against, not an estimate.

### 2.3 The tag contract, and the one surprise in it

- `:latest` and `:<package version>` both track the newest build of the default
  branch. **They move.** `:0.1.9` names *the newest build carrying package version
  0.1.9*, not one artifact.
- `:sha-<short>` and the `@sha256:` digest are immutable. The digest is what
  README tells readers to pin, and it is stronger than pinning a base image would
  be: it pins the whole image rather than only its base.
- The `v*` tag trigger and the `type=semver` patterns exist and **have never
  fired** — the repository has no tags and no releases. They are kept because a
  release process is the intended direction.

**Why the base image and `chromium` are deliberately unpinned.** Chromium is this
image's attack surface and it fetches arbitrary URLs on a user's behalf. A pinned
base digest makes every security update wait for somebody to notice and bump it;
`workflow_dispatch` with `no-cache:` refreshes it on demand instead. The digest
above is what gives a user reproducibility, so nothing is lost. This is an
explicit exception to `.github/review/rules/packaging.md`'s "pin what the image
installs", recorded in that file so the next reader cannot mistake it for an
oversight.

### 2.4 Reachability is not controlled by anything in this repository

GitHub creates a new container package as **private** even under a public
repository: a package inherits the repository's permissions but not its
visibility, and there is no API for it. So the first successful publish leaves an
image nobody can pull until a maintainer changes the setting by hand. This is the
only thing the repository produces whose reachability no file here controls —
which is why README documents the `denied` / `unauthorized` symptom rather than
assuming the pull works.

### 2.5 How this is kept honest

The publishing workflow gates no merge (it is one of exactly two jobs outside
`ci-required`), so its correctness cannot rely on a red check stopping a bad
change. It relies instead on offline guards in
`.github/review/tests/test_review_scripts.py` — L2 contract tests in
`TEST_SUITE.md`'s sense, pairing the workflow against itself, against `README.md`
and against the `Dockerfile`. `.github/review/rules/ci.md` § `docker-publish.yml`
names them and says what each defends.
