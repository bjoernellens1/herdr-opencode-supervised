"""Supervisor failover (F1+F2): hos-supervisor CLI, MCP fencing, and durable `hos report` storage.
All state goes to a temp dir via HOS_SUPERVISOR_STATE_DIR; no real hc, no network."""
import argparse, contextlib, importlib.machinery, importlib.util, io, json, os, sqlite3, stat, subprocess, sys, tempfile, unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
SUP = SCRIPTS / "hos-supervisor"


class SupBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name) / "state"
        self.env = dict(os.environ, HOS_SUPERVISOR_STATE_DIR=str(self.state))
        for var in ("HOS_SUPERVISOR_PROJECT", "HOS_SUPERVISOR_ID", "HOS_SUPERVISOR_GEN", "HOS_SUPERVISOR_POLICY"):
            self.env.pop(var, None)

    def sup(self, *args, expect=0, env=None):
        res = subprocess.run([sys.executable, str(SUP), *args], capture_output=True, text=True,
                             env=env or self.env, timeout=60)
        if expect is not None:
            self.assertEqual(res.returncode, expect, f"{args}: {res.stderr}")
        return res

    def sup_json(self, *args, expect=0, env=None):
        res = self.sup(*args, expect=expect, env=env)
        return json.loads(res.stdout) if res.stdout.strip() else None

    def stored_reports(self):
        db = sqlite3.connect(str(self.state / "supervisor.db"))
        db.row_factory = sqlite3.Row
        try:
            return [dict(r) for r in db.execute("SELECT * FROM reports ORDER BY rowid")]
        finally:
            db.close()


