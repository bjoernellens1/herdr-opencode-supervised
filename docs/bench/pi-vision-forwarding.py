#!/usr/bin/env python3
"""Exercise native Pi image input and continuation against a private CPU or managed Gufo provider."""

import argparse
from contextlib import contextmanager, nullcontext
import hashlib
from http.server import BaseHTTPRequestHandler
import json
import os
from pathlib import Path
import re
import runpy
import socket
from socketserver import UnixStreamServer
import subprocess
import sys
import tempfile
from threading import Event, Thread
import time


HERE = Path(__file__).resolve().parent
VERSION = "1.10.0"
PACKAGE = Path("node_modules/@earendil-works/pi-coding-agent")
ENTRY = PACKAGE / "dist/bundle/cli.js"
INTEGRITY = "sha512-9300XHCA+1ZeRH8QeDhA2JVKhDhRAtyUZ5/goIzDMy0dfmNH+K4/wtLZczrSy10KyULW3c2a6E8XLmHqr6rArg=="
PORT = 38901
PLACEHOLDER = "hos-pi-vision-fixture-only"
CASES = ("mixed", "mixed_followup")


def require(condition, message):
    if not condition:
        raise ValueError(message)


def isolated_cli(outer_netns, argv):
    require(os.readlink("/proc/self/ns/net") != outer_netns, "Pi did not enter a private network namespace")
    relay = subprocess.Popen(["/usr/bin/socat", f"TCP4-LISTEN:{PORT},bind=127.0.0.1,reuseaddr,fork",
                              "UNIX-CONNECT:/provider.sock"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
    try:
        deadline = time.monotonic() + 3
        while True:
            try:
                with socket.create_connection(("127.0.0.1", PORT), timeout=.1):
                    break
            except OSError:
                require(relay.poll() is None and time.monotonic() < deadline, "private provider relay did not start")
                time.sleep(.025)
        return subprocess.call(argv, stdin=subprocess.DEVNULL)
    finally:
        if relay.poll() is None:
            relay.terminate()
            relay.wait(timeout=3)


class ManagedGufo:
    def __init__(self, vision, args):
        self.vision = vision
        self.hos = vision["load_hos"]()
        self.invocation = args.invocation
        self.floor = vision["verify_candidate"](self.hos, args)
        self.hos.assert_off("npu")
        self.minimum = self.hos.mem_available_gib()
        self.check_candidate()
        self.require_idle_slot()
        self.receipts = []

    def check_candidate(self):
        require(self.hos.gufo_service_epoch() == ("active", self.invocation), "managed Gufo invocation changed")
        require(self.minimum >= self.floor, "host memory fell below the HOS safety floor")

    def require_idle_slot(self):
        require(not any(self.vision["working_slot_counts"](self.hos).values()), "managed Gufo must have an idle slot and queue")

    def complete(self, raw, payload, expected):
        self.check_candidate()
        # The private handler has already verified the full history and attachments.
        self.vision["validate_chat"](payload, {**expected, "messages": payload["messages"]})
        wire = self.vision["WIRE"]
        started = time.monotonic()
        try:
            reply = wire.post(self.vision["GUFO"][1], self.vision["ROUTE"], raw, 85,
                              max_request=self.vision["WIRE_LIMIT"])
            receipt = dict(finish_reason=None, prompt_tokens=None, completion_tokens=None)
            digest = self.vision["native_terminal"](reply, expected["max_completion_tokens"], receipt)
        except wire.ProbeFailure as exc:
            raise ValueError(f"managed Gufo vision request failed: {exc.outcome}") from exc
        self.check_candidate()
        require(receipt["finish_reason"] == "stop" and receipt["prompt_tokens"] > 0 and receipt["completion_tokens"] > 0,
                "managed Gufo reply did not stop with native token usage")
        self.receipts.append({**receipt, "sha256": digest, "wall_seconds": round(time.monotonic() - started, 3)})
        return reply

    @contextmanager
    def monitor(self):
        done = Event()
        error = Event()

        def sample():
            try:
                while not done.wait(.25):
                    self.minimum = min(self.minimum, self.hos.mem_available_gib())
            except (OSError, ValueError, RuntimeError):
                error.set()

        thread = Thread(target=sample, daemon=True)
        thread.start()
        try:
            yield
        finally:
            done.set()
            thread.join()
            self.minimum = min(self.minimum, self.hos.mem_available_gib())
        require(not error.is_set(), "could not sample host memory")
        self.check_candidate()
        self.require_idle_slot()
        self.hos.assert_off("npu")


class Provider(BaseHTTPRequestHandler):
    def setup(self):
        self.request.settimeout(5)
        super().setup()

    def log_message(self, *_):
        pass

    def do_POST(self):
        try:
            turn = self.server.turn
            self.server.attempted += 1
            require(self.server.attempted == turn + 1 and turn == len(self.server.observed),
                    "unexpected provider retry or extra request")
            require(self.path == self.server.route, "unexpected provider path")
            require(not (set(map(str.lower, self.headers)) & {"api-key", "x-api-key", "cookie", "proxy-authorization"}),
                    "unexpected credential header")
            auth = self.headers.get_all("Authorization") or []
            require(auth in ([], [f"Bearer {PLACEHOLDER}"]), "unexpected provider authorization")
            length = int(self.headers["Content-Length"])
            require(0 < length < 256 << 10, "unexpected request size")
            raw = self.rfile.read(length)
            require(len(raw) == length, "incomplete provider request")
            try:
                payload = self.server.wire.decode(raw)
            except self.server.wire.ProbeFailure as exc:
                raise ValueError("malformed private provider payload") from exc
            require(payload.get("model") == self.server.model and payload.get("stream") is True and not payload.get("tools"),
                    "Pi selected a different model, request mode or tools")
            history = [row for row in payload["messages"] if row["role"] != "system"]
            roles = [row["role"] for row in history]
            require(roles == (["user"] if turn == 0 else ["user", "assistant", "user"]), "unexpected history roles")
            text, images = self.server.parts(history[0]["content"])
            require(images == self.server.images, "Pi changed the bytes, image URL format or attachment order")
            require(text == [self.server.first_wire_text], "Pi changed the first prompt or its attachment references")
            if turn == 1:
                require(history[0] == self.server.observed[0], "Pi changed the persisted initial text or images")
                require(self.server.parts(history[1]["content"]) == ([self.server.replies[0]], []),
                        "Pi did not replay the visible assistant reply")
                require(self.server.parts(history[2]["content"]) == ([self.server.prompts[1]], []),
                        "Pi changed the continuation or introduced a new image")
            self.server.observed.append(history[0])
        except (OSError, ValueError, KeyError, TypeError, RecursionError) as exc:
            self.server.error = self.server.error or str(exc)
            self.send_error(400, "invalid private fixture request")
            return

        if self.server.gufo is None:
            reply = self.scripted_reply(turn)
        else:
            try:
                reply = self.server.gufo.complete(raw, payload, self.server.expected[turn])
            except (OSError, TypeError, ValueError, RuntimeError, AttributeError) as exc:
                self.server.error = self.server.error or str(exc)
                self.send_error(502, "private Gufo validation failed")
                return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(reply)))
        self.end_headers()
        self.wfile.write(reply)

    def scripted_reply(self, turn):
        chunk = {"id": f"vision-fixture-{turn}", "model": self.server.model,
                 "object": "chat.completion.chunk", "created": 1}
        content = {**chunk, "choices": [{"index": 0, "delta": {"role": "assistant", "content": self.server.replies[turn]},
                                        "finish_reason": None}]}
        terminal = {**chunk, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 30, "completion_tokens": 10, "total_tokens": 40}}
        return f"data: {json.dumps(content)}\n\ndata: {json.dumps(terminal)}\n\ndata: [DONE]\n\n".encode()


