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
  and then replaces itself with the browser. It is a separate program, and not
  a ``preexec_fn``, because Python documents ``preexec_fn`` as unsafe in a
  process that has threads, and the server has.

Every function here is module-private. The script ``exec``s the argv it is
given, and nothing outside this package's own spawn sites should come to rely
on that.

**Keep this file importable with the standard library alone, and with no
relative import.** As a script it has no package, and it runs with ``-S``.
"""

from __future__ import annotations

import contextlib
import errno
import os
import shutil
import signal
import sys

#: ``PR_SET_PDEATHSIG`` from ``<linux/prctl.h>``.
PR_SET_PDEATHSIG = 1

#: Environment variable in which the server tells a worker the server's pid, so
#: the worker can tell a parent that is alive from one that has already died.
PARENT_PID_ENV = "KINDLY_NODRIVER_PARENT_PID"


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
    """Wrap a command so that, on Linux, it dies with the calling process

    The wrapped command starts this file as a script, which sets the
    parent-death signal and then ``exec``s ``command``. The process keeps its
    pid and its session, so a caller that addresses it by pid or by process
    group needs to know nothing about the wrapper.

    Call it from the thread that will spawn the command, and only from a thread
    that lives as long as the process: the kernel's "parent" is the spawning
    *thread*, and the command is killed when that thread ends.

    Args:
        command: The argv to run, executable first.

    Returns:
        The argv to spawn instead. ``command`` itself, unchanged, on every
        platform but Linux, and where this file is not a file on disk (a
        zipped install), since there would be nothing for the wrapper to run.

    Raises:
        FileNotFoundError: On Linux, when the executable does not exist.
        PermissionError: On Linux, when it exists and cannot be executed. Both
            are what the unwrapped spawn raises; the wrapper would start
            regardless, and the error would lose the executable's name.
    """
    if sys.platform != "linux" or not os.path.isfile(__file__):
        return command
    # The wrapper always starts, so an unusable executable has to be caught here.
    if shutil.which(command[0]) is None:
        code = errno.EACCES if os.path.exists(command[0]) else errno.ENOENT
        raise OSError(code, os.strerror(code), command[0])
    # `-P` keeps this directory's `types.py` from shadowing the standard library's.
    return [sys.executable, "-P", "-S", __file__, str(os.getpid()), *command]


def _main(argv: list[str]) -> None:
    """Run as the wrapper: tie this process to its parent, then become the command

    ``SIGPIPE`` and ``SIGXFSZ`` are put back to their default action because
    Python ignores both when it starts and an ignored signal stays ignored
    across ``exec``; a command spawned directly gets the default action.

    Nothing is written anywhere: the argv can carry a proxy's credentials.

    Args:
        argv: The expected parent's pid, then the command to ``exec``.

    Raises:
        SystemExit: When the parent is no longer the expected process.
    """
    _die_with_parent(int(argv[0]))
    if sys.platform == "linux":
        for signum in (signal.SIGPIPE, signal.SIGXFSZ):
            signal.signal(signum, signal.SIG_DFL)
    os.execvp(argv[1], argv[1:])


if __name__ == "__main__":
    _main(sys.argv[1:])
