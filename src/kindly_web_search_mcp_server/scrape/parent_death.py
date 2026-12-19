"""Make a process die when the process that started it dies.

A browser this package launches leads its own session, so nothing that ends the
launching process reaches it, and a process killed with ``SIGKILL`` runs no
cleanup at all. On Linux the kernel can be asked to do it instead:
``prctl(PR_SET_PDEATHSIG)`` names a signal a process receives when its parent
dies. ``.system_design/SYSTEM_DESIGN.md`` §1.7 has the reasoning and the limits.

The setting has to be made *in the child*, because the kernel clears it across
``fork``. There are two kinds of child:

- **The worker** is this package's own Python, so it makes the call itself:
  ``nodriver_worker.main`` starts with :func:`_die_with_parent_from_env`, and
  the server names its pid in :data:`PARENT_PID_ENV`.
- **A browser** is not, so it is started through a wrapper. Imported, this file
  gives the launcher :func:`_wrap_command`; run as a script, which is what a
  wrapped command does, it is that wrapper (:func:`_main`): it makes the call
  and then replaces itself with the browser. On Linux the call is the
  ``prctl`` below. macOS has no parent-death signal, so there the wrapper
  first ``fork``s :func:`_watch`, a process of its own that waits on the
  kernel for the launcher's death and then kills the browser's group — and
  that exits when the browser itself does, whatever it died of. The pid, the
  session and the process group survive both the ``fork`` and the ``exec``,
  so every caller that addresses the browser by pid or by group still can.
  It is a separate program, and not a ``preexec_fn``, because Python
  documents ``preexec_fn`` as unsafe in a process that has threads, and the
  server has — the ``fork`` lives in the wrapper, a fresh interpreter with no
  threads, never in the server. The darwin design is
  ``.system_design/steps/no_orphaned_browsers_parent_death_darwin.md``.

Every function here is module-private. As the wrapper the script ``exec``s the
argv it is given, and nothing outside this package's own spawn sites should
come to rely on that; as a spawned watcher it kills only what its flags name,
and prints nothing.

**Keep this file importable with the standard library alone, and with no
relative import.** As a script it has no package, and it runs with ``-S``.
"""

from __future__ import annotations

import argparse
import contextlib
import errno
import os
import select
import shutil
import signal
import sys
import time
from typing import NoReturn

#: ``PR_SET_PDEATHSIG`` from ``<linux/prctl.h>``.
PR_SET_PDEATHSIG = 1

#: Environment variable in which the server tells a worker the server's pid, so
#: the worker can tell a parent that is alive from one that has already died.
PARENT_PID_ENV = "KINDLY_NODRIVER_PARENT_PID"

#: How often :func:`_watch_by_polling` re-probes, when kqueue cannot be had.
#: The design trades wake-up latency for the fallback, never protection.
_POLL_SECONDS = 0.05


def _die_with_parent(expected_parent_pid: int) -> None:
    """Ask the kernel to kill this process when its parent dies

    Does nothing on a platform other than Linux, which is the only one with a
    parent-death signal. The signal is ``SIGKILL``: the process that would have
    escalated from anything gentler is the one that died.

    Setting it is best effort. Where it cannot be set (a sandbox that forbids
    ``prctl``, a Python built without ``ctypes``) the process carries on
    unprotected, which is how every process ran before, instead of not running.

    The parent is checked *after* the setting is made, never before: a parent
    that dies in between is then caught by one or the other.

    Args:
        expected_parent_pid: The pid of the process that started this one.

    Raises:
        SystemExit: When the parent is no longer that process. It died before
            the setting was made, and the kernel sends no signal for a death
            that has already happened.
    """
    if sys.platform != "linux":
        return
    with contextlib.suppress(Exception):
        import ctypes

        ctypes.CDLL(None).prctl(PR_SET_PDEATHSIG, ctypes.c_ulong(signal.SIGKILL))
    if os.getppid() != expected_parent_pid:
        raise SystemExit(1)


def _die_with_parent_from_env() -> None:
    """Tie this process to the parent named in :data:`PARENT_PID_ENV`, if any

    The worker's first act. A worker started by hand has no such variable, or
    not a pid in it, and is left alone.

    Raises:
        SystemExit: When the named parent is no longer this process's parent.
    """
    parent_pid = os.environ.get(PARENT_PID_ENV, "")
    if parent_pid.isdigit():
        _die_with_parent(int(parent_pid))


