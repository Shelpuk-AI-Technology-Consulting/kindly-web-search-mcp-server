# Rule: universal retrieval and the browser (`scrape/`)

The fallback path for every URL no site-specific handler claims: HTTP fetch, HTML
extraction and sanitising, and a headless-Chromium loader driven through
`nodriver`. `nodriver_worker.py` (~1,280 lines) is the largest file in the
repository; `universal_html.py` (~900) was the second until the parent-side
process management moved out of it into `worker_runner.py` (~690).

**This is the only part of this server that starts a subprocess and hands it a
command line.** That is a different risk class from parsing a JSON API, and it is
why this rule is separate from `content-resolvers`.

That risk now has a deliberate shape, and a change that blurs it is a finding.
`universal_html.py` decides *what* to run and builds the command; `worker_runner.py`
runs it and owns everything about the child — spawn, streams, heartbeat,
termination. The loader imports neither `asyncio` nor `subprocess`, and neither
module exposes a public callable taking a caller-supplied command. The split is
not stylistic: the gating coverage configuration exempts files rather than
regions, so process code drifting back into the loader either un-gates the
hermetically tested Markdown path or gates code that has no hermetic seam.

## Launch arguments are a credential surface

`_resolve_chrome_proxy` reads `KINDLY_CHROME_PROXY`, and a proxy URL routinely
carries `user:pass@`. Those values become **process command-line arguments**,
which are visible to any other process on the machine and land in any log that
echoes the launch.

- `nodriver_worker.py` imports `redact_url_credentials` from
  `utils/diagnostics` *"so the redaction keeps one definition of what a
  credential looks like"*. A change that formats a launch argument into a log,
  a diagnostics payload or an error message **without** passing it through that
  helper is a **critical** finding.
- `tests/test_worker_launch_args_redaction.py` is the guard. A change to how
  arguments are built or reported, with no movement there, is a finding.
- A second definition of "what a credential looks like" anywhere in this package
  is itself the defect — the single definition is the point.

## The sandbox

`_resolve_sandbox_enabled` reads `KINDLY_NODRIVER_SANDBOX`, and `.env.example`
ships it as `0`. `tests/test_nodriver_worker_launch_resolvers.py` covers it.

- **Running Chromium with `--no-sandbox` on untrusted pages is a real exposure**,
  and this server's whole job is loading pages chosen by a search engine. The
  default is what it is for container and CI compatibility; that is a documented
  trade-off, not something to silently widen.
- A change that removes the ability to turn the sandbox **on**, or that ignores
  the variable on some path, is a critical finding.
- A change that adds a new Chromium flag needs a stated reason. Flags that
  disable isolation, web security, certificate checks or CORS are the ones to
  challenge; `_base_browser_args` is where they live.

## Process and port lifecycle

`ChromiumPool` / `ChromiumSlot` keep browsers warm
(`KINDLY_NODRIVER_REUSE_BROWSER=1`, `KINDLY_NODRIVER_BROWSER_POOL_SIZE=1`).

- **Every acquire must have a matching release on every path, including the
  exception path.** A leaked slot with a pool size of 1 wedges the server for
  every subsequent request until `KINDLY_NODRIVER_ACQUIRE_TIMEOUT_SECONDS`
  expires — and then for the next one too. That includes a cancellation while
  `acquire` is probing or launching the slot's browser: the caller never
  received the slot, so its `finally` cannot return it. `acquire` puts it back
  itself, and awaits nothing on that path, because an await there is somewhere
  for the cancellation to land.
- Both `terminate`/`terminate_sync` and `shutdown`/`shutdown_sync` exist because
  teardown happens from both async and interpreter-exit contexts. A new teardown
  path that only handles one leaves orphaned Chromium processes on the user's
  machine. Check `_register_shutdown` still covers the change.
