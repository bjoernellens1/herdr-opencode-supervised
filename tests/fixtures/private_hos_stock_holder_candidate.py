"""Use a stock OpenCode process at the private scoped holder-loss boundary."""

import hashlib
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import signal
import sys
import threading

from native_opencode_readiness import is_prompt, marker_ready
from private_hc_routing import fail_unless
from private_hos_activation import StaticGateway
from private_hos_continuation import scripted_stream
from private_hos_scoped_q8_worker import native_export


OPENCODE = Path("/opencode")
MODEL = "hos-qwen4"
TITLE = "holder-loss-fixture-title"
PROMPT = "Reply with exactly HOS-PENDING-CANDIDATE. Do not use any tools."
ANSWER = "HOS-PENDING-CANDIDATE"
KEEPER = ("/usr/bin/python3", "-B", "-c",
          "import signal,time; signal.signal(signal.SIGHUP, signal.SIG_IGN); "
          "signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(90)")


class FixtureGateway(StaticGateway):
    def do_POST(self):
        state = self.server
        try:
            length = int(self.headers.get("Content-Length", 0))
            fail_unless(self.path == "/v1/chat/completions" and 0 < length <= 512 * 1024
                        and self.headers.get("Authorization") in (None, "Bearer local-unused"),
                        "unexpected credential or request route in the private candidate")
            data = json.loads(self.rfile.read(length))
            model = data["model"]
            users = [row["content"] for row in data["messages"] if row["role"] == "user"]
            fail_unless(data["stream"] is True and model in (MODEL, TITLE) and state.posts.count(model) == 0,
                        "unexpected additional private candidate turn")
            if model == MODEL:
                fail_unless(len(users) == 1 and (is_prompt(users[0], PROMPT) or is_prompt(users[0], PROMPT + " "))
                            and not any(row["role"] == "tool" for row in data["messages"]),
                            "stock OpenCode did not submit the exact bounded candidate prompt")
            state.posts.append(model)
            body = scripted_stream(model, {"content": ANSWER if model == MODEL else "Private candidate"}, "stop")
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (OSError, RuntimeError, ValueError, KeyError) as error:
            state.errors.append(str(error))
            self.send_error(400)


def setup_stock(root, checkout, env, stack, installed, live_start):
    base = (installed.parent / "context/managed-chat-opencode.json").read_bytes()
    installed_config = Path(env["HOME"]) / ".config/hos/opencode-v2/opencode/opencode.json"
    installed_config.parent.mkdir(mode=0o700, parents=True)
    installed_config.write_bytes(base)
    config = json.loads(base)
    config["small_model"] = "hos-gpu/holder-loss-fixture-title"
    config["providers"]["hos-gpu"]["models"]["holder-loss-fixture-title"] = {
        "modelID": TITLE, "name": "Private candidate title", "limit": {"context": 4096, "output": 64},
    }
    cli_config = Path(env["XDG_CONFIG_HOME"]) / "opencode"
    cli_config.mkdir(mode=0o700, exist_ok=True)
    (cli_config / "opencode.json").write_text(json.dumps(config))
    (cli_config / "cli.json").write_text('{"highlights":false}\n')
    for feature in ("AUTOUPDATE", "MODELS_FETCH", "FREE_MODELS", "PROJECT_CONFIG", "CLAUDE_CODE"):
        env["OPENCODE_DISABLE_" + feature] = "1"
    gateway = stack.enter_context(ThreadingHTTPServer(("127.0.0.1", 18090), FixtureGateway))
    gateway.posts, gateway.errors = [], []
    thread = threading.Thread(target=gateway.serve_forever, kwargs={"poll_interval": .025})
    thread.start()
    stack.callback(thread.join, 3)
    stack.callback(gateway.shutdown)

    marker = root / "stock-opencode.json"
    cli = root / "native/bin/opencode"
    cli.write_text(f"""#!/usr/bin/python3
import json
import os
from pathlib import Path
import subprocess
import sys

if sys.argv[1:] == ["--standalone", {str(checkout)!r}]:
    # Keep the scope populated after the real TUI and its wrapper exit.
    # This fixture child has no lease, network request, or authority.
    child = subprocess.Popen({KEEPER!r}, start_new_session=True,
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, env={{}})
    def start(pid):
        return Path("/proc", str(pid), "stat").read_text().rsplit(")", 1)[1].split()[19]
    with open({str(marker)!r}, "x") as stream:
        json.dump({{"pid": os.getpid(), "start": start(os.getpid()),
                   "descendant": child.pid, "descendant_start": start(child.pid)}}, stream)
        stream.flush()
        os.fsync(stream.fileno())
os.execv({str(OPENCODE)!r}, [{str(OPENCODE)!r}, *sys.argv[1:]])
""")
    cli.chmod(0o700)

    def cleanup_descendant():
        if not marker.is_file():
            return
        child = json.loads(marker.read_bytes())
        pid = child["descendant"]
        if live_start(pid) != child["descendant_start"]:
            return
        proc = Path("/proc") / str(pid)
        expected_command = b"\0".join(os.fsencode(word) for word in (*KEEPER, ""))
        fail_unless((proc / "cwd").resolve(strict=True) == checkout
                    and (proc / "cmdline").read_bytes() == expected_command,
                    "the surviving fixture descendant is not the original private control")
        group = (proc / "cgroup").read_text().strip().removeprefix("0::")
        fail_unless(Path(group).name.startswith("hos-activation-"), "the private fixture descendant lost its scope")
        terminate_exact(pid, child["descendant_start"], group, live_start, signum=signal.SIGKILL)

    stack.callback(cleanup_descendant)
    return gateway, marker


