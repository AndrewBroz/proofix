"""Run a command until its owner goes away: python -m proofix.watch COMMAND...

LanguageToolServer starts languagetool-server through this, with a pipe on its stdin.
When the owner exits, however it exits (SIGKILL included), the pipe closes and the
command is stopped. Without this, a killed owner leaves the server running for good.
The watcher exits with the command's exit code.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading

STOP_GRACE = 5.0   # seconds the command has to stop after SIGTERM, before SIGKILL


def _stop_when_owner_leaves(command: subprocess.Popen) -> None:
    sys.stdin.buffer.read()          # returns at end of file: the owner closed the pipe or died
    command.terminate()
    try:
        command.wait(timeout=STOP_GRACE)
    except subprocess.TimeoutExpired:
        command.kill()


def main() -> None:
    command = subprocess.Popen(sys.argv[1:], stdin=subprocess.DEVNULL)
    # The owner stops the server by sending SIGTERM to the whole process group, then
    # waits for the watcher. Ignoring it keeps the watcher alive until the command has
    # exited, so the wait covers the JVM's shutdown. Set after the command started,
    # which would otherwise inherit it.
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    threading.Thread(target=_stop_when_owner_leaves, args=(command,), daemon=True).start()
    # os._exit, not sys.exit: the thread is still blocked reading stdin, and Python
    # aborts if it shuts down normally around that read. There is nothing to clean up.
    code = command.wait()
    os._exit(code if code >= 0 else 128 - code)   # killed by signal N: 128 + N, as a shell reports it


if __name__ == "__main__":
    main()