class SupervisorCLI(SupBase):
    def test_init_owner_and_duplicate_init(self):
        row = self.sup_json("init", "--holder", "claude")
        self.assertEqual((row["holder"], row["generation"], row["state"], row["pending_holder"]),
                         ("claude", 1, "active", None))
        self.assertEqual(self.sup_json("owner"), row)
        self.sup("init", "--holder", "claude", expect=4)  # already exists -> conflict
        self.sup("owner", expect=2, env=dict(self.env, HOS_SUPERVISOR_PROJECT="other"))  # no row -> not found

    def test_report_dedupe_by_id_and_size_limits(self):
        self.assertEqual(self.sup_json("report", "--worker", "w", "--text", "hello", "--id", "abc"),
                         {"id": "abc", "duplicate": False})
        self.assertTrue(self.sup_json("report", "--worker", "w", "--text", "hello", "--id", "abc")["duplicate"])
        fresh = [self.sup_json("report", "--worker", "w", "--text", f"t{i}") for i in range(2)]
        self.assertNotEqual(fresh[0]["id"], fresh[1]["id"])
        self.sup("report", "--worker", "w", "--text", "x" * 4001, expect=2)
        self.sup("report", "--worker", "w", "--text", "", expect=2)
        self.assertEqual(len(self.stored_reports()), 3)

    def test_report_survives_with_no_owner_row(self):
        self.sup_json("report", "--worker", "w", "--text", "durable", "--id", "r0")  # works without init
        rows = self.stored_reports()
        self.assertEqual([(r["id"], r["body"], r["worker"], r["generation"]) for r in rows],
                         [("r0", "durable", "w", 0)])  # generation 0: no owner row at send time
        self.assertEqual([r["id"] for r in self.sup_json("inbox")], ["r0"])

    def test_report_retry_reuses_acked_identity_after_transfer(self):
        self.sup("init", "--holder", "claude")
        report = ("report", "--worker", "w", "--text", "finished")
        rid = self.sup_json(*report)["id"]
        self.sup("ack", rid, "--holder", "claude", "--generation", "1")
        prior = self.stored_reports()[0]
        self.sup("transfer", "--to", "codex")
        self.assertEqual(self.sup_json(*report), {"id": rid, "duplicate": True})
        self.assertEqual(self.stored_reports(), [prior])
        self.assertEqual(len([e for e in self.sup_json("journal") if e["event"] == "report"]), 1)
        self.assertFalse(self.sup_json(*report, "--id", "second-completion")["duplicate"])
        self.assertNotEqual(self.sup_json("report", "--worker", "other", "--text", "finished")["id"], rid)

    def test_report_id_conflict_keeps_original_body(self):
        report = ("report", "--worker", "w", "--id", "report1", "--text")
        self.sup(*report, "original")
        prior = self.stored_reports()
        self.assertIn("identifies a different report", self.sup(*report, "changed", expect=4).stderr)
        self.assertEqual(self.stored_reports(), prior)

    def test_inbox_order_and_unacked(self):
        for rid in ("r1", "r2", "r3"):
            self.sup("report", "--worker", "w", "--text", rid, "--id", rid)
        self.assertEqual([r["id"] for r in self.sup_json("inbox")], ["r1", "r2", "r3"])  # oldest first
        self.sup("ack", "r2", "--holder", "claude", "--generation", "1")  # unmanaged project: not fenced
        self.assertEqual([r["id"] for r in self.sup_json("inbox", "--unacked")], ["r1", "r3"])
        self.sup("ack", "nope", "--holder", "claude", "--generation", "1", expect=2)  # unknown id

    def test_ack_fencing_idempotence_and_conflict(self):
        self.sup("init", "--holder", "claude")
        self.sup("report", "--worker", "w", "--text", "hi", "--id", "r1")
        self.sup("ack", "r1", "--holder", "claude", "--generation", "7", expect=3)  # stale generation fenced
        self.assertEqual(self.stored_reports()[0]["acked_by"], None)  # nothing mutated by the fenced ack
        self.sup("ack", "r1", "--holder", "claude", "--generation", "1")
        self.sup("ack", "r1", "--holder", "claude", "--generation", "1")  # idempotent for same holder+generation
        row = self.stored_reports()[0]
        self.assertEqual((row["acked_by"], row["acked_generation"]), ("claude", 1))
        self.assertIsNotNone(row["acked_at"])
        self.sup("transfer", "--to", "codex")
        self.sup("ack", "r1", "--holder", "codex", "--generation", "2", expect=4)  # different acker -> conflict
        self.sup("ack", "r1", "--holder", "mallory", "--generation", "2", expect=3)  # not the holder -> fenced

    def test_transfer_increments_generation_and_journals(self):
        self.sup("init", "--holder", "claude")
        row = self.sup_json("transfer", "--to", "codex", "--reason", "failover")
        self.assertEqual((row["holder"], row["generation"], row["state"], row["pending_holder"]),
                         ("codex", 2, "active", None))
        entries = [e for e in self.sup_json("journal") if e["event"] == "transfer"]
        self.assertEqual(len(entries), 1)
        detail = json.loads(entries[0]["detail"])
        self.assertEqual((detail["from"], detail["to"], detail["reason"], detail["generation"]),
                         ("claude", "codex", "failover", 2))
        self.sup("transfer", "--to", "alice", "--from", "claude", expect=4)  # --from mismatch
        self.sup("transfer", "--to", "codex", expect=4)  # cannot transfer to the current holder
        row = self.sup_json("transfer", "--to", "alice", "--from", "codex")
        self.assertEqual((row["holder"], row["generation"]), ("alice", 3))  # generation only increases
        self.sup("report", "--worker", "w", "--text", "gen", "--id", "rgen")
        self.assertEqual(self.stored_reports()[-1]["generation"], 3)  # reports record the send-time generation
        self.sup("transfer", "--to", "x", expect=2, env=dict(self.env, HOS_SUPERVISOR_PROJECT="empty"))

    def test_stale_check_after_transfer(self):
        self.sup("init", "--holder", "claude")
        self.sup("transfer", "--to", "codex")
        res = self.sup("check", "--holder", "claude", "--generation", "1", expect=3)
        self.assertTrue(res.stderr.startswith("FENCED:"), res.stderr)
        for token in ("claude", "codex", "2", "active"):
            self.assertIn(token, res.stderr)  # names the current holder/generation/state
        self.sup("check", "--holder", "codex", "--generation", "2")
        self.sup("check", "--holder", "claude", "--generation", "2", expect=3)  # right generation, stale holder

    def test_handback_and_claim(self):
        self.sup("init", "--holder", "claude")
        row = self.sup_json("handback", "--to", "codex")
        self.assertEqual((row["state"], row["pending_holder"], row["holder"]),
                         ("handback_pending", "codex", "claude"))  # holder remains, but is no longer active
        self.sup("check", "--holder", "claude", "--generation", "1", expect=3)  # old holder stops dispatching
        self.sup("check", "--holder", "codex", "--generation", "2", expect=3)   # pending holder is not active yet
        self.sup("claim", "--holder", "mallory", expect=3)  # non-target refused
        self.sup("claim", "--holder", "claude", expect=3)   # old holder cannot self-claim while pending
        row = self.sup_json("claim", "--holder", "codex")
        self.assertEqual((row["holder"], row["generation"], row["state"], row["pending_holder"]),
                         ("codex", 2, "active", None))
        self.sup("check", "--holder", "codex", "--generation", "2")
        self.assertEqual(self.sup_json("claim", "--holder", "codex"), row)  # idempotent for the current holder
        self.sup("handback", "--to", "codex", expect=4)  # cannot hand back to the holder itself
        self.sup("handback", "--to", "mallory")
        self.sup("handback", "--to", "alice", expect=4)  # not active while a handback is pending
        self.assertEqual([e["event"] for e in self.sup_json("journal")],
                         ["init", "handback", "claim", "handback"])

    def test_unmanaged_project_check_ok(self):
        res = self.sup("check", "--holder", "claude", "--generation", "1")  # no owner row anywhere
        self.assertEqual(json.loads(res.stdout), {"managed": False})

    def test_concurrent_reports_eight_processes(self):
        def fire(i):
            return subprocess.run([sys.executable, str(SUP), "report", "--worker", f"w{i}", "--text", f"m{i}",
                                   "--id", f"cid{i}"], capture_output=True, text=True, env=self.env, timeout=60)
        with ThreadPoolExecutor(max_workers=8) as ex:
            results = list(ex.map(fire, range(8)))
        self.assertTrue(all(r.returncode == 0 for r in results), [r.stderr for r in results])
        self.assertEqual(sorted(r["id"] for r in self.stored_reports()), [f"cid{i}" for i in range(8)])
        self.assertTrue(all(json.loads(r.stdout)["duplicate"] is False for r in results))

    def test_concurrent_transfer_from_same_holder_exactly_one_winner(self):
        self.sup("init", "--holder", "claude")
        def fire(i):
            return subprocess.run([sys.executable, str(SUP), "transfer", "--from", "claude", "--to", f"t{i}"],
                                  capture_output=True, text=True, env=self.env, timeout=60)
        with ThreadPoolExecutor(max_workers=8) as ex:
            results = list(ex.map(fire, range(8)))
        codes = [r.returncode for r in results]
        self.assertEqual(codes.count(0), 1, results)
        self.assertTrue(all(c in (0, 4) for c in codes))
        row = self.sup_json("owner")
        self.assertEqual((row["generation"], row["holder"]), (2, row["holder"]))
        self.assertIn(row["holder"], {f"t{i}" for i in range(8)})

    def test_transfer_during_pending_handback_needs_explicit_abort_and_journals_it(self):
        self.sup("init", "--holder", "A")
        self.sup("handback", "--to", "B")
        res = self.sup("transfer", "--to", "C", expect=4)
        self.assertIn("handback", res.stderr)
        self.assertEqual(self.sup_json("owner")["state"], "handback_pending")  # nothing mutated
        row = self.sup_json("transfer", "--to", "C", "--abort-handback", "--reason", "B dead")
        self.assertEqual((row["holder"], row["state"], row["generation"], row["pending_holder"]), ("C", "active", 2, None))
        events = self.sup_json("journal", "--tail", "1")
        detail = events[-1]["detail"]; detail = json.loads(detail) if isinstance(detail, str) else detail
        self.assertEqual(detail["cancelled_handback_to"], "B")
        self.sup("claim", "--holder", "B", expect=3)  # the cancelled target can no longer claim

    def test_report_ids_are_scoped_per_project(self):
        a = dict(self.env, HOS_SUPERVISOR_PROJECT="a"); b = dict(self.env, HOS_SUPERVISOR_PROJECT="b")
        self.assertFalse(self.sup_json("report", "--worker", "w", "--text", "one", "--id", "same", env=a)["duplicate"])
        self.assertFalse(self.sup_json("report", "--worker", "w", "--text", "two", "--id", "same", env=b)["duplicate"])
        self.assertTrue(self.sup_json("report", "--worker", "w", "--text", "one", "--id", "same", env=a)["duplicate"])
        self.assertEqual(len(self.sup_json("inbox", env=b)), 1)