def stock_launcher_command(installed):
    wrapper = """
import json
import os
import runpy
import signal
import sys

main = runpy.run_path(sys.argv[1])["main"]
api = main.__globals__

def fault(attempt, outcome, terminal=None, *, launch=None, observed_terminal=None):
    if (outcome != "ready" or terminal is None or observed_terminal != terminal
            or launch is None or launch["state"] != "submitted" or launch["id"] != attempt["id"]):
        raise RuntimeError("installed readiness did not reach the expected launch boundary")
    print(json.dumps({"attempt": attempt["id"], "terminal": terminal,
                      "fault": "after_native_ready_before_activation_commit"}), flush=True)
    os.kill(os.getpid(), signal.SIGKILL)

api["finalize"] = fault
sys.exit(main(sys.argv[2:]))
"""
    return [sys.executable, "-B", "-c", wrapper, str(installed)]


def observe_stock(root, checkout, env, native, ctl, attempt, terminal, gateway, marker, wait_for, live_start):
    child = json.loads(marker.read_bytes())
    witness = json.loads((root / "supervisor/launches" / (attempt["id"] + ".scope.json")).read_bytes())
    assignment_path = Path(env["HOME"]) / ".local/state/hos/assignments" / (attempt["launch_name"] + ".json")
    assignment = json.loads(assignment_path.read_bytes())
    pid = child["pid"]
    group = ["0::" + witness["cgroup"]]
    fail_unless(assignment["pid"] == pid and assignment["start"] == child["start"] == live_start(pid)
                and witness["pid"] == terminal["pid"] != pid
                and (Path("/proc") / str(pid) / "exe").resolve(strict=True) == OPENCODE
                and all((Path("/proc") / str(member) / "cgroup").read_text().splitlines() == group
                        for member in (pid, child["descendant"]))
                and not gateway.posts,
                "stock OpenCode and the fixture child did not belong to the exact enrolled activation")
    sent = native("send", "--if", "idle", "--", terminal["address"], PROMPT)
    fail_unless(sent.get("started") is True and sent.get("turn") == 0, "private stock OpenCode did not start its only turn")

    def complete():
        fail_unless(not gateway.errors, str(gateway.errors))
        current = native("get", terminal["address"])
        if marker_ready(current) and MODEL in gateway.posts:
            return ANSWER in native("read", terminal["address"], "--lines", "0")["text"]
        return False

    wait_for(complete, "stock OpenCode did not finish its scripted local turn", seconds=18)
    sid, exported = native_export(str(OPENCODE), checkout, env)
    user, answer, idle = exported["messages"]
    fail_unless(exported["info"]["id"] == sid and exported["info"]["location"]["directory"] == str(checkout)
                and exported["info"]["outcome"] == "succeeded" and user["type"] == "user"
                and user["text"].rstrip() == PROMPT and answer["type"] == "assistant"
                and answer["agent"] == "hos-local-supervisor" and answer["model"]["providerID"] == "hos-gpu"
                and answer["model"]["id"] == "worker" and answer["rawFinish"] == "stop"
                and "".join(part["text"] for part in answer["content"] if part["type"] == "text").strip() == ANSWER
                and all(part["type"] in {"reasoning", "text"} for part in answer["content"])
                and idle["type"] == "idle" and idle["outcome"] == "succeeded"
                and live_start(pid) == child["start"] and gateway.posts.count(MODEL) == 1,
                "stock OpenCode did not complete the exact scripted turn in its original enrolled scope")
    owner = ctl("owner")
    fail_unless(owner["state"] == "activation_pending" and owner["generation"] == attempt["generation"],
                "native ready observation or scripted turn granted ownership before settlement")
    with OPENCODE.open("rb") as binary:
        fingerprint = hashlib.file_digest(binary, "sha256").hexdigest()
    return child, {"native_opencode_version": "opencode v2.5.1",
                   "native_opencode_sha256": fingerprint,
                   "native_session_sha256": hashlib.sha256(sid.encode()).hexdigest(),
                   "native_scripted_turn_verified": True, "scripted_model_requests": len(gateway.posts),
                   "real_activation_ready_commit_interrupted": True}


def terminate_exact(pid, start, group, live_start, *, signum=signal.SIGTERM):
    if live_start(pid) is None:
        return
    try:
        fd = os.pidfd_open(pid)
    except ProcessLookupError:
        return
    try:
        current = live_start(pid)
        if current is None:
            return
        fail_unless(current == start and Path(f"/proc/{pid}/cgroup").read_text().splitlines() == ["0::" + group],
                    "refusing to release a process outside the exact private activation")
        signal.pidfd_send_signal(fd, signum)
    except ProcessLookupError:
        pass
    finally:
        os.close(fd)
