"""Reap a broker command group if the Bridge supervisor disappears."""

import os
import select
import signal
import subprocess
import sys


def main(argv):
    # fd 0 is a private liveness pipe from Bridge. The actual command gets no stdin.
    # The supervisor starts this guard as a new session/process-group leader.
    if os.getpgrp() != os.getpid():
        raise SystemExit("Expected a dedicated process group")
    with subprocess.Popen(argv, stdin=subprocess.DEVNULL) as child:
        while child.poll() is None:
            if select.select([0], [], [], 0.2)[0] and not os.read(0, 1):
                os.killpg(os.getpgrp(), signal.SIGKILL)
        return child.returncode


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