class McpFencing(SupBase):
    """Fake-hc pattern from tests/test_mcp.py plus a real hos-supervisor in a temp state dir."""

    def setUp(self):
        super().setUp()
        log = Path(self.tmp.name) / "calls.log"
        fake = Path(self.tmp.name) / "hc"
        fake.write_text(f"#!/bin/sh\necho \"$@\" >> {log}\necho ok-$1\n")
        fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
        self.log = log
        slots = Path(self.tmp.name) / "slots.json"
        slots.write_text(json.dumps({"gpu": "free", "npu": "free"}))
        fake_hos = Path(self.tmp.name) / "hos"
        fake_hos.write_text("import json, sys, os\nargs = sys.argv[1:]\n"
                            "if args[:2] == ['agents', '--json']:\n"
                            f"    print(json.dumps({{'agent_slots': json.load(open({str(slots)!r}))}}))\n"
                            "elif args[:1] == ['result']:\n    print('saved answer for ' + args[1])\n")
        self.base_env = dict(os.environ, HOS_HC=str(fake), HC_TERMINAL_ID="t3", HOS_BIN=str(fake_hos))
        self.base_env["HOS_SUPERVISOR_STATE_DIR"] = str(self.state)
        for var in ("HOS_SUPERVISOR_ID", "HOS_SUPERVISOR_GEN", "HOS_SUPERVISOR_PROJECT"):
            self.base_env.pop(var, None)

    def env_for(self, sid=None, gen=None):
        env = dict(self.base_env)
        if sid is None:
            return env  # unmanaged: no HOS_SUPERVISOR_ID at all
        env["HOS_SUPERVISOR_ID"] = sid
        env.pop("HOS_SUPERVISOR_GEN", None)
        if gen is not None:
            env["HOS_SUPERVISOR_GEN"] = str(gen)
        return env

    def rpc(self, env, *msgs):
        data = "".join(json.dumps(m) + "\n" for m in msgs)
        out = subprocess.run([sys.executable, str(SCRIPTS / "hos-mcp")], input=data, capture_output=True,
                             text=True, env=env, timeout=60).stdout
        return [json.loads(line) for line in out.splitlines()]

    def call(self, env, tool, **args):
        return self.call_many(env, (tool, args))[0]

    def call_many(self, env, *calls):
        """One server process for all calls: generation adoption must persist within a server's life."""
        init = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}}
        msgs = [init, {"jsonrpc": "2.0", "method": "notifications/initialized"}]
        msgs += [{"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": t, "arguments": a}}
                 for i, (t, a) in enumerate(calls, start=2)]
        res = self.rpc(env, *msgs)
        self.assertEqual(len(res), len(calls) + 1)  # the notification gets no reply
        return [r["result"] for r in res[1:]]

    def test_stale_server_is_fenced_fresh_server_is_not(self):
        self.sup("init", "--holder", "newguy")
        self.sup("transfer", "--to", "someone")  # now holder=someone generation 2
        env_stale = self.env_for("oldguy", gen=1)
        r = self.call(env_stale, "hos_spawn", role="implementer", name="impl", task="do it")
        self.assertTrue(r["isError"])
        self.assertTrue(r["content"][0]["text"].startswith("FENCED:"), r)
        self.assertFalse(self.log.exists())  # hc was never called
        r = self.call(env_stale, "hos_agents")  # read-only tools still work for the stale server
        self.assertFalse(r["isError"], r)
        r = self.call(env_stale, "hos_result", name="impl")
        self.assertFalse(r["isError"], r)
        env_fresh = self.env_for("someone")  # adopts generation 2 at startup
        r = self.call(env_fresh, "hos_spawn", role="implementer", name="impl", task="do it")
        self.assertFalse(r["isError"], r)
        self.assertIn("run --bg --name impl", self.log.read_text())

    def test_stale_server_without_gen_env_is_fenced_until_it_is_the_holder(self):
        self.sup("init", "--holder", "someone")
        env = self.env_for("oldguy")  # no HOS_SUPERVISOR_GEN: adoption fails, holder is someone else
        r = self.call(env, "hos_send", name="impl", text="hi")
        self.assertTrue(r["isError"])
        self.assertTrue(r["content"][0]["text"].startswith("FENCED:"), r)
        self.assertFalse(self.log.exists())
        r = self.call(env, "hos_wait", name="impl", timeout=1)  # read-only still fine
        self.assertFalse(r["isError"], r)

    def test_unmanaged_server_is_not_fenced(self):
        self.sup("init", "--holder", "someone")  # a managed project exists, but this server is unmanaged
        env = self.env_for(None)
        r = self.call(env, "hos_spawn", role="implementer", name="impl", task="do it")
        self.assertFalse(r["isError"], r)
        self.assertIn("run --bg --name impl", self.log.read_text())
        r = self.call(env, "hos_send", name="impl", text="hi")
        self.assertFalse(r["isError"], r)

    def test_claim_tool_adopts_the_new_generation(self):
        self.sup("init", "--holder", "oldguy")
        self.sup("handback", "--to", "newguy")
        env = self.env_for("newguy", gen=1)  # stale generation, not yet the holder
        r = self.call(env, "hos_spawn", role="implementer", name="impl", task="do it")
        self.assertTrue(r["isError"])
        self.assertTrue(r["content"][0]["text"].startswith("FENCED:"), r)
        results = self.call_many(env, ("hos_claim", {}),
                                 ("hos_spawn", {"role": "implementer", "name": "impl", "task": "do it"}))
        self.assertFalse(results[0]["isError"], results[0])
        self.assertEqual(json.loads(results[0]["content"][0]["text"])["generation"], 2)
        self.assertFalse(results[1]["isError"], results[1])  # adopted generation: spawn now passes
        self.assertIn("run --bg --name impl", self.log.read_text())

    def test_ack_tool_and_inbox_tool(self):
        self.sup("init", "--holder", "claude")
        rid = self.sup_json("report", "--worker", "w", "--text", "note", "--id", "note1")["id"]
        env = self.env_for("claude")  # adopts generation 1
        r = self.call(env, "hos_inbox", unacked=True)
        self.assertFalse(r["isError"], r)
        self.assertEqual([x["id"] for x in json.loads(r["content"][0]["text"])], ["note1"])
        r = self.call(env, "hos_ack", id=rid)
        self.assertFalse(r["isError"], r)
        self.assertEqual(self.stored_reports()[0]["acked_by"], "claude")
        stale = self.call(self.env_for("claude", gen=9), "hos_ack", id=rid)
        self.assertTrue(stale["isError"])
        self.assertTrue(stale["content"][0]["text"].startswith("FENCED:"), stale)

    def test_managed_server_without_owner_row_refuses_consequential_tools(self):
        env = self.env_for("claude")  # HOS_SUPERVISOR_ID set but `init` never ran
        r = self.call(env, "hos_spawn", role="implementer", name="impl", task="do it")
        self.assertTrue(r["isError"]); self.assertIn("no owner row", r["content"][0]["text"])
        self.assertFalse(self.log.exists())

    def test_managed_server_fails_closed_when_store_is_unreadable(self):
        self.sup("init", "--holder", "claude")
        env = self.env_for("claude", gen=1)
        (self.state / "supervisor.db").write_bytes(b"this is not a sqlite database" * 50)
        r = self.call(env, "hos_spawn", role="implementer", name="impl", task="do it")
        self.assertTrue(r["isError"]); self.assertTrue(r["content"][0]["text"].startswith("FENCED:"), r)
        self.assertFalse(self.log.exists())


