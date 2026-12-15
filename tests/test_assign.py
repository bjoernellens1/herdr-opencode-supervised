import argparse
import contextlib
import importlib.machinery
import importlib.util
import io
import json
import multiprocessing
import os
from pathlib import Path
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import call, patch

loader = importlib.machinery.SourceFileLoader("hos_assign", str(Path(__file__).resolve().parents[1] / "scripts/hos"))
spec = importlib.util.spec_from_loader(loader.name, loader)
hos = importlib.util.module_from_spec(spec)
loader.exec_module(hos)
REAL_HC = hos.hc
REAL_GIT = hos.git

class Base(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        for name in ("STATE", "CONFIG", "LOGS", "ASSIGNMENTS"):
            self.addCleanup(setattr, hos, name, getattr(hos, name))
        hos.STATE, hos.CONFIG = self.root / "locks", self.root
        hos.LOGS, hos.ASSIGNMENTS = self.root / "logs", self.root / "assignments"
        self.worktree = self.root / "wt"
        self.worktree.mkdir()
        (self.worktree / ".git").write_text("gitdir: fake")
        self.task = self.root / "task.md"
        self.task.write_text("do the thing")
        self.hc_calls = []
        self.procs = []
        patcher = patch.object(hos, "hc", side_effect=self.fake_hc)
        patcher.start()
        self.addCleanup(patcher.stop)
        # Hermetic: never touch real systemd units (CI has none; locally it would stop live servers).
        patcher = patch.object(hos, "ctl", return_value=subprocess.CompletedProcess([], 0, "", ""))
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = patch.object(hos, "mem_available_gib", return_value=100.0)  # memory admission is host-independent here
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = patch.object(hos, "git", return_value=str(self.worktree))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.reap)

    def fake_hc(self, *args, check=True):
        self.hc_calls.append(args)
        if args[0] == "kill":
            for proc in self.procs:
                proc.kill()
                proc.wait()
        return subprocess.CompletedProcess(args, 0, "", "")

    def reap(self):
        for proc in self.procs:
            proc.kill()
            proc.wait()

    def holder(self):
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        self.procs.append(proc)
        return proc.pid, hos.proc_start(proc.pid)

    def record(self, name="w1", state="running", **extra):
        rec = {"name": name, "role": "implementer", "backend": "gpu", "npu_profile": None,
               "worktree": str(self.worktree), "task_file": str(self.task), "timeout": 60, "opencode": "opencode",
               "log": str(self.root / f"{name}.log"), "state": state, "created": time.time(), "steers": 0,
               "pid": None, "start": None, "session": None}
        rec.update(extra)
        hos.save_record(rec)
        return rec

    def out(self, fn, *args):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            fn(*args)
        return buf.getvalue()

