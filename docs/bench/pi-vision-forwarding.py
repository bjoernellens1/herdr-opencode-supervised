#!/usr/bin/env python3
"""Exercise native Pi image input and continuation against a private CPU provider."""

import argparse
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler
import json
import os
from pathlib import Path
import runpy
import socket
from socketserver import UnixStreamServer
import subprocess
import sys
import tempfile
from threading import Thread
import time


HERE = Path(__file__).resolve().parent
VERSION = "1.10.0"
PACKAGE = Path("node_modules/@earendil-works/pi-coding-agent")
ENTRY = PACKAGE / "dist/bundle/cli.js"
INTEGRITY = "sha512-9300XHCA+1ZeRH8QeDhA2JVKhDhRAtyUZ5/goIzDMy0dfmNH+K4/wtLZczrSy10KyULW3c2a6E8XLmHqr6rArg=="
PORT = 38901
PLACEHOLDER = "hos-pi-vision-fixture-only"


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


class Provider(BaseHTTPRequestHandler):
    def setup(self):
        self.request.settimeout(5)
        super().setup()

    def log_message(self, *_):
        pass

    def do_POST(self):
        try:
            require(self.path == self.server.route, "unexpected provider path")
            require(not (set(map(str.lower, self.headers)) & {"api-key", "x-api-key", "cookie", "proxy-authorization"}),
                    "unexpected credential header")
            auth = self.headers.get_all("Authorization") or []
            require(auth in ([], [f"Bearer {PLACEHOLDER}"]), "unexpected provider authorization")
            length = int(self.headers["Content-Length"])
            require(0 < length < 256 << 10, "unexpected request size")
            raw = self.rfile.read(length)
            require(len(raw) == length, "incomplete provider request")
            payload = json.loads(raw)
            turn = self.server.turn
            require(turn == len(self.server.observed), "unexpected provider retry or extra request")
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
        except (OSError, ValueError, KeyError, TypeError) as exc:
            self.server.error = str(exc)
            self.send_error(400, "invalid private fixture request")
            return

        chunk = {"id": f"vision-fixture-{turn}", "model": self.server.model,
                 "object": "chat.completion.chunk", "created": 1}
        content = {**chunk, "choices": [{"index": 0, "delta": {"role": "assistant", "content": self.server.replies[turn]},
                                        "finish_reason": None}]}
        terminal = {**chunk, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 30, "completion_tokens": 10, "total_tokens": 40}}
        raw = f"data: {json.dumps(content)}\n\ndata: {json.dumps(terminal)}\n\ndata: [DONE]\n\n".encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


@contextmanager
def serve(path, vision):
    with UnixStreamServer(str(path), Provider) as server:
        server.route, server.model, server.parts = vision["ROUTE"], vision["MODEL"], vision["user_parts"]
        cases = (vision["CASES"]["mixed"], vision["FOLLOWUPS"]["mixed_followup"])
        images = vision["load_images"]()
        prompts = [vision["request"](case, images, 0)["messages"][0]["content"]
                   for case in ("mixed", "mixed_followup")]
        server.prompts = (prompts[0][0]["text"], prompts[1])
        file_refs = "".join(f'<file name="/images/{name}.png"></file>\n' for name in cases[0][0])
        server.first_wire_text = file_refs + server.prompts[0]
        server.replies = tuple(json.dumps(case[2], separators=(",", ":")) for case in cases)
        server.images = [images[name]["image_url"]["url"] for name in cases[0][0]]
        server.observed = []
        server.error = None
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": .025}, daemon=True)
        thread.start()
        try:
            yield server, cases[0][0]
        finally:
            server.shutdown()
            thread.join(2)


