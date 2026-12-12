"""Private controller shim that cuts one native report reply after the commit."""

import json
import os
from pathlib import Path
import runpy
import signal
import sys


REAL_CONTROLLER = Path("/fixture-authority/hos-supervisor")
LOST_REPLY = Path("/scratch/lost-native-report-reply.json")
READBACK = Path("/scratch/recovered-native-report.json")


def capture_once(path, value):
    try:
        descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        return False
    with os.fdopen(descriptor, "w") as stream:
        json.dump(value, stream)
    return True


def main(argv):
    operation = argv[2:3] if argv[:1] == ["--project"] else []
    cut = operation == ["report"] and "--native-provenance" in argv and not LOST_REPLY.exists()
    witness = (operation == ["native-report-source"] and LOST_REPLY.exists() and not READBACK.exists()
               and argv[3:] == [json.loads(LOST_REPLY.read_bytes())["id"]])
    if not (cut or witness):
        os.execv(sys.executable, (sys.executable, "-B", str(REAL_CONTROLLER), *argv))

    controller = runpy.run_path(str(REAL_CONTROLLER))["main"]

    def capture(reply, *args, **kwargs):
        if args or kwargs:
            print(reply, *args, **kwargs)
            return
        # The real controller has finished its transaction before emitting this JSON.
        value = json.loads(reply)
        if cut and value.get("duplicate") is False and capture_once(LOST_REPLY, value):
            os.kill(os.getpid(), signal.SIGKILL)
        if witness:
            capture_once(READBACK, value)
        print(reply)

    controller.__globals__["print"] = capture
    return controller(argv)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