loader = importlib.machinery.SourceFileLoader("hos_sup_report", str(SCRIPTS / "hos"))
spec = importlib.util.spec_from_loader("hos_sup_report", loader)
hos_mod = importlib.util.module_from_spec(spec); loader.exec_module(hos_mod)

class HosReportDurable(SupBase):
    """`hos report` must store a durable copy FIRST; hc delivery failure must not lose it."""

    def setUp(self):
        super().setUp()
        self.log = Path(self.tmp.name) / "calls.log"
        self.fake_hc = Path(self.tmp.name) / "hc"
        self.fake_hc.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, sys\n"
            f"open({str(self.log)!r}, 'a').write(' '.join(sys.argv[1:]) + chr(10))\n"
            "args = sys.argv[1:]\n"
            "if args[0] == 'get' and os.environ.get('FAKE_HC_FAIL_GET') == '1':\n"
            "    sys.exit(1)\n"
            "elif args[:2] == ['get', 't3']:\n"
            "    print(json.dumps({'parent': 't1', 'name': 'worker-1'}))\n"
            "elif args[0] == 'send' and os.environ.get('FAKE_HC_FAIL_SEND') == '1':\n"
            "    sys.exit(1)\n"
            "else:\n"
            "    print('ok')\n")
        self.fake_hc.chmod(self.fake_hc.stat().st_mode | stat.S_IEXEC)

    def run_report(self, text="done task", terminal="t3", fail_send=False, broken_state=False, fail_get=False,
                   report_id=None, project=None):
        env = dict(self.env, HOS_HC=str(self.fake_hc))
        if project is not None:
            env["HOS_SUPERVISOR_PROJECT"] = project
        if terminal:
            env["HC_TERMINAL_ID"] = terminal
        else:
            env.pop("HC_TERMINAL_ID", None)
        if fail_send:
            env["FAKE_HC_FAIL_SEND"] = "1"
        if fail_get:
            env["FAKE_HC_FAIL_GET"] = "1"
        if broken_state:
            blocker = Path(self.tmp.name) / "not-a-dir"
            blocker.write_text("x")
            env["HOS_SUPERVISOR_STATE_DIR"] = str(blocker)  # makedirs fails: the durable store is down
        args = argparse.Namespace(text=text.split(), id=report_id)
        buf = io.StringIO()
        with patch.dict(os.environ, env, clear=True):  # clear: an inherited HC_TERMINAL_ID must not leak in
            with contextlib.redirect_stdout(buf):
                hos_mod.report(args)
        return buf.getvalue()

    def test_hc_get_failure_is_an_error_but_the_report_is_stored(self):
        with self.assertRaisesRegex(RuntimeError, "could not determine the parent terminal; report stored as [0-9a-f]{32}"):
            self.run_report(fail_get=True)
        prior = self.stored_reports()
        self.assertEqual(len(prior), 1)
        self.assertEqual(prior[0]["worker"], "t3")
        self.assertEqual(self.run_report().strip(), "reported to t1")
        self.assertEqual(self.stored_reports(), prior)

    def test_no_parent_terminal_still_stores(self):
        out = self.run_report(terminal=None)
        self.assertRegex(out, r"^stored report [0-9a-f]{32}; no parent terminal$")
        rows = self.stored_reports()
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["worker"], rows[0]["body"]), ("unknown", "done task"))
        self.assertFalse(self.log.exists())  # hc was never touched

    def test_parent_exists_sends_via_hc_and_stores(self):
        env = {**self.env, "HOS_HC": str(self.fake_hc), "HC_TERMINAL_ID": "t3"}
        result = subprocess.run([sys.executable, "-B", str(SCRIPTS / "hos"), "report", "done task"],
                                env=env, text=True, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "reported to t1")
        rows = self.stored_reports()
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["worker"], rows[0]["body"]), ("worker-1", "done task"))
        log = self.log.read_text()
        self.assertIn("get t3 --json", log)
        self.assertIn("send t1 [worker-1] done task", log)

    def test_hc_delivery_failure_does_not_lose_the_stored_report(self):
        with self.assertRaises(subprocess.CalledProcessError):
            self.run_report(fail_send=True)
        prior = self.stored_reports()
        self.assertEqual(len(prior), 1)
        self.assertEqual(self.run_report().strip(), "reported to t1")
        self.assertEqual(self.stored_reports(), prior)

    def test_report_identity_conflict_does_not_send_to_parent(self):
        self.run_report(report_id="first-task")
        with self.assertRaisesRegex(RuntimeError, "identifies a different report"):
            self.run_report(text="different report", report_id="first-task")
        self.assertEqual(self.log.read_text().count("send t1 "), 1)
        self.assertEqual([row["id"] for row in self.stored_reports()], ["first-task"])

    def test_store_failure_does_not_crash_when_a_parent_exists(self):
        out = self.run_report(broken_state=True)
        self.assertEqual(out.strip(), "reported to t1")  # best effort: hc delivery still happens
        self.assertFalse(self.state.exists())  # the broken state dir was never created (makedirs failed)

    def test_managed_report_only_sends_after_the_expected_controller_receipt(self):
        env = dict(self.env, HC_TERMINAL_ID="t3", HOS_SUPERVISOR_PROJECT="managed-project")
        args = argparse.Namespace(text=["done task"], id="original-report")
        terminal = subprocess.CompletedProcess([], 0, json.dumps({"parent": "t1", "name": "worker-1"}), "")
        outcomes = (
            subprocess.CompletedProcess([], 1, "", "storage failed"),
            subprocess.TimeoutExpired("hos-supervisor", 30),
            subprocess.CompletedProcess([], 0, "not-json", ""),
            subprocess.CompletedProcess([], 0, '{"id":"different-report","duplicate":false}', ""),
            subprocess.CompletedProcess([], 0, '{"id":"original-report","duplicate":0}', ""),
        )
        for outcome in outcomes:
            with self.subTest(outcome=outcome), patch.dict(os.environ, env, clear=True), \
                    patch.object(hos_mod, "hc", return_value=terminal) as native, \
                    patch.object(hos_mod.sp, "run", side_effect=[outcome]) as storage:
                with self.assertRaisesRegex(RuntimeError, "confirm durable report storage; retry the same hos report command"):
                    hos_mod.report(args)
                native.assert_called_once_with("get", "t3", "--json")
                self.assertEqual(storage.call_args.args[0][2:],
                                 ["--project", "managed-project", "report", "--worker", "worker-1",
                                  "--text=done task", "--id=original-report"])

    def test_managed_implicit_report_identity_survives_a_duplicate_retry(self):
        project = "managed-project"
        self.assertEqual(self.run_report(project=project).strip(), "reported to t1")
        original, = self.sup_json("--project", project, "inbox")
        self.assertEqual((original["worker"], original["body"]), ("worker-1", "done task"))
        self.assertEqual(self.run_report(project=project).strip(), "reported to t1")
        self.assertEqual(self.sup_json("--project", project, "inbox"), [original])
        self.assertEqual(self.sup_json("inbox"), [])
        self.assertEqual(self.log.read_text().count("send t1 "), 2)


if __name__ == "__main__":
    unittest.main()