@contextmanager
def serve(path, vision, gufo):
    with UnixStreamServer(str(path), Provider) as server:
        server.route, server.model, server.parts = vision["ROUTE"], vision["MODEL"], vision["user_parts"]
        cases = [(vision["CASES"] | vision["FOLLOWUPS"])[name] for name in CASES]
        images = vision["load_images"]()
        server.expected = [vision["request"](case, images, turn) for turn, case in enumerate(CASES)]
        prompts = [payload["messages"][0]["content"] for payload in server.expected]
        server.prompts = (prompts[0][0]["text"], prompts[1])
        file_refs = "".join(f'<file name="/images/{name}.png"></file>\n' for name in cases[0][0])
        server.first_wire_text = file_refs + server.prompts[0]
        server.gufo, server.wire = gufo, vision["WIRE"]
        server.replies = [json.dumps(case[2], separators=(",", ":")) for case in cases]
        server.images = [images[name]["image_url"]["url"] for name in cases[0][0]]
        server.observed = []
        server.attempted = 0
        server.error = None
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": .025}, daemon=True)
        thread.start()
        try:
            yield server, cases[0][0]
        finally:
            server.shutdown()
            thread.join(2)


def run_turn(package, root, server, context, images=(), session=None):
    gufo = server.gufo
    expected = server.expected[server.turn]
    model = {"id": server.model, "name": "Private fixture", "reasoning": gufo is not None,
             "input": ["text", "image"], "contextWindow": context,
             "maxTokens": expected["max_completion_tokens"] if gufo else 256}
    if gufo is not None:
        model["samplingParams"] = {key: expected[key] for key in ("temperature", "top_p", "top_k", "seed", "response_format")}
    provider = {"baseUrl": f"http://127.0.0.1:{PORT}/v1", "api": "openai-completions", "apiKey": PLACEHOLDER,
                "models": [model]}
    (root / "state/pi/models.json").write_text(json.dumps({"providers": {"vision-fixture": provider}}))
    command = ["/usr/bin/bwrap", "--unshare-net", "--unshare-pid", "--unshare-ipc", "--new-session",
               "--die-with-parent", "--clearenv", "--ro-bind", "/usr", "/usr", "--symlink", "usr/bin", "/bin",
               "--symlink", "usr/lib", "/lib", "--symlink", "usr/lib64", "/lib64", "--proc", "/proc",
               "--dev", "/dev", "--tmpfs", "/tmp", "--ro-bind", str(package / "node_modules"), "/package/node_modules",
               "--ro-bind", str(HERE / "vision-fixtures"), "/images", "--ro-bind", str(root / "provider.sock"), "/provider.sock",
               "--bind", str(root / "state"), "/state", "--ro-bind", str(Path(__file__).resolve()), "/fixture.py",
               "--setenv", "HOME", "/state/home", "--setenv", "PATH", "/usr/bin:/bin", "--setenv", "LANG", "C.UTF-8",
               "--setenv", "PI_CODING_AGENT_DIR", "/state/pi", "--chdir", "/state/home", "--", "/usr/bin/python3",
               "-B", "/fixture.py", "--inside", os.readlink("/proc/self/ns/net"), "/usr/bin/node", f"/package/{ENTRY}",
               "--mode", "json", "--provider", "vision-fixture", "--model", server.model,
               "--thinking", expected["reasoning_effort"] if gufo else "off",
               "--no-tools", "--no-mcp", "--no-extensions", "--no-skills", "--no-prompt-templates", "--no-context-files",
               "--session-dir", "/state/sessions"]
    if session:
        command.extend(("--session", session))
    command.extend(f"@/images/{name}.png" for name in images)
    command.extend(("--", server.prompts[server.turn]))
    result = subprocess.run(command, input=b"", capture_output=True, timeout=100 if gufo else 30)
    require(server.error is None, server.error)
    require(result.returncode == 0, f"Pi exited {result.returncode}: {result.stderr.decode(errors='replace')[-600:]}")
    events = [json.loads(line) for line in result.stdout.splitlines() if line.startswith(b"{")]
    messages = [row["message"] for row in events if row.get("type") == "message_end" and row["message"]["role"] == "assistant"]
    require(len(messages) == 1 and messages[0].get("stopReason") == "stop", "missing completed Pi assistant event")
    visible = "".join(part["text"] for part in messages[0]["content"] if part["type"] == "text")
    if gufo is None:
        require(visible == server.replies[server.turn], "Pi did not return the exact provider text")
    else:
        require(hashlib.sha256(visible.strip().encode()).hexdigest() == gufo.receipts[server.turn]["sha256"],
                "Pi did not deliver the completed native Gufo reply")
        server.replies[server.turn] = visible
    require(len(server.observed) == server.turn + 1, "missing provider request")
    paths = list((root / "state/sessions").rglob("*.jsonl"))
    require(len(paths) == 1, "expected one persisted Pi session")
    return "/state/" + str(paths[0].relative_to(root / "state"))