def run_turn(package, root, server, images=(), session=None):
    command = ["/usr/bin/bwrap", "--unshare-net", "--unshare-pid", "--unshare-ipc", "--new-session",
               "--die-with-parent", "--clearenv", "--ro-bind", "/usr", "/usr", "--symlink", "usr/bin", "/bin",
               "--symlink", "usr/lib", "/lib", "--symlink", "usr/lib64", "/lib64", "--proc", "/proc",
               "--dev", "/dev", "--tmpfs", "/tmp", "--ro-bind", str(package / "node_modules"), "/package/node_modules",
               "--ro-bind", str(HERE / "vision-fixtures"), "/images", "--ro-bind", str(root / "provider.sock"), "/provider.sock",
               "--bind", str(root / "state"), "/state", "--ro-bind", str(Path(__file__).resolve()), "/fixture.py",
               "--setenv", "HOME", "/state/home", "--setenv", "PATH", "/usr/bin:/bin", "--setenv", "LANG", "C.UTF-8",
               "--setenv", "PI_CODING_AGENT_DIR", "/state/pi", "--chdir", "/state/home", "--", "/usr/bin/python3",
               "-B", "/fixture.py", "--inside", os.readlink("/proc/self/ns/net"), "/usr/bin/node", f"/package/{ENTRY}",
               "--mode", "json", "--provider", "vision-fixture", "--model", server.model, "--thinking", "off",
               "--no-tools", "--no-mcp", "--no-extensions", "--no-skills", "--no-prompt-templates", "--no-context-files",
               "--session-dir", "/state/sessions"]
    if session:
        command.extend(("--session", session))
    command.extend(f"@/images/{name}.png" for name in images)
    command.extend(("--", server.prompts[server.turn]))
    result = subprocess.run(command, input=b"", capture_output=True, timeout=30)
    require(server.error is None, server.error)
    require(result.returncode == 0, f"Pi exited {result.returncode}: {result.stderr.decode(errors='replace')[-600:]}")
    events = [json.loads(line) for line in result.stdout.splitlines() if line.startswith(b"{")]
    messages = [row["message"] for row in events if row.get("type") == "message_end" and row["message"]["role"] == "assistant"]
    require(len(messages) == 1 and messages[0].get("stopReason") == "stop", "missing completed Pi assistant event")
    require("".join(part["text"] for part in messages[0]["content"] if part["type"] == "text") == server.replies[server.turn],
            "Pi did not return the exact provider text")
    require(len(server.observed) == server.turn + 1, "missing provider request")
    paths = list((root / "state/sessions").rglob("*.jsonl"))
    require(len(paths) == 1, "expected one persisted Pi session")
    return "/state/" + str(paths[0].relative_to(root / "state"))


def main(package):
    package = package.resolve(strict=True)
    meta = json.loads((package / PACKAGE / "package.json").read_text())
    lock = json.loads((package / "package-lock.json").read_text())["packages"][str(PACKAGE)]
    require(meta["version"] == lock["version"] == VERSION and lock["integrity"] == INTEGRITY
            and (package / ENTRY).is_file(), "expected the pinned Pi 1.10.0 package")
    vision = runpy.run_path(str(HERE / "gufo-vision.py"))
    with tempfile.TemporaryDirectory(prefix="hos-pi-vision-") as temp:
        root = Path(temp)
        for name in ("home", "pi", "sessions"):
            (root / "state" / name).mkdir(parents=True, mode=0o700)
        model = {"id": vision["MODEL"], "name": "Private fixture", "reasoning": False,
                 "input": ["text", "image"], "contextWindow": 262144, "maxTokens": 256}
        provider = {"baseUrl": f"http://127.0.0.1:{PORT}/v1", "api": "openai-completions", "apiKey": PLACEHOLDER,
                    "models": [model]}
        (root / "state/pi/models.json").write_text(json.dumps({"providers": {"vision-fixture": provider}}))
        with serve(root / "provider.sock", vision) as (server, images):
            server.turn = 0
            session = run_turn(package, root, server, images=images)
            server.turn = 1
            require(run_turn(package, root, server, session=session) == session, "Pi did not resume the same session")
    print(json.dumps({"pi": VERSION, "model": vision["MODEL"], "wire_type": "image_url", "mime_type": "image/png",
                      "image_sha256_in_order": [vision["IMAGES"][name][0] for name in images], "provider_requests": 2,
                      "same_session": True, "text_only_continuation": True, "credentials": "local placeholder only"}, indent=2))


if __name__ == "__main__":
    if sys.argv[1:2] == ["--inside"]:
        sys.exit(isolated_cli(sys.argv[2], sys.argv[3:]))
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pi-package", required=True, type=Path, help="pinned installation root with node_modules and lockfile")
    args = parser.parse_args()
    os.umask(0o077)
    try:
        main(args.pi_package)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        sys.exit(f"Pi vision fixture: {exc}")
