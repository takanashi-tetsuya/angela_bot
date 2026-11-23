"""Start an inference server whose lifetime is bounded by its Linux host process."""
from __future__ import annotations

import os
import sys


def spawn(argv, **options):
    from concurrent.futures import Future
    from pathlib import Path
    import subprocess
    from threading import Thread

    started = Future()

    def supervise():
        # Linux delivers the parent-death signal when the *spawning thread* exits.
        # A recall may run in a short-lived executor, so keep this thread until exit.
        try:
            launcher = [sys.executable, "-I", "-S", str(Path(__file__).resolve()), str(os.getpid())]
            process = subprocess.Popen([*launcher, *argv], **options)
        except BaseException as error:
            started.set_exception(error)
            return
        started.set_result(process)
        process.wait()

    Thread(target=supervise, name="bge-server-owner", daemon=True).start()
    return started.result()


def _exec_server(owner_pid, argv):
    # Configure the kernel in a fresh interpreter before replacing it with llama-server.
    import ctypes
    import signal

    pr_set_pdeathsig = 1
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(pr_set_pdeathsig, signal.SIGKILL, 0, 0, 0) != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))
    if os.getppid() == owner_pid:
        os.execvp(argv[0], argv)


if __name__ == "__main__":
    _exec_server(int(sys.argv[1]), sys.argv[2:])