def main(args):
    vision = runpy.run_path(str(HERE / "gufo-vision.py"))
    if args.check_unloaded:
        hos = vision["load_hos"]()
        for backend in ("gpu", "npu"):
            hos.assert_off(backend)
            require(all(hos.lease_status(name) == "free" for name in (backend, hos.experiment_lock(backend))),
                    f"{backend} model lease or experiment reservation is still held")
        print(json.dumps({"managed_accelerators_unloaded": True, "experiment_leases_released": True}))
        return 0
    package = args.pi_package.resolve(strict=True)
    meta = json.loads((package / PACKAGE / "package.json").read_text())
    lock = json.loads((package / "package-lock.json").read_text())["packages"][str(PACKAGE)]
    require(meta["version"] == lock["version"] == VERSION and lock["integrity"] == INTEGRITY
            and (package / ENTRY).is_file(), "expected the pinned Pi 1.10.0 package")
    gufo = ManagedGufo(vision, args) if args.live else None
    with (gufo.monitor() if gufo else nullcontext()), tempfile.TemporaryDirectory(prefix="hos-pi-vision-") as temp:
        root = Path(temp)
        for name in ("home", "pi", "sessions"):
            (root / "state" / name).mkdir(parents=True, mode=0o700)
        with serve(root / "provider.sock", vision, gufo) as (server, images):
            server.turn = 0
            session = run_turn(package, root, server, args.context, images=images)
            server.turn = 1
            require(run_turn(package, root, server, args.context, session=session) == session, "Pi did not resume the same session")
    report = {"pi": VERSION, "model": vision["MODEL"], "wire_type": "image_url", "mime_type": "image/png",
              "image_sha256_in_order": [vision["IMAGES"][name][0] for name in images], "provider_requests": 2,
              "same_session": True, "text_only_continuation": True, "credentials": "local placeholder only"}
    if gufo is not None:
        results = []
        for case, text, receipt in zip(CASES, server.replies, gufo.receipts, strict=True):
            reply = {"choices": [{"finish_reason": "stop", "message": {"content": text}}], "usage": receipt}
            results.append({"case": case, **receipt, **vision["score_response"](case, reply)})
        report.update(passed=all(row["earned"] == row["possible"] for row in results), invocation=args.invocation,
                      context=args.context, slots=args.slots, speculative=args.speculative,
                      memory_floor_gib=gufo.floor, minimum_host_mem_available_gib=gufo.minimum, results=results)
    print(json.dumps(report, indent=2))
    return 0 if report.get("passed", True) else 1


if __name__ == "__main__":
    if sys.argv[1:2] == ["--inside"]:
        sys.exit(isolated_cli(sys.argv[2], sys.argv[3:]))
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--live", action="store_true", help="use an already-reserved managed Gufo Q8/vision candidate")
    mode.add_argument("--check-unloaded", action="store_true", help="verify managed services and leases after owner cleanup")
    parser.add_argument("--pi-package", type=Path, help="pinned installation root with node_modules and lockfile")
    parser.add_argument("--invocation", help="active managed GPU invocation ID required for --live")
    parser.add_argument("--context", type=int, choices=(262144, 524288), default=262144)
    parser.add_argument("--speculative", choices=("mtp", "dflash2"), default="mtp")
    parser.set_defaults(slots=1, working_context=False)
    args = parser.parse_args()
    if not args.check_unloaded and args.pi_package is None:
        parser.error("--pi-package is required for a Pi run")
    if args.live != bool(args.invocation) or (args.invocation and not re.fullmatch(r"[a-f0-9]{32}", args.invocation)):
        parser.error("--live requires the already-running managed service --invocation")
    os.umask(0o077)
    try:
        sys.exit(main(args))
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        sys.exit(f"Pi vision fixture: {exc}")
