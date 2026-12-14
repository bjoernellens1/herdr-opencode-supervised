"""CPU verification of strict native Mac Pi continuation benchmark scoring."""

import json
import os
from pathlib import Path
import runpy
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch


ROOT = Path(__file__).resolve().parents[1]
FIXTURE = runpy.run_path(str(ROOT / "docs/bench/mac-pi-omlx-continuation.py"))
SOURCE = ROOT / "scripts/hos-plan-attribution"
SESSION = "01a269f8-6f84-719e-930f-a4c5803ba2c4"
REVIEW_SESSION = "01a269f8-6f85-71a7-98e9-937a2649b241"


def lines(*records):
    return "".join(json.dumps(record) + "\n" for record in records).encode()


def user(prompt):
    return {"type": "message", "message": {"role": "user", "content": [{"type": "text", "text": prompt}]}}


def assistant(answer):
    return {"type": "message", "message": {"role": "assistant", "content": [{"type": "text", "text": answer}]}}


class MacPiContinuationTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.workspace = self.root / "source"
        self.workspace.mkdir()
        self.sessions = self.root / "sessions"
        self.sessions.mkdir()
        self.record = self.sessions / f"native_{SESSION}.jsonl"
        self.first = lines(
            {"type": "session", "id": SESSION, "version": 3, "cwd": str(self.workspace)},
            user("repair"), assistant("EDITED"),
        )
        self.tail = lines(user("continue"), assistant("CONTINUED"))
        self.record.write_bytes(self.first)
        self.record.chmod(0o600)

    def test_pinned_functional_edits_and_safe_code_execution_boundary(self):
        original = SOURCE.read_bytes()
        first, final = FIXTURE["approved_sources"](original)
        check = FIXTURE["functional_checks"]
        self.assertEqual(len(check(original, first, continued=False)), 5)
        self.assertEqual(len(check(original, final, continued=True)), 7)
        with patch("builtins.exec", side_effect=AssertionError("unapproved code ran")):
            with self.assertRaisesRegex(ValueError, "approved immutable-source edit"):
                check(original, final + b"\nraise SystemExit(4)\n", continued=True)
            with self.assertRaisesRegex(ValueError, "approved immutable-source edit"):
                check(original, first, continued=True)

    def test_continuation_requires_exact_old_bytes_inode_session_and_prompt(self):
        capture = FIXTURE["session_record"]
        previous = capture(self.sessions, self.workspace, "repair")
        with self.record.open("ab") as stream:
            stream.write(self.tail)
        advanced = capture(self.sessions, self.workspace, "continue", previous)
        self.assertEqual(advanced["id"], SESSION)
        self.assertEqual(advanced["bytes"], self.first + self.tail)
        self.record.write_bytes(self.first.replace(b"repair", b"edited") + self.tail)
        with self.assertRaisesRegex(ValueError, "complete prefix"):
            capture(self.sessions, self.workspace, "continue", previous)

        self.record.write_bytes(self.first + self.tail + lines(user("unexpected")))
        with self.assertRaisesRegex(ValueError, "exactly the requested turn"):
            capture(self.sessions, self.workspace, "continue", previous)

        replacement = self.sessions / "replacement"
        replacement.write_bytes(self.first + self.tail)
        replacement.chmod(0o600)
        os.replace(replacement, self.record)
        with self.assertRaisesRegex(ValueError, "complete prefix"):
            capture(self.sessions, self.workspace, "continue", previous)

    def test_provider_usage_and_tools_are_scored_per_native_turn(self):
        usage = {"input": 312, "output": 4, "cacheRead": 101, "cacheWrite": 0, "totalTokens": 417}
        answer = {"type": "message_end", "message": {"role": "assistant", "provider": "hos",
                   "model": FIXTURE["MODEL"], "api": "openai-completions",
                   "usage": usage, "stopReason": "stop", "content": [{"type": "text", "text": "EDITED"}]}}
        results = [{"type": "tool_execution_end", "toolName": tool, "isError": False} for tool in ("read", "edit")]
        score = FIXTURE["parse_turn"](lines(*results, answer), ["read", "edit"])
        self.assertTrue(score["native_metadata_passed"])
        self.assertEqual(score["native_usage"], [usage])
        self.assertEqual(score["answer"], "EDITED")
        mismatched = {**answer, "message": {**answer["message"], "provider": "unknown"}}
        self.assertFalse(FIXTURE["parse_turn"](lines(*results, mismatched), ["read", "edit"])["native_metadata_passed"])
        self.assertFalse(FIXTURE["parse_turn"](lines(*results, answer), ["read"])["native_metadata_passed"])

    def test_optional_ls_preserves_required_read_and_fails_on_any_tool_error(self):
        usage = {"input": 1, "output": 1, "cacheRead": 0, "cacheWrite": 0, "totalTokens": 2}
        answer = {"type": "message_end", "message": {"role": "assistant", "provider": "hos", "model": FIXTURE["MODEL"],
                  "api": "openai-completions", "usage": usage, "stopReason": "stop",
                  "content": [{"type": "text", "text": "yes no yes no no"}]}}
        read = {"type": "tool_execution_end", "toolName": "read", "isError": False}
        ls = {"type": "tool_execution_end", "toolName": "ls", "isError": False}
        parse = FIXTURE["parse_turn"]
        for events, passed in (((ls, read), True), ((read,), True), ((ls,), False), (({**ls, "isError": True}, read), False)):
            with self.subTest(events=events):
                turn = parse(lines(*events, answer), ("read",), allowed_tools=("read", "ls"))
                self.assertEqual(turn["native_metadata_passed"], passed)

    def test_review_checks_exact_file_and_result_covering_requested_lines(self):
        target = self.workspace / "hos-plan-attribution"
        source = ("\n".join(f"  row {number}" for number in range(1, 60)) + "\n").encode()
        selected = "\n".join(source.decode().split("\n")[13:55])
        selected += "\n\n[5 more lines in file. Use offset=56 to continue.]"

        def call(token, path, text, failed=False):
            return ({"type": "tool_execution_start", "toolName": "read", "toolCallId": token,
                     "args": {"path": str(path), "offset": 14, "limit": 42}},
                    {"type": "tool_execution_end", "toolName": "read", "toolCallId": token, "isError": failed,
                     "result": {"content": [{"type": "text", "text": text}]}})

        trace = FIXTURE["review_reads"](lines(*call("1", target.name, selected), *call("2", ".", "EISDIR: directory", True),
                                             *call("3", "..", "EPERM: protected", True),
                                             *call("4", target.parent / "other", selected),
                                             *call("5", target, selected.replace("  row 35", "row 35"))), target, source)
        self.assertEqual(trace["read_errors"], {"directory": 1, "protected": 1, "other": 0})
        self.assertEqual(trace["paired_tool_calls"], 5)
        self.assertEqual(trace["unpaired_tool_calls"], 0)
        self.assertEqual(trace["verified_reads"], [{"first_line": 14, "last_line": 55,
                                                    "result_sha256": FIXTURE["sha"](selected.encode())}])

    def test_frozen_review_runs_both_arms_with_same_workspace_and_strict_receipts(self):
        evidence = self.root / "evidence"
        evidence.mkdir()
        created = []

        def fake_arm(base, runtime, original, port, editable, *, review_discovery, context):
            self.assertFalse(editable)
            self.assertEqual(original, b"immutable")
            self.assertEqual(context, 8192)
            base.mkdir()
            workspace = base / "source"
            target = workspace / "hos-plan-attribution"
            created.append((base, workspace, review_discovery))

            def turn(prompt, label, directory, *, required_tools):
                self.assertEqual(prompt, FIXTURE["REVIEW"])
                self.assertEqual(required_tools, ("read",))
                (directory / f"{label}.native.jsonl").write_bytes(label.encode())
                return {"exit": 0, "answer": "yes no yes no no" if review_discovery else "yes no no no no",
                        "native_metadata_passed": True, "native_usage": [{"input": 1, "output": 1}]}

            return SimpleNamespace(workspace=workspace, target=target, sessions=base / "sessions",
                                   tools=["read", "ls"] if review_discovery else ["read"],
                                   verify_sandbox=Mock(), versions=Mock(), turn=turn, source=lambda: original)

        namespace = FIXTURE["compare_review_tools"].__globals__
        native = Mock(side_effect=({"id": "stock", "bytes": b"stock"}, {"id": "candidate", "bytes": b"candidate"}))
        check_listener = Mock()
        proof = {"verified_reads": [{}], "unpaired_tool_calls": 0}
        with patch.dict(namespace, PiArm=fake_arm, sample_memory=lambda: {"level": 1},
                        session_record=native, review_reads=lambda *_: proof), \
                patch.dict(namespace["SMOKE"], check_listener=check_listener):
            result = FIXTURE["compare_review_tools"](SimpleNamespace(approved_local_listener=True, listener_pid=123),
                                                     self.root, b"immutable", evidence, self.root / "canary", 19990, 18990)
        self.assertEqual(created[0][:2], created[1][:2])
        self.assertEqual([arm[2] for arm in created], [False, True])
        self.assertEqual(check_listener.call_count, 2)
        self.assertTrue(result["review-read"]["measurement_valid"])
        self.assertFalse(result["review-read"]["accepted"])
        self.assertTrue(result["review-read-ls"]["accepted"])
        for label, receipt in result.items():
            saved = json.loads((evidence / f"{label}.receipt.json").read_bytes())
            self.assertEqual(saved, receipt)
            digest = saved.pop("receipt_sha256")
            self.assertEqual(digest, FIXTURE["sha"](json.dumps(saved, sort_keys=True, separators=(",", ":")).encode()))

    def test_explicit_source_runs_one_stock_read_and_requires_exact_range_and_clean_tools(self):
        _, final = FIXTURE["approved_sources"](SOURCE.read_bytes())
        source_lines = final.decode().split("\n")
        selected = "\n".join(source_lines[13:55])
        selected += f"\n\n[{len(source_lines) - 55} more lines in file. Use offset=56 to continue.]"
        requested = {"path": "hos-plan-attribution", "offset": 14, "limit": 42}
        label = "review-explicit-source"
        prompt = FIXTURE["EXPLICIT_REVIEW"]
        self.assertIn('path "hos-plan-attribution", offset 14, and limit 42', prompt)
        self.assertEqual(prompt.replace(
            'Call read with path "hos-plan-attribution", offset 14, and limit 42.',
            "Use read on lines 14 through 55."), FIXTURE["REVIEW"])
        cases = (
            ("exact", requested, selected, False, "yes no yes no no", True),
            ("whole-file", {"path": requested["path"]}, final.decode(), False, "yes no yes no no", False),
            ("tool-error", requested, selected, True, "yes no yes no no", False),
            ("wrong-answer", requested, selected, False, "yes no no no no", False),
        )
        for case, arguments, content, failed_read, answer, accepted in cases:
            with self.subTest(case=case):
                evidence = self.root / case
                evidence.mkdir()

                def tool_pair(token, arguments, text, failed=False):
                    return (
                        {"type": "tool_execution_start", "toolName": "read", "toolCallId": token, "args": arguments},
                        {"type": "tool_execution_end", "toolName": "read", "toolCallId": token, "isError": failed,
                         "result": {"content": [{"type": "text", "text": text}]}},
                    )

                def turn(arm, task, name, directory, *, required_tools):
                    self.assertEqual((task, name, directory, required_tools), (prompt, label, evidence, ("read",)))
                    self.assertEqual(arm.tools, ["read"])
                    self.assertFalse(arm.editable)
                    self.assertEqual(list(arm.sessions.iterdir()), [])
                    model = json.loads((arm.state / "pi/models.json").read_bytes())["providers"]["hos"]["models"][0]
                    self.assertEqual(model["samplingParams"], {"temperature": 0, "seed": FIXTURE["REVIEW_SEED"]})
                    self.assertEqual((model["contextWindow"], model["maxTokens"], model["reasoning"]), (8192, 384, False))
                    arm.target.chmod(0o600)
                    native = arm.sessions / f"native_{SESSION}.jsonl"
                    native.write_bytes(lines({"type": "session", "id": SESSION, "version": 3, "cwd": str(arm.workspace)},
                                             user(prompt), assistant(answer)))
                    native.chmod(0o600)
                    events = tool_pair("source", arguments, content)
                    if failed_read:
                        events += tool_pair("directory", {"path": "."}, "EISDIR: directory", failed=True)
                    message = dict(assistant(answer)["message"], provider="hos", model=FIXTURE["MODEL"],
                                   api="openai-completions", stopReason="stop",
                                   usage={"input": 1, "output": 1, "cacheRead": 0, "cacheWrite": 0, "totalTokens": 2})
                    stdout = lines(*events, {"type": "message_end", "message": message})
                    (directory / f"{label}.native.jsonl").write_bytes(stdout)
                    return {"exit": 0, **FIXTURE["parse_turn"](stdout, required_tools, allowed_tools=arm.tools)}

                arm_class = FIXTURE["PiArm"]
                namespace = FIXTURE["compare_review_tools"].__globals__
                with patch.object(arm_class, "turn", autospec=True, side_effect=turn) as native_turn, \
                        patch.object(arm_class, "versions"), patch.object(arm_class, "verify_sandbox"), \
                        patch.dict(namespace, sample_memory=lambda: {"level": 1}), \
                        patch.dict(namespace["SMOKE"], check_listener=Mock()):
                    receipts = FIXTURE["compare_review_tools"](
                        SimpleNamespace(approved_local_listener=True, listener_pid=123), self.root, final,
                        evidence, self.root / "canary", 19990, 18990, explicit_source=True)
                self.assertEqual(list(receipts), [label])
                self.assertEqual(native_turn.call_count, 1)
                receipt = receipts[label]
                self.assertEqual(receipt["accepted"], accepted)
                self.assertEqual(receipt["session_id"], SESSION)
                self.assertEqual(receipt["prompt"], prompt)
                self.assertEqual(receipt["prompt_sha256"], FIXTURE["sha"](prompt.encode()))
                self.assertEqual(receipt["source_sha256"], FIXTURE["sha"](final))
                saved = json.loads((evidence / f"{label}.receipt.json").read_bytes())
                self.assertEqual(saved, json.loads(json.dumps(receipt)))
                digest = saved.pop("receipt_sha256")
                self.assertEqual(digest, FIXTURE["sha"](json.dumps(saved, sort_keys=True, separators=(",", ":")).encode()))

    def test_combined_gate_reviews_the_resumed_edit_in_a_distinct_native_session(self):
        original = SOURCE.read_bytes()
        first, final = FIXTURE["approved_sources"](original)
        edit, continued = FIXTURE["FIRST"], FIXTURE["CONTINUE"]
        explicit = FIXTURE["EXPLICIT_REVIEW"]
        review_label = FIXTURE["EXPLICIT_REVIEW_LABEL"]
        native_usage = {"input": 312, "output": 4, "cacheRead": 101, "cacheWrite": 0, "totalTokens": 417}
        wide_usage = {"input": 8629, "output": 4, "cacheRead": 573, "cacheWrite": 0, "totalTokens": 9206}
        source_lines = final.decode().split("\n")
        selected = "\n".join(source_lines[13:55])
        selected += f"\n\n[{len(source_lines) - 55} more lines in file. Use offset=56 to continue.]"

        for case, reviewer, patch_bytes in (("passing", REVIEW_SESSION, final), ("same-session", SESSION, final),
                                             ("changed-patch", REVIEW_SESSION, final + b"\n"),
                                             ("wide-passing", REVIEW_SESSION, final), ("wide-short", REVIEW_SESSION, final)):
            with self.subTest(case=case):
                wide = case.startswith("wide-")
                accepted = case in ("passing", "wide-passing")
                continued_prompt = FIXTURE["wide_continuation"]() if wide else continued
                context = 16384 if wide else 8192
                evidence = self.root / case
                evidence.mkdir()
                invocations = []

                def turn(arm, prompt, label, directory, previous=None, *, required_tools=None):
                    self.assertEqual(directory, evidence)
                    model = json.loads((arm.state / "pi/models.json").read_bytes())["providers"]["hos"]["models"][0]
                    self.assertEqual((model["contextWindow"], model["maxTokens"]), (context, 384))
                    invocations.append((label, prompt, arm.workspace))
                    session = reviewer if label == review_label else SESSION
                    transcript = arm.sessions / f"native_{session}.jsonl"
                    if label == review_label:
                        self.assertEqual((arm.target.read_bytes(), required_tools, previous), (final, ("read",), None))
                        self.assertFalse(arm.editable)
                        self.assertEqual(arm.tools, ["read"])
                        answer = "yes no yes no no"
                        events = [
                            {"type": "tool_execution_start", "toolName": "read", "toolCallId": "source",
                             "args": {"path": SOURCE.name, "offset": 14, "limit": 42}},
                            {"type": "tool_execution_end", "toolName": "read", "toolCallId": "source", "isError": False,
                             "result": {"content": [{"type": "text", "text": selected}]}},
                        ]
                    else:
                        self.assertTrue(arm.editable)
                        self.assertEqual(arm.tools, ["read", "edit"])
                        if label == "edit":
                            self.assertIsNone(previous)
                            self.assertEqual(arm.target.read_bytes(), original)
                            arm.target.write_bytes(first)
                            answer = "EDITED"
                        else:
                            self.assertEqual((arm.target.read_bytes(), previous["path"], previous["id"]),
                                             (first, transcript, SESSION))
                            self.assertEqual(transcript.read_bytes(), previous["bytes"])
                            arm.target.write_bytes(patch_bytes)
                            answer = "CONTINUED BRONZE" if wide else "CONTINUED"
                        events = [{"type": "tool_execution_end", "toolName": name, "isError": False}
                                  for name in arm.tools]
                    arm.target.chmod(0o600)
                    if previous is None:
                        self.assertEqual(list(arm.sessions.iterdir()), [])
                        transcript.write_bytes(lines({"type": "session", "id": session, "version": 3,
                                                      "cwd": str(arm.workspace)}))
                        transcript.chmod(0o600)
                    with transcript.open("ab") as stream:
                        stream.write(lines(user(prompt), assistant(answer)))
                    message = dict(assistant(answer)["message"], provider="hos", model=FIXTURE["MODEL"],
                                   api="openai-completions", stopReason="stop",
                                   usage=wide_usage if case == "wide-passing" and label == "continue" else native_usage)
                    stdout = lines(*events, {"type": "message_end", "message": message})
                    (directory / f"{label}.native.jsonl").write_bytes(stdout)
                    return {"exit": 0, "wall_seconds": 1.0,
                            **FIXTURE["parse_turn"](stdout, required_tools or arm.tools, allowed_tools=arm.tools)}

                args = SimpleNamespace(approved_local_listener=True, listener_pid=123, port=18990, source=SOURCE,
                                       review_discovery=False, review_explicit_source=False,
                                       combined_explicit_source=not wide, combined_16k_context=wide,
                                       context_adapter_sha256="a" * 64)
                arm_class = FIXTURE["PiArm"]
                namespace = FIXTURE["run"].__globals__
                attestation = Mock()
                with patch.object(arm_class, "turn", autospec=True, side_effect=turn), \
                        patch.object(arm_class, "versions"), patch.object(arm_class, "verify_sandbox"), \
                        patch.dict(namespace, sample_memory=lambda: {"level": 1, "swap_mib": 0}), \
                        patch.dict(namespace["SMOKE"], check_listener=Mock()):
                    result = FIXTURE["run"](args, self.root, original, evidence,
                                            check_listener=attestation if wide else None)

                self.assertEqual(result["accepted"], accepted)
                self.assertEqual(result["context"], context)
                self.assertEqual(result["order"], ["edit", "continue", review_label])
                self.assertEqual([item[1] for item in invocations[:2]], [edit, continued_prompt])
                self.assertEqual(invocations[0][2], invocations[1][2])
                self.assertEqual(result["turns"]["edit"]["session_id"], SESSION)
                if case in ("changed-patch", "wide-short"):
                    self.assertEqual(len(invocations), 2)
                    self.assertNotIn(review_label, result["turns"])
                    if case == "wide-short":
                        self.assertIn("required prompt occupancy", result["failure"])
                    continue
                self.assertEqual(result["turns"]["continue"]["session_id"], SESSION)
                self.assertEqual((len(invocations), invocations[2][1]), (3, explicit))
                self.assertNotEqual(invocations[2][2], invocations[1][2])
                self.assertEqual(result["turns"]["continue"]["preserved_native_prefix_sha256"],
                                 result["turns"]["edit"]["transcript_sha256"])
                self.assertEqual(len(result["turns"]["continue"]["independent_cases"]), 7)
                receipt = result["turns"][review_label]
                self.assertEqual(receipt["native_usage"], [native_usage])
                self.assertEqual(receipt["source_sha256"], FIXTURE["sha"](final))
                self.assertEqual(receipt["accepted"], accepted)
                if accepted:
                    self.assertEqual(receipt["session_id"], REVIEW_SESSION)
                else:
                    self.assertIn("reused another trial", receipt["failure"])
                if wide:
                    self.assertEqual(result["turns"]["continue"]["native_prompt_tokens"], [9202])
                    self.assertEqual(result["context_adapter_sha256"], "a" * 64)
                    self.assertGreaterEqual(attestation.call_count, 4)

    def test_wide_usage_refuses_inconsistent_totals_and_overflow(self):
        check = FIXTURE["score_wide_usage"]
        for usage in ({"input": 9000, "output": 4, "cacheRead": 100, "cacheWrite": 0, "totalTokens": 9004},
                      {"input": 16380, "output": 5, "cacheRead": 0, "cacheWrite": 0, "totalTokens": 16385}):
            with self.subTest(usage=usage), self.assertRaisesRegex(ValueError, "token accounting"):
                check({"native_metadata_passed": True, "native_usage": [usage]}, 9000)

    def test_wide_listener_requires_the_exact_16k_adapter_bytes(self):
        adapter = self.root / "adapter"
        model = FIXTURE["MODEL"]
        template = (f"MODEL = {model!r}\nCONTEXT = {{}}\n"
                    "def verify_listener(pid, port):\n"
                    "    assert pid == 142 and port == 17929\n")
        for context in (8192, 16384):
            with self.subTest(context=context):
                data = template.format(context).encode()
                adapter.write_bytes(data)
                verify = FIXTURE["wide_listener_check"]
                with self.assertRaisesRegex(ValueError, "SHA-256-pinned"):
                    verify(adapter, "0" * 64)
                if context == 8192:
                    with self.assertRaisesRegex(ValueError, "pinned 16K"):
                        verify(adapter, FIXTURE["sha"](data))
                else:
                    verify(adapter, FIXTURE["sha"](data))(17929, 142)


if __name__ == "__main__":
    unittest.main()
