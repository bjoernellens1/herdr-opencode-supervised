"""Private controller shim that cuts the native worker acknowledgment receipt once."""

import json
import os
from pathlib import Path
import re
import runpy
import signal
import sys


CONTROLLER = "/fixture-authority/hos-supervisor"
MARKER = Path("/scratch/private-worker-ack-commit.json")


def main(argv):
    command = ["--project", "native-claude-handback", "ack", "--holder", "claude:private-resume",
               "--generation", "3", "--expect-sequence", "2", "--"]
    if len(argv) != len(command) + 1 or argv[:-1] != command or not re.fullmatch(r"[a-f0-9]{32}", argv[-1]) \
            or MARKER.exists():
        os.execv(sys.executable, (sys.executable, "-B", CONTROLLER, *argv))

    controller = runpy.run_path(CONTROLLER)["main"]

    def emit(reply, *args, **kwargs):
        if not (args or kwargs) and json.loads(reply) == {"id": argv[-1], "acked": True}:
            # The real controller has already committed the row and journal at this point.
            descriptor = os.open(MARKER, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            with os.fdopen(descriptor, "w") as stream:
                stream.write(reply)
            os.kill(os.getpid(), signal.SIGKILL)
        print(reply, *args, **kwargs)

    controller.__globals__["print"] = emit
    return controller(argv)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
elif __name__ == "<run_path>":
    # Native capture helpers also load the controller's verification functions.
    globals().update(runpy.run_path(CONTROLLER))