def _wrap_command(command: list[str]) -> list[str]:
    """Wrap a command so that, on Linux and macOS, it dies with the calling process

    The wrapped command starts this file as a script. On Linux the script
    sets the parent-death signal and then ``exec``s ``command``; on macOS,
    where there is no parent-death signal, it forks a watcher for the same
    job first. The process keeps its pid, its session and its process group,
    so a caller that addresses it by pid or by process group needs to know
    nothing about the wrapper.

    Call it from the thread that will spawn the command, and only from a thread
    that lives as long as the process: the kernel's "parent" is the spawning
    *thread*, on Linux, and the command is killed when that thread ends.

    Args:
        command: The argv to run, executable first.

    Returns:
        The argv to spawn instead. ``command`` itself, unchanged, on every
        platform but Linux and macOS, and where this file is not a file on
        disk (a zipped install), since there would be nothing for the wrapper
        to run.

    Raises:
        FileNotFoundError: On Linux and macOS, when the executable does not exist.
        PermissionError: On Linux and macOS, when it exists and cannot be
            executed. Both are what the unwrapped spawn raises; the wrapper
            would start regardless, and the error would lose the executable's
            name.
    """
    if sys.platform not in ("linux", "darwin") or not os.path.isfile(__file__):
        return command
    # The wrapper always starts, so an unusable executable has to be caught here.
    if shutil.which(command[0]) is None:
        code = errno.EACCES if os.path.exists(command[0]) else errno.ENOENT
        raise OSError(code, os.strerror(code), command[0])
    # `-P` keeps this directory's `types.py` from shadowing the standard library's.
    return [sys.executable, "-P", "-S", __file__, str(os.getpid()), *command]


def _pid_is_alive(pid: int) -> bool:
    """Tell whether a process still exists, without signalling it

    ``kill(pid, 0)`` performs every check but the send. ``EPERM`` also means
    the process exists — it belongs to someone else — and that still counts as
    alive: this module only watches processes it started, so the case is not
    expected, and calling it a death would unprotect a running browser.

    Args:
        pid: The process to look at.

    Returns:
        Whether the kernel still has the process.
    """
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    return True


def _kill_target(target_pid: int, kill_group_pid: int | None) -> None:
    """Kill the target pid, or its process group when one is named

    A target that is already gone is not an error: the watcher races every
    other killer of the same process, including its own exit, so the kill is
    idempotent by design.

    Args:
        target_pid: The pid to kill when no group is named.
        kill_group_pid: The process group to strike instead of the bare pid.
            A browser's helpers share its group, so its watcher names the
            group; a worker leads no group of its own, so its watcher passes
            ``None``. ``ProcessLookupError`` is suppressed either way.
    """
    with contextlib.suppress(ProcessLookupError):
        if kill_group_pid is None:
            os.kill(target_pid, signal.SIGKILL)
        else:
            os.killpg(kill_group_pid, signal.SIGKILL)


def _watch_by_polling(
    launcher_pid: int, protected_pid: int, target_pid: int, kill_group_pid: int | None
) -> NoReturn:
    """Do :func:`_watch`'s job by probing, when kqueue cannot be had

    The degradation path, and the shape of the arming probe carried on
    forever: both pids are probed every :data:`_POLL_SECONDS`, the launcher's
    death pulling the trigger under the same guard, the protected process's
    death ending the watcher. The protection is unchanged; only the wake-up
    latency grows.

    One corpse stays beyond this path's sight: a launcher that died unreaped
    reads alive to ``kill(pid, 0)`` until something reaps it, and only the
    kqueue path can treat such a corpse as the death it is. This path runs
    where the kernel refused to arm at all, so the corpse's own refusal
    never arrives here.

    Args:
        launcher_pid: The pid whose death pulls the trigger.
        protected_pid: The pid whose death disarms the watcher.
        target_pid: The pid to kill.
        kill_group_pid: The group to kill instead of the bare pid, or ``None``
            to kill the pid alone.
    """
    while True:
        if not _pid_is_alive(protected_pid):
            os._exit(0)
        if not _pid_is_alive(launcher_pid):
            _kill_target(target_pid, kill_group_pid)
            os._exit(0)
        time.sleep(_POLL_SECONDS)


