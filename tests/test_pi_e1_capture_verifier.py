import json
import os
from pathlib import Path
import runpy
import tempfile
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
VERIFY = runpy.run_path(str(ROOT / "docs/bench/hos-local-first-e1-pi-verify.py"))
FROZEN = VERIFY["FROZEN"]
SHA = VERIFY["sha"]
SESSION = "019b0000-00ab-7000-8000-0123456789ab"
WORKER = "019b0000-00ac-7000-8000-0123456789ab"
PROMPT = b"Read the approved evidence.\n"
ANSWER = b"Supervisor answer."
CHILD_ANSWER = "Child source evidence."
CORE, ACT, GATE = "a" * 32, "b" * 32, "c" * 32
INDEX = "d" * 64
CID = "9" * 64
CONTAINER = "hos-gufo-native-chain-" + "7" * 12


def json_bytes(row):
    return (json.dumps(row, sort_keys=True) + "\n").encode()


def bound(raw):
    return {"bytes": len(raw), "sha256": SHA(raw)}


def content(text):
    return [{"type": "text", "text": text}]


def assistant(text=None, name=None, arguments=None, call_id="call-1"):
    parts = content(text) if name is None else [
        {"type": "toolCall", "name": name, "arguments": arguments, "id": call_id},
    ]
    return {"role": "assistant", "provider": "hos", "model": "hos-qwen4", "api": "openai-completions",
            "stopReason": "toolUse" if name else "stop", "content": parts}


def tool_result(name, result, call_id="call-1", error=False):
    return {"role": "toolResult", "toolCallId": call_id, "toolName": name,
            "isError": error, "content": content(json.dumps(result))}


def tape(session, prompt, messages):
    rows = [{"type": "session", "cwd": "/work", "id": session, "version": 3}]
    nodes = [{"type": "model_change", "provider": "hos", "modelId": "hos-qwen4"},
             {"type": "thinking_level_change", "thinkingLevel": "xhigh"}]
    nodes.extend({"type": "message", "message": message} for message in (
        {"role": "system", "content": ""},
        {"role": "user", "content": content(prompt.decode())}, *messages,
    ))
    for index, row in enumerate(nodes, 1):
        rows.append(dict(row, id=f"{index:08x}", parentId=None if index == 1 else f"{index-1:08x}"))
    return b"".join(map(json_bytes, rows))


def metric(session, timestamp):
    return {"t": timestamp, "backend": "gpu", "source": "agent", "status": 200,
            "reported_pi_session_sha256": SHA(session.encode()), "prompt_tokens": 15, "completion_tokens": 4,
            "reasoning_tokens": 0}


