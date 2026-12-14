"""Quota-exhaustion detection (F3): the hos-supervisor signal log, the pure `quota_state`
function, and the hos-quota-hook adapters. All state goes to a temp dir via
HOS_SUPERVISOR_STATE_DIR; no real hc, no network, CPU-only."""
import importlib.machinery, importlib.util, json, os, select, sqlite3, subprocess, sys, tempfile, textwrap, time, unittest
import io
import hashlib
import runpy
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, redirect_stderr
from pathlib import Path
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
SUP = SCRIPTS / "hos-supervisor"
HOOK = SCRIPTS / "hos-quota-hook"
HOOK_STORE_FIXTURE = textwrap.dedent("""
    import runpy
    import sys

    argv = sys.argv[1:]
    main = runpy.run_path(argv[0])["main"]
    # These integration cases test signal storage rather than scheduler speed.
    main.__globals__["TIMEOUT"] = 10.0
    sys.exit(main(argv))
""")
CLAUDE_STOP = {"hook_event_name": "Stop", "session_id": "s1", "stop_hook_active": False,
               "last_assistant_message": "Finished."}
CLAUDE_LIMIT = {"hook_event_name": "StopFailure", "session_id": "s1", "error": "rate_limit"}
ENROLLED_CLAUDE_SESSION = "550e8400-e29b-41d4-a716-446655440000"
FOREIGN_CLAUDE_SESSION = "550e8400-e29b-41d4-a716-446655440001"

_ld = importlib.machinery.SourceFileLoader("hos_sup_quota", str(SUP))
_spec = importlib.util.spec_from_loader("hos_sup_quota", _ld)
sup = importlib.util.module_from_spec(_spec)
_ld.exec_module(sup)

OLD_SCHEMA = """
CREATE TABLE IF NOT EXISTS owner(
    project TEXT PRIMARY KEY, holder TEXT, generation INTEGER, state TEXT,
    pending_holder TEXT, updated REAL);
CREATE TABLE IF NOT EXISTS reports(
    id TEXT, project TEXT, worker TEXT, body TEXT, created REAL, generation INTEGER,
    acked_by TEXT, acked_generation INTEGER, acked_at REAL, PRIMARY KEY(project, id));
CREATE TABLE IF NOT EXISTS journal(
    seq INTEGER PRIMARY KEY AUTOINCREMENT, project TEXT, ts REAL, event TEXT, detail TEXT);
"""


CODEX_PROXY_STUB = textwrap.dedent(r"""
    import base64
    import hashlib
    import json
    import sys

    assert sys.argv[1:] == ["app-server", "proxy"]
    source, sink = sys.stdin.buffer, sys.stdout.buffer
    assert source.readline() == b"GET /rpc HTTP/1.1\r\n"
    headers = {}
    while True:
        line = source.readline(16384)
        assert line
        if line == b"\r\n":
            break
        name, _, value = line.partition(b":")
        headers[name] = value.strip()
    accept = base64.b64encode(hashlib.sha1(headers[b"Sec-WebSocket-Key"] +
                                          b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11").digest())
    sink.write(b"HTTP/1.1 101 Switching Protocols\r\nConnection: Upgrade\r\n"
               b"Upgrade: websocket\r\nSec-WebSocket-Accept: " + accept + b"\r\n\r\n")
    sink.flush()

    def read():
        first, length = source.read(2)
        assert first == 0x81 and length & 0x80
        size = length & 0x7f
        if size == 126:
            size = int.from_bytes(source.read(2), "big")
        mask = source.read(4)
        return json.loads(bytes(byte ^ mask[index % 4] for index, byte in enumerate(source.read(size))))

    def send(payload):
        raw = json.dumps(payload).encode()
        header = bytes((0x81, min(len(raw), 126)))
        if len(raw) >= 126:
            header += len(raw).to_bytes(2, "big")
        sink.write(header + raw)
        sink.flush()
""")


def load_hook():
    """Import scripts/hos-quota-hook as a module (for direct main() calls if ever needed)."""
    ld = importlib.machinery.SourceFileLoader("hos_quota_hook", str(HOOK))
    spec = importlib.util.spec_from_loader("hos_quota_hook", ld)
    mod = importlib.util.module_from_spec(spec)
    ld.exec_module(mod)
    return mod


def sig_rows(*specs):
    """Build quota_state input rows: (id, kind, ts, source)."""
    return [{"id": i, "kind": k, "ts": t, "source": s} for i, k, t, s in specs]


class QuotaStatePure(unittest.TestCase):
    """quota_state(rows, now, max_age[, source]) is a pure deterministic function."""

    def test_none_is_unknown(self):
        st = sup.quota_state([], 1000.0, 600.0)
        self.assertEqual(st, {"source": None, "status": "unknown", "signal_id": None, "since": None})
        # api_error-only history never yields a quota status
        st = sup.quota_state(sig_rows((1, "api_error", 999.0, "claude")), 1000.0, 600.0)
        self.assertEqual((st["status"], st["signal_id"], st["since"]), ("unknown", None, None))

    def test_exhausted(self):
        st = sup.quota_state(sig_rows((1, "quota_exhausted", 900.0, "claude")), 1000.0, 600.0)
        self.assertEqual((st["source"], st["status"], st["signal_id"], st["since"]),
                         ("claude", "exhausted", 1, 900.0))

    def test_exhausted_then_recovered_is_ok(self):
        rows = sig_rows((1, "quota_exhausted", 900.0, "claude"), (2, "quota_recovered", 950.0, "claude"))
        self.assertEqual(sup.quota_state(rows, 1000.0, 600.0)["status"], "ok")

    def test_recovered_then_newer_exhausted(self):
        rows = sig_rows((1, "quota_recovered", 900.0, "claude"), (2, "quota_exhausted", 950.0, "claude"))
        st = sup.quota_state(rows, 1000.0, 600.0)
        self.assertEqual((st["status"], st["signal_id"]), ("exhausted", 2))

    def test_signals_older_than_max_age_are_ignored(self):
        rows = sig_rows((1, "quota_exhausted", 399.0, "claude"))   # now - ts = 601 > 600 -> stale
        self.assertEqual(sup.quota_state(rows, 1000.0, 600.0)["status"], "unknown")
        rows = sig_rows((1, "quota_exhausted", 400.1, "claude"))   # newer than now - 600 -> kept
        self.assertEqual(sup.quota_state(rows, 1000.0, 600.0)["status"], "exhausted")
        # a stale exhausted signal followed by nothing fresh: still unknown
        rows = sig_rows((1, "quota_exhausted", 100.0, "claude"), (2, "api_error", 999.0, "claude"))
        self.assertEqual(sup.quota_state(rows, 1000.0, 600.0)["status"], "unknown")

    def test_api_error_never_changes_quota_status(self):
        rows = sig_rows((1, "quota_exhausted", 900.0, "claude"), (2, "api_error", 950.0, "claude"))
        st = sup.quota_state(rows, 1000.0, 600.0)
        self.assertEqual((st["status"], st["signal_id"]), ("exhausted", 1))

    def test_ties_on_ts_broken_by_id(self):
        rows = sig_rows((1, "quota_exhausted", 900.0, "claude"), (2, "quota_recovered", 900.0, "claude"))
        self.assertEqual(sup.quota_state(rows, 1000.0, 600.0)["status"], "ok")          # id 2 wins
        rows = sig_rows((2, "quota_exhausted", 900.0, "claude"), (1, "quota_recovered", 900.0, "claude"))
        st = sup.quota_state(rows, 1000.0, 600.0)
        self.assertEqual((st["status"], st["signal_id"]), ("exhausted", 2))              # id wins, not order

    def test_source_filter_and_output(self):
        rows = sig_rows((1, "quota_exhausted", 900.0, "claude"), (2, "quota_recovered", 950.0, "codex"))
        st = sup.quota_state(rows, 1000.0, 600.0, source="claude")
        self.assertEqual((st["source"], st["status"], st["signal_id"]), ("claude", "exhausted", 1))
        st = sup.quota_state(rows, 1000.0, 600.0, source="codex")
        self.assertEqual((st["source"], st["status"], st["signal_id"]), ("codex", "ok", 2))
        st = sup.quota_state(rows, 1000.0, 600.0, source="nobody")
        self.assertEqual((st["source"], st["status"]), ("nobody", "unknown"))


class QuotaBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name) / "state"
        self.env = {"PATH": os.environ.get("PATH", os.defpath), "HOS_SUPERVISOR_STATE_DIR": str(self.state)}

    def sup(self, *args, expect=0, env=None):
        res = subprocess.run([sys.executable, str(SUP), *args], capture_output=True, text=True,
                             env=env or self.env, timeout=60)
        if expect is not None:
            self.assertEqual(res.returncode, expect, f"{args}: {res.stderr}")
        return res

    def sup_json(self, *args, expect=0, env=None):
        res = self.sup(*args, expect=expect, env=env)
        return json.loads(res.stdout) if res.stdout.strip() else None

    def hook(self, mode, stdin_text, *opts, env=None, expect=0, stderr=""):
        """Check hook output and any bounded operational diagnostic."""
        res = subprocess.run(
            [sys.executable, "-B", "-c", HOOK_STORE_FIXTURE, str(HOOK), mode, *opts],
            input=stdin_text, capture_output=True, text=True, env=env or self.env, timeout=60,
        )
        self.assertEqual(res.returncode, expect, f"hook {mode}: {res.stderr}")
        self.assertEqual(res.stdout, "")
        if stderr:
            self.assertIn(stderr, res.stderr)
        else:
            self.assertEqual(res.stderr, "")
        return res

    def signal_rows(self):
        db_path = self.state / "supervisor.db"
        if not db_path.exists():
            return []  # nothing ever touched the store
        db = sqlite3.connect(str(db_path))
        db.row_factory = sqlite3.Row
        try:
            return [dict(r) for r in db.execute("SELECT * FROM signals ORDER BY id")]
        finally:
            db.close()

    def quota_status(self, source, *extra):
        return self.sup_json("quota-status", "--source", source, *extra)


class QuotaHookDeadline(unittest.TestCase):
    def test_store_timeout_keeps_client_diagnostic_bounded(self):
        run_supervisor = runpy.run_path(str(HOOK))["run_supervisor"]
        err = io.StringIO()
        timeout = subprocess.TimeoutExpired(["private-child-path"], 1.0, stderr="private-child-output")
        with patch.object(subprocess, "run", side_effect=timeout) as child, redirect_stderr(err):
            self.assertIsNone(run_supervisor("codex", "signal"))
        self.assertEqual(child.call_args.kwargs["timeout"], 1.0)
        self.assertEqual(err.getvalue(), "hos-quota-hook: codex signal timed out\n")