def _watch(
    launcher_pid: int, protected_pid: int, target_pid: int, kill_group_pid: int | None
) -> NoReturn:
    """Kill the target when the launcher dies, and stop when the protected does

    The kernel watches both pids through one kqueue, each armed with
    ``NOTE_EXIT`` in a registration of its own, every registration preceding
    every probe and every wait, because kqueue reports nothing for a death
    that happened before it. The filters register one at a time, not as one
    changelist: kqueue refuses to arm a process that is already a zombie
    (``ESRCH``), and one refused entry fails the whole changelist, which
    would disarm both filters for one corpse. The launcher's refusal is
    taken for the death it is — a zombie reads alive to ``kill(pid, 0)``, so
    no probe would catch it. Then each pid is probed once — the darwin
    counterpart of the Linux wrapper's parent check after ``prctl`` — so a
    launcher or a protected process that died inside the arming window and
    left no corpse is caught by a probe, not missed by an event that was
    never queued. From then on the event is trusted: a ``NOTE_EXIT`` on the
    launcher is itself the proof of death, and the launcher's pid is never
    re-checked before the kill, where a reused pid would succeed and
    suppress a warranted one. The guard that fires validates the target
    through the other filter: the kill lands only while the protected
    process was alive at a probe, so a group is never struck through a
    dead-and-maybe-reused leader.

    A registration the kernel refuses (a sandbox, an unexpected ``EPERM``)
    degrades to :func:`_watch_by_polling`, as does any later kqueue failure:
    the protection stays, and only the wake-up latency grows. The launcher
    filter's ``ESRCH`` does not degrade — it is itself the death — and the
    protected filter's ``ESRCH`` ends the watcher, its protected process
    having died unwatched.

    Never returns: every way out is ``os._exit``, so a forked watcher never
    runs its parent's cleanup. Nothing is written anywhere.

    Args:
        launcher_pid: The pid whose death pulls the trigger — for the
            wrapper's forked watcher, the wrapper's own parent.
        protected_pid: The pid whose death disarms the watcher — the process
            being protected. Its exit by any path, graceful or violent, ends
            the watcher, so no later launcher death finds it ready to fire at
            a pid the kernel may have given to someone else.
        target_pid: The pid to kill when the launcher dies.
        kill_group_pid: The group to kill instead of the bare pid, or
            ``None`` to kill the pid alone.
    """
    try:
        watcher = select.kqueue()
    except OSError:
        _watch_by_polling(launcher_pid, protected_pid, target_pid, kill_group_pid)
    # One corpse, one filter. kqueue refuses to arm NOTE_EXIT on a process
    # that is already a zombie (ESRCH), and one refused entry fails a whole
    # shared changelist -- so the filters register one at a time, and the
    # launcher's refusal is taken for the death it is: a zombie reads alive
    # to kill(pid, 0), so the probes below could never catch it.
    try:
        watcher.control(
            [
                select.kevent(
                    launcher_pid,
                    select.KQ_FILTER_PROC,
                    select.KQ_EV_ADD,
                    select.KQ_NOTE_EXIT,
                )
            ],
            0,
            0,
        )
    except OSError as refused:
        watcher.close()
        if refused.errno == errno.ESRCH:
            if _pid_is_alive(protected_pid):
                _kill_target(target_pid, kill_group_pid)
            os._exit(0)
        _watch_by_polling(launcher_pid, protected_pid, target_pid, kill_group_pid)
    try:
        watcher.control(
            [
                select.kevent(
                    protected_pid,
                    select.KQ_FILTER_PROC,
                    select.KQ_EV_ADD,
                    select.KQ_NOTE_EXIT,
                )
            ],
            0,
            0,
        )
    except OSError:
        # The protected process died before this registration and left a
        # corpse the kernel refuses to arm: its death ends the watcher.
        watcher.close()
        os._exit(0)
    launcher_was_alive = _pid_is_alive(launcher_pid)
    protected_was_alive = _pid_is_alive(protected_pid)
    if not protected_was_alive:
        os._exit(0)
    if not launcher_was_alive:
        _kill_target(target_pid, kill_group_pid)
        os._exit(0)
    try:
        while True:
            for event in watcher.control(None, 2, None):
                if event.ident == protected_pid:
                    os._exit(0)
                if _pid_is_alive(protected_pid):
                    _kill_target(target_pid, kill_group_pid)
                os._exit(0)
    except OSError:
        watcher.close()
        _watch_by_polling(launcher_pid, protected_pid, target_pid, kill_group_pid)


