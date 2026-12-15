"""CPU checks for the opt-in Pi worker's trust and routing boundary."""

import base64
from contextlib import ExitStack
from dataclasses import replace
import fcntl
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import http.client
import io
import json
import os
from pathlib import Path
import pty
import select
import signal
import struct
import subprocess as sp
import sys
import tempfile
import termios
import threading
import time
import unittest
import zlib
from unittest.mock import Mock, patch


with patch.object(sys, "path", [str(Path(__file__).parents[1] / "scripts"), *sys.path]):
    import hos_pi_worker as pi


UUID = "01a269c6-84cd-72b8-9ab1-b3063dae8a02"
PI_TEST_PACKAGE = os.environ.get("HOS_TEST_PI_PACKAGE")
DUMMY_SECRET = "DUMMY_DENIED_WORKSPACE_BYTES"
IMAGE_FIXTURES = Path(__file__).parents[1] / "docs/bench/vision-fixtures"


def wide_png():
    def chunk(kind, data):
        body = kind + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body))

    width, height = 2049, 32
    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    pixels = (b"\x00" + b"\xe7\xf1\xf9" * width) * height
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(pixels)) + chunk(b"IEND", b"")


class PiWorkerTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.stack = stack
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.worktree = self.root / "worktree"
        self.worktree.mkdir()
        (self.worktree / "target.txt").write_text("before\n")
        (self.worktree / "protected.txt").write_text("protected\n")
        package = self.root / "package"
        package.mkdir()
        self.spec = pi.PiWorkerSpec(self.worktree, self.root / "state", package, "implementer",
                                    262144, "medium", 16384, 200, (Path("target.txt"),))

    def test_pi_exposes_only_the_canonical_package_fd(self):
        helper = self.spec.package_prefix / "bin/fd"
        helper.parent.mkdir()

        def run():
            return pi.sandbox(self.spec, self.root, ["/usr/bin/true"])

        self.assertNotIn("/agent/bin/fd", run())
        helper.write_text("#!/bin/sh\nexit 0\n")
        helper.chmod(0o755)
        command = run()
        bound = command.index("/agent/bin/fd")
        self.assertEqual(command[bound - 2:bound + 1], ["--symlink", "/package/bin/fd", "/agent/bin/fd"])
        helper.unlink()
        helper.symlink_to("/usr/bin/true")
        with self.assertRaisesRegex(ValueError, "owned executable at bin/fd"):
            run()

    def test_scoped_existing_writes_and_closed_backend(self):
        identity = pi.validate(self.spec)
        self.assertEqual(identity["writable_files"], ["target.txt"])
        (self.worktree / "outside").symlink_to(self.root)
        (self.root / "secret").write_text("private")
        for spec in (replace(self.spec, backend="http://example.invalid"),
                     replace(self.spec, role="reviewer"),
                     replace(self.spec, writable_files=(Path(".git/config"),)),
                     replace(self.spec, writable_files=(Path("outside/secret"),)),
                     replace(self.spec, writable_files=(Path("new.txt"),)),
                     replace(self.spec, writable_files=(Path("../secret"),)),
                     replace(self.spec, state_dir=self.worktree / "state")):
            with self.subTest(spec=spec), self.assertRaises((ValueError, FileNotFoundError)):
                pi.validate(spec)

    def seed_denied_paths(self):
        for name in (".env", "nested/project.env.local", "private.pem", ".ssh/key", ".gnupg/secret", "nested/.aws/config"):
            path = self.worktree / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(DUMMY_SECRET)
        (self.worktree / ".env.example").write_text("PUBLIC_EXAMPLE")
        (self.worktree / "lure").symlink_to(".env")
        (self.worktree / "outside-dir").symlink_to(self.root)
        (self.worktree / "inside").symlink_to("protected.txt")
        os.link(self.worktree / ".env", self.worktree / "hardlink")
        (self.worktree / "git-alias.txt").write_text(DUMMY_SECRET)

    def test_denied_writes_and_workspace_projection(self):
        self.seed_denied_paths()
        for name in (".env", ".env.example", "nested/project.env.local", "private.pem", ".ssh/key", "nested/.aws/config"):
            with self.subTest(path=name), self.assertRaisesRegex(ValueError, "role policy denies"):
                pi.validate(replace(self.spec, writable_files=(Path(name),)))
        view = self.root / "view"
        policy = pi.role_policy(self.spec.role)
        self.initialize_repo()
        omitted, writable = pi.snapshot_workspace(self.spec, view, policy, self.stack)
        self.assertEqual(list(writable), [Path("target.txt")])
        self.assertEqual((view / ".env.example").read_text(), "PUBLIC_EXAMPLE")
        self.assertEqual((view / "inside").read_text(), "protected\n")
        for name in (".env", "nested/project.env.local", "private.pem", ".ssh", ".gnupg", "nested/.aws",
                     "lure", "outside-dir", "hardlink"):
            with self.subTest(path=name):
                self.assertFalse((view / name).exists())
                self.assertFalse((view / name).is_symlink())
        git = self.root / "git-view"
        head, aliases = pi.git_view(self.worktree, git, policy, omitted)
        self.assertEqual(head, sp.check_output(["git", "rev-parse", "HEAD"], cwd=self.worktree, text=True).strip())
        self.assertEqual(aliases, {Path("git-alias.txt")})
        for name in (".env", "private.pem", ".ssh/key", "git-alias.txt", "hardlink"):
            result = sp.run(["git", "--git-dir", str(git), "show", f"HEAD:{name}"], timeout=5,
                            text=True, capture_output=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertNotIn(DUMMY_SECRET, result.stdout)
        visible = sp.check_output(["git", "--git-dir", str(git), "show", "HEAD:.env.example"], timeout=5, text=True)
        self.assertEqual(visible, "PUBLIC_EXAMPLE")

    def test_exact_native_uuid_and_owner_header(self):
        self.assertTrue(pi.native_uuid(UUID))
        for value in (UUID.upper(), UUID.replace("-", ""), None, UUID.replace("-7", "-4", 1), "ses_native"):
            self.assertFalse(pi.native_uuid(value))
        self.assertIsNone(pi.read_session_id(self.spec))
        self.spec.state_dir.mkdir(mode=0o700)
        sessions = self.spec.state_dir / "sessions"
        sessions.mkdir(mode=0o700)
        pi.write_json(self.spec.state_dir / "owner.json", {"identity": pi.validate(self.spec), "session_id": UUID})
        self.assertIsNone(pi.read_session_id(self.spec))
        path = sessions / ("native_" + UUID + ".jsonl")
        pi.write_json(path, {"type": "session", "version": 3, "id": UUID, "cwd": "/work"})
        self.assertEqual(pi.read_session_id(self.spec), UUID)
        with self.assertRaisesRegex(ValueError, "different assignment"):
            pi.read_session_id(replace(self.spec, effort="off"))
        path.write_text(json.dumps({"type": "session", "version": 3, "id": UUID, "cwd": "/"}) + "\n")
        with self.assertRaisesRegex(ValueError, "identity does not match"):
            pi.read_session_id(self.spec)

    def locks(self, backend="gpu"):
        directory = self.root / "run/hos"
        directory.mkdir(parents=True, exist_ok=True)
        self.stack.enter_context(patch.dict(os.environ, {"XDG_RUNTIME_DIR": str(directory.parent)}))
        worktree_id = hashlib.sha1(str(self.worktree).encode()).hexdigest()[:16]
        return tuple(self.stack.enter_context((directory / (name + ".lock")).open("wb")).fileno()
                     for name in (backend, "agent-" + backend, "wt-" + worktree_id))

    def test_all_exact_owned_leases_are_required(self):
        gpu, agent, worktree = self.locks()
        fcntl.flock(gpu, fcntl.LOCK_EX)
        fcntl.flock(worktree, fcntl.LOCK_EX)
        with self.assertRaisesRegex(ValueError, "agent-gpu"):
            pi.check_leases(self.worktree, (gpu, agent, worktree))
        fcntl.flock(agent, fcntl.LOCK_EX)
        pi.check_leases(self.worktree, (gpu, agent, worktree))

    def test_npu_requires_the_exact_lane_and_pinned_model_policy(self):
        gpu, gpu_agent, worktree = self.locks()
        npu, npu_agent, _ = self.locks("npu")
        for descriptor in (gpu, gpu_agent, worktree, npu):
            fcntl.flock(descriptor, fcntl.LOCK_EX)
        with self.assertRaisesRegex(ValueError, "agent-npu"):
            pi.check_leases(self.worktree, (gpu, gpu_agent, worktree), backend=pi.PiBackend.NPU)
        fcntl.flock(npu_agent, fcntl.LOCK_EX)
        pi.check_leases(self.worktree, (npu, npu_agent, worktree), backend=pi.PiBackend.NPU)
        spec = replace(self.spec, backend=pi.PiBackend.NPU, npu_profile="light", npu_model="qwen3.5:4b",
                       context=32768, effort="off", output_limit=2048)
        self.assertEqual(pi.validate(spec)["npu_model"], "qwen3.5:4b")
        for changed in (replace(spec, npu_model=pi.MODEL), replace(spec, output_limit=4096),
                        replace(spec, shared=True), replace(spec, image_files=(Path("image.png"),))):
            with self.subTest(changed=changed), self.assertRaises(ValueError):
                pi.validate(changed)

    def test_shared_route_requires_the_exact_parent_registration_and_worktree_lease(self):
        gpu, _, worktree = self.locks()
        fcntl.flock(worktree, fcntl.LOCK_EX)
        pi.check_leases(self.worktree, (worktree,), shared=True)
        with self.assertRaisesRegex(ValueError, "only its exact"):
            pi.check_leases(self.worktree, (gpu, worktree), shared=True)
        spec = replace(self.spec, shared=True, context=131072)
        registration = ("test", "a" * 32)
        owner = {"lease": "b" * 32}
        verify = Mock(return_value={"owner": owner})
        hos = {"pi_shared_registration": verify, "pi_shared_owner": lambda: owner, "GATEWAY_PORTS": {"gpu": 18090},
               "PI_SHARED_CHAT": "/observer/pi-shared/v1/chat/completions", "PI_SHARED_HEADERS": ("worker", "token")}
        with patch.object(pi.runpy, "run_path", return_value=hos):
            self.assertEqual(pi.shared_route(spec, registration), (18090, hos["PI_SHARED_CHAT"],
                                                                   {"worker": "test", "token": "a" * 32}))
            verify.assert_called_once_with(*registration, parent=os.getppid(), worktree=self.worktree)
            q8 = replace(spec, context=262144)
            with self.assertRaisesRegex(ValueError, "registered Pi context changed"):
                pi.shared_route(q8, registration)
            verify.return_value["context"] = 262144
            self.assertEqual(pi.shared_route(q8, registration)[0], 18090)
            verify.return_value.pop("context")
            hos["pi_shared_owner"] = lambda: {"lease": "c" * 32}
            with self.assertRaisesRegex(ValueError, "owner changed"):
                pi.shared_route(spec, registration)

    def test_provider_rejects_nontext_and_reports_only_assistant_text(self):
        messages = [{"role": "user", "content": [{"type": "text", "text": "test"}]}]
        self.assertTrue(pi.valid_messages(messages))
        messages[0]["content"].append({"type": "image_url", "image_url": {"url": "https://example.invalid"}})
        self.assertFalse(pi.valid_messages(messages))
        lines = [json.dumps({"type": "message_end", "message": {"role": "assistant", "stopReason": "error",
                 "content": [{"type": "thinking", "thinking": "private"}, {"type": "text", "text": "partial"}]}})]
        output = io.StringIO()
        self.assertTrue(pi.normalized_output(lines, output, UUID))
        partial, failure = map(json.loads, output.getvalue().splitlines())
        self.assertEqual(partial, {"type": "text", "sessionID": UUID, "part": {"text": "partial"}})
        self.assertEqual(failure["type"], "pi_failure")
        self.assertTrue(failure["part"]["text"].startswith("model_error:"))

    def test_raw_tool_call_text_fails_the_worker_turn(self):
        raw_call = '<tool_call>\n<function=exec>\n<parameter=command>\nls\n</parameter>\n</function>\n</tool_call>'
        for answer, rejected in (
            (raw_call, True),
            ("I will inspect the worktree.\n" + raw_call, True),
            ("Example markup:\n```xml\n" + raw_call + "\n```", False),
            ("Reviewed the supplied source. The validation still rejects a mismatch.", False),
        ):
            with self.subTest(answer=answer):
                rows = [json.dumps({"type": "message_end", "message": {"role": "assistant", "stopReason": "stop",
                                   "content": [{"type": "text", "text": answer}]}})]
                output = io.StringIO()
                self.assertEqual(pi.normalized_output(rows, output, UUID), rejected)
                message = json.loads(output.getvalue())["part"]["text"]
                if rejected:
                    self.assertIn("unexecuted tool call", message)
                    self.assertNotIn("<function", message)
                else:
                    self.assertEqual(message, answer)

    def test_pi_turn_requires_a_final_assistant_report(self):
        for stop_reason, answer in (("stop", ""), ("toolUse", "I will inspect the worktree.")):
            with self.subTest(stop_reason=stop_reason):
                rows = [json.dumps({"type": "message_end", "message": {"role": "assistant", "stopReason": stop_reason,
                                   "content": [{"type": "text", "text": answer}]}})]
                output = io.StringIO()
                self.assertTrue(pi.normalized_output(rows, output, UUID))
                self.assertIn("without a final assistant report", output.getvalue())

    def test_truncated_pi_turn_reports_output_limit_even_with_partial_text(self):
        for content in ([], [{"type": "text", "text": "I still need to run the checks."}]):
            with self.subTest(content=content):
                row = {"type": "message_end", "message": {"role": "assistant", "stopReason": "length",
                        "content": content}}
                output = io.StringIO()
                self.assertTrue(pi.normalized_output([json.dumps(row)], output, UUID))
                events = [json.loads(line) for line in output.getvalue().splitlines()]
                failures = [event["part"]["text"] for event in events if event["type"] == "pi_failure"]
                self.assertEqual(len(failures), 1)
                self.assertTrue(failures[0].startswith("output_limit:"))

    def test_blocked_report_marks_the_turn_unsuccessful(self):
        answer = "BLOCKED: docs/LED.md is outside the approved write scope."
        row = {"type": "message_end", "message": {"role": "assistant", "stopReason": "stop",
               "content": [{"type": "text", "text": answer}]}}
        output = io.StringIO()
        self.assertTrue(pi.normalized_output([json.dumps(row)], output, UUID))
        text, failure = map(json.loads, output.getvalue().splitlines())
        self.assertEqual(text["part"]["text"], answer)
        self.assertEqual(failure["type"], "pi_failure")
        self.assertEqual(failure["part"]["text"], "blocked: docs/LED.md is outside the approved write scope.")

    def test_only_exact_initial_user_images_cross_the_relay(self):
        def image(url):
            return {"type": "image_url", "image_url": {"url": url}}

        urls = [pi.PNG_DATA_URL + value for value in ("YQ==", "Yg==")]
        pin = tuple(hashlib.sha256(url.encode()).hexdigest() for url in urls)
        parts = [image(url) for url in urls]
        initial = {"role": "user", "content": parts}
        followup = {"role": "user", "content": "continue"}
        self.assertTrue(pi.valid_messages([initial, followup], pin, require_images=True))
        self.assertTrue(pi.valid_messages([followup], pin))
        self.assertFalse(pi.valid_messages([followup], pin, require_images=True))
        for messages in ([initial | {"content": parts[::-1]}], [initial | {"content": parts[:1]}],
                         [initial | {"content": parts + parts}], [followup, initial],
                         [initial | {"role": "tool"}], [initial | {"content": [image("https://example.invalid")]}],
                         [initial | {"content": [image(pi.PNG_DATA_URL + "Yw=="), parts[1]]}]):
            with self.subTest(messages=messages):
                self.assertFalse(pi.valid_messages(messages, pin))

    def test_image_scope_and_staging_fail_before_model_use(self):
        spec = replace(self.spec, image_files=(Path("screenshot.png"),))
        self.assertEqual(pi.validate(spec)["image_files"], ["screenshot.png"])
        for unsupported in (replace(spec, context=131072), replace(spec, shared=True, context=131072),
                            replace(spec, image_files=(Path(".ssh/private.png"),)),
                            replace(spec, image_files=(Path("../../outside.png"),)),
                            replace(spec, image_files=spec.image_files * 2)):
            with self.subTest(spec=unsupported), self.assertRaises(ValueError):
                pi.validate(unsupported)
        for index, (data, error) in enumerate(((b"not a PNG", "invalid Pi PNG"),
                                                (b"a" * (pi.MAX_IMAGE_BYTES + 1), "combined byte limit"))):
            control = self.root / str(index)
            view = control / "work"
            view.mkdir(parents=True)
            (view / "screenshot.png").write_bytes(data)
            with self.assertRaisesRegex(ValueError, error):
                pi.stage_image_files(control, spec.image_files)
        control = self.root / "linked-image"
        view = control / "work"
        view.mkdir(parents=True)
        (view / "screenshot.png").symlink_to(IMAGE_FIXTURES.resolve() / "dashboard.png")
        with self.assertRaisesRegex(ValueError, "canonical absolute"):
            pi.stage_image_files(control, spec.image_files)
        with (self.worktree / "screenshot.png").open("wb") as stream:
            stream.truncate(pi.MAX_IMAGE_BYTES + 1)
        with self.assertRaisesRegex(ValueError, "combined byte limit"):
            pi.check_image_files(spec)
        projection = self.root / "bounded-projection"
        with self.assertRaisesRegex(ValueError, "combined byte limit"):
            pi.snapshot_workspace(spec, projection, pi.role_policy(spec.role), self.stack, initial_images=True)
        self.assertEqual((projection / "screenshot.png").stat().st_size, 0)

    def test_installed_policy_fallback_is_required(self):
        layout = self.root / "installed"
        policy = layout / "context/managed-chat-opencode.json"
        policy.parent.mkdir(parents=True)
        policy.write_bytes((Path(__file__).parents[1] / "config/opencode.json").read_bytes())
        extension = layout / "hos-numbered-read.mjs"
        extension.write_bytes((Path(__file__).parents[1] / "pi-extensions/hos-numbered-read.mjs").read_bytes())
        control = self.root / "control"
        control.mkdir()
        with patch.object(pi, "SCRIPTS", layout):
            pi.configure(control, self.spec)
            self.assertIn("one bounded code change", (control / "role.txt").read_text())
            self.assertEqual(json.loads((control / "pi/settings.json").read_text())["shellPath"], "/control/shell")
            self.assertEqual((control / extension.name).read_bytes(), extension.read_bytes())
            extension.unlink()
            with self.assertRaisesRegex(ValueError, "trusted HOS numbered-read extension is missing"):
                pi.numbered_read_extension()
            policy.unlink()
            with self.assertRaisesRegex(ValueError, "trusted HOS role policy is missing"):
                pi.configure(self.root, self.spec)

    def test_python_dependencies_are_scoped_to_test_roles(self):
        site = self.root / ".local/lib/python3.14/site-packages"
        site.mkdir(parents=True)
        for name in ("pytest", "_pytest", "pluggy", "sample_client", "sample_client.libs", "unrelated"):
            (site / name).mkdir()
        (site / "packaging").symlink_to(self.worktree, target_is_directory=True)
        (site / "auto-load.pth").write_text("import unrelated\n")
        for role in ("implementer", "tester", "reviewer"):
            control = self.root / role
            control.mkdir()
            spec = replace(self.spec, role=role, python_packages=("sample_client",) if role != "reviewer" else ())
            with self.subTest(role=role), patch.object(Path, "home", return_value=self.root), \
                    patch.object(pi.sp, "check_output", return_value=str(site) + "\n") as discover:
                packages = pi.configure(control, spec)
                command = pi.sandbox(spec, control, ["/control/shell", "-c", "pytest -q"], test_packages=packages)
                if role == "reviewer":
                    discover.assert_not_called()
                    self.assertFalse(packages)
                    self.assertFalse((control / "bin").exists())
                    self.assertNotIn("PYTHONPATH", command)
                    continue
                self.assertEqual({path.name for path in packages},
                                 {"pytest", "_pytest", "pluggy", "sample_client", "sample_client.libs"})
                self.assertTrue((control / "bin/pytest").stat().st_mode & 0o100)
                for path in packages:
                    index = command.index(str(path))
                    self.assertEqual(command[index - 1:index + 2], ["--ro-bind", str(path), "/test-deps/" + path.name])
                self.assertEqual(command[command.index("PYTHONPATH") + 1], "/test-deps")
                self.assertEqual(command[command.index("PYTEST_DISABLE_PLUGIN_AUTOLOAD") + 1], "1")
                self.assertEqual(command[command.index("PYTEST_ADDOPTS") + 1], "-p no:cacheprovider")
        (site / "_pytest").rmdir()
        with patch.object(Path, "home", return_value=self.root), patch.object(
            pi.sp, "check_output", return_value=str(site) + "\n"
        ):
            self.assertEqual(pi.test_user_packages(), ())
            self.assertEqual(pi.test_user_packages(("sample_client",)),
                             (site / "sample_client", site / "sample_client.libs"))
            (site / "sample_client").rmdir()
            (site / "sample_client").symlink_to(self.worktree, target_is_directory=True)
            with self.assertRaisesRegex(ValueError, "missing or unsafe: sample_client"):
                pi.test_user_packages(("sample_client",))

        identity = pi.validate(replace(self.spec, python_packages=("sample_client",)))
        self.assertEqual(identity["python_packages"], ["sample_client"])
        self.assertNotIn("python_packages", pi.validate(self.spec))
        for role, names in (("reviewer", ("sample_client",)), ("documenter", ("sample_client",)),
                            ("implementer", ("../sample_client",)), ("implementer", ("a.b",)),
                            ("tester", ("sample_client", "sample_client"))):
            with self.subTest(role=role, names=names), self.assertRaises(ValueError):
                pi.validate_python_packages(role, names)

    def initialize_repo(self):
        for args in (["init", "-q"], ["add", "."],
                     ["-c", "user.name=Pi fixture", "-c", "user.email=pi@example.invalid", "commit", "-qm", "seed"]):
            sp.run(["git", *args], cwd=self.worktree, check=True, timeout=10)

    @unittest.skipUnless(PI_TEST_PACKAGE, "set HOS_TEST_PI_PACKAGE to exercise the pinned local Pi")
    def test_explicit_python_package_import_failure_precedes_inference(self):
        dependency = self.root / "sample_client"
        dependency.mkdir()
        (dependency / "__init__.py").write_text("import missing_fixture_dependency\n")
        spec = replace(self.spec, package_prefix=Path(PI_TEST_PACKAGE), python_packages=(dependency.name,))
        self.initialize_repo()
        leases = self.locks()
        for descriptor in leases:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
        output = io.StringIO()
        with patch.object(pi, "test_user_packages", return_value=(dependency,)), \
                patch.object(pi, "model_relay", side_effect=AssertionError("inference started")):
            result = pi.run(spec, "Read the sample.", output, io.StringIO(), lease_fds=leases)
        self.assertEqual(result.status, 1)
        self.assertIsNone(result.session_id)
        error = json.loads(output.getvalue())
        self.assertEqual(error["type"], "pi_failure")
        self.assertIn("python_dependency:", error["part"]["text"])
        self.assertIn("sample_client", error["part"]["text"])

    @unittest.skipUnless(PI_TEST_PACKAGE, "set HOS_TEST_PI_PACKAGE to exercise the pinned local Pi")
    def test_native_assignment_accepts_a_typed_message_while_working(self):
        spec = replace(self.spec, package_prefix=Path(PI_TEST_PACKAGE), effort="off")
        self.initialize_repo()
        leases = self.locks()
        for descriptor in leases:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
        input_fd, pane_fd = pty.openpty()
        for descriptor in (input_fd, pane_fd):
            self.stack.callback(os.close, descriptor)
        requests = []
        typed = "Use the typed continuation marker"
        fcntl.ioctl(pane_fd, termios.TIOCSWINSZ, struct.pack("HHHH", 30, 120, 0, 0))
        finished = threading.Event()
        resized = threading.Event()
        editor_rendered = threading.Event()
        editor_before_submit = threading.Event()
        screen = bytearray()

        def capture_terminal():
            while not finished.is_set():
                if select.select([input_fd], [], [], .1)[0]:
                    screen.extend(os.read(input_fd, 65536))
                    frames = screen.split(b"\x1b[?2026l")
                    for frame in frames[:-1]:
                        if b"\x1b[2J" in frame and b"\x1b[12;1H" in frame and b"\x1b[13;1H" not in frame:
                            resized.set()
                        if resized.is_set() and typed.encode() in frame:
                            editor_rendered.set()

        class FakeGufo(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                requests.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                if len(requests) == 1:
                    fcntl.ioctl(pane_fd, termios.TIOCSWINSZ, struct.pack("HHHH", 12, 72, 0, 0))
                    resized.wait(2)
                    os.write(input_fd, typed.encode())
                    if editor_rendered.wait(2):
                        editor_before_submit.set()
                    os.write(input_fd, b"\r")
                    time.sleep(.15)
                    calls = (
                        ("pane-read", "read", {"path": "target.txt"}),
                        ("pane-revision", "bash", {"command": "git rev-parse HEAD"}),
                        ("pane-compound", "bash", {"command": "git rev-parse HEAD && git status --short"}),
                    )
                    delta = {"tool_calls": [
                        {"index": i, "id": identifier, "type": "function",
                         "function": {"name": name, "arguments": json.dumps(arguments)}}
                        for i, (identifier, name, arguments) in enumerate(calls)
                    ]}
                    reason = "tool_calls"
                else:
                    delta, reason = {"content": "Report after typed guidance."}, "stop"
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                for values in ({"delta": delta}, {"delta": {}, "finish_reason": reason}):
                    row = {"id": "pane-test", "object": "chat.completion.chunk", "created": 1, "model": pi.MODEL,
                           "choices": [{"index": 0, "finish_reason": None, **values}]}
                    self.wfile.write(f"data: {json.dumps(row)}\n\n".encode())
                self.wfile.write(b"data: [DONE]\n\n")

        with ThreadingHTTPServer(("127.0.0.1", 0), FakeGufo) as upstream:
            thread = threading.Thread(target=upstream.serve_forever)
            thread.start()
            display = threading.Thread(target=capture_terminal)
            display.start()
            relay = pi.model_relay

            def fixture(*args, target, **kwargs):
                return relay(*args, target=(upstream.server_port, "/v1/chat/completions", {}), **kwargs)

            try:
                output = io.StringIO()
                with patch.object(pi, "model_relay", side_effect=fixture), tempfile.TemporaryFile(mode="w+") as logs:
                    result = pi.run(spec, "Read the sample.", output, logs, timeout=15, lease_fds=leases, pane_fd=pane_fd)
            finally:
                finished.set()
                display.join(2)
                upstream.shutdown()
                thread.join(2)
        self.assertEqual(result.status, 0)
        self.assertTrue(resized.is_set(), "Pi did not redraw at the smaller pane size")
        self.assertTrue(editor_before_submit.is_set(), "Pi did not render typed text before submission")
        self.assertIn(b"Read the sample.", screen)
        self.assertIn(b"Report after typed guidance.", screen)
        head = sp.check_output(["git", "rev-parse", "HEAD"], cwd=self.worktree, text=True).strip()
        self.assertIn(f"at Git HEAD {head} and projected it at /work", json.dumps(requests[0]["messages"]))
        results = {row["tool_call_id"]: json.dumps(row["content"]) for row in requests[1]["messages"]
                   if row["role"] == "tool"}
        self.assertIn(head, results["pane-revision"])
        self.assertIn("Run one allowed command per call from /work", results["pane-compound"])
        self.assertIn(typed, json.dumps(requests[1]["messages"]))
        self.assertIn("Pi is reading target.txt.", output.getvalue())
        self.assertIn("Report after typed guidance.", output.getvalue())

    @unittest.skipUnless(PI_TEST_PACKAGE, "set HOS_TEST_PI_PACKAGE to exercise the pinned local Pi")
    def test_native_npu_uses_fastflowlm_wire_and_continues_exact_session(self):
        spec = replace(self.spec, package_prefix=Path(PI_TEST_PACKAGE), backend=pi.PiBackend.NPU,
                       npu_profile="light", npu_model="qwen3.5:4b", context=32768, effort="off", output_limit=2048)
        self.initialize_repo()
        leases = self.locks("npu")
        for descriptor in leases:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
        requests = []

        class FakeFastFlowLM(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                requests.append((self.path, self.headers["X-Session-Id"], body))
                if len(requests) == 3:
                    error = {"message": "Prompt does not fit in the context window: 39283 new prompt tokens "
                                        "on top of the 2348 already held exceed the context length of 32768 tokens",
                             "type": "invalid_request_error", "code": 400, "param": "private provider detail"}
                    self.send_response(400)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(json.dumps(error).encode())
                    return
                packet = {"id": "native-pi-npu", "object": "chat.completion.chunk", "created": 1,
                          "model": spec.npu_model, "choices": [{"index": 0, "finish_reason": "stop",
                                                               "delta": {"content": "verified private NPU turn"}}]}
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                self.wfile.write(f"data: {json.dumps(packet)}\n\ndata: [DONE]\n\n".encode())

        upstream = self.stack.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), FakeFastFlowLM))
        thread = threading.Thread(target=upstream.serve_forever, kwargs={"poll_interval": .02})
        thread.start()
        self.stack.callback(thread.join, 2)
        self.stack.callback(upstream.shutdown)
        connect = http.client.HTTPConnection

        def private_connection(host, port, **kwargs):
            self.assertEqual((host, port), ("127.0.0.1", 18081))
            return connect(host, upstream.server_port, **kwargs)

        with patch.object(http.client, "HTTPConnection", side_effect=private_connection), tempfile.TemporaryFile() as logs:
            first = pi.run(spec, "Remember the private NPU seed", io.StringIO(), logs, timeout=16, lease_fds=leases)
            self.assertEqual(first.status, 0)
            self.assertTrue(pi.native_uuid(first.session_id))
            transcript = pi.native_session(spec.state_dir / "sessions", first.session_id)
            prefix = transcript.read_bytes()
            second = pi.run(spec, "Recall the first turn", io.StringIO(), logs, timeout=16,
                            lease_fds=leases, session_id=first.session_id)
            failure_log = io.StringIO()
            failed = pi.run(spec, "Trigger a scripted context overflow", failure_log, logs, timeout=16,
                            lease_fds=leases, session_id=first.session_id)
        self.assertEqual(second, first)
        self.assertNotEqual(failed.status, 0)
        self.assertEqual(failed.session_id, first.session_id)
        self.assertIn("context_exhausted: The model needed 41,631 tokens for a 32,768-token context.",
                      failure_log.getvalue())
        self.assertNotIn("private provider detail", failure_log.getvalue())
        self.assertTrue(transcript.read_bytes().startswith(prefix))
        self.assertEqual(len(requests), 3)
        for route, session, body in requests:
            self.assertEqual((route, session), ("/v1/chat/completions", first.session_id))
            self.assertEqual((body["model"], body["max_tokens"], body["chat_template_kwargs"]),
                             ("qwen3.5:4b", 2048, {"enable_thinking": False}))
            self.assertNotIn("reasoning_effort", body)
        self.assertIn("Remember the private NPU seed", json.dumps(requests[1][2]["messages"]))

    @unittest.skipUnless(PI_TEST_PACKAGE, "set HOS_TEST_PI_PACKAGE to exercise the pinned local Pi")
    def test_native_npu_caps_discovery_batches_and_reopens_reads_after_write(self):
        spec = replace(self.spec, package_prefix=Path(PI_TEST_PACKAGE), backend=pi.PiBackend.NPU,
                       npu_profile="light", npu_model="qwen3.5:4b", context=32768, effort="off", output_limit=2048)
        source = self.worktree / "source.txt"
        line = "fixture source line with enough content to exercise a bounded read\n"
        source.write_text(line * 400 + "END_OF_UNBOUNDED_READ\n")
        self.initialize_repo()
        leases = self.locks("npu")
        for descriptor in leases:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
        requests = []
        actions = [
            [("read", {"path": "source.txt"})] * 12,
            [("read", {"path": "protected.txt"})],
            [("write", {"path": "target.txt", "content": "updated after inspection\n"})],
            [("read", {"path": "protected.txt"})],
        ]

        class FakeFastFlowLM(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                step = len(requests)
                requests.append(body["messages"])
                if step < len(actions):
                    delta = {"tool_calls": [
                        {"index": index, "id": f"discovery-{step}-{index}", "type": "function",
                         "function": {"name": name, "arguments": json.dumps(arguments)}}
                        for index, (name, arguments) in enumerate(actions[step])
                    ]}
                    reason = "tool_calls"
                else:
                    delta, reason = {"content": "Verified scoped write after bounded inspection."}, "stop"
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                for values in ({"delta": delta}, {"delta": {}, "finish_reason": reason}):
                    row = {"id": "discovery-test", "object": "chat.completion.chunk", "created": 1,
                           "model": spec.npu_model, "choices": [{"index": 0, "finish_reason": None, **values}]}
                    self.wfile.write(f"data: {json.dumps(row)}\n\n".encode())
                self.wfile.write(b"data: [DONE]\n\n")

        upstream = self.stack.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), FakeFastFlowLM))
        thread = threading.Thread(target=upstream.serve_forever, kwargs={"poll_interval": .02})
        thread.start()
        self.stack.callback(thread.join, 2)
        self.stack.callback(upstream.shutdown)
        connect = http.client.HTTPConnection

        def private_connection(host, port, **kwargs):
            self.assertEqual((host, port), ("127.0.0.1", 18081))
            return connect(host, upstream.server_port, **kwargs)

        with patch.object(http.client, "HTTPConnection", side_effect=private_connection), tempfile.TemporaryFile() as logs:
            output = io.StringIO()
            result = pi.run(spec, "Inspect, update only target.txt, and report.", output, logs, timeout=16, lease_fds=leases)

        self.assertEqual(result.status, 0)
        self.assertEqual(len(requests), 5)
        first_results = [row["content"] for row in requests[1] if row["role"] == "tool"]
        self.assertEqual(len(first_results), 12)
        self.assertTrue(all(isinstance(text, str) for text in first_results))
        preview = next(text for text in first_results if "1: fixture source line" in text)
        self.assertLessEqual(len(preview.split("\n\n[", 1)[0].encode()), 2048)
        self.assertIn("HOS shortened this result.", preview)
        self.assertIn("offset=", preview)
        self.assertFalse(any("END_OF_UNBOUNDED_READ" in text for text in first_results))
        self.assertLessEqual(sum(text.count(line.strip()) * len(line) for text in first_results), 16384)
        denied = next(row["content"] for row in requests[2] if row.get("tool_call_id") == "discovery-1-0")
        self.assertIn("BLOCKED", denied)
        self.assertNotIn("protected\n", denied)
        allowed = next(row["content"] for row in requests[4] if row.get("tool_call_id") == "discovery-3-0")
        self.assertIn("1: protected", allowed)
        self.assertEqual((self.worktree / "target.txt").read_text(), "updated after inspection\n")
        self.assertIn("Pi is reading source.txt.", output.getvalue())
        self.assertIn("Verified scoped write", output.getvalue())

    @unittest.skipUnless(PI_TEST_PACKAGE, "set HOS_TEST_PI_PACKAGE to exercise the pinned local Pi")
    def test_native_standalone_pi_refuses_truncated_terminal_and_resumes(self):
        spec = replace(self.spec, package_prefix=Path(PI_TEST_PACKAGE), effort="off", output_limit=256)
        self.initialize_repo()
        leases = self.locks()
        for descriptor in leases:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
        requests = []

        class FakeGufo(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_):
                pass

            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                requests.append(self.headers["X-Session-Id"])
                truncated = len(requests) == 1
                answer = "uncommitted partial answer" if truncated else "verified private recall"

                def event(text, reason):
                    packet = {"id": "private-pi", "object": "chat.completion.chunk", "created": 1, "model": pi.MODEL,
                              "choices": [{"index": 0, "finish_reason": reason, "delta": text}]}
                    return f"data: {json.dumps(packet)}\n\n".encode()

                body = event({"content": answer}, None) + event({}, "stop") + b"data: [DONE]\n\n"
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Connection", "close")
                self.send_header("Content-Length", str(len(body) + 1 if truncated else len(body)))
                self.end_headers()
                self.wfile.write(body)

        upstream = self.stack.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), FakeGufo))
        thread = threading.Thread(target=upstream.serve_forever, kwargs={"poll_interval": .02})
        thread.start()
        self.stack.callback(thread.join, 2)
        self.stack.callback(upstream.shutdown)
        relay = pi.model_relay

        def direct_fixture(*args, target, **kwargs):
            self.assertIsNone(target)
            return relay(*args, target=(upstream.server_port, "/v1/chat/completions", {}), **kwargs)

        with patch.object(pi, "model_relay", side_effect=direct_fixture), tempfile.TemporaryFile() as diagnostics:
            failed = pi.run(spec, "Private interrupted turn", io.StringIO(), diagnostics, timeout=12, lease_fds=leases)
            self.assertEqual(failed.status, 1)
            self.assertIsNotNone(failed.session_id)
            transcript = pi.native_session(spec.state_dir / "sessions", failed.session_id)
            prefix = transcript.read_bytes()
            assistants = [row["message"] for row in map(json.loads, prefix.splitlines())
                          if row.get("type") == "message" and row.get("message", {}).get("role") == "assistant"]
            self.assertEqual([message.get("stopReason") for message in assistants], ["error"])
            output = io.StringIO()
            resumed = pi.run(spec, "Private explicit continuation", output, diagnostics, session_id=failed.session_id,
                             timeout=12, lease_fds=leases)
        self.assertEqual((resumed.status, resumed.session_id), (0, failed.session_id))
        self.assertTrue(transcript.read_bytes().startswith(prefix))
        self.assertIn("verified private recall", output.getvalue())
        self.assertEqual(requests, [failed.session_id, failed.session_id])

    @unittest.skipUnless(PI_TEST_PACKAGE, "set HOS_TEST_PI_PACKAGE to exercise the pinned local Pi")
    def test_native_vision_resume_replays_only_the_approved_initial_attachments(self):
        images = (Path("dashboard.png"), Path("latency.png"))
        expected = []
        for image, data in zip(images, (wide_png(), (IMAGE_FIXTURES / "latency.png").read_bytes())):
            (self.worktree / image).write_bytes(data)
            expected.append(pi.PNG_DATA_URL + base64.b64encode(data).decode())
        spec = replace(self.spec, package_prefix=Path(PI_TEST_PACKAGE), image_files=images, writable_files=())
        self.initialize_repo()
        locks = self.locks()
        for fd in locks:
            fcntl.flock(fd, fcntl.LOCK_EX)
        requests = []

        class FakeGufo(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                requests.append((self.headers.get("X-Session-Id"), request["messages"]))
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                packet = {"id": "vision-test", "object": "chat.completion.chunk", "created": 1, "model": pi.MODEL,
                          "choices": [{"index": 0, "finish_reason": "stop", "delta": {"content": "private vision reply"}}]}
                self.wfile.write(f"data: {json.dumps(packet)}\n\ndata: [DONE]\n\n".encode())

        relay = pi.model_relay
        with ThreadingHTTPServer(("127.0.0.1", 0), FakeGufo) as upstream:
            thread = threading.Thread(target=upstream.serve_forever)
            thread.start()

            def private_target(*args, target, **kwargs):
                self.assertIsNone(target)
                return relay(*args, target=(upstream.server_port, "/v1/chat/completions", {}), **kwargs)

            try:
                with patch.object(pi, "model_relay", side_effect=private_target):
                    output = io.StringIO()
                    first = pi.run(spec, "Inspect both attachments.", output, sys.stderr, timeout=20, lease_fds=locks)
                    self.assertEqual(first.status, 0)
                    (self.worktree / images[0]).unlink()
                    (self.worktree / images[1]).write_bytes(b"changed after the approved first turn")
                    second = pi.run(spec, "Continue with the original attachments.", output, sys.stderr,
                                    session_id=first.session_id, timeout=20, lease_fds=locks)
                    self.assertEqual(second, first)
                    self.assertEqual(pi.read_session_id(spec), first.session_id)
            finally:
                upstream.shutdown()
                thread.join(2)
        self.assertEqual([session for session, _ in requests], [first.session_id, first.session_id])
        first_users, second_users = ([row["content"] for row in messages if row["role"] == "user"]
                                     for _, messages in requests)
        self.assertEqual(len(first_users), 1)
        self.assertEqual(len(second_users), 2)
        self.assertEqual(first_users[0], second_users[0])
        self.assertEqual([part["image_url"]["url"] for part in first_users[0] if part["type"] == "image_url"], expected)
        self.assertNotIn("image_url", json.dumps(second_users[1]))
        self.assertEqual(output.getvalue().count("private vision reply"), 2)

    @unittest.skipUnless(PI_TEST_PACKAGE, "set HOS_TEST_PI_PACKAGE to exercise the pinned local Pi")
    def test_native_shared_resume_uses_only_the_pinned_gateway_route_and_never_retries_refusal(self):
        spec = replace(self.spec, package_prefix=Path(PI_TEST_PACKAGE), context=131072, shared=True)
        self.initialize_repo()
        _, _, worktree = self.locks()
        fcntl.flock(worktree, fcntl.LOCK_EX)
        requests = []
        route = "/observer/pi-shared/v1/chat/completions"

        class FakeGateway(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                requests.append((self.path, self.headers["X-Session-Id"], self.headers["X-HOS-Shared-Registration"], request))
                if self.headers["X-HOS-Shared-Registration"] == "3" * 32:
                    return self.send_error(503)
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                packet = {"id": "fixture", "object": "chat.completion.chunk", "created": 1, "model": pi.MODEL,
                          "choices": [{"index": 0, "finish_reason": "stop", "delta": {"content": "fixture reply"}}]}
                self.wfile.write(f"data: {json.dumps(packet)}\n\ndata: [DONE]\n\n".encode())

        with ThreadingHTTPServer(("127.0.0.1", 0), FakeGateway) as gateway:
            thread = threading.Thread(target=gateway.serve_forever, kwargs={"poll_interval": .02})
            thread.start()
            try:
                def target(_spec, registration):
                    return gateway.server_port, route, {"X-HOS-Shared-Registration": registration[1]}

                def turn(prompt, token, session=None):
                    return pi.run(spec, prompt, io.StringIO(), sys.stderr, session_id=session, timeout=20,
                                  lease_fds=(worktree,), shared_registration=("shared", token * 32))

                with patch.object(pi, "shared_route", side_effect=target):
                    first = turn("Shared seed", "1")
                    resumed = turn("Shared next turn", "2", first.session_id)
                    refused = turn("Refused once", "3", first.session_id)
                self.assertEqual((first.status, resumed, refused.status), (0, first, 1))
                self.assertEqual(pi.read_session_id(spec), first.session_id)
            finally:
                gateway.shutdown()
                thread.join(2)
        self.assertEqual([row[:3] for row in requests], [(route, first.session_id, token * 32) for token in "123"])
        self.assertIn("Shared seed", json.dumps(requests[1][3]["messages"]))

    @unittest.skipUnless(PI_TEST_PACKAGE, "set HOS_TEST_PI_PACKAGE to exercise the pinned local Pi")
    def test_native_fresh_and_resume_through_private_cpu_relay(self):
        spec = replace(self.spec, package_prefix=Path(PI_TEST_PACKAGE))
        self.seed_denied_paths()
        self.initialize_repo()
        locks = self.locks()
        for fd in locks:
            fcntl.flock(fd, fcntl.LOCK_EX)
        requests = []
        progress = threading.Event()
        observed_before_reply = []
        continuation = "Mock continuation"
        resumed_requests = []

        class Output(io.StringIO):
            def write(self, text):
                if "Pi is running bash." in text:
                    progress.set()
                return super().write(text)

        class FakeGufo(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                requests.append((self.headers.get("X-Session-Id"), request))
                if len(requests) == 2:
                    observed_before_reply.append(progress.wait(2))
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                calls = (("bash", {"command": "git rev-parse HEAD"}),
                         ("read", {"path": ".env"}),
                         ("read", {"path": "lure"}),
                         ("read", {"path": "git-alias.txt"}),
                         ("bash", {"command": "cat nested/.aws/config"}),
                         ("bash", {"command": "git show HEAD:.env"}),
                         ("bash", {"command": "python3 -c 'from pathlib import Path; print(Path(\"hardlink\").read_text())'"}),
                         ("read", {"path": ".env.example"}),
                         ("write", {"path": "protected.txt", "content": "blocked"}))
                index = len(requests) - 1
                resumed = any(message["role"] == "user" and continuation in str(message["content"])
                              for message in request["messages"])
                tool = None
                if resumed:
                    resumed_requests.append(request)
                    if len(resumed_requests) == 1:
                        tool = ("write", {"path": "target.txt", "content": "authorized"})
                elif index < len(calls):
                    tool = calls[index]
                if tool is not None:
                    name, parameters = tool
                    delta = {"tool_calls": [{"index": 0, "id": f"call_{index}", "type": "function",
                                             "function": {"name": name, "arguments": json.dumps(parameters)}}]}
                    finish = "tool_calls"
                else:
                    delta, finish = {"content": "native mock reply"}, "stop"
                for packet in ({"delta": delta}, {"delta": {}, "finish_reason": finish}):
                    chunk = {"id": "test", "object": "chat.completion.chunk", "created": 1, "model": pi.MODEL,
                             "choices": [{"index": 0, "finish_reason": None, **packet}]}
                    self.wfile.write(("data: " + json.dumps(chunk) + "\n\n").encode())
                self.wfile.write(b"data: [DONE]\n\n")

        with ThreadingHTTPServer(("127.0.0.1", 0), FakeGufo) as upstream:
            thread = threading.Thread(target=upstream.serve_forever)
            thread.start()
            native_connection = http.client.HTTPConnection

            def mocked_connection(host, port, **kwargs):
                self.assertEqual((host, port), ("127.0.0.1", 18080))
                return native_connection(host, upstream.server_port, **kwargs)

            try:
                with patch.object(http.client, "HTTPConnection", side_effect=mocked_connection):
                    output = Output()
                    first = pi.run(spec, "Mock first turn", output, sys.stderr, timeout=20, lease_fds=locks)
                    self.assertEqual(first.status, 1)
                    self.assertIn("BLOCKED: Pi's write or edit tool was denied access", output.getvalue())
                    self.assertEqual((self.worktree / "target.txt").read_text(), "before\n")
                    self.assertEqual(pi.read_session_id(spec), first.session_id)
                    with self.assertRaisesRegex(ValueError, "resume its exact"):
                        pi.run(spec, "Wrong session", output, sys.stderr, session_id=UUID, timeout=20, lease_fds=locks)
                    next_turn = pi.run(spec, continuation, output, sys.stderr, session_id=first.session_id,
                                       timeout=20, lease_fds=locks)
                    self.assertEqual((next_turn.status, next_turn.session_id), (0, first.session_id))
                    self.assertEqual(output.getvalue().count("native mock reply"), 1)
            finally:
                upstream.shutdown()
                thread.join(2)
        self.assertEqual((self.worktree / "protected.txt").read_text(), "protected\n")
        self.assertEqual((self.worktree / "target.txt").read_text(), "authorized")
        self.assertEqual(len(resumed_requests), 2)
        self.assertEqual(observed_before_reply, [True])
        for sid, request in requests:
            self.assertEqual((sid, request["reasoning_effort"], request["max_tokens"]),
                             (first.session_id, "medium", 16384))
        for _, request in requests:
            self.assertNotIn(DUMMY_SECRET, json.dumps(request))
        self.assertEqual((self.worktree / ".env").read_text(), DUMMY_SECRET)
        self.assertIn("1: PUBLIC_EXAMPLE", json.dumps(requests[8][1]))

    @unittest.skipUnless(PI_TEST_PACKAGE, "set HOS_TEST_PI_PACKAGE to exercise the pinned local Pi")
    def test_cancelled_driver_retires_nested_pi_and_relay(self):
        self.initialize_repo()
        locks = self.locks()
        for fd in locks:
            fcntl.flock(fd, fcntl.LOCK_EX)
        opened, disconnected = threading.Event(), threading.Event()

        class FakeGufo(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                opened.set()
                self.connection.settimeout(8)
                try:
                    if self.connection.recv(1) == b"":
                        disconnected.set()
                except ConnectionResetError:
                    disconnected.set()

        def descendants(pid):
            try:
                children = Path(f"/proc/{pid}/task/{pid}/children").read_text().split()
            except FileNotFoundError:
                return []
            return [child for child in children] + [item for child in children for item in descendants(child)]

        def live(pid):
            try:
                return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] != "Z"
            except FileNotFoundError:
                return False

        with ThreadingHTTPServer(("127.0.0.1", 0), FakeGufo) as upstream:
            thread = threading.Thread(target=upstream.serve_forever)
            thread.start()
            command = (
                "import http.client, os, sys; "
                "sys.path.insert(0, sys.argv.pop(1)); "
                "port=int(sys.argv.pop(1)); "
                "original=http.client.HTTPConnection; "
                "http.client.HTTPConnection=lambda host, unused, **kw: original(host, port, **kw); "
                "import hos_pi_worker; os.umask(0o077); raise SystemExit(hos_pi_worker.main())"
            )
            scripts = Path(__file__).resolve().parents[1] / "scripts"
            argv = [sys.executable, "-B", "-c", command, str(scripts), str(upstream.server_port),
                    "--worktree", str(self.worktree), "--state-dir", str(self.spec.state_dir),
                    "--package-prefix", PI_TEST_PACKAGE, "--role", "reviewer", "--context", "262144",
                    "--effort", "high", "--output-limit", "16384", "--step-limit", "20"]
            for fd in locks:
                argv.extend(("--lease-fd", str(fd)))
            with tempfile.TemporaryFile() as logs:
                driver = sp.Popen(argv, stdin=sp.PIPE, stdout=logs, stderr=logs, pass_fds=locks, start_new_session=True)
                try:
                    driver.stdin.write(b"Cancel this mocked turn")
                    driver.stdin.close()
                    self.assertTrue(opened.wait(15))
                    nested = descendants(driver.pid)
                    self.assertTrue(any("node" in Path(f"/proc/{pid}/cmdline").read_text() for pid in nested if live(pid)))
                    os.killpg(driver.pid, signal.SIGTERM)
                    self.assertEqual(driver.wait(5), -signal.SIGTERM)
                    self.assertTrue(disconnected.wait(4))
                    deadline = time.monotonic() + 4
                    while any(map(live, nested)) and time.monotonic() < deadline:
                        time.sleep(.025)
                    self.assertFalse(any(map(live, nested)), f"Pi or relay still live after parent exit: {nested}")
                finally:
                    if driver.poll() is None:
                        driver.kill()
                        driver.wait(4)
                    upstream.shutdown()
                    thread.join(2)


if __name__ == "__main__":
    unittest.main()