- **A browser must not outlive the process that launched it**
  (`.system_design/SYSTEM_DESIGN.md` §1.7; 196 orphans were found in
  production). Four things hold that, and a change that loosens one is a
  critical finding:
  - `chromium_pool.close_browsers_on_termination` handles `SIGTERM`, `SIGHUP`
    and `SIGINT` while `server.main` serves. Its handler closes the pool
    synchronously and never returns. Replacing that with `sys.exit()` or a
    cancellation hangs the stdio server, whose stdin reader cannot be
    cancelled; that was measured, not assumed.
  - On Linux a browser and a worker each ask the kernel for `SIGKILL` when
    their parent dies (`scrape/parent_death.py`). A browser is started through
    that file as a wrapper, by `_launch_chromium`, for both browser paths. The
    worker makes the call itself, first thing in `nodriver_worker.main`, with
    the server's pid handed to it in `KINDLY_NODRIVER_PARENT_PID`; that is why
    `_run_worker_command` still executes its command exactly as given. A new
    spawn of a browser or a worker that bypasses this is an orphan waiting for
    a `SIGKILL`.
  - On macOS the wrapper does the same job without the kernel's signal: a browser on macOS is spawned through the wrapper (`scrape/parent_death.py` forks a kqueue watcher against its launcher and kills the browser's group), and the wrapper's argv reaches no log. The worker spawns a watcher subprocess of its own when `KINDLY_NODRIVER_PARENT_PID` is set, aimed at its pid alone. A new spawn of a browser or a worker that bypasses this is an orphan waiting for a `SIGKILL`.
  - The kernel ties the parent-death signal to the spawning **thread**. Both
    spawns run on the event loop's thread, which is the main thread. Moving
    either into an executor thread kills the browser when that thread ends.
  - The wrapper carries the browser's whole command line, proxy credentials
    included, and writes none of it anywhere. It also `exec`s whatever it is
    given, which is why everything in `parent_death.py` is module-private.
  `tests/test_parent_death.py` and `tests/test_browser_shutdown_signals.py` kill and signal real processes to hold these; a change here with no movement there is a finding. On Windows a hard kill still leaves the browser running, as does one of a snap-packaged Chromium on Linux: documented limits, not regressions.
- **The idle close (`KINDLY_NODRIVER_BROWSER_IDLE_TIMEOUT_SECONDS`) detaches a
  browser before terminating it, and `acquire` disarms the timer as soon as it
  has the slot.** Either reordered hands a request a browser that is being
  closed. `.system_design/SYSTEM_DESIGN.md` §1.6 gives the reasoning, and
  `tests/test_chromium_pool_idle_close.py` pins both orders. With the idle
  close on, the free-slot queue hands out a running browser before an empty
  slot, most recently released first. A plain FIFO queue there turns idle
  closes into a cold start per request once the pool holds more than one slot,
  and a plain LIFO queue cold-starts the restart path's re-acquire while a
  running browser waits. With it off the queue stays FIFO, so pools that never
  set the timeout behave as before.
- `_pick_port` / `_pick_free_port` / `KINDLY_NODRIVER_PORT_RANGE`: a change that
  reintroduces a check-then-bind race between choosing a port and starting the
  browser produces a failure that only appears under concurrency.
- **A reused browser carries state.** Cookies, storage and service workers
  survive between requests to different sites when reuse is on. A change that
  starts storing more per-page state should say what stops site A's state
  reaching site B. With the idle close on, sequential traffic is served
  by one browser, so that state concentrates in one profile
  (`.system_design/SYSTEM_DESIGN.md` §1.5).

## Retries must not amplify

`KINDLY_NODRIVER_RETRY_ATTEMPTS`, `KINDLY_NODRIVER_RETRY_BACKOFF_SECONDS` and
`KINDLY_NODRIVER_SNAP_BACKOFF_MULTIPLIER` bound startup retries, and
`_is_retryable_browser_connect_error` decides what is worth retrying.

- Widening that predicate to retry a non-transient failure turns one failed
  request into N browser launches. Check a new error class is genuinely
  transient.
- Every retry loop must respect the caller's budget. The tool-level ceiling is
  `KINDLY_TOOL_TOTAL_TIMEOUT_SECONDS`; a retry loop that can outlive it produces
  a hang the caller cannot distinguish from a slow page.
- `KINDLY_HTML_TOTAL_TIMEOUT_SECONDS` bounds the load itself. A new await with no
  timeout inside that path is a finding.

## Environment mutation is global