def _watch_from_cli(argv: list[str]) -> NoReturn:
    """Run the watcher a worker spawns: ``--watch/--guard/--kill [--kill-group]``

    The spawned form of :func:`_watch` — a fresh ``python -P -S``
    interpreter standing in for the fork a threaded process must not
    perform. Same watcher, same silence.

    Args:
        argv: The watcher's flags, as the design's grammar names them:
            ``--watch <launcher-pid> --guard <protected-pid> --kill
            <target-pid> [--kill-group <group-pid>]``. ``--kill-group`` has
            no caller yet; it is accepted, and reserved.

    Raises:
        SystemExit: On a malformed command line. Only this package's own
            spawn sites build one, so a bad line is a bug, not an input.
    """
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--watch", type=int, required=True, metavar="launcher-pid")
    parser.add_argument("--guard", type=int, required=True, metavar="protected-pid")
    parser.add_argument("--kill", type=int, required=True, metavar="target-pid")
    parser.add_argument("--kill-group", type=int, default=None, metavar="group-pid")
    args = parser.parse_args(argv)
    _watch(args.watch, args.guard, args.kill, args.kill_group)


def _main(argv: list[str]) -> None:
    """Run as the wrapper: tie this process to its parent, then become the command

    ``SIGPIPE``/``SIGXFSZ`` are put back to their default action because
    Python ignores both when it starts and an ignored signal stays ignored
    across ``exec``; a command spawned directly gets the default action. On
    Linux the tie is :func:`_die_with_parent`'s ``prctl``, made in the child
    as the kernel requires. On darwin there is no parent-death signal, so the
    wrapper checks its parent, puts the signals back, forks :func:`_watch` —
    which from then on is the browser's death insurance — and only then
    replaces itself with the command. The fork runs here and nowhere else:
    this is a fresh, single-threaded interpreter; the server is threaded.

    A watcher can also be spawned instead of forked, as ``--watch <launcher
    pid> --guard <protected pid> --kill <target pid> [--kill-group <group
    pid>]`` — the worker's shape, on a fresh interpreter of its own (see
    :func:`_watch_from_cli`).

    Nothing is written anywhere: the argv can carry a proxy's credentials.

    Args:
        argv: The expected parent's pid, then the command to ``exec``; or the
            watcher flags of :func:`_watch_from_cli`.

    Raises:
        SystemExit: When the parent is no longer the expected process, or
            when the watcher flags are malformed.
    """
    if argv[:1] == ["--watch"]:
        _watch_from_cli(argv)
    expected_parent_pid = int(argv[0])
    if sys.platform == "darwin":
        if os.getppid() != expected_parent_pid:
            raise SystemExit(1)
    else:
        _die_with_parent(expected_parent_pid)
    for signum in (signal.SIGPIPE, signal.SIGXFSZ):
        signal.signal(signum, signal.SIG_DFL)
    if sys.platform == "darwin":
        # The pid that is about to become the browser's, taken before the
        # fork: the child must guard and strike the wrapper's pid, which the
        # exec keeps, never its own, which is nobody's after the fork.
        # The forked watcher holds this wrapper's descriptors until it exits,
        # the browser's pipes among them, so a parent reading those pipes sees
        # EOF only then; the guard filter bounds that wait to the browser's
        # own lifetime. (The worker's spawned watcher takes DEVNULL streams,
        # so it cannot delay anything's EOF.)
        protected_pid = os.getpid()
        watcher_pid = os.fork()
        if watcher_pid == 0:
            _watch(expected_parent_pid, protected_pid, protected_pid, protected_pid)
            os._exit(0)
    os.execvp(argv[1], argv[1:])


if __name__ == "__main__":
    _main(sys.argv[1:])
