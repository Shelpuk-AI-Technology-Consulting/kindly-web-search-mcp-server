---
id: no_orphaned_browsers_parent_death
depends_on: []
---

# A browser, and a worker, die with the process that launched them (Linux)

Design: `SYSTEM_DESIGN.md` §1.7, "Killed: the kernel closes the browser".
Requirements: `.requirements/20261201T234736Z_no_orphaned_browsers/REQUIREMENTS.md`
R5–R8.

## Stage

1. `scrape/parent_death.py`: `_wrap_command`, `_die_with_parent`, and the script
   entry point `_main`, which sets `PR_SET_PDEATHSIG`, checks `getppid()` and
   `exec`s.
2. `nodriver_worker._launch_chromium` spawns the wrapped command.
3. The worker ties itself to the server: `_die_with_parent_from_env` at the top
   of `nodriver_worker.main`, with the server's pid set in the worker's
   environment by `fetch_html_via_nodriver`.

## Done when

- `tests/test_parent_death.py` passes on Linux, including the two cases that
  kill a parent with `SIGKILL` and find its stand-in browser (and worker) gone.
- The same module's hermetic cases pass on Windows, and its Linux-only cases are
  skipped there.
- `tests/test_worker_runner.py` and `tests/test_universal_html_loader.py` still
  pass: the runner is unchanged, and the loader only adds one environment
  variable.

## Implementation notes

- **The worker was first started through the wrapper as well**, inside
  `_run_worker_command`. It worked and was withdrawn after design review: that
  function documents that it executes its command exactly as given, and
  `.github/review/rules/scrape-browser.md` holds it to that. The worker is our
  own Python, so it makes the `prctl` call itself and the runner is untouched.
- **A case must not kill the parent before the wrapper has `exec`ed.** The
  launcher returns as soon as the wrapper process exists, about 10 ms before it
  becomes the browser. A kill in that window is caught by the wrapper's
  `getppid()` check, so the case would pass without ever exercising the kernel's
  signal. The real-process cases wait until `/proc/<pid>/comm` is `sleep`.
- **Mutation-checked on Linux.** With `_wrap_command` taken out of
  `_launch_chromium`, both `SIGKILL` cases fail ("outlived the process that
  launched it"). With the one call taken out of `nodriver_worker.main`, the
  chain case fails ("the worker outlived its server"): its worker is the real
  `main`, with only the page fetch replaced.
- **Measured with a real browser** (Chrome for Testing 147, real pool, real
  `server.main`): the server killed with `SIGKILL`, every browser process gone
  within 0.5 s, with the sandbox on and with `--no-sandbox`. The profile
  directory stays, as §1.7 "Known limits" says.