class SignalLogCLI(QuotaBase):
    def test_signal_dedupe_and_journal(self):
        out = self.sup_json("signal", "--source", "claude", "--kind", "quota_exhausted",
                            "--dedupe", "d1", "--detail", json.dumps({"error": "rate_limit"}))
        self.assertEqual(out, {"id": 1, "duplicate": False})
        self.assertEqual(self.sup_json("signal", "--source", "claude", "--kind", "quota_exhausted",
                                       "--dedupe", "d1"), {"duplicate": True})
        self.assertEqual(len(self.signal_rows()), 1)
        entries = [e for e in self.sup_json("journal") if e["event"] == "signal"]
        self.assertEqual(len(entries), 1)
        self.assertEqual(json.loads(entries[0]["detail"])["dedupe"], "d1")
        # different kind or different dedupe key are distinct signals
        self.sup("signal", "--source", "claude", "--kind", "api_error", "--dedupe", "d1")
        self.sup("signal", "--source", "claude", "--kind", "quota_exhausted", "--dedupe", "d2")
        self.assertEqual(len(self.signal_rows()), 3)
        # without --dedupe the key is a fresh uuid4 hex each call
        a = self.sup_json("signal", "--source", "codex", "--kind", "api_error")
        b = self.sup_json("signal", "--source", "codex", "--kind", "api_error")
        self.assertNotEqual(a["id"], b["id"])
        self.assertEqual(len({r["dedupe_key"] for r in self.signal_rows() if r["source"] == "codex"}), 2)

    def test_signal_validation_exit_2(self):
        self.sup("signal", "--source", "c", "--kind", "bogus", expect=2)
        self.sup("signal", "--source", "c", "--kind", "QUOTA_EXHAUSTED", expect=2)
        self.sup("signal", "--source", "c", "--kind", "quota_exhausted", "--detail", "not json", expect=2)
        self.sup("signal", "--source", "c", "--kind", "quota_exhausted", "--detail", "[1, 2]", expect=2)
        self.sup("signal", "--source", "c", "--kind", "quota_exhausted",
                 "--detail", '{"x": "' + "y" * 2001 + '"}', expect=2)
        self.assertEqual(self.signal_rows(), [])  # nothing written by the refused calls
        detail = json.dumps({"x": "y" * 1900})    # exactly <= 2000 bytes is fine
        self.assertLessEqual(len(detail.encode()), 2000)
        self.sup("signal", "--source", "c", "--kind", "api_error", "--detail", detail)
        self.assertEqual(len(self.signal_rows()), 1)

    def test_signals_listing_newest_last_and_source_filter(self):
        self.sup("signal", "--source", "claude", "--kind", "quota_exhausted", "--dedupe", "a")
        self.sup("signal", "--source", "codex", "--kind", "api_error", "--dedupe", "b")
        rows = self.sup_json("signals")
        self.assertEqual([r["dedupe_key"] for r in rows], ["a", "b"])
        self.assertEqual([r["dedupe_key"] for r in self.sup_json("signals", "--source", "claude")], ["a"])
        self.assertEqual([r["dedupe_key"] for r in self.sup_json("signals", "--tail", "1")], ["b"])

    def test_quota_status_per_source_isolation_and_window(self):
        self.sup("signal", "--source", "claude", "--kind", "quota_exhausted", "--dedupe", "d")
        st = self.quota_status("claude")
        self.assertEqual((st["source"], st["status"], st["signal_id"]), ("claude", "exhausted", 1))
        self.assertIsNotNone(st["since"])
        st = self.quota_status("codex")  # claude's exhaustion does not leak into codex
        self.assertEqual((st["source"], st["status"], st["signal_id"], st["since"]),
                         ("codex", "unknown", None, None))
        self.sup("signal", "--source", "claude", "--kind", "quota_recovered", "--dedupe", "r")
        self.assertEqual(self.quota_status("claude")["status"], "ok")
        self.sup("signal", "--source", "claude", "--kind", "api_error", "--dedupe", "e")
        self.assertEqual(self.quota_status("claude")["status"], "ok")  # api_error changes nothing
        self.assertEqual(self.quota_status("claude", "--max-age", "0")["status"], "unknown")

    def test_hook_claude_rate_limit_and_billing_error_exhaust(self):
        self.hook("claude", json.dumps({"hook_event_name": "StopFailure", "session_id": "s1",
                                        "error": "rate_limit", "error_details": "x" * 600}))
        self.assertEqual(self.quota_status("claude")["status"], "exhausted")
        row = self.signal_rows()[0]
        self.assertEqual((row["source"], row["kind"], row["dedupe_key"]),
                         ("claude", "quota_exhausted", "s1|rate_limit"))
        detail = json.loads(row["detail"])
        self.assertEqual(detail["error"], "rate_limit")
        self.assertEqual(detail["session_id"], "s1")
        self.assertNotIn("error_details", detail)  # provider text is excluded from durable records
        self.hook("claude", json.dumps({"hook_event_name": "StopFailure", "session_id": "s2",
                                        "error": "billing_error"}))
        self.assertEqual(self.quota_status("claude")["status"], "exhausted")
        self.assertEqual([r["dedupe_key"] for r in self.signal_rows()], ["s1|rate_limit", "s2|billing_error"])

    def test_hook_claude_other_error_is_api_error_only(self):
        self.hook("claude", json.dumps({"hook_event_name": "StopFailure", "session_id": "s1",
                                        "error": "server_error"}))
        self.assertEqual([r["kind"] for r in self.signal_rows()], ["api_error"])
        self.assertEqual(self.quota_status("claude")["status"], "unknown")

    def test_hook_claude_stop_after_exhaustion_recovers(self):
        self.hook("claude", json.dumps({"hook_event_name": "StopFailure", "session_id": "s1",
                                        "error": "rate_limit"}))
        self.assertEqual(self.quota_status("claude")["status"], "exhausted")
        self.hook("claude", json.dumps(CLAUDE_STOP))
        self.assertEqual(self.quota_status("claude")["status"], "ok")
        self.assertEqual([r["kind"] for r in self.signal_rows()], ["quota_exhausted", "quota_recovered"])

    def test_hook_claude_stop_without_exhaustion_writes_nothing(self):
        self.hook("claude", json.dumps(CLAUDE_STOP))
        self.hook("claude", json.dumps({"hook_event_name": "SessionStart", "session_id": "s1"}))
        self.hook("claude", json.dumps({"hook_event_name": "PreToolUse", "session_id": "s1"}))
        self.assertEqual(self.signal_rows(), [])
        self.assertEqual(self.quota_status("claude")["status"], "unknown")

    def test_claude_wait_ending_cannot_activate_or_clear_an_episode(self):
        self.env.update(HOS_SUPERVISOR_PROJECT="adapter-fixture", HOS_SUPERVISOR_POLICY="auto-failover")
        self.sup("init", "--holder", "claude:fixture")
        plan = ("activation-plan", "--source", "claude", "--cloud-holder", "claude:fixture",
                "--local-holder", "local-fixture", "--generation", "1",
                "--lanes", '{"gpu":{"state":"ready","profile":"q8","qualified":true}}')

        def wait_ending():
            for suffix in ("fired", "stale", "disabled"):
                self.hook("claude", json.dumps({
                    "hook_event_name": "Notification", "session_id": "s1",
                    "notification_type": f"quota_auto_resume_{suffix}", "message": "Synthetic notification.",
                }))

        wait_ending()
        self.hook("claude", json.dumps(CLAUDE_STOP))
        self.assertEqual(self.signal_rows(), [])
        self.assertEqual(self.sup_json(*plan)["reason"], "no_current_exhaustion")
        failure = json.dumps({"hook_event_name": "StopFailure", "session_id": "s1", "error": "rate_limit",
                              "last_assistant_message": "Synthetic error.", "error_details": "Synthetic provider body."})
        self.hook("claude", failure)
        self.hook("claude", failure)
        exhausted = self.signal_rows()[0]
        self.assertEqual(self.sup_json(*plan)["status"], "ready")
        wait_ending()
        self.hook("claude", json.dumps(dict(CLAUDE_STOP, session_id="unrelated")))
        self.assertEqual([row["id"] for row in self.signal_rows()], [exhausted["id"]])
        with closing(sqlite3.connect(self.state / "supervisor.db")) as db, db:
            db.execute("""
                CREATE TRIGGER reject_fixture_recovery BEFORE INSERT ON signals
                WHEN NEW.kind = 'quota_recovered'
                BEGIN SELECT RAISE(ABORT, 'Synthetic store error.'); END
            """)
        diagnostic = "hos-quota-hook: claude signal failed (exit 1)\n"
        result = self.hook("claude", json.dumps(CLAUDE_STOP), stderr=diagnostic)
        self.assertEqual(result.stderr, diagnostic)
        self.assertEqual([row["id"] for row in self.signal_rows()], [exhausted["id"]])
        self.assertEqual(self.sup_json(*plan)["status"], "ready")
        with closing(sqlite3.connect(self.state / "supervisor.db")) as db, db:
            db.execute("DROP TRIGGER reject_fixture_recovery")
        self.hook("claude", json.dumps(CLAUDE_STOP))
        self.hook("claude", json.dumps(CLAUDE_STOP))
        wait_ending()
        self.assertEqual([row["kind"] for row in self.signal_rows()], ["quota_exhausted", "quota_recovered"])
        self.assertEqual(self.sup_json(*plan)["reason"], "no_current_exhaustion")

    def test_hook_claude_same_payload_twice_is_one_row(self):
        payload = json.dumps({"hook_event_name": "StopFailure", "session_id": "s1",
                              "error": "billing_error", "error_details": "429 too many requests"})
        self.hook("claude", payload)
        self.hook("claude", payload)
        rows = self.signal_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["kind"], rows[0]["dedupe_key"]), ("quota_exhausted", "s1|billing_error"))

    def test_hook_codex_snapshot_exhaust_and_recover(self):
        snap = {"rateLimits": {"primary": {"usedPercent": 100, "resetsAt": 1796999999},
                               "secondary": {"usedPercent": 40, "resetsAt": 1797000000},
                               "rateLimitReachedType": None}}
        self.hook("codex", json.dumps(snap))
        self.assertEqual(self.quota_status("codex")["status"], "exhausted")
        self.assertTrue(self.signal_rows()[0]["dedupe_key"].startswith("1796999999|"))
        ok = {"rateLimits": {"primary": {"usedPercent": 5, "resetsAt": 1797000000},
                             "secondary": {"usedPercent": 1, "resetsAt": 1797000100},
                             "rateLimitReachedType": None}}
        self.hook("codex", json.dumps(ok))
        self.assertEqual(self.quota_status("codex")["status"], "ok")
        kinds = [r["kind"] for r in self.signal_rows()]
        self.assertEqual(kinds, ["quota_exhausted", "quota_recovered"])
        self.assertTrue(self.signal_rows()[1]["dedupe_key"].startswith("ok|"))

    def test_hook_codex_below_threshold_nothing(self):
        self.hook("codex", json.dumps({"rateLimits": {"primary": {"usedPercent": 99, "resetsAt": 1}}}))
        self.assertEqual(self.signal_rows(), [])
        self.assertEqual(self.quota_status("codex")["status"], "unknown")

    def test_hook_codex_reached_type(self):
        self.hook("codex", json.dumps({"rateLimits": {"primary": {"usedPercent": 10, "resetsAt": 1},
                                                      "rateLimitReachedType": "rate_limit_reached"}}))
        self.assertEqual(self.quota_status("codex")["status"], "exhausted")
        self.assertTrue(self.signal_rows()[0]["dedupe_key"].startswith("reached|"))

    # --- D1 regressions: re-exhaustion after recovery must not be swallowed by the dedupe key ---

    def test_repeated_identical_exhaustion_without_recovery_is_one_row(self):
        # dedupe's original purpose: identical events with NO intervening recovery stay one row
        payload = json.dumps({"hook_event_name": "StopFailure", "session_id": "s1",
                              "error": "rate_limit"})
        for _ in range(3):
            self.hook("claude", payload)
        rows = [r for r in self.signal_rows() if r["kind"] == "quota_exhausted"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["dedupe_key"], "s1|rate_limit")
        self.assertEqual(self.quota_status("claude")["status"], "exhausted")

    def test_hook_claude_reexhaust_after_recovery_inserts_new_row(self):
        stopfailure = json.dumps({"hook_event_name": "StopFailure", "session_id": "s1",
                                  "error": "rate_limit"})
        self.hook("claude", stopfailure)
        self.assertEqual(self.quota_status("claude")["status"], "exhausted")
        self.hook("claude", json.dumps(CLAUDE_STOP))
        self.assertEqual(self.quota_status("claude")["status"], "ok")
        self.hook("claude", stopfailure)  # SAME session+error after recovery: must insert a new row
        self.hook("claude", stopfailure)  # ... and repeat within the new epoch still dedupes
        exhausted = [r for r in self.signal_rows() if r["kind"] == "quota_exhausted"]
        self.assertEqual(len(exhausted), 2)
        self.assertEqual(exhausted[0]["dedupe_key"], "s1|rate_limit")
        self.assertNotEqual(exhausted[1]["dedupe_key"], exhausted[0]["dedupe_key"])
        self.assertEqual(self.quota_status("claude")["status"], "exhausted")

    def test_hook_codex_reexhaust_after_recovery_inserts_new_row(self):
        reached = json.dumps({"rateLimits": {"primary": {"usedPercent": 10, "resetsAt": 1},
                                             "rateLimitReachedType": "rate_limit_reached"}})
        self.hook("codex", reached)
        self.assertEqual(self.quota_status("codex")["status"], "exhausted")
        self.assertTrue(self.signal_rows()[0]["dedupe_key"].startswith("reached|"))
        self.hook("codex", json.dumps({"rateLimits": {"primary": {"usedPercent": 5, "resetsAt": 2},
                                                      "secondary": None, "rateLimitReachedType": None}}))
        self.assertEqual(self.quota_status("codex")["status"], "ok")
        self.hook("codex", reached)  # same constant "reached" key after recovery
        self.hook("codex", reached)
        exhausted = [r for r in self.signal_rows() if r["kind"] == "quota_exhausted"]
        self.assertEqual(len(exhausted), 2)
        self.assertTrue(exhausted[0]["dedupe_key"].startswith("reached|"))
        self.assertNotEqual(exhausted[1]["dedupe_key"], exhausted[0]["dedupe_key"])
        self.assertEqual(self.quota_status("codex")["status"], "exhausted")

    def test_signal_exhaustion_epoch_is_per_source_and_project(self):
        # the epoch counts quota_recovered rows of the SAME (project, source) only
        self.sup("signal", "--source", "claude", "--kind", "quota_recovered", "--dedupe", "r1")
        self.sup("signal", "--source", "codex", "--kind", "quota_exhausted", "--dedupe", "reached")
        self.assertEqual([r["dedupe_key"] for r in self.sup_json("signals", "--source", "codex")],
                         ["reached"])  # claude's recovery does not suffix codex keys
        self.sup("--project", "other", "signal", "--source", "claude", "--kind", "quota_exhausted",
                 "--dedupe", "x")
        self.assertEqual([r["dedupe_key"] for r in self.sup_json("--project", "other", "signals")],
                         ["x"])  # another project is unaffected
        # with a recovery in this project, the next claude exhaustion folds epoch 1 into the key
        self.sup("signal", "--source", "claude", "--kind", "quota_exhausted", "--dedupe", "x")
        self.assertEqual([r["dedupe_key"] for r in self.sup_json("signals", "--source", "claude")],
                         ["r1", "x#e1"])
        # repeat within the same epoch dedupes; recovered/api_error keys are never folded
        self.sup("signal", "--source", "claude", "--kind", "quota_exhausted", "--dedupe", "x")
        self.sup("signal", "--source", "claude", "--kind", "quota_recovered", "--dedupe", "r2")
        self.sup("signal", "--source", "claude", "--kind", "quota_recovered", "--dedupe", "r2")
        self.sup("signal", "--source", "claude", "--kind", "api_error", "--dedupe", "e1")
        self.sup("signal", "--source", "claude", "--kind", "api_error", "--dedupe", "e1")
        self.assertEqual([r["dedupe_key"] for r in self.sup_json("signals", "--source", "claude")],
                         ["r1", "x#e1", "r2", "e1"])

    def test_literal_suffix_in_legacy_history_does_not_hide_new_exhaustion(self):
        self.state.mkdir()
        with sqlite3.connect(self.state / "supervisor.db") as db:
            db.executescript(OLD_SCHEMA + """
                CREATE TABLE signals(
                    id INTEGER PRIMARY KEY AUTOINCREMENT, project TEXT, ts REAL,
                    source TEXT, kind TEXT, dedupe_key TEXT, detail TEXT,
                    UNIQUE(project, source, kind, dedupe_key));
            """)
            for kind, key in (("quota_exhausted", "x#e1"), ("quota_recovered", "r1"),
                              ("quota_exhausted", "legacy#e1")):
                db.execute("INSERT INTO signals(project, ts, source, kind, dedupe_key, detail) "
                           "VALUES ('default', ?, 'claude', ?, ?, '{}')", (time.time(), kind, key))
        old_history = self.signal_rows()
        signal = ("signal", "--source", "claude")
        exhausted = (*signal, "--kind", "quota_exhausted", "--dedupe")
        self.assertEqual(self.sup_json(*exhausted, "legacy"), {"duplicate": True})
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda _: self.sup_json(*exhausted, "x"), range(4)))
        inserted = [result for result in results if not result["duplicate"]]
        self.assertEqual(len(inserted), 1)
        fresh = inserted[0]
        self.assertEqual(self.sup_json(*exhausted, "x"), {"duplicate": True})
        self.assertEqual(self.signal_rows()[:3], old_history)
        history = self.sup_json("signals")
        self.assertEqual(history[:3], old_history)
        self.assertEqual(history[-1]["dedupe_key"], "x#e1")
        self.assertEqual((history[-1]["natural_key"], history[-1]["recovery_id"]), ("x", 2))
        self.assertEqual(self.quota_status("claude")["signal_id"], fresh["id"])
        recover = (*signal, "--kind", "quota_recovered", "--dedupe", "r2", "--expect-exhausted")
        self.assertEqual(self.sup_json(*recover, "3"), {"stale": True})
        self.assertFalse(self.sup_json(*recover, str(fresh["id"]))["duplicate"])
        self.assertFalse(self.sup_json(*exhausted, "x")["duplicate"])

    def test_hook_codex_bare_object_and_string_numbers(self):
        self.hook("codex", json.dumps({"primary": {"usedPercent": "100", "resetsAt": "42"}}))
        self.assertEqual(self.quota_status("codex")["status"], "exhausted")
        self.assertTrue(self.signal_rows()[0]["dedupe_key"].startswith("42|"))
        # missing/odd fields are tolerated
        self.hook("codex", json.dumps({"rateLimits": {"primary": {"usedPercent": None},
                                                      "rateLimitReachedType": None}, "junk": 5}))
        self.hook("codex", json.dumps({"rateLimits": None}))

    def test_hook_robustness_always_exit_0_silent(self):
        for mode in ("claude", "codex"):
            self.hook(mode, "not json at all {{{")
            self.hook(mode, "")                       # empty stdin
            self.hook(mode, json.dumps([1, 2, 3]))    # non-object document
            self.hook(mode, json.dumps({}))
            self.hook(mode, json.dumps({"hook_event_name": "Weird", "error": "rate_limit"}))
        self.hook("nosuchmode", json.dumps({"hook_event_name": "StopFailure", "error": "rate_limit"}))

    def test_hook_survives_unwritable_store(self):
        blocked = Path(self.tmp.name) / "blocked"
        blocked.write_text("i am not a directory")  # state dir cannot be created/used
        env = dict(self.env, HOS_SUPERVISOR_STATE_DIR=str(blocked))
        self.hook("claude", json.dumps({"hook_event_name": "StopFailure", "session_id": "s",
                                        "error": "rate_limit", "error_details": "private text"}),
                  env=env, stderr="hos-quota-hook: claude signal failed (exit 1)\n")
        self.hook("claude", json.dumps(CLAUDE_STOP), env=env,
                  stderr="hos-quota-hook: claude quota-status failed (exit 1)\n")
        result = self.hook("codex", json.dumps({"rateLimits": {"primary": {"usedPercent": 100, "resetsAt": 1}}}),
                           env=env, stderr="hos-quota-hook: codex signal failed (exit 1)\n")
        self.assertNotIn(str(blocked), result.stderr)
        self.hook("codex", "garbage", env=env)

    def test_guarded_recovery_only_applies_to_the_current_exhaustion(self):
        def exhaust(key):
            return self.sup_json("signal", "--source", "claude", "--kind", "quota_exhausted",
                                 "--dedupe", key)["id"]

        first = exhaust("first")
        latest = exhaust("latest")
        recovery = ("signal", "--source", "claude", "--kind", "quota_recovered", "--expect-exhausted")
        self.assertEqual(self.sup_json(*recovery, str(first)), {"stale": True})
        self.assertEqual(self.sup_json("--project", "unrelated", *recovery, str(latest)), {"stale": True})
        self.assertEqual(self.quota_status("claude")["signal_id"], latest)
        applied = self.sup_json(*recovery, str(latest))
        self.assertEqual(self.sup_json(*recovery, str(latest)), {"stale": True})
        self.assertEqual(self.quota_status("claude")["signal_id"], applied["id"])
        self.assertEqual(len(self.signal_rows()), 3)

    def test_claude_recovery_requires_same_session_and_completed_turn(self):
        self.hook("claude", json.dumps({"hook_event_name": "StopFailure", "session_id": "s1",
                                        "error": "rate_limit"}))
        for payload in (
            dict(CLAUDE_STOP, session_id="unrelated"),
            dict(CLAUDE_STOP, hook_event_name="SessionStart"),
            dict(CLAUDE_STOP, stop_hook_active=True),
            dict(CLAUDE_STOP, last_assistant_message="  "),
            dict(CLAUDE_STOP, last_assistant_message=["not a supported field"]),
        ):
            self.hook("claude", json.dumps(payload))
        self.assertEqual(self.quota_status("claude")["status"], "exhausted")
        self.hook("claude", json.dumps(CLAUDE_STOP))
        self.assertEqual(self.quota_status("claude")["status"], "ok")
        self.assertNotIn("Finished.", self.signal_rows()[-1]["detail"])

    def test_pinned_claude_hook_never_rebinds_to_a_replacement_owner(self):
        self.env["HOS_SUPERVISOR_PROJECT"] = "claude-pinned-quota"
        self.sup("init", "--holder", "claude:old")
        overlay = json.loads((SCRIPTS.parent / "claude" / "quota-hooks.json").read_text())["hooks"]
        for event in ("StopFailure", "Stop"):
            self.assertEqual(overlay[event][0]["hooks"][0]["command"], "hos-quota-hook claude --pinned")
        for overrides in ({}, {"HOS_SUPERVISOR_ID": "claude:old"}, {"HOS_SUPERVISOR_GEN": "1"},
                          {"HOS_SUPERVISOR_ID": "codex:other", "HOS_SUPERVISOR_GEN": "1"}):
            with self.subTest(overrides=overrides):
                self.hook("claude", json.dumps(CLAUDE_LIMIT), "--pinned", env={**self.env, **overrides},
                          stderr="cannot establish project owner pin")
        self.assertEqual(self.signal_rows(), [])
        original = dict(self.env, HOS_SUPERVISOR_ID="claude:old", HOS_SUPERVISOR_GEN="1")
        self.sup("transfer", "--to", "claude:new")
        self.hook("claude", json.dumps(CLAUDE_LIMIT), "--pinned", env=original)
        self.assertEqual(self.signal_rows(), [])
        replacement = dict(self.env, HOS_SUPERVISOR_ID="claude:new", HOS_SUPERVISOR_GEN="2")
        for _ in range(2):
            self.hook("claude", json.dumps(CLAUDE_LIMIT), "--pinned", env=replacement)
        self.hook("claude", json.dumps(CLAUDE_STOP), "--pinned", env=original)
        self.hook("claude", json.dumps(CLAUDE_STOP))
        latest = self.quota_status("claude", "--include-signal")
        self.assertEqual(latest["owner_pin"], {"holder": "claude:new", "generation": 2})
        self.assertEqual(latest["status"], "exhausted")
        self.assertEqual(len(self.signal_rows()), 1)

    def pinned_claude_takeover(self, *, verified=False, earlier_session=None):
        self.env.update(HOS_SUPERVISOR_PROJECT="claude-handback", HOS_SUPERVISOR_AUTO_FAILOVER="1")
        self.sup("init", "--holder", "claude:original")
        pin = dict(self.env, HOS_SUPERVISOR_ID="claude:original", HOS_SUPERVISOR_GEN="1")
        if earlier_session is not None:
            self.hook("claude", json.dumps(dict(CLAUDE_LIMIT, session_id=earlier_session)), "--pinned", env=pin)
        self.hook("claude", json.dumps(CLAUDE_LIMIT), "--pinned", env=pin)
        exhausted = self.quota_status("claude")["signal_id"]
        activation = ("--source", "claude", "--cloud-holder", "claude:original", "--local-holder", "local-supervisor",
                      "--generation", "1", "--lanes", '{"gpu":{"state":"ready","profile":"q8","qualified":true}}',
                      *(("--verified-feed",) if verified else ()))
        planned = self.sup_json("activation-plan", *activation)
        attempt = self.sup_json("activation-reserve", *activation, "--signal-id", str(planned["signal_id"]))["attempt"]
        receipt = {key: attempt[key] for key in ("id", "project", "generation", "local_holder", "backend", "profile")}
        self.assertEqual(self.sup_json("activation-finalize", "--receipt",
                                       json.dumps(dict(receipt, outcome="ready", terminal="fixture-local")))["state"], "active")
        checkpoint = {"repository": "team/hos", "revision": "a" * 40, "plan": {"path": "PLAN.md", "sha256": "a" * 64},
                      "tasks": [], "assignments": [], "pending_decisions": [], "evidence": []}
        save = subprocess.run([sys.executable, str(SUP), "handover-save", "--holder", "local-supervisor",
                               "--generation", "2", "--expect-sequence", "0"], env=self.env,
                              input=json.dumps(checkpoint), text=True, capture_output=True, timeout=5)
        self.assertEqual(save.returncode, 0, save.stderr)
        stage = ("handback-stage", "--attempt", attempt["id"], "--holder", "local-supervisor", "--generation", "2",
                 "--checkpoint-sequence", "1", "--pending", "preserve", "--approve", "--recovery-signal")
        return pin, exhausted, stage

    def enrolled_claude_owner(self):
        self.env.update(HOS_SUPERVISOR_PROJECT="claude-enrolled-quota", HOS_SUPERVISOR_AUTO_FAILOVER="1",
                        GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1")
        self.sup("init", "--holder", "claude:original")
        return dict(self.env, HOS_SUPERVISOR_ID="claude:original", HOS_SUPERVISOR_GEN="1")

    def enroll_claude_quota_session(self):
        repo, native = self.state.parent / "repo", self.state.parent / "claude"
        repo.mkdir()
        native.mkdir()
        plan = b"# Fixture\n\n- [~] Review the recovery {#recover}\n  by: reviewer\n"
        (repo / "PLAN.md").write_bytes(plan)

        def git(*args):
            return subprocess.check_output(
                ["git", "-c", "user.name=HOS Fixture", "-c", "user.email=fixture@example.invalid", *args],
                cwd=repo, env=self.env, text=True, timeout=5,
            ).strip()

        git("init", "-q")
        git("commit", "--allow-empty", "-qm", "approved revision")
        checkpoint = {"repository": "team/hos", "revision": git("rev-parse", "HEAD"),
                      "plan": {"path": "PLAN.md", "sha256": hashlib.sha256(plan).hexdigest()},
                      "tasks": [{"id": "recover", "title": "Review the recovery", "state": "active",
                                 "acceptance": ["Keep the original quota session."]}],
                      "assignments": [{"name": "reviewer", "task": "recover", "source": "claude", "session": None}],
                      "pending_decisions": [], "evidence": []}
        self.save_claude_quota_checkpoint(checkpoint, "claude:original", "1", "0")
        original = self.sup_json(
            "cloud-session-enroll", "--source", "claude", "--holder", "claude:original", "--generation", "1",
            "--expect-sequence", "1", "--task", "recover", "--assignment", "reviewer", "--repo", str(repo),
            "--worktree", str(repo), "--provider-root", str(native), "--approve",
        )
        command = [sys.executable, str(SUP), "cloud-session-bind", "--source", "claude", "--holder", "claude:original",
                   "--generation", "1", "--enrollment", original["id"]]
        hook = {"hook_event_name": "SessionStart", "session_id": ENROLLED_CLAUDE_SESSION, "source": "startup",
                "cwd": str(repo), "transcript_path": str(native / f"{ENROLLED_CLAUDE_SESSION}.jsonl")}
        bound = subprocess.run(command, input=json.dumps(hook), env=self.env, text=True, capture_output=True, timeout=5)
        self.assertEqual(bound.returncode, 0, bound.stderr)
        self.assertEqual(json.loads(bound.stdout)["session"], ENROLLED_CLAUDE_SESSION)
        return checkpoint

    def save_claude_quota_checkpoint(self, checkpoint, holder, generation, previous):
        result = subprocess.run(
            [sys.executable, str(SUP), "handover-save", "--holder", holder, "--generation", generation,
             "--expect-sequence", previous], input=json.dumps(checkpoint), env=self.env, text=True,
            capture_output=True, timeout=5,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def enrolled_claude_takeover(self):
        env = self.enrolled_claude_owner()
        checkpoint = self.enroll_claude_quota_session()
        self.hook("claude", json.dumps(dict(CLAUDE_LIMIT, session_id=FOREIGN_CLAUDE_SESSION)), "--pinned", env=env)
        self.assertEqual(self.signal_rows(), [])
        self.hook("claude", json.dumps(dict(CLAUDE_LIMIT, session_id=ENROLLED_CLAUDE_SESSION)), "--pinned", env=env)
        settings = ("--source", "claude", "--cloud-holder", "claude:original", "--local-holder", "local-supervisor",
                    "--generation", "1", "--lanes", '{"gpu":{"state":"ready","profile":"q8","qualified":true}}',
                    "--verified-feed")
        planned = self.sup_json("activation-plan", *settings)
        attempt = self.sup_json("activation-reserve", *settings, "--signal-id", str(planned["signal_id"]))["attempt"]
        receipt = {key: attempt[key] for key in ("id", "project", "generation", "local_holder", "backend", "profile")}
        active = self.sup_json("activation-finalize", "--receipt",
                               json.dumps(dict(receipt, outcome="ready", terminal="fixture-local")))
        self.assertEqual(active["state"], "active")
        checkpoint["assignments"][0]["session"] = ENROLLED_CLAUDE_SESSION
        self.save_claude_quota_checkpoint(checkpoint, "local-supervisor", "2", "1")
        return env, attempt["id"], planned["signal_id"]

    def test_enrolled_claude_quota_refuses_other_threads_and_accepts_exact_native_hooks(self):
        env, attempt, exhausted = self.enrolled_claude_takeover()
        for event in (CLAUDE_LIMIT, CLAUDE_STOP):
            self.hook("claude", json.dumps(dict(event, session_id=FOREIGN_CLAUDE_SESSION)), "--pinned", env=env)
        self.assertEqual([row["id"] for row in self.signal_rows()], [exhausted])
        self.hook("claude", json.dumps(dict(CLAUDE_STOP, session_id=ENROLLED_CLAUDE_SESSION)), "--pinned", env=env)
        rows = self.signal_rows()
        self.assertEqual([row["kind"] for row in rows], ["quota_exhausted", "quota_recovered"])
        self.assertEqual(json.loads(rows[1]["detail"]), {"session_id": ENROLLED_CLAUDE_SESSION})
        handback = ("--attempt", attempt, "--generation", "2", "--checkpoint-sequence", "2", "--approve")
        self.sup_json("handback-stage", *handback, "--holder", "local-supervisor", "--pending", "preserve",
                      "--recovery-signal", str(rows[1]["id"]))
        for event in (CLAUDE_LIMIT, CLAUDE_STOP):
            self.hook("claude", json.dumps(dict(event, session_id=FOREIGN_CLAUDE_SESSION)), "--pinned", env=env)
        claim = ("handback-claim", *handback, "--holder", "claude:original")
        self.assertEqual(self.sup_json(*claim)["owner"]["generation"], 3)
        self.assertEqual(self.sup_json(*claim)["owner"]["generation"], 3)
        self.assertEqual(self.signal_rows(), rows)
        self.assertEqual([row["event"] for row in self.sup_json("journal")].count("managed_handback_claimed"), 1)

    def test_verified_claude_activation_refuses_preexisting_foreign_feed_after_enrollment(self):
        env = self.enrolled_claude_owner()
        self.hook("claude", json.dumps(dict(CLAUDE_LIMIT, session_id=FOREIGN_CLAUDE_SESSION)), "--pinned", env=env)
        foreign, = self.signal_rows()
        self.enroll_claude_quota_session()
        settings = ("--source", "claude", "--cloud-holder", "claude:original", "--local-holder", "local-supervisor",
                    "--generation", "1", "--lanes", '{"gpu":{"state":"ready","profile":"q8","qualified":true}}')
        manual = self.sup_json("activation-plan", *settings)
        self.assertEqual(manual["signal_id"], foreign["id"])
        self.assertEqual(self.sup_json("activation-plan", *settings, "--verified-feed"),
                         {"status": "idle", "reason": "unverified_quota_feed"})
        self.assertEqual(self.sup_json("activation-reserve", *settings, "--verified-feed", "--signal-id", str(foreign["id"])),
                         {"status": "idle", "reason": "unverified_quota_feed"})
        self.assertIsNone(self.sup_json("activation-status"))
        self.hook("claude", json.dumps(dict(CLAUDE_LIMIT, session_id=ENROLLED_CLAUDE_SESSION)), "--pinned", env=env)
        accepted = self.sup_json("activation-plan", *settings, "--verified-feed")
        selected = self.signal_rows()[-1]
        self.assertEqual(accepted["observed_signal_id"], selected["id"])
        attempt = self.sup_json("activation-reserve", *settings, "--verified-feed",
                                "--signal-id", str(accepted["signal_id"]))["attempt"]
        receipt = {key: attempt[key] for key in ("id", "project", "generation", "local_holder", "backend", "profile")}
        finalize = ("activation-finalize", "--receipt", json.dumps(dict(receipt, outcome="ready", terminal="fixture-local")))
        with closing(sqlite3.connect(self.state / "supervisor.db")) as db, db:
            db.execute("UPDATE signals SET detail=? WHERE id=?", (foreign["detail"], selected["id"]))
            db.execute("UPDATE quota_owner_pins SET natural_key=? WHERE signal_id=?",
                       (f"{FOREIGN_CLAUDE_SESSION}|rate_limit", selected["id"]))
        refused = self.sup_json(*finalize)
        self.assertEqual((refused["state"], refused["reason"]), ("needs_reconciliation", "quota_signal_changed"))
        self.assertEqual(self.sup_json("owner")["state"], "activation_pending")
        with closing(sqlite3.connect(self.state / "supervisor.db")) as db, db:
            db.execute("UPDATE signals SET detail=? WHERE id=?", (selected["detail"], selected["id"]))
            db.execute("UPDATE quota_owner_pins SET natural_key=? WHERE signal_id=?",
                       (f"{ENROLLED_CLAUDE_SESSION}|rate_limit", selected["id"]))
        self.assertEqual(self.sup_json(*finalize)["state"], "active")

    def test_verified_claude_handback_refuses_persisted_foreign_matched_pair(self):
        env, attempt, exhausted = self.enrolled_claude_takeover()
        self.hook("claude", json.dumps(dict(CLAUDE_STOP, session_id=ENROLLED_CLAUDE_SESSION)), "--pinned", env=env)
        first, recovered = self.signal_rows()
        self.assertEqual(first["id"], exhausted)
        handback = ("--attempt", attempt, "--generation", "2", "--checkpoint-sequence", "2", "--approve")
        stage = ("handback-stage", *handback, "--holder", "local-supervisor", "--pending", "preserve",
                 "--recovery-signal", str(recovered["id"]))
        claim = ("handback-claim", *handback, "--holder", "claude:original")

        def set_recorded_session(session):
            with closing(sqlite3.connect(self.state / "supervisor.db")) as db, db:
                for row in (first, recovered):
                    detail = dict(json.loads(row["detail"]), session_id=session)
                    db.execute("UPDATE signals SET detail=? WHERE id=?", (json.dumps(detail), row["id"]))

        set_recorded_session(FOREIGN_CLAUDE_SESSION)
        self.assertIn("no matching fresh recovery", self.sup(*stage, expect=4).stderr)
        self.assertEqual(self.sup_json("owner")["state"], "active")
        set_recorded_session(ENROLLED_CLAUDE_SESSION)
        staged = self.sup_json(*stage)
        set_recorded_session(FOREIGN_CLAUDE_SESSION)
        self.assertIn("no matching fresh recovery", self.sup(*claim, expect=4).stderr)
        self.assertEqual(self.sup_json("owner"), staged["owner"])
        set_recorded_session(ENROLLED_CLAUDE_SESSION)
        self.assertEqual(self.sup_json(*claim)["owner"]["generation"], 3)

    def test_original_pinned_claude_session_can_recover_during_local_takeover(self):
        pin, exhausted, stage = self.pinned_claude_takeover()
        for wrong in (dict(pin, HOS_SUPERVISOR_ID="claude:different-account"), dict(pin, HOS_SUPERVISOR_GEN="2")):
            self.hook("claude", json.dumps(CLAUDE_STOP), "--pinned", env=wrong)
        self.hook("claude", json.dumps(dict(CLAUDE_STOP, session_id="unrelated")), "--pinned", env=pin)
        self.hook("claude", json.dumps(dict(CLAUDE_LIMIT, session_id="late")), "--pinned", env=pin)
        self.assertEqual([row["id"] for row in self.signal_rows()], [exhausted])
        for _ in range(2):
            self.hook("claude", json.dumps(CLAUDE_STOP), "--pinned", env=pin)
        _, recovered = self.signal_rows()
        self.assertEqual(recovered["dedupe_key"], f"ok|{exhausted}")
        self.hook("claude", json.dumps(CLAUDE_LIMIT), "--pinned", env=pin)
        self.assertEqual(self.quota_status("claude")["signal_id"], recovered["id"])
        owner = self.sup_json(*stage, str(recovered["id"]))["owner"]
        self.assertEqual((owner["holder"], owner["generation"], owner["pending_holder"]),
                         ("local-supervisor", 2, "claude:original"))

    def test_verified_claude_handback_checks_recovery_session_at_write_stage_and_claim(self):
        pin, exhausted, stage = self.pinned_claude_takeover(verified=True, earlier_session="another-thread")
        before = self.signal_rows()
        self.assertEqual(len(before), 2)
        recovery = ("signal", "--source", "claude", "--kind", "quota_recovered", "--expect-exhausted", str(exhausted),
                    "--expect-holder", "claude:original", "--expect-generation", "1", "--dedupe", f"ok|{exhausted}")
        for detail in ('{"session_id":"another-thread"}', "{}", '{"session_id":"s1","session_id":"s1"}'):
            with self.subTest(detail=detail):
                self.assertEqual(self.sup_json(*recovery, "--detail", detail), {"stale": True})
        self.assertEqual(self.signal_rows(), before)

        self.hook("claude", json.dumps(CLAUDE_STOP), "--pinned", env=pin)
        recovered = self.signal_rows()[-1]
        self.assertEqual(json.loads(recovered["detail"]), {"session_id": "s1"})
        db_path = self.state / "supervisor.db"
        with closing(sqlite3.connect(db_path)) as db:
            # The first verified report starts the episode, but the latest
            # verified observation is the one approved for this activation.
            self.assertEqual(db.execute("SELECT a.signal_id, f.observation_id FROM activations a "
                                        "JOIN verified_activation_feeds f ON f.attempt_id=a.id").fetchone(),
                             (before[0]["id"], exhausted))

        def preexisting_detail(detail):
            with closing(sqlite3.connect(db_path)) as old, old:
                old.execute("UPDATE signals SET detail=? WHERE id=?", (detail, recovered["id"]))

        stage += (str(recovered["id"]),)
        claim = ("handback-claim", "--attempt", stage[2], "--holder", "claude:original",
                 "--generation", "2", "--checkpoint-sequence", "1", "--approve")
        preexisting_detail('{"session_id":"another-thread"}')
        self.assertIn("no matching fresh recovery", self.sup(*stage, expect=4).stderr)
        self.assertEqual(self.sup_json("owner")["state"], "active")
        preexisting_detail(recovered["detail"])
        self.assertEqual(self.sup_json(*stage)["owner"]["state"], "managed_handback_pending")
        preexisting_detail('{"session_id":"another-thread"}')
        self.assertIn("no matching fresh recovery", self.sup(*claim, expect=4).stderr)
        self.assertEqual(self.sup_json("owner")["state"], "managed_handback_pending")
        preexisting_detail(recovered["detail"])
        owner = self.sup_json(*claim)["owner"]
        self.assertEqual((owner["holder"], owner["generation"], owner["state"]), ("claude:original", 3, "active"))

    def test_pinned_activation_refuses_handback_from_later_unpinned_claude_episode(self):
        _, exhausted, stage = self.pinned_claude_takeover()
        self.hook("claude", json.dumps(dict(CLAUDE_LIMIT, session_id="legacy")))
        self.hook("claude", json.dumps(dict(CLAUDE_STOP, session_id="legacy")))
        original, unrelated, recovery = self.signal_rows()
        self.assertEqual(original["id"], exhausted)
        self.assertEqual(recovery["dedupe_key"], f"ok|{unrelated['id']}")
        refused = self.sup(*stage, str(recovery["id"]), expect=4)
        self.assertIn("no matching fresh recovery", refused.stderr)
        owner = self.sup_json("owner")
        self.assertEqual((owner["holder"], owner["generation"], owner["state"]), ("local-supervisor", 2, "active"))

    def test_verified_claude_reexhaustion_fences_pending_handback(self):
        pin, exhausted, stage = self.pinned_claude_takeover(verified=True)
        self.hook("claude", json.dumps(CLAUDE_STOP), "--pinned", env=pin)
        recovered = self.quota_status("claude")["signal_id"]
        self.assertGreater(recovered, exhausted)
        self.sup_json(*stage, str(recovered))
        failures = self.signal_rows()
        for wrong_env, wrong_event in (
            (pin, dict(CLAUDE_LIMIT, session_id="foreign-thread")),
            (dict(pin, HOS_SUPERVISOR_GEN="2"), CLAUDE_LIMIT),
            (dict(pin, HOS_SUPERVISOR_ID="claude:other"), CLAUDE_LIMIT),
        ):
            self.hook("claude", json.dumps(wrong_event), "--pinned", env=wrong_env)
        self.assertEqual(self.signal_rows(), failures)
        self.hook("claude", json.dumps(CLAUDE_LIMIT), "--pinned", env=pin)
        claim = ("handback-claim", "--attempt", stage[2], "--holder", "claude:original",
                 "--generation", "2", "--checkpoint-sequence", "1", "--approve")
        self.assertIn("no matching fresh recovery", self.sup(*claim, expect=4).stderr)
        self.assertEqual(self.sup_json("owner")["state"], "managed_handback_pending")
        signals = self.signal_rows()
        self.assertEqual([row["kind"] for row in signals], ["quota_exhausted", "quota_recovered", "quota_exhausted"])

    def test_verified_claude_reexhaustion_requires_new_recovery_before_staging(self):
        pin, exhausted, stage = self.pinned_claude_takeover(verified=True)
        self.hook("claude", json.dumps(CLAUDE_STOP), "--pinned", env=pin)
        recovered = self.quota_status("claude")["signal_id"]
        self.hook("claude", json.dumps(CLAUDE_LIMIT), "--pinned", env=pin)
        second = self.quota_status("claude")["signal_id"]
        self.assertGreater(second, recovered)
        self.assertIn("no matching fresh recovery", self.sup(*stage, str(recovered), expect=4).stderr)
        self.hook("claude", json.dumps(dict(CLAUDE_STOP, session_id="foreign-thread")), "--pinned", env=pin)
        self.assertEqual(self.quota_status("claude")["signal_id"], second)
        self.hook("claude", json.dumps(CLAUDE_STOP), "--pinned", env=pin)
        newest = self.signal_rows()[-1]
        self.assertEqual(newest["dedupe_key"], f"ok|{second}")
        self.assertGreater(newest["id"], exhausted)
        self.assertEqual(self.sup_json(*stage, str(newest["id"]))["owner"]["state"], "managed_handback_pending")

    def test_verified_claude_reexhaustion_fences_handback_restage_after_abort(self):
        pin, _, stage = self.pinned_claude_takeover(verified=True)
        self.hook("claude", json.dumps(CLAUDE_STOP), "--pinned", env=pin)
        recovered = str(self.quota_status("claude")["signal_id"])
        self.sup_json(*stage, recovered)
        attempt = stage[2]
        aborted = self.sup_json("handback-abort", "--attempt", attempt, "--holder", "local-supervisor",
                                "--generation", "2", "--checkpoint-sequence", "1", "--approve")
        self.assertEqual(aborted["owner"]["generation"], 3)
        checkpoint = self.sup_json("handover-read")["handover"]["checkpoint"]
        save = subprocess.run([sys.executable, str(SUP), "handover-save", "--holder", "local-supervisor",
                               "--generation", "3", "--expect-sequence", "1"], env=self.env,
                              input=json.dumps(checkpoint), text=True, capture_output=True, timeout=5)
        self.assertEqual(save.returncode, 0, save.stderr)
        common = ("--attempt", attempt, "--generation", "3", "--checkpoint-sequence", "2", "--approve")
        staged = self.sup_json("handback-stage", *common, "--holder", "local-supervisor",
                               "--pending", "preserve", "--recovery-signal", recovered)
        self.hook("claude", json.dumps(CLAUDE_LIMIT), "--pinned", env=pin)
        claim = ("handback-claim", *common, "--holder", "claude:original")
        self.assertIn("no matching fresh recovery", self.sup(*claim, expect=4).stderr)
        self.assertEqual(self.sup_json("owner"), staged["owner"])
        signals = self.signal_rows()
        self.hook("claude", json.dumps(CLAUDE_STOP), "--pinned", env=pin)
        self.assertEqual(self.signal_rows(), signals)
        self.sup_json("handback-abort", *common, "--holder", "local-supervisor")
        self.sup_json("transfer", "--to", "claude:replacement")
        self.hook("claude", json.dumps(CLAUDE_STOP), "--pinned", env=pin)
        self.assertEqual(self.signal_rows(), signals)

    def test_codex_sparse_stale_or_other_bucket_does_not_clear_exhaustion(self):
        full = {"limitId": "codex", "primary": {"usedPercent": 20, "resetsAt": 10, "windowDurationMins": 60},
                "secondary": {"usedPercent": 30, "resetsAt": 20}, "rateLimitReachedType": None}
        exhausted = dict(full, secondary={"usedPercent": 100, "resetsAt": 20})
        notification = {"method": "account/rateLimits/updated", "params": {"rateLimits": exhausted}}
        self.hook("codex", json.dumps(notification))
        for payload in (
            {"rateLimits": None},
            {"rateLimits": dict(full, limitId="codex_other")},
            {"rateLimits": dict(full, secondary=None)},
            {"rateLimits": dict(full, secondary={"usedPercent": 20, "resetsAt": 19})},
            {"rateLimits": dict(full, primary=dict(full["primary"], windowDurationMins=5))},
            {"rateLimits": dict(full, primary={"usedPercent": True, "resetsAt": 10})},
            {"rateLimits": dict(full, secondary={"usedPercent": "NaN", "resetsAt": 20})},
            {"rateLimits": dict(full, rateLimitReachedType="unrecognized")},
            {"rateLimits": dict(full, spendControlReached=True)},
            {"rateLimits": {key: value for key, value in full.items() if key != "rateLimitReachedType"}},
            {"rateLimitsByLimitId": {"codex_other": full}, "rateLimits": full},
        ):
            self.hook("codex", json.dumps(payload))
        self.assertEqual(self.quota_status("codex")["status"], "exhausted")
        self.hook("codex", json.dumps({"id": 13, "result": {"rateLimitsByLimitId": {"codex": full}}}))
        self.assertEqual(self.quota_status("codex")["status"], "ok")

    def test_codex_can_recover_when_the_account_only_has_a_secondary_window(self):
        full = {"limitId": "codex", "primary": None,
                "secondary": {"usedPercent": 100, "resetsAt": 20}, "rateLimitReachedType": None}
        self.hook("codex", json.dumps({"rateLimits": full}))
        self.assertEqual(self.quota_status("codex")["status"], "exhausted")
        full["secondary"] = {"usedPercent": 20, "resetsAt": 40}
        self.hook("codex", json.dumps({"rateLimits": full}))
        self.assertEqual(self.quota_status("codex")["status"], "ok")

    def test_codex_stream_matches_only_native_quota_notifications(self):
        snap = {"limitId": "codex", "primary": {"usedPercent": 100, "resetsAt": 60},
                "secondary": None, "rateLimitReachedType": None}
        events = [
            {"method": "account/rateLimits/updated", "params": {"rateLimits": snap}},
            {"method": "thread/updated", "params": {"rateLimits": dict(snap, primary={"usedPercent": 1, "resetsAt": 70})}},
        ]
        oversized = "x" * (load_hook().MAX_INPUT + 20)
        self.hook("codex", oversized + "\n" + "\n".join(map(json.dumps, events)) + "\n", "--stream")
        self.assertEqual(self.quota_status("codex")["status"], "exhausted")

    def test_codex_watch_correlates_read_and_prefers_native_update(self):
        proxy = Path(self.tmp.name) / "codex"
        proxy.write_text("#!" + sys.executable + "\n" + CODEX_PROXY_STUB + textwrap.dedent("""\
            assert read()["method"] == "initialize"
            send({"id": 0, "result": {}})
            assert read()["method"] == "initialized"
            assert read() == {"id": 1, "method": "account/rateLimits/read"}
            snapshot = {"limitId": "codex", "primary": {"usedPercent": 100, "resetsAt": 60},
                        "secondary": None, "rateLimitReachedType": None}
            good = dict(snapshot, primary={"usedPercent": 1, "resetsAt": 60})
            send({"method": "account/rateLimits/updated", "params": {"rateLimits": good}})
            send({"method": "account/rateLimits/updated", "params": {"rateLimits": snapshot}})
            send({"method": "account/rateLimits/updated", "params": {"rateLimits": snapshot}})
            send({"id": 1, "result": {"rateLimits": good}})
            send({"id": 23, "result": {"rateLimits": good}})
        """))
        proxy.chmod(0o700)
        env = dict(self.env, PATH=str(proxy.parent) + os.pathsep + os.environ.get("PATH", ""))
        self.hook("codex", "", "--watch", env=env, expect=1,
                  stderr="hos-quota-hook: codex watch app-server connection closed")
        self.assertEqual([row["kind"] for row in self.signal_rows()], ["quota_exhausted"])

    def test_codex_watcher_rejects_bad_upgrade_without_leaking_headers(self):
        proxy = Path(self.tmp.name) / "codex"
        stub = CODEX_PROXY_STUB.replace(' + accept + ', ' + b"private_invalid_nonce" + ')
        proxy.write_text("#!" + sys.executable + "\n" + stub)
        proxy.chmod(0o700)
        env = dict(self.env, PATH=str(proxy.parent) + os.pathsep + os.defpath)
        result = self.hook("codex", "", "--watch", env=env, expect=1,
                           stderr="hos-quota-hook: codex watch invalid app-server transport")
        self.assertNotIn("private_invalid_nonce", result.stderr)
        self.assertEqual(self.signal_rows(), [])

    def test_existing_db_without_signals_table_is_upgraded(self):
        self.state.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(str(self.state / "supervisor.db"))
        db.executescript(OLD_SCHEMA)  # an old database: owner/reports/journal, no signals
        db.execute("INSERT INTO owner(project, holder, generation, state, pending_holder, updated) "
                   "VALUES ('default', 'claude', 1, 'active', NULL, 1.0)")
        db.execute("INSERT INTO reports(id, project, worker, body, created, generation, "
                   "acked_by, acked_generation, acked_at) VALUES ('r1', 'default', 'w', 'old', 1.0, 0, NULL, NULL, NULL)")
        db.commit()
        db.close()
        out = self.sup_json("signal", "--source", "claude", "--kind", "quota_exhausted", "--dedupe", "d1")
        self.assertFalse(out["duplicate"])
        self.assertEqual([r["dedupe_key"] for r in self.sup_json("signals")], ["d1"])
        self.assertEqual(self.quota_status("claude")["status"], "exhausted")
        db = sqlite3.connect(str(self.state / "supervisor.db"))
        try:  # pre-existing data survived the upgrade untouched
            self.assertEqual(db.execute("SELECT body FROM reports WHERE id='r1'").fetchone()[0], "old")
            self.assertEqual(db.execute("SELECT holder FROM owner").fetchone()[0], "claude")
        finally:
            db.close()

    def private_codex_watch(self, scenario, *, write_failures=0, repair_store=False):
        private = Path(self.tmp.name)
        proxy = private / "codex"
        marker = private / "proxy-finished"
        marker.unlink(missing_ok=True)
        proxy.write_text("#!" + sys.executable + "\n" + CODEX_PROXY_STUB + textwrap.dedent("""\
            import select
            import subprocess
            import time
            from pathlib import Path

            def update(snapshot):
                send({"method": "account/rateLimits/updated", "params": {"rateLimits": snapshot}})
            def result(request_id, snapshot, allowed=True):
                send({"id": request_id, "result": {"rateLimits": snapshot, "ordinaryUsageAllowed": allowed}})
            def quiet():
                assert not select.select([sys.stdin], [], [], .25)[0]
            def window(used, reset):
                return {"usedPercent": used, "windowDurationMins": 60, "resetsAt": reset}
            def sparse(reset):
                return {"limitId": "codex", "primary": window(12, reset)}
            def snapshot(used, reset):
                return {"limitId": "codex", "primary": window(used, reset),
                        "secondary": None, "rateLimitReachedType": None}

            assert read()["method"] == "initialize"
            send({"id": 0, "result": {}})
            assert read() == {"method": "initialized"}
            assert read() == {"id": 1, "method": "account/rateLimits/read"}
        """) + textwrap.dedent(f"""
            def wait_for_write_failure(number):
                marker = Path({str(private)!r}) / f"signal-failure-{{number}}"
                deadline = time.monotonic() + 5
                while not marker.exists():
                    assert time.monotonic() < deadline
                    time.sleep(.02)

            def controller(*args):
                result = subprocess.run([sys.executable, {str(SUP)!r}, *args],
                                        check=True, capture_output=True, text=True, timeout=3)
                return json.loads(result.stdout)
        """) + textwrap.dedent(scenario) + f"\nPath({str(marker)!r}).touch()\n")
        proxy.chmod(0o700)
        env = {**self.env, "PATH": f"{private}{os.pathsep}{os.defpath}"}
        connection_closed = "hos-quota-hook: codex watch app-server connection closed\n"
        if not write_failures:
            self.hook("codex", "", "--watch", env=env, expect=1, stderr=connection_closed.strip())
        else:
            with closing(sqlite3.connect(self.state / "supervisor.db")) as db, db:
                db.execute("""
                    CREATE TRIGGER reject_native_recovery BEFORE INSERT ON journal
                    WHEN NEW.event = 'signal' AND json_extract(NEW.detail, '$.kind') = 'quota_recovered'
                    BEGIN SELECT RAISE(ABORT, 'Private write fault.'); END
                """)
            with subprocess.Popen([sys.executable, "-B", str(HOOK), "codex", "--watch"], env=env,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as watcher:
                try:
                    for number in range(1, write_failures + 1):
                        self.assertTrue(select.select([watcher.stderr], [], [], 5)[0],
                                        "watcher did not report the failed recovery write")
                        self.assertEqual(watcher.stderr.readline(), "hos-quota-hook: codex signal failed (exit 1)\n")
                        self.assertEqual([row["kind"] for row in self.signal_rows()], ["quota_exhausted"])
                        with closing(sqlite3.connect(self.state / "supervisor.db")) as db, db:
                            self.assertEqual(db.execute("SELECT COUNT(*) FROM quota_recoveries").fetchone()[0], 0)
                            if repair_store:
                                db.execute("DROP TRIGGER reject_native_recovery")
                        (private / f"signal-failure-{number}").touch()
                    self.assertEqual(watcher.communicate(timeout=6), ("", connection_closed))
                    self.assertEqual(watcher.returncode, 1)
                finally:
                    if watcher.poll() is None:
                        watcher.kill()
                        watcher.wait(timeout=5)
        self.assertTrue(marker.exists(), "private proxy did not complete the expected protocol")

    def test_codex_watch_correlates_sparse_recovery_only_for_active_episode(self):
        self.private_codex_watch("""
            result(1, snapshot(10, 60))
            update(sparse(70))  # no active exhaustion
            quiet()
            update(snapshot(100, 60))
            update(dict(sparse(70), limitId="codex_other"))
            update(sparse(50))  # backward reset
            update(dict(sparse(70), primary={"usedPercent": True}))
            quiet()
            update(sparse(70))
            assert read() == {"id": 2, "method": "account/rateLimits/read"}
            result(20, snapshot(5, 70))  # response to an unrelated request
            update(sparse(70))  # duplicate notice while read is pending
            result(2, snapshot(15, 70))
            update(sparse(70))
            quiet()
        """)
        rows = self.signal_rows()
        self.assertEqual([row["kind"] for row in rows], ["quota_exhausted", "quota_recovered"])
        self.assertEqual(rows[1]["dedupe_key"], f"ok|{rows[0]['id']}")

    def test_codex_watch_malformed_notifications_do_not_discard_correlated_reads(self):
        self.private_codex_watch("""
            update({"limitId": "codex"})  # no quota evidence during the initial read
            result(1, snapshot(100, 60), allowed=False)
            update(sparse(70))
            assert select.select([sys.stdin], [], [], 2)[0], "initial quota read was discarded"
            assert read() == {"id": 2, "method": "account/rateLimits/read"}
            update(dict(sparse(90), primary={"usedPercent": True, "resetsAt": 90}))
            result(2, snapshot(10, 70))
            update(sparse(80))
            quiet()  # The first refresh committed, so there is no second request.
        """)
        exhausted, recovered = self.signal_rows()
        self.assertEqual((exhausted["kind"], recovered["kind"]), ("quota_exhausted", "quota_recovered"))
        self.assertEqual(recovered["dedupe_key"], f"ok|{exhausted['id']}")

    def test_codex_watch_exhaustion_notification_still_supersedes_a_pending_read(self):
        self.private_codex_watch("""
            result(1, snapshot(100, 60), allowed=False)
            update(sparse(70))
            assert read() == {"id": 2, "method": "account/rateLimits/read"}
            update(snapshot(100, 60))  # Valid exhaustion, even when the ledger dedupes it.
            result(2, snapshot(10, 70))
            quiet()
        """)
        self.assertEqual([row["kind"] for row in self.signal_rows()], ["quota_exhausted"])

    def test_codex_watch_limits_refreshes_and_preserves_newer_notifications(self):
        self.private_codex_watch("""
            result(1, snapshot(100, 60), allowed=False)
            update(sparse(70))
            assert read() == {"id": 2, "method": "account/rateLimits/read"}
            update(sparse(80))
            result(2, snapshot(10, 70))
            assert read() == {"id": 3, "method": "account/rateLimits/read"}
            update(sparse(75))  # older than the most recent hint
            result(3, snapshot(9, 79))  # fresh relative to the episode, stale relative to hint
            update(sparse(90))
            quiet()  # at most two refresh reads for the same exhaustion
        """)
        self.assertEqual([row["kind"] for row in self.signal_rows()], ["quota_exhausted"])

    def test_codex_watch_rechecks_identical_window_after_a_failed_recovery_write(self):
        self.env["HOS_SUPERVISOR_PROJECT"] = "codex-write-retry"
        self.sup("init", "--holder", "codex:fixture")
        self.private_codex_watch("""
            result(1, snapshot(100, 60), allowed=False)
            update(sparse(70))
            assert read() == {"id": 2, "method": "account/rateLimits/read"}
            update(sparse(70))  # This copy arrived before the failed write.
            result(2, snapshot(10, 70))
            wait_for_write_failure(1)
            quiet()  # Wait for a fresh hint rather than retrying the pending copy.
            update(sparse(70))
            assert read() == {"id": 3, "method": "account/rateLimits/read"}
            result(3, snapshot(10, 70))
            update(sparse(70))
            quiet()
        """, write_failures=1, repair_store=True)
        exhausted, recovered = self.signal_rows()
        self.assertEqual((exhausted["kind"], recovered["kind"]), ("quota_exhausted", "quota_recovered"))
        with closing(sqlite3.connect(self.state / "supervisor.db")) as db:
            self.assertEqual(db.execute("SELECT signal_id, exhausted_id FROM quota_recoveries").fetchall(),
                             [(recovered["id"], exhausted["id"])])

    def test_codex_watch_failed_write_retries_still_spend_the_read_budget(self):
        self.env["HOS_SUPERVISOR_PROJECT"] = "codex-write-budget"
        self.sup("init", "--holder", "codex:fixture")
        self.private_codex_watch("""
            result(1, snapshot(100, 60), allowed=False)
            for attempt, request in enumerate((2, 3), start=1):
                update(sparse(70))
                assert read() == {"id": request, "method": "account/rateLimits/read"}
                result(request, snapshot(10, 70))
                wait_for_write_failure(attempt)
            update(sparse(70))
            update(sparse(80))
            quiet()
        """, write_failures=2)
        self.assertEqual([row["kind"] for row in self.signal_rows()], ["quota_exhausted"])

    def test_codex_watch_refresh_requires_true_backend_permission(self):
        self.private_codex_watch("""
            result(1, snapshot(100, 60), allowed=False)
            update(snapshot(10, 70))  # complete-looking rolling snapshots can also be sparse
            assert read() == {"id": 2, "method": "account/rateLimits/read"}
            result(2, snapshot(10, 70), allowed=None)
            update(sparse(80))
            assert read() == {"id": 3, "method": "account/rateLimits/read"}
            result(3, snapshot(10, 80), allowed=False)
            quiet()
        """)
        self.assertEqual([row["kind"] for row in self.signal_rows()], ["quota_exhausted"])

    def test_codex_watcher_pins_exhaustion_and_recovery_to_the_observing_generation(self):
        self.env.update(HOS_SUPERVISOR_PROJECT="codex-watch-fixture", HOS_SUPERVISOR_POLICY="auto-failover")
        self.sup("init", "--holder", "codex:original")
        self.private_codex_watch("""
            result(1, snapshot(100, 60), allowed=False)
            update(sparse(70))
            assert read() == {"id": 2, "method": "account/rateLimits/read"}
            current = controller("quota-status", "--source", "codex", "--include-signal")
            assert current["owner_pin"] == {"holder": "codex:original", "generation": 1}
            assert controller("transfer", "--to", "codex:replacement")["generation"] == 2
            result(2, snapshot(10, 70), allowed=False)
            update(snapshot(100, 80))  # arrives after transfer on the old connection
        """)
        old, = self.signal_rows()
        plan = ("--source", "codex", "--cloud-holder", "codex:replacement", "--local-holder", "fixture-local",
                "--generation", "2", "--lanes", '{"gpu":{"state":"ready","profile":"q8","qualified":true}}')
        self.assertEqual(self.sup_json("activation-plan", *plan)["reason"], "no_current_exhaustion")
        self.assertEqual(self.sup_json("activation-reserve", *plan, "--signal-id", str(old["id"]))["status"], "idle")
        self.assertEqual(self.sup_json("owner")["generation"], 2)

        self.env.update(HOS_SUPERVISOR_ID="codex:replacement", HOS_SUPERVISOR_GEN="2")
        self.private_codex_watch(f"""
            result(1, snapshot(100, 60), allowed=False)  # same windows as the old holder
            update(sparse(70))
            assert read() == {{"id": 2, "method": "account/rateLimits/read"}}
            ready = controller("activation-plan", *{plan!r})
            assert ready["status"] == "ready" and ready["signal_id"] != {old["id"]}
            reserved = controller("activation-reserve", *{plan!r}, "--signal-id", str(ready["signal_id"]))
            assert reserved["status"] == "reserved" and reserved["attempt"]["generation"] == 3
            result(99, snapshot(10, 80))  # unrelated response
            update(sparse(80))
            result(2, snapshot(10, 70))  # previous hint
            assert read() == {{"id": 3, "method": "account/rateLimits/read"}}
            assert controller("quota-status", "--source", "codex")["status"] == "exhausted"
            result(3, snapshot(10, 80))
        """)
        _, current, recovery = self.signal_rows()
        self.assertEqual((current["kind"], recovery["kind"]), ("quota_exhausted", "quota_recovered"))
        self.assertEqual(recovery["dedupe_key"], f"ok|{current['id']}")
        signals = self.sup_json("signals")
        self.assertEqual(signals[0]["natural_key"], signals[1]["natural_key"])
        attempt = self.sup_json("activation-status")
        receipt = {key: attempt[key] for key in ("id", "project", "generation", "local_holder", "backend", "profile")}
        outcome = self.sup_json("activation-finalize", "--receipt",
                                json.dumps(dict(receipt, outcome="ready", terminal="fixture-terminal")))
        self.assertEqual((outcome["state"], outcome["reason"]), ("needs_reconciliation", "quota_signal_changed"))
        self.assertEqual(self.sup_json("owner")["state"], "activation_pending")


    def durable_codex_takeover(self, *, pinned=True):
        self.env.update(HOS_SUPERVISOR_PROJECT="durable-codex-quota", HOS_SUPERVISOR_POLICY="auto-failover")
        self.sup("init", "--holder", "codex:original")
        if pinned:
            self.private_codex_watch("""
                result(1, snapshot(100, 60), allowed=False)
                update(snapshot(100, 70))
            """)
        else:
            self.sup("signal", "--source", "codex", "--kind", "quota_exhausted")
        signals = self.signal_rows()
        attempt = self.sup_json("activation-reserve", "--source", "codex", "--cloud-holder", "codex:original",
                                "--local-holder", "local-supervisor", "--generation", "1",
                                "--signal-id", str(signals[0]["id"]),
                                "--lanes", '{"gpu":{"state":"ready","profile":"q8","qualified":true}}')["attempt"]
        receipt = {key: attempt[key] for key in ("id", "project", "generation", "local_holder", "backend", "profile")}
        self.assertEqual(self.sup_json("activation-finalize", "--receipt",
                                       json.dumps(dict(receipt, outcome="ready", terminal="fixture-local")))["state"], "active")
        elapsed = 3 * 86400
        with closing(sqlite3.connect(self.state / "supervisor.db")) as db, db:
            db.execute("UPDATE signals SET ts=ts-?", (elapsed,))
            db.execute("UPDATE activations SET created=created-?, updated=updated-?", (elapsed, elapsed))
            db.execute("UPDATE owner SET updated=updated-?", (elapsed,))
        return attempt, signals[0]["id"], signals[-1]["id"]

    def test_codex_durable_episode_recovers_through_claim_after_three_days(self):
        attempt, anchor, episode = self.durable_codex_takeover()
        self.assertNotEqual(anchor, episode)
        self.assertEqual(self.quota_status("codex")["status"], "unknown")
        status = self.quota_status("codex", "--include-signal", "--for-recovery")
        self.assertEqual((status["signal_id"], status["owner_pin"]),
                         (episode, {"holder": "codex:original", "generation": 1}))
        self.assertEqual(status["detail"]["windows"]["primary"]["resetsAt"], 70)
        recover = ("signal", "--source", "codex", "--kind", "quota_recovered", "--expect-holder", "codex:original")
        self.assertEqual(self.sup_json(*recover, "--expect-generation", "1", "--expect-exhausted", str(anchor)),
                         {"stale": True})
        self.assertEqual(self.sup_json(*recover, "--expect-generation", "2", "--expect-exhausted", str(episode)),
                         {"stale": True})

        self.env.update(HOS_SUPERVISOR_ID="codex:original", HOS_SUPERVISOR_GEN="1")
        self.private_codex_watch("""
            result(1, snapshot(10, 65), allowed=False)
            update(sparse(65))  # older than the most recent exhaustion
            quiet()
            update(sparse(80))
            assert read() == {"id": 2, "method": "account/rateLimits/read"}
            result(2, snapshot(10, 80), allowed=True)
        """)
        recovered = self.signal_rows()[-1]
        self.assertEqual((recovered["kind"], recovered["dedupe_key"]), ("quota_recovered", f"ok|{episode}"))
        self.assertLess(time.time() - recovered["ts"], 30)

        checkpoint = {"repository": "team/hos", "revision": "a" * 40, "plan": {"path": "PLAN.md", "sha256": "a" * 64},
                      "tasks": [], "assignments": [], "pending_decisions": [], "evidence": []}
        save = subprocess.run([sys.executable, str(SUP), "handover-save", "--holder", "local-supervisor",
                               "--generation", "2", "--expect-sequence", "0"], env=self.env,
                              input=json.dumps(checkpoint), text=True, capture_output=True, timeout=5)
        self.assertEqual(save.returncode, 0, save.stderr)
        scope = ("--attempt", attempt["id"], "--generation", "2", "--checkpoint-sequence", "1", "--approve")
        stage = self.sup_json("handback-stage", *scope, "--holder", "local-supervisor",
                              "--pending", "preserve", "--recovery-signal", str(recovered["id"]))
        self.assertEqual(stage["owner"]["state"], "managed_handback_pending")
        with closing(sqlite3.connect(self.state / "supervisor.db")) as db, db:
            db.execute("UPDATE signals SET ts=ts-? WHERE id=?", (sup.DEFAULT_QUOTA_MAX_AGE + 1, recovered["id"]))
        claim = ("handback-claim", *scope, "--holder", "codex:original")
        self.assertIn("no matching fresh recovery", self.sup(*claim, expect=4).stderr)
        with closing(sqlite3.connect(self.state / "supervisor.db")) as db, db:
            db.execute("UPDATE signals SET ts=? WHERE id=?", (recovered["ts"], recovered["id"]))
        owner = self.sup_json(*claim)["owner"]
        self.assertEqual((owner["holder"], owner["generation"], owner["state"]), ("codex:original", 3, "active"))

    def test_codex_aged_exhaustion_without_active_takeover_stays_ineligible(self):
        self.env.update(HOS_SUPERVISOR_PROJECT="expired-codex-quota", HOS_SUPERVISOR_POLICY="auto-failover")
        self.sup("init", "--holder", "codex:original")
        pin = ("--source", "codex", "--expect-holder", "codex:original", "--expect-generation", "1")
        exhausted = self.sup_json("signal", *pin, "--kind", "quota_exhausted")["id"]
        with closing(sqlite3.connect(self.state / "supervisor.db")) as db, db:
            db.execute("UPDATE signals SET ts=ts-?", (sup.DEFAULT_QUOTA_MAX_AGE + 1,))
        plan = self.sup_json("activation-plan", "--source", "codex", "--cloud-holder", "codex:original",
                             "--local-holder", "local-supervisor", "--generation", "1",
                             "--lanes", '{"gpu":{"state":"ready","profile":"q8","qualified":true}}')
        self.assertEqual(plan["reason"], "no_current_exhaustion")
        self.assertEqual(self.quota_status("codex", "--for-recovery")["status"], "unknown")
        self.assertEqual(self.sup_json("signal", *pin, "--kind", "quota_recovered",
                                       "--expect-exhausted", str(exhausted)), {"stale": True})

    def test_codex_durable_episode_refuses_legacy_exhaustion(self):
        _, _, exhausted = self.durable_codex_takeover(pinned=False)
        self.assertEqual(self.quota_status("codex", "--for-recovery")["status"], "unknown")
        self.assertEqual(self.sup_json("signal", "--source", "codex", "--kind", "quota_recovered",
                                       "--expect-exhausted", str(exhausted)), {"stale": True})

    def test_codex_durable_episode_cannot_skip_a_later_unpinned_signal(self):
        _, _, exhausted = self.durable_codex_takeover()
        newer = self.sup_json("signal", "--source", "codex", "--kind", "quota_exhausted")["id"]
        self.assertEqual(self.quota_status("codex", "--for-recovery")["signal_id"], newer)
        self.assertEqual(self.sup_json("signal", "--source", "codex", "--kind", "quota_recovered",
                                       "--expect-holder", "codex:original", "--expect-generation", "1",
                                       "--expect-exhausted", str(exhausted)), {"stale": True})
        self.assertEqual(self.sup_json("owner")["holder"], "local-supervisor")

    def test_codex_durable_episode_refuses_replaced_episode_and_owner(self):
        _, _, exhausted = self.durable_codex_takeover()
        self.sup("transfer", "--to", "codex:replacement")
        self.assertEqual(self.quota_status("codex", "--for-recovery")["status"], "unknown")
        pin = ("--source", "codex", "--expect-holder", "codex:original", "--expect-generation", "1")
        recover = ("signal", *pin, "--kind", "quota_recovered", "--expect-exhausted", str(exhausted))
        self.assertEqual(self.sup_json(*recover), {"stale": True})
        newer = self.sup_json("signal", "--source", "codex", "--kind", "quota_exhausted",
                              "--expect-holder", "codex:replacement", "--expect-generation", "3")["id"]
        self.assertEqual(self.quota_status("codex", "--for-recovery")["signal_id"], newer)
        self.assertEqual(self.sup_json(*recover), {"stale": True})

    def test_codex_watcher_does_not_repeat_an_attempt_after_same_holder_rollback(self):
        self.env.update(HOS_SUPERVISOR_PROJECT="codex-rollback-fixture", HOS_SUPERVISOR_POLICY="auto-failover")
        self.sup("init", "--holder", "codex:original")
        observation = "result(1, snapshot(100, 60), allowed=False)"
        self.private_codex_watch(observation)
        old, = self.signal_rows()
        plan = ("--source", "codex", "--cloud-holder", "codex:original", "--local-holder", "fixture-local",
                "--lanes", '{"gpu":{"state":"ready","profile":"q8","qualified":true}}')
        attempt = self.sup_json("activation-reserve", *plan, "--generation", "1",
                                "--signal-id", str(old["id"]))["attempt"]
        receipt = {key: attempt[key] for key in ("id", "project", "generation", "local_holder", "backend", "profile")}
        self.sup_json("activation-finalize", "--receipt", json.dumps(dict(receipt, outcome="absent", terminal=None)))
        self.assertEqual(self.sup_json("activation-plan", *plan, "--generation", "3")["reason"],
                         "no_current_exhaustion")
        self.private_codex_watch(observation)
        self.assertEqual(len(self.signal_rows()), 2)
        decision = self.sup_json("activation-plan", *plan, "--generation", "3")
        self.assertEqual((decision["status"], decision["attempt"]["id"]), ("already_attempted", attempt["id"]))

    def test_codex_watcher_started_unmanaged_cannot_supply_activation_evidence_after_init(self):
        self.env.update(HOS_SUPERVISOR_PROJECT="codex-init-fixture", HOS_SUPERVISOR_POLICY="auto-failover")
        plan = ("--source", "codex", "--cloud-holder", "codex:initialized", "--local-holder", "fixture-local",
                "--generation", "1", "--lanes", '{"gpu":{"state":"ready","profile":"q8","qualified":true}}')
        self.private_codex_watch(f"""
            result(1, snapshot(100, 60), allowed=False)
            update(sparse(70))
            assert read() == {{"id": 2, "method": "account/rateLimits/read"}}
            status = controller("quota-status", "--source", "codex", "--include-signal")
            assert status["status"] == "exhausted" and status["observed_unmanaged"] is True
            assert controller("init", "--holder", "codex:initialized")["generation"] == 1
            assert controller("activation-plan", *{plan!r})["reason"] == "no_current_exhaustion"
            result(2, snapshot(10, 70))  # completion from before init
            update(snapshot(100, 80))  # same watcher after init
        """)
        observed, = self.signal_rows()
        self.assertEqual(observed["kind"], "quota_exhausted")
        self.assertEqual(self.sup_json("activation-plan", *plan)["reason"], "no_current_exhaustion")
        self.sup("signal", "--source", "codex", "--kind", "quota_exhausted", "--expect-unmanaged",
                 "--expect-holder", "codex:initialized", "--expect-generation", "1", expect=2)

        same_window = {"limitId": "codex", "primary": {"usedPercent": 100, "windowDurationMins": 60, "resetsAt": 60},
                       "secondary": None, "rateLimitReachedType": None}
        self.hook("codex", json.dumps({"method": "account/rateLimits/updated", "params": {"rateLimits": same_window}}),
                  "--stream")
        _, legacy = self.signal_rows()
        ready = self.sup_json("activation-plan", *plan)
        self.assertEqual((ready["status"], ready["signal_id"]), ("ready", legacy["id"]))

    def test_codex_unmanaged_recovery_leaves_legacy_activation_and_dedupe_intact(self):
        self.env.update(HOS_SUPERVISOR_PROJECT="codex-diagnostic-fixture", HOS_SUPERVISOR_POLICY="auto-failover")
        window = {"limitId": "codex", "primary": {"usedPercent": 100, "windowDurationMins": 60, "resetsAt": 60},
                  "secondary": None, "rateLimitReachedType": None}
        legacy_event = json.dumps({"method": "account/rateLimits/updated", "params": {"rateLimits": window}})
        self.hook("codex", legacy_event, "--stream")
        legacy, = self.signal_rows()
        self.assertEqual(self.sup_json("signal", "--source", "codex", "--kind", "quota_recovered",
                                      "--expect-unmanaged", "--expect-exhausted", str(legacy["id"])), {"stale": True})

        self.private_codex_watch("""
            result(1, snapshot(10, 70))
            update(sparse(70))  # the only existing exhaustion is explicit legacy input
            quiet()
            update(snapshot(100, 80))
            update(sparse(90))
            assert read() == {"id": 2, "method": "account/rateLimits/read"}
            current = controller("quota-status", "--source", "codex", "--include-signal")
            assert current["observed_unmanaged"] is True
            assert controller("signal", "--source", "codex", "--kind", "quota_recovered",
                              "--expect-exhausted", str(current["signal_id"])) == {"stale": True}
            result(2, snapshot(10, 90))
        """)
        _, observed, recovery = self.signal_rows()
        self.assertEqual((observed["kind"], recovery["kind"], recovery["dedupe_key"]),
                         ("quota_exhausted", "quota_recovered", f"ok|{observed['id']}"))
        status = self.quota_status("codex", "--include-signal")
        self.assertEqual((status["status"], status["observed_unmanaged"]), ("ok", True))

        self.sup("init", "--holder", "codex:initialized")
        plan = ("--source", "codex", "--cloud-holder", "codex:initialized", "--local-holder", "fixture-local",
                "--generation", "1", "--lanes", '{"gpu":{"state":"ready","profile":"q8","qualified":true}}')
        self.hook("codex", legacy_event, "--stream")
        self.assertEqual(len(self.signal_rows()), 3)
        ready = self.sup_json("activation-plan", *plan)
        self.assertEqual((ready["status"], ready["signal_id"]), ("ready", legacy["id"]))


class CodexSocketTests(unittest.TestCase):
    def test_fragmented_text_ping_and_oversized_message(self):
        import io
        from types import SimpleNamespace

        mod = load_hook()
        sink = io.BytesIO()
        wire = mod.CodexSocket(SimpleNamespace(stdin=sink))
        self.assertEqual(list(wire.feed(b'\x01\x05{"id"')), [])
        self.assertEqual(list(wire.feed(b'\x89\x01p\x80\x03:1}')), [{"id": 1}])
        pong = sink.getvalue()
        self.assertEqual(pong[:2], b"\x8a\x81")
        self.assertEqual(pong[2] ^ pong[6], ord("p"))

        size = mod.MAX_INPUT + 1
        self.assertEqual(list(wire.feed(b"\x81\x7f" + size.to_bytes(8, "big"))), [])
        while size:
            chunk = min(size, 4096)
            self.assertEqual(list(wire.feed(b"x" * chunk)), [])
            self.assertLessEqual(len(wire.message), mod.MAX_INPUT)
            size -= chunk
        self.assertEqual(list(wire.feed(b'\x81\x09{\n"id":2')), [])
        self.assertEqual(list(wire.feed(b"}")), [{"id": 2}])

    def test_unexpected_mask_fragment_and_protocol_flags_are_rejected(self):
        mod = load_hook()
        for frame in (b"\x81\x80", b"\x80\x00", b"\xc1\x00", b"\x09\x00",
                      b"\x81\x7e\x00\x01x", b"\x81\x01\xff"):
            with self.subTest(frame=frame), self.assertRaises(ValueError):
                list(mod.CodexSocket(None).feed(frame))


class HookModuleLoadable(unittest.TestCase):
    def test_hook_module_imports_and_is_a_silent_noop(self):
        import io
        mod = load_hook()
        self.assertTrue(callable(mod.main))
        old_stdin = sys.stdin
        sys.stdin = io.StringIO("")  # main() reads exactly one document from stdin
        try:
            self.assertEqual(mod.main(["hos-quota-hook"]), 0)               # no mode -> no-op
            self.assertEqual(mod.main(["hos-quota-hook", "claude"]), 0)     # empty stdin -> no-op
        finally:
            sys.stdin = old_stdin


if __name__ == "__main__":
    unittest.main()