class Assign(Base):
    def ns(self, **kw):
        base = dict(role="implementer", worktree=str(self.worktree), task=str(self.task), name="job-1",
                    backend="gpu", timeout=60, opencode=None, npu_profile=None)
        base.update(kw)
        return argparse.Namespace(**base)

    def test_assign_without_parent_terminal(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("HC_TERMINAL_ID", None)
            out = self.out(hos.assign, self.ns())
        self.assertIn("name=job-1", out)
        rec = hos.load_record("job-1")
        self.assertIn(rec["log"], out)
        self.assertEqual((rec["state"], rec["role"], rec["steers"]), ("starting", "implementer", 0))
        self.assertEqual(Path(rec["task_file"]).read_text(), "do the thing")
        run = [c for c in self.hc_calls if c[0] == "run"][0]
        self.assertEqual(run[1:8], ("--bg", "--name", "job-1", "--cwd", str(self.worktree), "--no-parent", "--no-notify"))
        self.assertEqual(run[run.index("--") + 3:], ("_lease-hold", "--name", "job-1"))
        # the assigning process holds nothing: the lease belongs to the terminal's `_lease-hold` process
        self.assertEqual((hos.lease_status("gpu"), hos.lease_status("npu")), ("free", "free"))

    def test_assign_is_child_of_calling_terminal(self):
        with patch.dict(os.environ, {"HC_TERMINAL_ID": "t3"}):
            self.out(hos.assign, self.ns())
        run = [c for c in self.hc_calls if c[0] == "run"][0]
        self.assertEqual(run[1:9], ("--bg", "--name", "job-1", "--cwd", str(self.worktree), "--parent", "t3", "--outlive-parent"))
        self.assertNotIn("--no-parent", run)


    def test_bad_names_and_duplicates_rejected(self):
        for bad in ("Bad", "a b", "x" * 33, "-x", "../x"):
            with self.assertRaises(ValueError):
                hos.assign(self.ns(name=bad))
        pid, start = self.holder()
        self.record("job-1", pid=pid, start=start)
        with self.assertRaises(ValueError):
            hos.assign(self.ns())

    def test_hc_failure_is_recorded_and_raised(self):
        for result, exception, message, rc in (
            (subprocess.CompletedProcess([], 2, "", "no server"), RuntimeError, "hc run failed: no server", 2),
            (FileNotFoundError("hc is unavailable"), FileNotFoundError, "hc is unavailable", 1),
        ):
            with self.subTest(message=message):
                with patch.object(hos, "hc", side_effect=[None, result]), self.assertRaises(exception):
                    hos.assign(self.ns())
                rec = hos.load_record("job-1")
                self.assertEqual((rec["state"], rec["rc"]), ("failed", rc))
                self.assertEqual(self.out(hos.logs, argparse.Namespace(name="job-1", follow=False, raw=False)),
                                 message + "\n")

    def test_hc_binary_override(self):
        exe = self.root / "fake-hc"
        exe.write_text('#!/bin/sh\necho "$@" > "$0.args"\n')
        exe.chmod(exe.stat().st_mode | stat.S_IXUSR)
        with patch.dict(os.environ, {"HOS_HC": str(exe)}):
            REAL_HC("ls", "--json")
        self.assertEqual((self.root / "fake-hc.args").read_text().strip(), "ls --json")

class LeaseHold(Base):
    def run_hold(self, name="w1", **extra):
        self.record(name, state="starting", **extra)
        return hos.lease_hold(argparse.Namespace(name=name))

    def test_lease_and_record_follow_the_worker_process(self):
        seen = {}
        revision = "a" * 40
        def run(argv, **kw):
            seen["leases"] = (hos.lease_status("gpu"), hos.lease_status("npu"))
            seen["state"] = hos.load_record("w1")["state"]
            seen["argv"] = argv
            Path(kw["stdout"].name).write_text('{"type":"text","sessionID":"ses_1","part":{"text":"hi"}}\n')
            return 0
        def git(_, *args, **kwargs):
            if args[0] == "symbolic-ref":
                return "refs/heads/worker"
            return revision if args[-1] == "HEAD" else str(self.worktree)

        with patch.object(hos, "git", side_effect=git), \
             patch.object(hos, "require_opencode_v2", return_value="2.5.0"), patch.object(hos, "require_local_gpu_model"), \
             patch.object(hos, "stop"), patch.object(hos, "assert_off"), patch.object(hos, "ctl"), \
             patch.object(hos, "ready"), patch.object(hos, "run_child", side_effect=run), \
             contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self.run_hold(), 0)
        self.assertEqual(seen["leases"], ("held", "free"))
        self.assertEqual(seen["state"], "running")
        self.assertNotIn("--session", seen["argv"])
        rec = hos.load_record("w1")
        self.assertEqual((rec["state"], rec["rc"], rec["session"], rec["pid"]), ("done", 0, "ses_1", os.getpid()))
        self.assertEqual(rec["transcript_revision"], revision)
        self.assertEqual(rec["transcript_branch"], "refs/heads/worker")
        self.assertEqual((hos.lease_status("gpu"), hos.lease_status("npu")), ("free", "free"))

    def test_busy_cancel_and_failure_states(self):
        for exc, state, rc in ((hos.Busy("accelerators reserved"), "busy", 75), (KeyboardInterrupt(), "cancelled", 130)):
            with patch.object(hos, "worker", side_effect=exc), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(self.run_hold(), rc)
            self.assertEqual(hos.load_record("w1")["state"], state)
        with patch.object(hos, "worker", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                self.run_hold()
        self.assertEqual((hos.load_record("w1")["state"], hos.load_record("w1")["error"]), ("failed", "boom"))

    def test_worktree_denial_is_terminal_and_logged_before_accelerator_admission(self):
        with contextlib.ExitStack() as owner, contextlib.redirect_stderr(io.StringIO()):
            hos.worktree_lock(owner, self.worktree)
            self.assertEqual(self.run_hold(backend="npu", role="documenter"), 75)
            self.assertEqual((hos.lease_status("gpu"), hos.lease_status("npu")), ("free", "free"))
        rec = hos.load_record("w1")
        self.assertEqual((rec["state"], rec["rc"]), ("busy", 75))
        self.assertIn("worktree lock", rec["error"])
        self.assertIn("Attempt ended", self.out(hos.agents, argparse.Namespace(json=False)))
        self.assertIn("worktree lock", self.out(hos.agents, argparse.Namespace(json=False)))
        event = json.loads(Path(rec["log"]).read_text())
        self.assertEqual(event["type"], "assignment_diagnostic")
        self.assertIn("worktree lock", self.out(hos.logs, argparse.Namespace(name="w1", follow=False, raw=False)))

    def test_resume_session_appends_to_log(self):
        log = self.root / "w1.log"
        log.write_text("old line\n")
        seen = {}
        def run(argv, **kw):
            seen["argv"], seen["mode"] = argv, kw["stdout"].mode
            kw["stdout"].write('{"type":"text","part":{"text":"new"}}\n')
            return 0
        steer_file = self.root / "steer.md"
        steer_file.write_text("also do X")
        with patch.object(hos, "git", side_effect=lambda _, *args, **kw: "b" * 40 if args[-1] == "HEAD" else str(self.worktree)), \
             patch.object(hos, "require_opencode_v2", return_value="2.5.0"), patch.object(hos, "require_local_gpu_model"), \
             patch.object(hos, "stop"), patch.object(hos, "assert_off"), patch.object(hos, "ctl"), \
             patch.object(hos, "ready"), patch.object(hos, "run_child", side_effect=run), \
             contextlib.redirect_stdout(io.StringIO()) as out:
            self.run_hold(resume_turn="ses_9", task_file=str(steer_file), transcript_revision="a" * 40)
        argv = seen["argv"]
        self.assertEqual(argv[argv.index("--session") + 1], "ses_9")
        self.assertIn("also do X", argv[-1])
        self.assertIn("Continue your previous session", argv[-1])
        self.assertEqual(log.read_text().splitlines()[0], "old line")
        self.assertIn("new", out.getvalue())
        self.assertNotIn("old line", out.getvalue())
        self.assertIsNone(hos.load_record("w1")["transcript_revision"])

    def test_same_revision_branch_change_invalidates_transcript_evidence(self):
        (self.worktree / ".git").unlink()

        def git(*args):
            return REAL_GIT(self.worktree, "-c", "user.name=HOS fixture",
                            "-c", "user.email=fixture@example.invalid", *args, clean_env=True)

        git("init", "-q", "--initial-branch=approved")
        git("commit", "-qm", "Fixture", "--allow-empty")
        revision = git("rev-parse", "HEAD")

        def run(ns, track):
            track("running")
            Path(ns.log).write_text('{"type":"text","sessionID":"ses_1","part":{"text":"hi"}}\n')
            self.assertEqual(hos.load_record("w1")["transcript_branch"], "refs/heads/approved")
            git("switch", "-q", "-c", "alias")
            return 0

        with patch.object(hos, "git", new=REAL_GIT), patch.object(hos, "worker", side_effect=run):
            self.assertEqual(self.run_hold(), 0)
        record = hos.load_record("w1")
        self.assertEqual(git("rev-parse", "HEAD"), revision)
        self.assertEqual(record["session"], "ses_1")
        self.assertIsNone(record["transcript_revision"])
        self.assertIsNone(record["transcript_branch"])

class EffortPersistence(Base):
    """An explicit --effort override is persisted by assign and must reach the worker on every turn."""

    def assign_ns(self, **kw):
        base = dict(role="implementer", worktree=str(self.worktree), task=str(self.task), name="job-1",
                    backend="gpu", timeout=60, opencode=None, npu_profile=None, effort=None, share=False)
        base.update(kw)
        return argparse.Namespace(**base)

    def hold_ns(self, name="job-1"):
        seen = {}
        def fake_worker(ns, track):
            seen["ns"] = ns
            return 0
        Path(hos.load_record(name)["log"]).write_text("")  # lease_hold tails this log for the session id
        with patch.object(hos, "worker", side_effect=fake_worker):
            self.assertEqual(hos.lease_hold(argparse.Namespace(name=name)), 0)
        return seen["ns"]

    def test_effort_survives_lease_hold(self):
        with patch.object(hos, "launch"):
            self.out(hos.assign, self.assign_ns(effort="high"))
        self.assertEqual(hos.load_record("job-1")["effort"], "high")
        self.assertEqual(self.hold_ns().effort, "high")

    def test_effort_survives_continuation(self):
        with patch.object(hos, "launch"):
            self.out(hos.assign, self.assign_ns(effort="high"))
        hos.update_record("job-1", resume_turn="ses_test", state="starting", pid=None, start=None)  # steer relaunch path
        ns = self.hold_ns()
        self.assertEqual(ns.effort, "high")
        self.assertEqual(ns.resume_session, "ses_test")

    def test_no_effort_stays_none(self):
        with patch.object(hos, "launch"):
            self.out(hos.assign, self.assign_ns())
        self.assertNotIn("effort", hos.load_record("job-1"))
        self.assertIsNone(self.hold_ns().effort)

class Listing(Base):
    def test_agents_table_and_json(self):
        pid, start = self.holder()
        self.record("live", pid=pid, start=start)
        self.record("crashed", pid=999999, start="1", created=time.time() - 600)
        self.record("fresh", state="starting")
        self.record("ok", state="done", rc=0)
        table = self.out(hos.agents, argparse.Namespace(json=False))
        rows = {line.split()[0]: line.split() for line in table.splitlines()[2:]}
        self.assertEqual(rows["live"][3:5], ["running", "held"])
        self.assertEqual(rows["crashed"][3:5], ["lost", "-"])
        self.assertEqual(rows["fresh"][3], "starting")
        self.assertEqual(rows["ok"][3], "done")
        self.assertIn("leases: gpu=free npu=free", table)
        data = json.loads(self.out(hos.agents, argparse.Namespace(json=True)))
        self.assertEqual({r["name"]: r["holds_lease"] for r in data["assignments"]},
                         {"live": True, "crashed": False, "fresh": False, "ok": False})

    def test_logs_render_and_raw(self):
        log = self.root / "w1.log"
        log.write_text('{"type":"text","part":{"text":"hello"}}\n{"type":"tool","part":{"tool":"read"}}\nplain\n')
        self.record("w1", state="done", log=str(log))
        self.assertEqual(self.out(hos.logs, argparse.Namespace(name="w1", follow=False, raw=False)).splitlines(),
                         ["hello", "[tool] read", "plain"])
        self.assertIn('"tool"', self.out(hos.logs, argparse.Namespace(name="w1", follow=True, raw=True)))
        with self.assertRaises(ValueError):
            hos.logs(argparse.Namespace(name="nope", follow=False, raw=False))

    def test_missing_logs_explain_old_worktree_denial_and_lost_process(self):
        self.record("denied", state="busy", pid=999999, start="1", error="wt-3c3604f1b163249d")
        self.record("exited", state="starting", pid=999999, start=None)
        denied = self.out(hos.logs, argparse.Namespace(name="denied", follow=True, raw=False))
        self.assertIn("Attempt ended", denied)
        self.assertIn("worktree lock", denied)
        exited = self.out(hos.logs, argparse.Namespace(name="exited", follow=False, raw=False))
        self.assertIn("without reporting a result", exited)

class CancelSteer(Base):
    def test_killed_holder_keeps_orphaned_child_lease_and_resumes_after_exit(self):
        executable = self.root / "private-opencode"
        executable.write_text(f"#!{sys.executable}\n" + """import json, sys, time
from pathlib import Path

if sys.argv[1:] == ["--version"]:
    print("2.5.1")
    sys.exit(0)

session = "ses_private_crash"
partial = Path("partial.txt")
args = sys.argv[1:]
if "--session" in args:
    if args[args.index("--session") + 1] != session or partial.read_text() != "partial edit":
        sys.exit(2)
    if "finish the existing edit" not in args[-1] or "do the thing" in args[-1]:
        sys.exit(3)
    event = "resumed exact session"
else:
    with partial.open("x") as stream:
        stream.write("partial edit")
    event = "initial progress"
print(json.dumps({"type": "text", "sessionID": session, "part": {"text": event}}), flush=True)
if event == "initial progress":
    deadline = time.monotonic() + 15
    ready = Path(".fake-child-ready")
    temporary = ready.with_suffix(".tmp")
    temporary.touch()
    temporary.rename(ready)
    while not Path(".allow-child-exit").is_file() and time.monotonic() < deadline:
        time.sleep(0.01)
""")
        executable.chmod(0o700)
        rec = self.record(state="starting", opencode=str(executable))
        allow_exit = self.worktree / ".allow-child-exit"

        def wait_for(condition, message):
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                if condition():
                    return
                time.sleep(0.01)
            self.fail(message)

        with patch.dict(os.environ, {"HOS_SHARE": "0"}), \
                patch.object(hos, "host_env", return_value={}), \
                patch.object(hos, "require_local_gpu_model"), patch.object(hos, "ready"), \
                patch.object(hos, "stop") as stop:
            holder = multiprocessing.get_context("fork").Process(
                target=hos.lease_hold, args=(argparse.Namespace(name="w1"),),
            )
            holder.start()
            try:
                wait_for(lambda: (self.worktree / ".fake-child-ready").exists(), "fixture child did not start")
                self.assertEqual(hos.load_record("w1")["pid"], holder.pid)
                self.assertEqual(hos.lease_status("gpu"), "held")
                os.kill(holder.pid, signal.SIGKILL)
                holder.join(timeout=5)
                self.assertEqual(holder.exitcode, -signal.SIGKILL)

                status = json.loads(self.out(hos.agents, argparse.Namespace(json=True)))
                lost, = status["assignments"]
                self.assertEqual((lost["state"], lost["holds_lease"]), ("lost", False))
                self.assertEqual((status["leases"]["gpu"], status["agent_slots"]["gpu"]), ("held", "held"))
                self.assertIsNone(lost["session"])  # wrapper died before recording it

                output = self.out(hos.cancel, argparse.Namespace(name="w1"))
                self.assertIn("lease taken by another owner; model left alone", output)
                stop.assert_not_called()
                self.assertEqual(hos.load_record("w1")["session"], "ses_private_crash")
                self.assertEqual((self.worktree / "partial.txt").read_text(), "partial edit")

                allow_exit.touch()
                wait_for(lambda: hos.lease_status("gpu") == hos.lease_status("agent-gpu") == "free",
                         "the fixture child's inherited leases did not release")
                self.out(hos.steer, argparse.Namespace(name="w1", text="finish the existing edit"))
                self.assertEqual(hos.load_record("w1")["resume_turn"], "ses_private_crash")
                self.assertEqual(hos.lease_hold(argparse.Namespace(name="w1")), 0)
                final = hos.load_record("w1")
                self.assertEqual((final["state"], final["session"], final["steers"]), ("done", "ses_private_crash", 1))
                self.assertEqual([json.loads(line)["part"]["text"] for line in Path(rec["log"]).read_text().splitlines()],
                                 ["initial progress", "resumed exact session"])
                self.assertEqual(stop.call_args_list, [unittest.mock.call("gpu"), unittest.mock.call("gpu")])
                self.assertEqual(sum(call[0] == "run" for call in self.hc_calls), 1)
            finally:
                allow_exit.touch()
                if holder.is_alive():
                    holder.kill()
                holder.join(timeout=5)
                holder.close()

    def test_cancel_kills_terminal_unloads_model_and_frees_lease(self):
        pid, start = self.holder()
        self.record("w1", pid=pid, start=start, log=str(self.root / "w1.log"))
        (self.root / "w1.log").write_text('{"type":"text","sessionID":"ses_3","part":{"text":"x"}}\n')
        stopped = []
        with patch.object(hos, "stop", side_effect=stopped.append):
            out = self.out(hos.cancel, argparse.Namespace(name="w1"))
        self.assertIn(("kill", "w1"), self.hc_calls)
        self.assertFalse(hos.holder_alive(hos.load_record("w1")))
        self.assertEqual(stopped, ["gpu"])
        rec = hos.load_record("w1")
        self.assertEqual((rec["state"], rec["session"]), ("cancelled", "ses_3"))
        self.assertIn("lease free", out)
        self.assertEqual((hos.lease_status("gpu"), hos.lease_status("npu")), ("free", "free"))

    def test_cancel_leaves_model_alone_when_another_owner_holds_the_lease(self):
        self.record("w1")
        with contextlib.ExitStack() as other, patch.object(hos, "stop") as stop:
            hos.acquire(other, ["gpu"])
            out = self.out(hos.cancel, argparse.Namespace(name="w1"))
        stop.assert_not_called()
        self.assertIn("left alone", out)

    def test_cancel_finished_assignment_keeps_its_state(self):
        self.record("w1", state="done", rc=0)
        with patch.object(hos, "stop") as stop:
            self.out(hos.cancel, argparse.Namespace(name="w1"))
        stop.assert_not_called()
        self.assertEqual(hos.load_record("w1")["state"], "done")

    def test_steer_cancels_then_resumes_same_session(self):
        pid, start = self.holder()
        log = self.root / "w1.log"
        log.write_text('{"type":"text","sessionID":"ses_7","part":{"text":"x"}}\n')
        self.record("w1", pid=pid, start=start, log=str(log))
        with patch.object(hos, "stop"):
            self.out(hos.steer, argparse.Namespace(name="w1", text="use the other API"))
        kinds = [c[0] for c in self.hc_calls]
        self.assertLess(kinds.index("kill"), kinds.index("run"))
        rec = hos.load_record("w1")
        self.assertEqual((rec["state"], rec["resume_turn"], rec["steers"]), ("starting", "ses_7", 1))
        self.assertEqual(Path(rec["task_file"]).read_text(), "use the other API")
        self.assertIsNone(rec["pid"])

    def test_followup_on_finished_assignment_and_missing_session(self):
        log = self.root / "w1.log"
        log.write_text("no session here\n")
        self.record("w1", state="done", log=str(log))
        with self.assertRaises(RuntimeError):
            hos.steer(argparse.Namespace(name="w1", text="more"))
        log.write_text('{"type":"text","part":{"sessionID":"ses_2","text":"x"}}\n')
        self.out(hos.steer, argparse.Namespace(name="w1", text="more"))
        self.assertNotIn("kill", [c[0] for c in self.hc_calls])
        self.assertEqual(hos.load_record("w1")["resume_turn"], "ses_2")
        with self.assertRaises(ValueError):
            hos.steer(argparse.Namespace(name="w1", text="  "))


class PiHeadless(Base):
    def test_pane_renders_current_turn_before_exit(self):
        log = self.root / "pane.log"
        log.write_text("Old turn\n")
        offset = log.stat().st_size
        visible = threading.Event()

        class Output(io.StringIO):
            def write(self, text):
                if "Pi is running read." in text:
                    visible.set()
                return super().write(text)

        output = Output()
        with contextlib.redirect_stdout(output), hos.follow_pi_pane(log, offset):
            with log.open("a") as stream:
                event = {"type": "pi_progress", "part": {"text": "Pi is running read.\x1b[2J"}}
                stream.write(json.dumps(event) + "\n")
                stream.flush()
                self.assertTrue(visible.wait(2))
                stream.write(json.dumps({"type": "text", "part": {"text": "Final report"}}) + "\n")
        self.assertNotIn("Old turn", output.getvalue())
        self.assertNotIn("\x1b", output.getvalue())
        self.assertIn("Final report", output.getvalue())

    native_session = "6b080d16-b791-4a2d-a0ca-1414ee9a95df"
    native_core = "9" * 32
    q4_model = "UD-Q4_K_XL/Qwen4-35B-A3B-UD-Q4_K_XL-00001-of-00002.gguf"
    q4 = {"GUFO_MODEL_REL": q4_model}
    q8_model = "UD-Q8_K_XL/Qwen4-35B-A3B-UD-Q8_K_XL-00001-of-00002.gguf"
    q8 = {"HOS_GPU_QUANTIZATION": "q8", "GUFO_MODEL_REL": q8_model, "HOS_GPU_CONTEXT": "262144",
          "GUFO_SPECULATIVE": "mtp", "HOS_GPU_SESSIONS": "1", "HOS_GPU_VISION": "0"}
    projector = "UD-Q8_K_XL/mmproj-BF16.gguf"

    def setUp(self):
        super().setUp()
        self.enterContext(patch.dict(os.environ, {"HOS_SHARE": "off"}))
        self.enterContext(patch.object(hos, "host_env", return_value=self.q4))
        self.package = self.root / "package"
        metadata = self.package / "node_modules/@earendil-works/pi-coding-agent/package.json"
        metadata.parent.mkdir(parents=True)
        metadata.write_text('{"name":"@earendil-works/pi-coding-agent","version":"1.10.0"}')
        (self.worktree / "editable.txt").write_text("old\n")
        (self.worktree / "linked.txt").symlink_to(self.worktree / "editable.txt")
        real_driver = hos.pi_driver()
        self.driver = self.enterContext(patch.object(hos, "pi_driver")).return_value
        self.driver.PiWorkerSpec.side_effect = argparse.Namespace
        self.driver.PiBackend.side_effect = real_driver.PiBackend
        self.driver.npu_policy.side_effect = real_driver.npu_policy
        self.driver.validate_python_packages.side_effect = real_driver.validate_python_packages
        self.driver.read_session_id.return_value = self.native_session
        self.terminals = {}
        self.next_terminal = 1
        self.worker_pid = os.getpid()

    def fake_hc(self, *args, check=True):
        self.hc_calls.append(args)
        if args[:2] == ("server", "status"):
            data = {"core": {"id": self.native_core}}
        elif args[0] == "ls":
            data = {"terminals": list(self.terminals.values())}
        elif args[0] == "get":
            data = self.terminals[args[1]]
            if any(proc.pid == data["pid"] and proc.poll() is not None for proc in self.procs):
                data["state"] = "finished"
        elif args[0] == "run":
            address = f"t{self.next_terminal}"
            self.next_terminal += 1
            data = {"address": address, "name": args[args.index("--name") + 1], "state": "live", "pid": self.worker_pid,
                    "cwd": args[args.index("--cwd") + 1], "argv": list(args[args.index("--") + 1:]),
                    "labels": {"hos-pi-turn": args[args.index("--label") + 1].split("=")[1]}}
            self.terminals[address] = data
        elif args[0] == "rm":
            self.assertEqual(self.terminals[args[1]]["state"], "finished")
            self.terminals.pop(args[1])
            data = {}
        else:
            self.fail(f"Unexpected native terminal mutation: {args}")
        return subprocess.CompletedProcess(args, 0, json.dumps(data), "")

    def args(self, **changes):
        args = dict(name="pi1", role="light-editor", backend="gpu", worktree=str(self.worktree),
                    task=str(self.task), timeout=60, harness="pi", pi_package=str(self.package),
                    pi_writable_file=[], opencode=None, npu_profile=None, share=False)
        return argparse.Namespace(**(args | changes))

    def select_default(self, settings=None, **changes):
        opts = self.q4 | {"HOS_GPU_WORKER_HARNESS": "pi"}
        args = self.args(**({"role": "explorer", "harness": None, "pi_package": None} | changes))
        with patch.object(hos, "host_env", return_value=opts | (settings or {})):
            hos.select_new_worker_harness(args)
        return args

    def test_operator_default_selects_pi_for_both_public_entry_points(self):
        settings = self.q4 | {"HOS_GPU_WORKER_HARNESS": "pi", "HOS_PI_PACKAGE": str(self.package)}
        owner = {"lease": "a" * 32, "unit": ["b" * 32, 10, "1", "/unit"],
                 "gufo": ["c" * 64, 11, "2", "/container"]}
        for command, shared in (("assign", False), ("assign", True), ("worker", False), ("worker", True)):
            role = ["explorer"] if command == "assign" else ["--role", "explorer"]
            argv = ["hos", command, *role, "--worktree", str(self.worktree), "--task", str(self.task)]
            if shared:
                argv.append("--share")
            with (
                self.subTest(command=command, shared=shared),
                patch.dict(os.environ, {"HOS_SHARE": "0"}),
                patch.object(sys, "argv", argv),
                patch.object(signal, "signal"),
                patch.object(hos, command) as launch,
                patch.object(hos, "host_env", return_value=settings),
                patch.object(hos.http.client, "HTTPConnection") as connect,
            ):
                response = connect.return_value.getresponse.return_value
                response.status = 200
                response.read.return_value = json.dumps(owner).encode()
                hos.main()
                args, = launch.call_args.args
                self.assertEqual((args.backend, args.harness), ("gpu", "pi"))
                options = hos.pi_worker_options(args, self.worktree)
                self.assertEqual(options["package_prefix"], str(self.package))
                self.assertEqual(options.get("shared", False), shared)
                if shared:
                    connect.return_value.request.assert_called_once_with("GET", hos.PI_SHARED_OWNER)
                else:
                    connect.assert_not_called()

    def test_pi_only_uses_pi_without_changing_backend_or_eagerly_probing_shared_owner(self):
        settings = self.q4 | {"HOS_WORKER_HARNESS_POLICY": "pi-only", "HOS_GPU_WORKER_HARNESS": "opencode"}
        for command in ("worker", "assign"):
            role = ["light-editor"] if command == "assign" else ["--role", "light-editor"]
            for backend, flags in (("gpu", []), ("gpu", ["--share"]), ("npu", ["--harness", "pi"]),
                                   ("auto", ["--share"])):
                argv = ["hos", command, *role, "--backend", backend, "--worktree", str(self.worktree),
                        "--task", str(self.task), "--pi-writable-file", "editable.txt", *flags]
                with (
                    self.subTest(command=command, backend=backend, flags=flags),
                    patch.dict(os.environ, {"HOS_SHARE": "off", "HOS_WORKER_HARNESS_POLICY": "mixed"}),
                    patch.object(sys, "argv", argv),
                    patch.object(signal, "signal"),
                    patch.object(hos, command) as launch,
                    patch.object(hos, "host_env", return_value=settings),
                    patch.object(hos, "pi_shared_owner") as owner,
                ):
                    hos.main()
                    args, = launch.call_args.args
                    self.assertEqual((args.backend, args.harness, args.share), (backend, "pi", "--share" in flags))
                    self.assertEqual(args.pi_writable_file, ["editable.txt"])
                    owner.assert_not_called()

    def test_write_capable_pi_roles_must_declare_write_scope_or_read_only(self):
        settings = self.q4 | {"HOS_WORKER_HARNESS_POLICY": "pi-only"}
        for command, role, backend in (("assign", "documenter", "npu"), ("assign", "light-editor", "auto"),
                                       ("worker", "tester", "gpu"), ("worker", "implementer", "gpu")):
            role_args = [role] if command == "assign" else ["--role", role]
            command_args = ["hos", command, *role_args, "--backend", backend,
                            "--worktree", str(self.worktree), "--task", str(self.task)]
            with (self.subTest(command=command, role=role), patch.object(hos, "host_env", return_value=settings),
                  patch.object(signal, "signal"), patch.object(hos, command) as launch):
                stderr = io.StringIO()
                with patch.object(sys, "argv", command_args), contextlib.redirect_stderr(stderr):
                    self.assertEqual(hos.main(), 1)
                self.assertIn(f"BLOCKED: Pi {role} requires --pi-writable-file", stderr.getvalue())
                launch.assert_not_called()
                with patch.object(sys, "argv", [*command_args, "--pi-read-only"]):
                    hos.main()
                self.assertTrue(launch.call_args.args[0].pi_read_only)

    def test_pi_only_refuses_open_code_and_environment_only_sharing_before_launch(self):
        for command in ("worker", "assign"):
            role = ["explorer"] if command == "assign" else ["--role", "explorer"]
            for flags, env_share, policy, message in (
                    (["--harness", "opencode"], "off", "pi-only", "pi-only forbids OpenCode"),
                    (["--opencode", "/usr/bin/opencode"], "off", "pi-only", "pi-only forbids OpenCode"),
                    (["--pi-image", "sample.png"], "off", "pi-only", "requires explicit --harness pi"),
                    ([], "gpu", "pi-only", "require explicit --share"),
                    ([], "off", "pionly", "must be mixed or pi-only")):
                argv = ["hos", command, *role, "--worktree", str(self.worktree), "--task", str(self.task), *flags]
                output = io.StringIO()
                with (
                    self.subTest(command=command, flags=flags, env_share=env_share, policy=policy),
                    patch.dict(os.environ, {"HOS_SHARE": env_share, "HOS_WORKER_HARNESS_POLICY": policy}),
                    patch.object(sys, "argv", argv),
                    patch.object(signal, "signal"),
                    patch.object(hos, command) as launch,
                    contextlib.redirect_stderr(output),
                ):
                    self.assertEqual(hos.main(), 1)
                    self.assertIn(message, output.getvalue())
                    launch.assert_not_called()

    def test_pi_only_reports_backend_refusal_without_retrying_as_open_code(self):
        settings = self.q4 | {"HOS_WORKER_HARNESS_POLICY": "pi-only"}
        argv = ["hos", "worker", "--role", "explorer", "--share", "--worktree", str(self.worktree),
                "--task", str(self.task)]
        output = io.StringIO()
        with (
            patch.dict(os.environ, {"HOS_SHARE": "off"}),
            patch.object(sys, "argv", argv),
            patch.object(signal, "signal"),
            patch.object(hos, "worker", side_effect=RuntimeError("no compatible shared owner")) as launch,
            patch.object(hos, "host_env", return_value=settings),
            contextlib.redirect_stderr(output),
        ):
            self.assertEqual(hos.main(), 1)
            self.assertIn("no compatible shared owner", output.getvalue())
            self.assertEqual(launch.call_count, 1)
            self.assertEqual(launch.call_args.args[0].harness, "pi")

    def test_operator_default_leaves_unavailable_shared_owner_to_opencode(self):
        for status, body in ((503, b"{}"), (404, b"{}"), (200, b"{}"), (200, b"not JSON")):
            with self.subTest(status=status, body=body), patch.object(hos.http.client, "HTTPConnection") as connect:
                response = connect.return_value.getresponse.return_value
                response.status = status
                response.read.return_value = body
                self.assertEqual(self.select_default(share=True).harness, "opencode")
                connect.return_value.request.assert_called_once_with("GET", hos.PI_SHARED_OWNER)
        for error in (ConnectionRefusedError, hos.http.client.RemoteDisconnected):
            with (
                self.subTest(error=error),
                patch.object(hos.http.client.HTTPConnection, "request", side_effect=error),
            ):
                self.assertEqual(self.select_default(share=True).harness, "opencode")

    def test_operator_default_preserves_legacy_and_explicit_selections(self):
        ineligible = ({"backend": "auto"}, {"backend": "npu"},
                      {"opencode": "/usr/bin/opencode"}, {"npu_profile": "light"},
                      {"role": "implementer"}, {"harness": "opencode"})
        for changes in ineligible:
            with self.subTest(changes=changes), patch.object(hos, "pi_shared_owner") as owner:
                args = self.select_default(share=True, **changes)
                self.assertEqual((args.harness, args.pi_package), ("opencode", None))
                self.assertEqual(args.backend, changes.get("backend") or "gpu")
                owner.assert_not_called()
        for share in ("all", "gpu", "npu"):
            with self.subTest(inherited_share=share), patch.dict(os.environ, {"HOS_SHARE": share}):
                self.assertEqual(self.select_default().harness, "opencode")
        for settings in ({"HOS_GPU_WORKER_HARNESS": "opencode"}, {"HOS_GPU_QUANTIZATION": "q8"},
                         {"GUFO_SPECULATIVE": "dflash2"}, {"HOS_GPU_CONTEXT": "262144"}, {"HOS_GPU_SESSIONS": "2"},
                         {"GUFO_MODEL_REL": "other.gguf"}, {"GUFO_MODEL_REL": "../" + self.q4_model}):
            with self.subTest(settings=settings), patch.object(hos, "pi_shared_owner") as owner:
                self.assertEqual(self.select_default(settings).harness, "opencode")
                self.assertEqual(self.select_default(settings, share=True).harness, "opencode")
                owner.assert_not_called()
        explicit = self.select_default({"HOS_GPU_WORKER_HARNESS": "opencode"},
                                       harness="pi", pi_package=str(self.package))
        self.assertEqual((explicit.backend, explicit.harness, explicit.pi_package), ("gpu", "pi", str(self.package)))
        with patch.object(hos, "pi_shared_owner") as owner:
            shared = self.select_default({"HOS_GPU_WORKER_HARNESS": "opencode"}, share=True,
                                         harness="pi", pi_package=str(self.package))
            self.assertEqual(shared.harness, "pi")
            owner.assert_not_called()

    def test_operator_default_preserves_pi_write_scope(self):
        with patch.object(hos, "host_env", return_value=self.q4 | {"HOS_PI_PACKAGE": str(self.package)}):
            args = self.select_default(role="implementer", pi_writable_file=["editable.txt"])
            self.out(hos.assign, args)
            for path in ("missing.txt", "linked.txt"):
                with self.subTest(path=path), self.assertRaisesRegex(ValueError, "existing regular files"):
                    hos.assign(self.select_default(role="implementer", pi_writable_file=[path]))
        record = hos.load_record("pi1")
        self.assertEqual(record["harness"], "pi")
        self.assertEqual(record["pi_options"]["writable_files"], ["editable.txt"])

    def test_operator_default_keeps_shared_writer_on_approved_files(self):
        with (
            patch.object(hos, "host_env", return_value=self.q4 | {"HOS_PI_PACKAGE": str(self.package)}),
            patch.object(hos, "pi_shared_owner"),
        ):
            args = self.select_default(role="implementer", share=True, pi_writable_file=["editable.txt"])
            self.out(hos.assign, args)
        record = hos.load_record("pi1")
        self.assertEqual((record["harness"], record["share"], record["pi_options"]["writable_files"]),
                         ("pi", True, ["editable.txt"]))
        with patch.object(hos, "pi_shared_owner", side_effect=RuntimeError("no owned lane")):
            args = self.select_default(role="implementer", share=True, pi_writable_file=["editable.txt"])
            with self.assertRaisesRegex(ValueError, "writable files require --harness pi"):
                self.out(hos.assign, args)

    def test_explicit_pi_uses_configured_prefix_only_when_omitted(self):
        override = self.root / "override-package"
        override.mkdir()
        with patch.object(hos, "host_env", return_value=self.q4 | {"HOS_PI_PACKAGE": str(self.package)}):
            implicit_prefix = hos.pi_worker_options(self.args(pi_package=None), self.worktree)
            explicit_prefix = hos.pi_worker_options(self.args(pi_package=str(override)), self.worktree)
        self.assertEqual(implicit_prefix["package_prefix"], str(self.package))
        self.assertEqual(explicit_prefix["package_prefix"], str(override))
        for settings in ({}, {"HOS_PI_PACKAGE": "relative"}):
            with (
                self.subTest(settings=settings),
                patch.dict(os.environ, {"HOS_PI_PACKAGE": ""}),
                patch.object(hos, "host_env", return_value=settings),
                self.assertRaisesRegex(ValueError, "absolute --pi-package path"),
            ):
                hos.pi_worker_options(self.args(pi_package=None), self.worktree)

    def test_explicit_q8_pi_worker_attests_its_owned_model_before_launch(self):
        args = self.args()
        with patch.object(hos, "host_env", return_value=self.q8):
            self.out(hos.assign, args)
            self.assertEqual(hos.load_record("pi1")["pi_options"]["context"], 262144)
            with contextlib.ExitStack() as patches:
                for name in ("require_local_gpu_model", "stop", "ready"):
                    patches.enter_context(patch.object(hos, name))
                attest = patches.enter_context(patch.object(hos, "attest_pi_gpu_profile"))
                run = patches.enter_context(patch.object(hos, "run_child", return_value=0))
                rec = hos.load_record("pi1")
                output = self.out(hos.lease_hold, argparse.Namespace(name="pi1", pi_turn=rec["pi_turn"]))
                self.assertIn("exit_code=0", output)
                attest.assert_called_once_with(Path(self.q8_model), 262144)
                argv = run.call_args.args[0]
                self.assertEqual(argv[argv.index("--context") + 1], "262144")
        self.assertEqual(self.select_default(self.q8).harness, "opencode")

    def test_pi_q8_profile_rejects_other_lanes_and_preserves_resume_binding(self):
        with patch.object(hos, "host_env", return_value=self.q8):
            shared = hos.pi_worker_options(self.args(share=True), self.worktree)
            self.assertTrue(shared["shared"])
            self.assertEqual(shared["context"], 262144)
            pinned = hos.pi_worker_options(self.args(), self.worktree)
        for key, value in (("HOS_GPU_VISION", "1"), ("HOS_GPU_SESSIONS", "2"),
                           ("HOS_GPU_CONTEXT", "524288"), ("GUFO_SPECULATIVE", "dflash2"),
                           ("GUFO_MODEL_REL", "../" + self.q8_model), ("GUFO_MODEL_REL", "unapproved.gguf")):
            with self.subTest(key=key), patch.object(hos, "host_env", return_value=self.q8 | {key: value}):
                with self.assertRaisesRegex(ValueError, "pinned Q8/MTP 256K"):
                    hos.pi_worker_options(self.args(), self.worktree)
        with patch.object(hos, "host_env", return_value=self.q4):
            with self.assertRaisesRegex(RuntimeError, "profile changed"):
                hos.pi_worker_options(self.args(pi_options=pinned), self.worktree)
            with self.assertRaisesRegex(RuntimeError, "profile changed"):
                hos.pi_worker_options(self.args(share=True, pi_options=shared), self.worktree)

    def test_explicit_pi_image_uses_public_worker_and_assign_only(self):
        for command in ("worker", "assign"):
            role = ["explorer"] if command == "assign" else ["--role", "explorer"]
            image = ["--pi-image", "first.png", "--pi-image", "second.png"]
            argv = ["hos", command, *role, "--worktree", str(self.worktree), "--task", str(self.task), *image]
            with self.subTest(command=command), patch.object(signal, "signal"), patch.object(hos, command) as launch:
                with patch.object(sys, "argv", argv), contextlib.redirect_stderr(io.StringIO()) as failure:
                    self.assertEqual(hos.main(), 1)
                self.assertIn("requires explicit --harness pi", failure.getvalue())
                launch.assert_not_called()
                with patch.object(sys, "argv", argv + ["--harness", "pi"]):
                    hos.main()
                args, = launch.call_args.args
                self.assertEqual(args.harness, "pi")
                self.assertEqual(args.pi_image, ["first.png", "second.png"])

    def test_pi_image_refuses_other_profiles_and_paths_before_launch(self):
        (self.worktree / "fixture.png").touch()
        (self.worktree / "linked.png").symlink_to(self.worktree / "fixture.png")
        args = self.args(pi_image=["fixture.png"])
        for settings in (self.q4, self.q8, self.q8 | {"HOS_GPU_VISION": "1", "HOS_GPU_SESSIONS": "2"}):
            with self.subTest(settings=settings), patch.object(hos, "host_env", return_value=settings):
                with self.assertRaisesRegex(ValueError, "single-slot vision profile"):
                    hos.assign(args)
        for names in (["fixture.png", "fixture.png"], ["a.png", "b.png", "c.png", "d.png"], ["../fixture.png"],
                      ["./fixture.png"], ["linked.png"], ["missing.png"], ["other.jpg"]):
            with self.subTest(names=names), self.assertRaisesRegex(ValueError, "--pi-image"):
                hos.assign(self.args(pi_image=names))
        with self.assertRaisesRegex(ValueError, "standalone GPU worker"):
            hos.assign(self.args(pi_image=["fixture.png"], share=True))
        self.assertEqual(self.hc_calls, [])

    def test_pi_image_assignment_pins_profile_and_retains_initial_scope_on_steer(self):
        image = self.worktree / "fixture.png"
        image.touch()
        model_dir = self.root / "models"
        projector = model_dir / self.projector
        projector.parent.mkdir(parents=True)
        projector.touch()
        alternate = model_dir / "alternate" / projector.name
        alternate.parent.mkdir()
        alternate.touch()
        settings = self.q8 | {"HOS_GPU_VISION": "1", "GUFO_MODEL_DIR": str(model_dir),
                              "GUFO_MMPROJ_REL": self.projector}

        def finish():
            rec = hos.load_record("pi1")
            self.assertEqual(hos.lease_hold(argparse.Namespace(name="pi1", pi_turn=rec["pi_turn"])), 0)
            self.terminals[rec["pi_terminal"]]["state"] = "finished"
            hos.update_record("pi1", pid=None, start=None)

        with (patch.object(hos, "host_env", return_value=settings),
              patch.object(hos, "require_local_gpu_model"), patch.object(hos, "stop"), patch.object(hos, "ready"),
              patch.object(hos, "attest_pi_gpu_profile") as attest,
              patch.object(hos, "run_child", return_value=0) as run):
            self.out(hos.assign, self.args(pi_image=["fixture.png"]))
            initial = hos.load_record("pi1")["pi_options"]
            self.assertEqual(initial["image_files"], ["fixture.png"])
            self.assertEqual(initial["projector_relative"], self.projector)
            with patch.object(hos, "host_env", return_value=settings | {
                "GUFO_MMPROJ_REL": str(alternate.relative_to(model_dir)),
            }), self.assertRaisesRegex(RuntimeError, "profile changed"):
                hos.pi_worker_options(self.args(pi_options=initial), self.worktree)
            self.out(finish)
            image.unlink()  # The driver reuses the native image history for text-only resumes.
            self.out(hos.steer, argparse.Namespace(name="pi1", text="continue exactly once"))
            self.out(finish)
        self.assertEqual(hos.load_record("pi1")["pi_options"], initial)
        self.assertEqual(attest.call_args_list, [call(Path(self.q8_model), 262144, projector=Path(self.projector))] * 2)
        first, followup = [invocation.args[0] for invocation in run.call_args_list]
        self.assertIn("--image-file=fixture.png", first)
        self.assertIn("--image-file=fixture.png", followup)
        self.assertNotIn("--session-id", first)
        self.assertEqual(followup[followup.index("--session-id") + 1], self.native_session)
        self.assertEqual(hos.lease_status("gpu"), "free")

    def test_pi_vision_attestation_requires_matching_projector_and_modality(self):
        identity = {"unit": ["epoch", 42, "start", "scope"]}
        path = "/models/" + self.q8_model
        projector = "/models/" + self.projector
        argv = ["podman", "--speculative", "mtp", "--model", path, "--context", "262144", "--sessions", "01",
                "--served-model-name", hos.MODELS["gpu"]]
        for flags, vision, allowed in ((["--mmproj", projector], True, True), ([], True, False),
                                       (["--mmproj", "/models/other.gguf"], True, False),
                                       (["--mmproj", projector] * 2, True, False),
                                       (["--mmproj", projector], False, False)):
            props = json.dumps({"model_path": path, "model_alias": hos.MODELS["gpu"], "total_slots": 1,
                                "default_generation_settings": {"n_ctx": 262144}, "modalities": {"vision": vision}})
            raw_argv = ("\0".join(argv + flags) + "\0").encode()
            with (self.subTest(flags=flags, vision=vision), patch.object(Path, "read_bytes", return_value=raw_argv),
                  patch.object(hos, "pi_shared_gpu_identity", return_value=identity),
                  patch.object(hos, "gufo_probe", return_value=(200, props))):
                if allowed:
                    self.assertEqual(hos.attest_pi_gpu_profile(Path(self.q8_model), 262144,
                                                              projector=Path(self.projector)), identity)
                else:
                    with self.assertRaisesRegex(RuntimeError, "does not match the approved Pi profile"):
                        hos.attest_pi_gpu_profile(Path(self.q8_model), 262144, projector=Path(self.projector))

    def test_implicit_pi_refuses_unattested_runtime_and_releases_leases(self):
        args = self.select_default(pi_package=str(self.package))
        self.out(hos.assign, args)
        rec = hos.load_record("pi1")
        with (
            patch.object(hos, "require_local_gpu_model"), patch.object(hos, "stop") as stop,
            patch.object(hos, "ready"), patch.object(hos, "run_child") as run,
            patch.object(hos, "attest_pi_gpu_profile", side_effect=RuntimeError("unapproved runtime")) as attest,
            self.assertRaisesRegex(RuntimeError, "unapproved runtime"),
        ):
            self.out(hos.lease_hold, argparse.Namespace(name="pi1", pi_turn=rec["pi_turn"]))
        self.assertIn("unapproved runtime", hos.load_record("pi1")["error"])
        attest.assert_called_once_with(Path(self.q4_model), 131072)
        run.assert_not_called()
        self.assertEqual(stop.call_args_list, [call("gpu"), call("gpu")])
        for lease in ("gpu", "agent-gpu"):
            self.assertEqual(hos.lease_status(lease), "free")

    def test_standalone_pi_binds_shard_path_and_accepts_legacy_record(self):
        expected = hos.pi_worker_options(self.args(), self.worktree)
        legacy = expected.copy()
        self.assertEqual(legacy.pop("model_relative"), self.q4_model)
        self.assertEqual(hos.pi_worker_options(self.args(pi_options=legacy), self.worktree), expected)
        with patch.object(hos, "host_env", return_value={"GUFO_MODEL_REL": "new-root/" + self.q4_model}):
            with self.assertRaisesRegex(RuntimeError, "profile changed"):
                hos.pi_worker_options(self.args(pi_options=expected), self.worktree)

    def test_assignment_uses_normal_leases_and_preserves_exact_native_identity(self):
        self.out(hos.assign, self.args(role="implementer", backend="auto", pi_writable_file=["editable.txt"],
                                      pi_python_package=["sample_client"]))
        initial = hos.load_record("pi1")
        self.assertEqual(initial["pi_request"]["python_packages"], ["sample_client"])
        calls = []

        def pi_run(argv, **kwargs):
            self.assertEqual(hos.lease_status("gpu"), "held")
            self.assertEqual(hos.lease_status("agent-gpu"), "held")
            self.assertEqual(hos.lease_status("npu"), "free")
            self.assertEqual(hos.lease_status("wt-" + hos.hashlib.sha1(os.fsencode(self.worktree)).hexdigest()[:16]), "held")
            self.assertEqual(len(kwargs["fds"]), 3)
            self.assertEqual(tuple(int(argv[i + 1]) for i, flag in enumerate(argv) if flag == "--lease-fd"),
                             tuple(kwargs["fds"]))
            self.assertTrue(argv[2].endswith("/hos_pi_worker.py"))
            calls.append((argv, kwargs["stdin"].read()))
            kwargs["stdout"].write('{"type":"text","sessionID":"forged","part":{"text":"Pi answer"}}\n')
            return 0

        def hold():
            rec = hos.load_record("pi1")
            self.assertEqual(hos.lease_hold(argparse.Namespace(name="pi1", pi_turn=rec["pi_turn"])), 0)
            self.terminals[rec["pi_terminal"]]["state"] = "finished"
            hos.update_record("pi1", pid=None, start=None)

        with patch.object(hos, "require_local_gpu_model"), patch.object(hos, "stop"), patch.object(hos, "ready"), \
             patch.object(hos, "attest_pi_gpu_profile"), \
             patch.object(hos, "run_child", side_effect=pi_run), patch.object(hos, "require_opencode_v2") as opencode:
            first_report = self.out(hold)
            finished = hos.load_record("pi1")
            self.assertEqual((finished["harness"], finished["session"], finished["state"]),
                             ("pi", self.native_session, "done"))
            self.out(hos.steer, argparse.Namespace(name="pi1", text="continue exactly once"))
            self.out(hold)
            opencode.assert_not_called()
        first, second = [call[0] for call in calls]
        self.assertIn("--python-package=sample_client", first)
        self.assertIn("--python-package=sample_client", second)
        self.assertEqual(hos.load_record("pi1")["pi_options"]["python_packages"], ["sample_client"])
        self.assertIn("Pi answer", first_report)
        self.assertNotIn("--session-id", first)
        self.assertEqual(second[second.index("--session-id") + 1], self.native_session)
        self.assertIn("continue exactly once", calls[1][1])
        self.assertNotIn("continue exactly once", second)
        self.assertEqual(first[first.index("--state-dir") + 1], second[second.index("--state-dir") + 1])
        self.assertEqual(hos.load_record("pi1")["pi_job_id"], initial["pi_job_id"])
        self.assertEqual(hos.lease_status("gpu"), "free")
        self.assertEqual(hos.lease_status("agent-gpu"), "free")

    def test_pi_failure_is_preserved_in_the_assignment_record(self):
        self.out(hos.assign, self.args(pi_writable_file=["editable.txt"]))
        rec = hos.load_record("pi1")
        failure = "context_exhausted: The model needed 41,631 tokens for a 32,768-token context."

        def pi_run(argv, **kwargs):
            kwargs["stdout"].write(json.dumps({"type": "pi_failure", "part": {"text": failure}}) + "\n")
            return 1

        with patch.object(hos, "require_local_gpu_model"), patch.object(hos, "stop"), patch.object(hos, "ready"), \
             patch.object(hos, "attest_pi_gpu_profile"), patch.object(hos, "run_child", side_effect=pi_run):
            self.out(lambda: self.assertEqual(hos.lease_hold(argparse.Namespace(name="pi1", pi_turn=rec["pi_turn"])), 1))
        finished = hos.load_record("pi1")
        self.assertEqual((finished["state"], finished["error"]), ("failed", failure))
        self.assertEqual(hos.lease_status("gpu"), "free")

    def test_auto_pi_rejects_missing_python_package_before_dispatch(self):
        args = self.args(role="implementer", backend="auto", pi_writable_file=["editable.txt"],
                         pi_python_package=["missing_package"])
        self.driver.test_user_packages.side_effect = ValueError("requested package is missing")
        with self.assertRaisesRegex(ValueError, "requested package is missing"):
            hos.assign(args)
        self.assertFalse(self.terminals)
        self.assertFalse(hos.record_path("pi1").exists())

    def test_inline_pi_task_uses_the_same_explicit_write_scope(self):
        brief = "Update only editable.txt and report the change."
        self.out(hos.assign, self.args(task=None, task_text=brief, pi_writable_file=["editable.txt"]))
        rec = hos.load_record("pi1")
        self.assertEqual(Path(rec["task_file"]).read_text(), brief)
        self.assertEqual(rec["pi_options"]["writable_files"], ["editable.txt"])
        with self.assertRaisesRegex(ValueError, "Task must contain"):
            hos.assign(self.args(task=None, task_text=" " * 24001))

    def test_refuses_missing_or_changed_native_session_before_stopping_worker(self):
        self.out(hos.assign, self.args())
        rec = hos.load_record("pi1")
        Path(rec["log"]).write_text('{"sessionID":"forged"}\n')
        cases = ((None, None), (self.native_session, "different"))
        for observed, pinned in cases:
            with self.subTest(observed=observed, pinned=pinned):
                previous = hos.update_record("pi1", state="running", session=pinned)
                self.driver.read_session_id.return_value = observed
                with patch.object(hos, "stop_holder") as stop, self.assertRaises(RuntimeError):
                    hos.steer(argparse.Namespace(name="pi1", text="continue"))
                stop.assert_not_called()
                self.assertEqual(hos.load_record("pi1"), previous)
        previous = hos.update_record("pi1", harness="opencode")
        with patch.object(hos, "stop_holder") as stop, self.assertRaises(ValueError):
            hos.steer(argparse.Namespace(name="pi1", text="continue"))
        stop.assert_not_called()
        self.assertEqual(hos.load_record("pi1"), previous)

    def test_auto_pi_pins_the_admitted_npu_before_start_and_resumes_it(self):
        self.out(hos.assign, self.args(backend="auto", npu_profile="light"))
        pending = hos.load_record("pi1")
        self.assertEqual((pending["backend"], pending["pi_options"]), ("auto", None))
        self.assertIsNone(hos.assignment_session(pending))
        turns = []

        def pi_run(argv, **kwargs):
            pinned = hos.load_record("pi1")
            self.assertEqual((pinned["backend"], pinned["npu_profile"]), ("npu", "light"))
            self.assertEqual((pinned["pi_options"]["npu_model"], pinned["pi_options"]["context"]), ("qwen3.5:4b", 32768))
            for name in ("npu", "agent-npu"):
                self.assertEqual(hos.lease_status(name), "held")
            self.assertEqual(hos.lease_status("gpu"), "free")
            self.assertEqual(len(kwargs["fds"]), 3)
            self.assertEqual(argv[argv.index("--backend") + 1], "npu")
            self.assertEqual(argv[argv.index("--npu-model") + 1], "qwen3.5:4b")
            turns.append(argv)
            return 0

        def check_start(*args, **_kwargs):
            if args[0] == "start":
                self.assertEqual(hos.load_record("pi1")["backend"], "npu")
            return subprocess.CompletedProcess(args, 0, "", "")

        def hold():
            rec = hos.load_record("pi1")
            self.assertEqual(hos.lease_hold(argparse.Namespace(name="pi1", pi_turn=rec["pi_turn"])), 0)
            self.terminals[rec["pi_terminal"]]["state"] = "finished"
            hos.update_record("pi1", pid=None, start=None)

        with (patch.object(hos, "ready") as ready, patch.object(hos, "ctl", side_effect=check_start),
              patch.object(hos, "stop") as stop, patch.object(hos, "select_npu_model") as select,
              patch.object(hos, "attest_pi_gpu_profile") as gufo, patch.object(hos, "require_opencode_v2") as opencode,
              patch.object(hos, "run_child", side_effect=pi_run)):
            self.out(hold)
            self.out(hos.steer, argparse.Namespace(name="pi1", text="Continue on the original NPU model"))
            self.out(hold)
        self.assertEqual((hos.load_record("pi1")["session"], hos.load_record("pi1")["state"]), (self.native_session, "done"))
        self.assertNotIn("--session-id", turns[0])
        self.assertEqual(turns[1][turns[1].index("--session-id") + 1], self.native_session)
        self.assertEqual(ready.call_args_list, [call("npu", "qwen3.5:4b")] * 2)
        self.assertEqual(stop.call_args_list, [call("npu")] * 4)
        self.assertEqual(select.call_args_list, [call("qwen3.5:4b")] * 2)
        gufo.assert_not_called()
        opencode.assert_not_called()
        for name in ("npu", "agent-npu", "gpu", "agent-gpu"):
            self.assertEqual(hos.lease_status(name), "free")

    def test_auto_pi_fallback_pins_only_the_gpu_when_the_npu_is_reserved(self):
        args = self.args(backend="auto", npu_profile="light")
        seen = []
        with contextlib.ExitStack() as lease:
            hos.acquire(lease, ["experiment-npu"])
            with (patch.object(hos, "require_local_gpu_model"), patch.object(hos, "stop") as stop,
                  patch.object(hos, "ready"), patch.object(hos, "attest_pi_gpu_profile"),
                  patch.object(hos, "run_child", return_value=0) as run, patch.object(hos, "require_opencode_v2") as opencode):
                self.out(hos.worker, args, lambda state, **fields: seen.append((state, fields)))
            self.assertEqual(stop.call_args_list, [call("gpu")] * 2)
            self.assertNotIn("--npu-model", run.call_args.args[0])
            opencode.assert_not_called()
        starting, fields = seen[0]
        self.assertEqual((starting, fields["backend"], fields["npu_profile"]), ("starting", "gpu", None))
        self.assertEqual(fields["pi_options"]["model_relative"], self.q4_model)

    def test_rejects_unsupported_options_before_creating_an_assignment(self):
        incompatible = ({"backend": "npu", "share": True}, {"backend": "npu", "role": "implementer"}, {"opencode": "opencode"},
                        {"pi_package": "relative"}, {"harness": "opencode"}, {"pi_writable_file": ["linked.txt"]},
                        {"role": "explorer", "pi_writable_file": ["editable.txt"]})
        for changes in incompatible:
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                hos.assign(self.args(**changes))
        with patch.object(hos, "host_env", return_value={"HOS_GPU_QUANTIZATION": "q8"}), self.assertRaises(ValueError):
            hos.assign(self.args())
        with patch.dict(os.environ, {"HOS_SHARE": "gpu"}), self.assertRaisesRegex(ValueError, "explicit --share"):
            hos.assign(self.args())
        self.assertFalse(hos.record_path("pi1").exists())
        self.assertEqual(self.hc_calls, [])

    def test_shared_pi_steer_renews_registration_without_taking_owner_leases(self):
        self.out(hos.assign, self.args(share=True))
        owner_pin = {"lease": "a" * 32, "gufo": ["b" * 32, os.getpid(), "1", "/unit"]}
        turns = []

        def pi_turn(argv, **kwargs):
            (row,) = hos.shared_registry()
            token = argv[argv.index("--shared-registration") + 1]
            self.assertEqual(argv[argv.index("--shared-worker") + 1], "pi1")
            self.assertEqual(row["pi"]["owner"], owner_pin)
            self.assertEqual(hos.pi_shared_registration("pi1", token, parent=os.getpid(), worktree=self.worktree), row["pi"])
            self.assertEqual(len(kwargs["fds"]), 1)
            self.assertEqual(hos.lease_status("gpu"), "held")
            self.assertEqual(hos.lease_status("agent-gpu"), "held")
            resume = argv[argv.index("--session-id") + 1] if "--session-id" in argv else None
            turns.append((token, resume))
            return 0

        def finish():
            rec = hos.load_record("pi1")
            self.assertEqual(hos.lease_hold(argparse.Namespace(name="pi1", pi_turn=rec["pi_turn"])), 0)
            self.terminals[rec["pi_terminal"]]["state"] = "finished"
            hos.update_record("pi1", pid=None, start=None)
            self.assertEqual(hos.shared_registry(), [])

        with contextlib.ExitStack() as owner, patch.object(hos, "require_shared_owner"), \
             patch.object(hos, "ready"), patch.object(hos, "gateway_up", return_value=True), \
             patch.object(hos, "pi_shared_owner", return_value=owner_pin), patch.object(hos, "run_child", side_effect=pi_turn), \
             patch.object(hos, "stop") as stop:
            hos.acquire(owner, ["gpu", "agent-gpu"])
            self.out(finish)
            self.out(hos.steer, argparse.Namespace(name="pi1", text="continue"))
            self.out(finish)
            self.assertEqual(hos.release_after_cancel(hos.load_record("pi1")), "shared GPU owner left alone")
            stop.assert_not_called()
        self.assertNotEqual(turns[0][0], turns[1][0])
        self.assertEqual([turn[1] for turn in turns], [None, self.native_session])
        self.assertEqual(hos.load_record("pi1")["session"], self.native_session)

    def test_shared_pi_rechecks_experiment_after_reading_gateway_owner(self):
        self.out(hos.assign, self.args(share=True))
        rec = hos.load_record("pi1")
        with contextlib.ExitStack() as owner, patch.object(hos, "port_open", return_value=True), \
             patch.object(hos, "ready"), patch.object(hos, "run_child") as launch, patch.object(hos, "stop") as stop, \
             patch.object(hos, "ctl", return_value=argparse.Namespace(stdout="active")):
            hos.acquire(owner, ["gpu", "agent-gpu"])

            def queued_owner():
                hos.acquire(owner, ["experiment-gpu"])
                return {"lease": "a" * 32, "gufo": ["b" * 32, os.getpid(), "1", "/unit"]}

            with patch.object(hos, "pi_shared_owner", side_effect=queued_owner):
                self.assertEqual(hos.lease_hold(argparse.Namespace(name="pi1", pi_turn=rec["pi_turn"])), 75)
            launch.assert_not_called()
            stop.assert_not_called()
            self.assertEqual(hos.shared_registry(), [])
            self.assertEqual(hos.load_record("pi1")["state"], "busy")

    def test_operator_lock_refuses_stale_steer_cancel_and_reassignment(self):
        self.out(hos.assign, self.args())
        initial = hos.load_record("pi1")
        self.terminals[initial["pi_terminal"]]["state"] = "finished"
        hos.update_record("pi1", state="done", session=self.native_session)
        checked = threading.Event()
        proceed = threading.Event()
        failures = []

        def verify():
            checked.set()
            self.assertTrue(proceed.wait(2))
            return self.native_session

        def steer():
            try:
                hos.steer(argparse.Namespace(name="pi1", text="first update"))
            except BaseException as exc:
                failures.append(exc)

        with patch.object(self.driver, "read_session_id", side_effect=lambda spec: verify()), \
             contextlib.redirect_stdout(io.StringIO()):
            thread = threading.Thread(target=steer)
            thread.start()
            try:
                self.assertTrue(checked.wait(2))
                for operation, args in ((hos.steer, argparse.Namespace(name="pi1", text="stale update")),
                                        (hos.cancel, argparse.Namespace(name="pi1")), (hos.assign, self.args())):
                    with self.assertRaises(hos.Busy):
                        operation(args)
                self.assertEqual(hos.load_record("pi1")["pi_turn"], initial["pi_turn"])
            finally:
                proceed.set()
                thread.join(2)
        self.assertFalse(thread.is_alive())
        self.assertEqual(failures, [])
        replacement = hos.load_record("pi1")
        self.assertEqual(replacement["steers"], 1)
        self.assertEqual(Path(replacement["task_file"]).read_text(), "first update")
        self.assertNotEqual(replacement["pi_turn"], initial["pi_turn"])
        self.assertNotEqual(replacement["pi_terminal"], initial["pi_terminal"])
        with self.assertRaises(RuntimeError):
            hos.lease_hold(argparse.Namespace(name="pi1", pi_turn=initial["pi_turn"]))
        self.assertEqual(hos.load_record("pi1"), replacement)

    def test_cancel_signals_only_the_pidfd_for_the_exact_native_terminal(self):
        pid, start = self.holder()
        other_pid, other_start = self.holder()
        self.worker_pid = pid
        self.out(hos.assign, self.args())
        hos.update_record("pi1", state="running", pid=pid, start=start)
        with patch.object(hos, "stop"):
            self.out(hos.cancel, argparse.Namespace(name="pi1"))
        self.assertFalse(hos.holder_alive({"pid": pid, "start": start}))
        self.assertTrue(hos.holder_alive({"pid": other_pid, "start": other_start}))
        self.assertEqual(hos.load_record("pi1")["state"], "cancelled")
        self.assertEqual(hos.load_record("pi1")["session"], self.native_session)

    def test_cancel_refuses_reused_terminal_before_mutating_record(self):
        self.out(hos.assign, self.args())
        previous = hos.load_record("pi1")
        old = self.terminals.pop(previous["pi_terminal"])
        self.terminals["t9"] = dict(old, address="t9")
        with patch.object(hos, "pidfd_api") as signal_candidate, self.assertRaises(RuntimeError):
            hos.cancel(argparse.Namespace(name="pi1"))
        signal_candidate.assert_not_called()
        self.assertEqual(hos.load_record("pi1"), previous)


class Cli(unittest.TestCase):
    def test_sighup_runs_the_same_cleanup_as_sigterm(self):
        import signal
        with patch.object(sys, "argv", ["hos", "agents", "--json"]), patch.object(hos, "agents"), \
             patch.object(hos.signal, "signal") as sig:
            hos.main()
        self.assertEqual({c.args[0] for c in sig.call_args_list}, {signal.SIGTERM, signal.SIGHUP})

if __name__ == "__main__":
    unittest.main()