`_ensure_no_proxy_localhost` and `_split_no_proxy_value` **modify the process
environment** so that loopback traffic bypasses a configured proxy.

- Mutating `os.environ` affects every other library in the process, including
  `httpx` in the search providers. A change that adds another such mutation needs
  to say what else it affects; a change that removes this one re-introduces the
  bug where the pool's own DevTools connection is sent through the user's proxy.
- Same for `KINDLY_CHROME_PROXY_BYPASS`: it and `NO_PROXY` must not disagree, or
  the browser and the HTTP client take different routes for the same host.

## Monkey-patching `nodriver`

`_patch_nodriver_network_encoding`, `_clear_nodriver_modules`,
`_is_nodriver_network_path`, `_inject_encoding_cookie` and
`_is_non_utf8_syntax_error` exist to work around a non-UTF-8 source file inside
the installed `nodriver` package.

**This is a deliberate, load-bearing workaround, not accidental complexity.** It
is fragile by nature: it is pinned to the shape of a third-party file. Judge a
change to it on whether it still fails *safely* when the upstream file changes —
the patch not applying should degrade to the original error, never to a silent
wrong result. Do not propose deleting it without evidence the upstream defect is
gone.

## Extraction and sanitising

`extract.py`, `sanitize.py` and `universal_html.py` turn arbitrary HTML into
Markdown.

- **The output goes straight into a model's context.** Sanitising is not only an
  XSS concern here; it is what keeps script content, hidden text and markup
  artefacts out of a prompt.
- `KINDLY_MARKDOWN_SUFFIX_HOSTS` and `KINDLY_MARKDOWN_ACCEPT_PROBE` are host-specific
  behaviour driven by configuration. A new host-specific branch hard-coded in
  source rather than driven by one of these is drift — say so.
- The universal loader **intentionally skips PDFs**; `content/arxiv.py` depends on
  that fact (it does not fall back here because of it). A change that adds PDF
  handling to this path must say what it does to arXiv's no-fallback decision.
- Bound the output. An unbounded extraction from a hostile page is a
  context-window exhaustion attack on the client.

## Tests

`test_universal_html_loader.py`, `test_nodriver_worker_sandbox.py`,
`test_nodriver_worker_launch_resolvers.py`, `test_worker_launch_args_redaction.py`,
`test_content_resolver_universal_fallback.py`.
These files are large and hard to test end to end — which raises rather than
lowers the bar for testing the *decisions*: which flags are built, what gets
redacted, what is retried, what is bounded. A change to any of those five with no
test is a finding.

Two more, both load-bearing and listed in `python-tests.md`:
`test_worker_command_builder.py` owns the worker command's exact shape and sweeps
both modules' public surfaces for a command parameter, and `test_worker_runner.py`
holds the loader/runner boundary described above and drives the runner against a
real child process. **The runner has no hermetic *spawn* seam by design**, so a
reviewer should expect cases about spawning, exit status, timeout and process
termination to start something and be marked `subsystem`; a change that adds a
spawn-injection point to make those hermetic is a design change to argue for,
not a test improvement.

**That does not extend to the stream readers, and the distinction is the whole
of the rule.** `_read_stderr_stream` takes its stream as a parameter, so feeding
it exact chunks replaces no process and moves no boundary. The frame-format
contract suite does exactly that in `tests/test_worker_frame_contract.py`,
unmarked and in the fast lane,
because four of the frame-format claims are about *where a chunk boundary falls*
— and where a boundary falls is decided by pipe timing, not by the child, so a
real process cannot be asked to put one in a chosen place. For those claims a
spawned child is not merely slower, it is unable to decide them. Hermetic cases
over a reader are ordinary work; hermetic cases over the spawn are the finding.

The split between the first two is deliberate and worth keeping. Flag and
default resolution — sandbox, browser executable, retry attempts, the Chromium
command line — belongs in `test_nodriver_worker_launch_resolvers.py`, against
the resolvers directly. `test_nodriver_worker_sandbox.py` keeps only what needs
`_fetch_html` itself: retry, termination and profile cleanup. A new flag
assertion added to the second file, or a browser started to check a boolean, is
a finding — routing flag assertions through `_fetch_html` is what let a
signature change silently disable eight tests at once.