class VerifyPiE1(unittest.TestCase):
    def setUp(self):
        place = tempfile.TemporaryDirectory()
        self.addCleanup(place.cleanup)
        self.root = Path(place.name).resolve()
        self.cap, self.checkout, self.child, self.common = (
            self.root / name for name in ("capture", "checkout", "worker", "git-common")
        )
        for path in (self.cap, self.checkout, self.child, self.common, self.cap / "sessions"):
            path.mkdir(mode=0o700)
        self.relative = f"sessions/2026-12-14T01-02-03-233Z_{SESSION}.jsonl"
        self.patch = patch.dict(FROZEN, {
            "frozen_checkout": lambda path: INDEX if path in (self.checkout, self.child) else "unfrozen",
            "frozen_input": lambda _: PROMPT,
            "command": lambda *args: os.fsencode(self.common) + b"\n",
        })
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.ready = {"id": ACT, "project": "fixture", "local_holder": "local:fixture", "terminal": "t1",
                      "generation": 1, "harness": "pi", "version": 1, "backend": "gpu", "profile": "q8",
                      "provider": "hos", "model": "hos-qwen4", "effort": "xhigh", "session_id": SESSION,
                      "session_file": self.relative, "extension_sha256": "e" * 64,
                      **{key: {"pid": index + 10, "start": "123"}
                         for index, key in enumerate(("launcher", "sandbox", "native"))}}
        self.activation = {key: self.ready[key] for key in ("id", "project", "local_holder", "terminal", "generation",
                                                            "backend", "profile")}
        self.activation.update(trigger="bootstrap", state="active", worktree=str(self.checkout), revision=FROZEN["REVISION"])
        self.children = {}

    def write(self, relative, raw):
        path = self.cap / relative
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        path.write_bytes(raw)
        path.chmod(0o600)
        return SHA(raw)

    def seal(self, messages, metrics, *, prefix=b"{}", journal_count=None):
        raw = tape(SESSION, PROMPT, messages)
        prefix += b"\n"
        gateway = prefix + b"".join(map(json_bytes, metrics))
        count = len(metrics) if journal_count is None else journal_count
        journal = b"".join(json_bytes({"_SYSTEMD_INVOCATION_ID": GATE, "_SYSTEMD_USER_UNIT": "hos-gpu.service",
                                      "MESSAGE": f"request=r{index+1} event=received method=POST "
                                                 "path=/v1/chat/completions body_bytes=100"})
                           for index in range(count))
        self.window = {"version": 1, "source_revision": FROZEN["REVISION"], "prompt_sha256": FROZEN["PROMPT"],
                       "source_index_sha256": INDEX, "core": CORE, "invocation": GATE,
                       "activation_sha256": self.write("activation.json", json_bytes(self.activation)),
                       "ready_sha256": self.write("ready.json", json_bytes(self.ready)),
                       "transcript": {"before": bound(b""), "after": bound(raw)},
                       "gateway": {"before": bound(prefix), "after": bound(gateway)},
                       "gufo_sha256": self.write("gufo.jsonl", journal), "children": self.children}
        self.write(self.relative, raw)
        self.write("answer.txt", ANSWER)
        self.write("gateway.jsonl", gateway)
        self.write("window.json", json_bytes(self.window))

    def verify(self):
        return VERIFY["verify"](self.cap, self.checkout, self.root / "assignment.txt")

    def test_only_complete_reported_usage_is_counted(self):
        self.seal([assistant(ANSWER.decode())], [metric(SESSION, 1)])
        result = self.verify()
        self.assertEqual((result["answer_sha256"], result["native_requests"]), (SHA(ANSWER), 1))
        self.assertEqual((result["local_prompt_tokens"], result["local_generated_tokens"]), (15, 4))
        self.assertIsNone(result["cached_prompt_tokens"])
        self.assertEqual(result["sessions"], {SHA(SESSION.encode()): 1})
        raw = (self.cap / "gateway.jsonl").read_bytes()
        tampered = b"[]\n" + raw[3:]
        self.write("gateway.jsonl", tampered)
        self.window["gateway"]["after"] = bound(tampered)
        self.write("window.json", json_bytes(self.window))
        with self.assertRaisesRegex(ValueError, "append-only"):
            self.verify()

    def test_wrong_unattributed_or_omitted_requests_refuse_capture(self):
        for rows, count in ([], 0), ([metric(WORKER, 1)], 1), ([metric(SESSION, 1)], 2), (
            [{"t": 1, "backend": "gpu", "source": "agent", "status": 200}], 1,
        ):
            with self.subTest(rows=rows, count=count):
                self.seal([assistant(ANSWER.decode())], rows, journal_count=count)
                with self.assertRaisesRegex(ValueError, "counts do not match|unattributed"):
                    self.verify()

    def test_native_gufo_unit_and_container_mirror_one_received_post(self):
        record = {"_SYSTEMD_INVOCATION_ID": GATE, "_SYSTEMD_USER_UNIT": "hos-gpu.service",
                  "MESSAGE": "request=r1 event=received method=POST path=/v1/chat/completions body_bytes=100"}
        unit = dict(record, _TRANSPORT="stdout", SYSLOG_IDENTIFIER="gpu-server")
        podman = dict(record, _TRANSPORT="journal", SYSLOG_IDENTIFIER="hos-gufo")
        original, mirror = json_bytes(unit), json_bytes(podman)
        self.assertEqual(VERIFY["invocation_posts"](original + mirror, GATE), {"r1"})
        self.assertEqual(VERIFY["invocation_posts"](mirror + original, GATE), {"r1"})
        for invalid in (original + original, original + mirror + mirror,
                        original + mirror.replace(b"body_bytes=100", b"body_bytes=200"),
                        original + mirror.replace(b"/v1/chat/completions", b"/v1/completions")):
            with self.subTest(invalid=invalid):
                with self.assertRaisesRegex(ValueError, "Gufo POST"):
                    VERIFY["invocation_posts"](invalid, GATE)

    def private_container(self):
        self.seal([assistant(ANSWER.decode())], [metric(SESSION, 1)])
        self.window.pop("invocation")
        owner = {"cid": CID, "pid": 1100, "start": "123", "uid": 1000, "boot_id": "d" * 32,
                 "container_name": CONTAINER, "cgroup": f"/user.slice/user-1000.slice/libpod-{CID}.scope/container",
                 "podman_config_sha256": SHA(b"pinned config")}
        rows = [dict(CONTAINER_ID_FULL=CID, CONTAINER_ID=CID[:12], CONTAINER_NAME=CONTAINER,
                     SYSLOG_IDENTIFIER=CONTAINER, _TRANSPORT="journal", _UID="1000", _BOOT_ID=owner["boot_id"],
                     MESSAGE=f"2026-12-14 06:30:42 [INFO] [http] {message}\n")
                for message in (
                    "request=r2 event=received method=GET path=/health body_bytes=0",
                    "request=r3 event=received method=POST path=/v1/chat/completions body_bytes=2899",
                    "request=r3 event=completed method=POST path=/v1/chat/completions "
                    "status=200 duration_ms=3428.1 outcome=completed prompt_tokens=738",
                )]
        receipt = {"version": 1, "identity": owner, "slot_drained": True, "requests": [
            {"request_id": "r3", "request_bytes": 2899, "request_sha256": SHA(b"body"), "response_sha256": SHA(b"stream")}
        ]}
        return rows, receipt

    def seal_container(self, rows, receipt):
        self.window["gufo_sha256"] = self.write("gufo.jsonl", b"".join(map(json_bytes, rows)))
        receipt["journal_sha256"] = self.window["gufo_sha256"]
        self.window["physical"] = {"container_id": CID, "sha256": self.write("host-owned.json", json_bytes(receipt))}
        self.write("window.json", json_bytes(self.window))

    def test_private_container_reports_only_native_joined_posts(self):
        rows, receipt = self.private_container()
        self.seal_container(rows, receipt)
        result = self.verify()
        self.assertEqual(result["native_requests"], 1)
        self.assertEqual(result["physical"], self.window["physical"])

    def test_private_container_requires_disjoint_metadata_and_sealed_host_receipt(self):
        rows, receipt = self.private_container()
        self.seal_container(rows, receipt)
        self.window["invocation"] = GATE
        self.write("window.json", json_bytes(self.window))
        with self.assertRaisesRegex(ValueError, "window contract"):
            self.verify()
        self.window.pop("invocation")
        self.write("window.json", json_bytes(self.window))
        self.write("host-owned.json", json_bytes(dict(receipt, slot_drained=False)))
        with self.assertRaisesRegex(ValueError, "host receipt changed"):
            self.verify()
        self.write("host-owned.json", json_bytes(receipt))
        self.write("gufo.jsonl", b"")
        with self.assertRaisesRegex(ValueError, "journal changed"):
            self.verify()

    def test_private_container_refuses_unowned_native_rows(self):
        for field, replacement in (("CONTAINER_ID_FULL", CID[:12]), ("CONTAINER_ID_FULL", "1" * 64),
                                   ("CONTAINER_NAME", "hos-gufo"), ("SYSLOG_IDENTIFIER", "hos-gufo"),
                                   ("_TRANSPORT", "stdout"), ("_UID", "0"), ("_BOOT_ID", "b" * 32)):
            with self.subTest(field=field, replacement=replacement):
                rows, receipt = self.private_container()
                rows[1][field] = replacement
                self.seal_container(rows, receipt)
                with self.assertRaisesRegex(ValueError, "another private container or host"):
                    self.verify()

    def test_private_container_requires_native_receive_and_completion(self):
        for change in (None, "size", "route", "status", "replay", "order", "receipt_order"):
            with self.subTest(change=change):
                rows, receipt = self.private_container()
                if change is None:
                    rows.pop()
                elif change == "size":
                    receipt["requests"][0]["request_bytes"] = 123
                elif change == "route":
                    rows[1]["MESSAGE"] = rows[1]["MESSAGE"].replace("/v1/chat/completions", "/v1/completions")
                elif change == "status":
                    rows[2]["MESSAGE"] = rows[2]["MESSAGE"].replace("status=200", "status=429")
                elif change == "replay":
                    rows.append(rows[2])
                elif change == "order":
                    rows[1], rows[2] = rows[2], rows[1]
                else:
                    receipt["requests"].insert(0, dict(receipt["requests"][0], request_id="r4"))
                    rows.extend(dict(row, MESSAGE=row["MESSAGE"].replace("request=r3", "request=r4")) for row in rows[1:])
                self.seal_container(rows, receipt)
                with self.assertRaisesRegex(ValueError, "private Gufo (POST|journal)"):
                    self.verify()

    def test_private_container_requires_pinned_host_identity_and_request_hashes(self):
        for field, replacement in (("cgroup", f"/tmp/libpod-{CID}.scope/../wrong"), ("cgroup", "/user.slice/foreign"),
                                   ("pid", True), ("start", "0"), ("cid", "0" * 64),
                                   ("podman_config_sha256", "unverified")):
            with self.subTest(field=field, replacement=replacement):
                rows, receipt = self.private_container()
                receipt["identity"][field] = replacement
                self.seal_container(rows, receipt)
                with self.assertRaisesRegex(ValueError, "private Gufo (host process identity|process cgroup|container identity)"):
                    self.verify()
        rows, receipt = self.private_container()
        receipt["requests"][0]["response_sha256"] = None
        self.seal_container(rows, receipt)
        with self.assertRaisesRegex(ValueError, "private Gufo host request"):
            self.verify()

    def delegated(self, result_change=None):
        action_id, worker_name = "e1-explore", "e1-explorer"
        task = PROMPT.decode()
        pi = {"package": "/pinned/pi", "writable_files": [], "resume_action_id": None, "session_id": None}
        payload = {"cwd": str(self.child), "git_common_dir": str(self.common), "expected_head": FROZEN["REVISION"],
                   "name": worker_name, "role": "explorer", "task": task, "mode": "shared-gpu-q8-pi", "pi": pi}
        request = dict(payload, project="fixture", holder="local:fixture", generation=1, core=CORE, parent="t1",
                       activation_id=ACT, action_id=action_id)
        digest = SHA(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode())
        target = f"worktree:{CORE}:{SHA(os.fsencode(self.child))}"
        action = {"id": action_id, "project": "fixture", "holder": "local:fixture", "generation": 1, "kind": "spawn",
                  "state": "applied", "target": target, "payload_sha256": digest, "reference": CORE + ":t2"}
        report_id = SHA(json.dumps(["hos-scoped-pi", "fixture", action_id], separators=(",", ":")).encode())[:32]
        body = f"Pi action {action_id}, native session {WORKER}.\n{CHILD_ANSWER}"
        child_tape = tape(WORKER, (VERIFY["WORKER_LEAD"] + task).encode(), [assistant(CHILD_ANSWER)])
        provenance = dict(
            project="fixture", action_id=action_id, report_id=report_id, reference=CORE + ":t2", target=target,
            worker=worker_name, generation=1, report_sha256=SHA(body.encode()),
        )
        custody = dict(provenance, session=WORKER, evidence=[len(child_tape), 1, 2, SHA(child_tape)])
        provenance.update(holder="local:fixture", payload_sha256=digest, activation=ACT, parent="t1")
        if result_change:
            provenance.update(result_change)
        prefix = f"children/{action_id}"
        (self.cap / "children").mkdir(mode=0o700, exist_ok=True)
        self.children[action_id] = {
            name: self.write(f"{prefix}/{name}.json", json_bytes(row))
            for name, row in (("request", request), ("action", action), ("custody", custody))
        }
        self.children[action_id]["transcript"] = self.write(f"{prefix}/transcript.jsonl", child_tape)
        spawn = {"action_id": action_id, "role": "explorer", "name": worker_name, "task": task,
                 "expected_head": FROZEN["REVISION"], "harness": "pi"}
        result = {"spawn_action_id": action_id}
        return [assistant(name="hos_spawn", arguments=spawn), tool_result("hos_spawn", action),
                assistant(name="hos_worker_result", arguments=result, call_id="call-2"),
                tool_result("hos_worker_result", {"provenance": provenance, "untrusted_report": body}, call_id="call-2"),
                assistant(ANSWER.decode())]

    def test_exact_approved_child_joins_once_to_its_report_and_usage(self):
        messages = self.delegated()
        rows = [metric(SESSION, 1), metric(WORKER, 2), metric(SESSION, 3), metric(SESSION, 4)]
        self.seal(messages, rows)
        result = self.verify()
        self.assertEqual(result["sessions"], {SHA(SESSION.encode()): 3, SHA(WORKER.encode()): 1})
        self.assertEqual(result["native_requests"], 4)
        self.seal(messages, [rows[0], rows[0], *rows[2:]])
        with self.assertRaisesRegex(ValueError, "duplicate|unattributed"):
            self.verify()
        self.seal(self.delegated({"parent": "t3"}), rows)
        with self.assertRaisesRegex(ValueError, "result provenance"):
            self.verify()
