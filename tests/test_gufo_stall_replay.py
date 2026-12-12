"""Private dry qualification of the managed historical-stall launcher."""

import contextlib
import io
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import textwrap
import threading
import unittest
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parents[1] / "docs" / "bench" / "gufo-stall-replay.py"
REPLAY = runpy.run_path(str(SCRIPT))
IMAGE = "ghcr.io/gufo-org/toolboxes/gufo-runtime:0.41.0@sha256:" + "a" * 64
SOURCE = (SCRIPT.parents[2] / "scripts" / "gpu-server").read_text()


class ManagedStallReplay(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()

    def prepare(self, **options):
        models = self.root / "models"
        for rel in (REPLAY["MODEL"], REPLAY["MODEL"].replace("00001-of", "00002-of")):
            shard = models / rel
            shard.parent.mkdir(parents=True, exist_ok=True)
            shard.write_bytes(b"synthetic stand-in")
        report = self.root / "report"
        REPLAY["prepare"](report, IMAGE, models, "fixture", **options)
        return report

    def test_prepare_is_offline_and_live_refuses_without_exclusive_leases(self):
        report = self.prepare()
        self.assertEqual(list(report.iterdir()), [report / "plan.json"])
        plan = json.loads((report / "plan.json").read_text())
        self.assertEqual(list(plan["requests"]), [f"r{i}" for i in range(3, 12)])
        self.assertEqual(plan["arms"], list(REPLAY["ARMS"]))
        result = subprocess.run([sys.executable, str(SCRIPT), "run", "--out", str(report)],
                                env={"PATH": os.defpath, "XDG_RUNTIME_DIR": str(self.root)}, text=True,
                                capture_output=True, timeout=5)
        self.assertEqual(result.returncode, 2)
        self.assertIn("requires inherited hos experiment --exclusive leases", result.stderr)
        self.assertFalse((report / "run.started").exists())

    def test_calibration_selects_the_exact_counted_body_within_fixed_workload_bounds(self):
        requests = []

        def count(body):
            requests.append(body)
            return len(body) // 4

        raw, selected = REPLAY["calibrate_cold_prompt"]("fixture", count)
        lower, upper = REPLAY["COLD_TOKEN_WINDOW"]
        self.assertTrue(lower <= selected["rendered_tokens"] <= upper)
        self.assertGreater(len(requests), 1)
        self.assertLessEqual(len(requests), 8)
        self.assertEqual(raw, requests[-1])
        self.assertEqual(selected["sha256"], REPLAY["digest"](raw))
        payload = json.loads(raw)
        self.assertFalse(payload["cache_prompt"])
        self.assertFalse(payload["cache_persist"])
        self.assertTrue(payload["return_progress"])
        self.assertEqual(payload["max_completion_tokens"], 16)
        with self.assertRaisesRegex(ValueError, "eight native count checks"):
            REPLAY["calibrate_cold_prompt"]("fixture", lambda _: 10)

    def test_cold_gate_requires_native_work_across_interval_and_complete_cold_response(self):
        tokens = 216000
        native = {"cache": 0, "total": tokens, "processed": tokens, "first_ms": 191, "last_ms": 74000, "updates": 17}
        timings = {"cache_n": 0, "prompt_n": tokens, "predicted_n": 13}
        row = {"native_prefill": native, "timings": timings, "first_output_s": 74.2, "status": 200,
               "request": "r3", "complete": True, "error_code": None, "curl_status": 0}
        qualifies = REPLAY["cold_gates"]
        self.assertTrue(all(qualifies(row, tokens, True).values()))
        for bad in (
                {**row, "native_prefill": {**native, "last_ms": 59999}},
                {**row, "native_prefill": {**native, "first_ms": 61000}},
                {**row, "native_prefill": {}},
                {**row, "native_prefill": {**native, "processed": tokens - 100}},
                {**row, "timings": {**timings, "cache_n": 1}},
                {**row, "timings": {**timings, "prompt_n": tokens - 1}},
                {**row, "timings": {**timings, "predicted_n": 0}},
                {**row, "first_output_s": 59.9},
                {**row, "complete": False},
                {**row, "error_code": "device_lost"},
        ):
            with self.subTest(row=bad):
                self.assertFalse(all(qualifies(bad, tokens, True).values()))
        self.assertFalse(all(qualifies(row, tokens, False).values()))

    def test_cold_plan_launches_only_the_positive_control(self):
        report = self.prepare(cold_prefill=True)
        plan = json.loads((report / "plan.json").read_text())
        self.assertEqual(plan["arms"], [REPLAY["PROGRESS_ARM"]])
        self.assertEqual(list(plan["requests"]), ["cold-progress"])
        self.assertEqual(plan["cold_token_window"], list(REPLAY["COLD_TOKEN_WINDOW"]))
        seen = []
        hos = {"require_exclusive_experiment_fds": lambda: None, "host_env": lambda: {}, "mem_floor_gib": lambda _: 16}

        def arm(_hos, _root, _source, _plan, name, *_args):
            seen.append(name)
            return {"cold_progress_qualified": False, "completed": 1, "matched_recurrence": True}

        live = REPLAY["live"]
        with patch.dict(live.__globals__, {"run_arm": arm}), patch.object(runpy, "run_path", return_value=hos), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(live(report), 1)
        self.assertEqual(seen, [REPLAY["PROGRESS_ARM"]])

    def test_historical_shape_stages_offline_and_bounds_exact_synthetic_calibration(self):
        root = self.prepare(historical_shape=True)
        plan = json.loads((root / "plan.json").read_text())
        self.assertEqual(plan["historical_shape"], REPLAY["shape_manifest"]())
        self.assertEqual(plan["historical_shape"]["overlap"], ["r3", "r4"])
        self.assertEqual(plan["historical_shape"]["targets"]["r11"]["prompt_tokens"], 25874)
        counted = []

        def count(body):
            counted.append(body)
            return len(body) // 4

        calibrate = REPLAY["calibrate_shape"]
        bodies, receipts = calibrate("fixture", count)
        self.assertEqual(list(bodies), list(plan["requests"]))
        self.assertLessEqual(len(counted), 72)
        for case, body in bodies.items():
            row = receipts[case]
            self.assertIn(body, counted)
            self.assertLessEqual(abs(row["rendered_tokens"] - row["target_prompt_tokens"]),
                                 max(24, row["target_prompt_tokens"] // 200))
            self.assertEqual(row["sha256"], REPLAY["digest"](body))
        first, queued, continuation = (json.loads(bodies[case]) for case in ("r3", "r4", "r5"))
        self.assertNotEqual(first["messages"][0], queued["messages"][0])
        self.assertEqual(queued["messages"], continuation["messages"][:len(queued["messages"])])
        self.assertEqual((first["max_completion_tokens"], queued["max_completion_tokens"]), (79, 158))
        with self.assertRaisesRegex(ValueError, "r3 could not approximate"):
            calibrate("fixture", lambda _: 10)

    def test_initial_two_requests_require_native_one_slot_queue_and_drain(self):
        first, second, clamped = threading.Event(), threading.Event(), threading.Event()
        finished = set()
        timeline = []

        def submit(case, raw, limit):
            timeline.append((case, raw, limit))
            (first if case == "r3" else second).set()
            if not clamped.wait(3):
                raise RuntimeError("private queue watermark did not arrive")
            finished.add(case)
            return {"case": case}

        def gufo_probe(path):
            if path == "/metrics":
                return 200, int(second.is_set() and not finished)
            running = first.is_set() and len(finished) < 2
            if second.is_set():
                clamped.set()
            return 200, int(running)

        hos = {"gufo_service_epoch": lambda: ("active", "a" * 32), "mem_available_gib": lambda: 36.0,
               "gufo_probe": gufo_probe, "gufo_metric_totals": lambda row: {"queued_requests": row},
               "gufo_slot_totals": lambda row: {"slots": 1, "processing_slots": row}}
        pair = REPLAY["overlap_pair"]
        rows, proof = pair(hos, "a" * 32, 16, {"r3": b"first", "r4": b"second"}, submit)
        self.assertEqual(timeline, [("r3", b"first", 20), ("r4", b"second", 20)])
        self.assertEqual([row["case"] for row in rows], ["r3", "r4"])
        self.assertEqual(proof, {"one_processing_one_pending": True, "drained": True})
        with self.assertRaisesRegex(ValueError, "lost replay invocation"):
            pair(hos, "b" * 32, 16, {}, submit)

    def test_shape_frontier_keeps_missing_and_shifted_cached_counts_visible(self):
        frontier = REPLAY["shape_frontiers"]
        calibration = {"r11": {"rendered_tokens": 25874}}
        row = {"case": "r11", "timings": {"cache_n": 25400, "prompt_n": 474}}
        self.assertTrue(frontier([row], calibration)["r11"]["frontier_near"])
        self.assertTrue(frontier([row], calibration)["r11"]["matches_count"])
        observed = frontier([{**row, "timings": {}}], calibration)["r11"]
        self.assertIsNone(observed["observed_cached"])
        self.assertFalse(observed["matches_count"])
        shifted = frontier([{**row, "timings": {"cache_n": 21108, "prompt_n": 4766}}], calibration)["r11"]
        self.assertFalse(shifted["frontier_near"])
        self.assertTrue(shifted["matches_count"])

    def test_private_stage_and_profile_differences(self):
        profile = REPLAY["profile"]
        arms = [profile(self.root, IMAGE, name, self.root / "cache", 16) for name in REPLAY["ARMS"]]
        self.assertEqual(arms[0]["HOS_GPU_CACHE_DISK_GIB"], "64")
        self.assertEqual(arms[0]["HOS_GPU_STALL_TIMEOUT_MS"], "300000")
        for arm, changed in zip(arms[1:], ("HOS_GPU_CACHE_DISK_GIB", "GUFO_SPECULATIVE")):
            self.assertEqual({key for key, value in arm.items() if value != arms[0][key]}, {changed})
        private = REPLAY["stage_launcher"](SOURCE, "hos-gufo-stall-private")
        self.assertIn('cache="${HOS_REPLAY_CACHE:?}/$namespace"', private)
        self.assertIn("--name hos-gufo-stall-private --pull=never", private)
        self.assertNotIn("$HOME/.cache/hos/gufo", private)
        with self.assertRaisesRegex(ValueError, "anchor changed"):
            REPLAY["stage_launcher"](SOURCE.replace("--pull=never", "--pull=always"), "private")

    def test_only_the_owned_invocation_is_stopped_and_dropin_removed(self):
        for scenario in ("delayed-exec", "replacement-during-exec", "replacement-after-ready"):
            with self.subTest(scenario=scenario):
                replaced = scenario != "delayed-exec"
                runtime = self.root / f"runtime-{scenario}"
                runtime.mkdir()
                scratch = self.root / f"scratch-{scenario}"
                scratch.mkdir()
                container = f"hos-gufo-stall-{scenario}"
                dropin = runtime / "systemd/user/hos-gpu.service.d" / f"99-{container}.conf"
                profile = scratch / "arm.env"
                launcher = scratch / "gpu-server"
                state = {"ActiveState": "inactive", "InvocationID": "0" * 32, "MainPID": "0"}
                calls = []
                env_reads = []
                guard_command = []

                def ctl(action, *_args):
                    calls.append(action)
                    if action == "show":
                        guard = next(line.partition("=")[2] for line in dropin.read_text().splitlines()
                                     if line.startswith("ExecCondition="))
                        guard_command.extend(guard.split())
                        return (f"DropInPaths={dropin}\nExecStart={{ path={launcher} ; }}\nRestart=no\n"
                                f"ExecCondition={{ {guard} ; }}\n"
                                f"ExecStop={{ stop -t 15 {container} ; }}\nExecStopPost={{ rm -f {container} ; }}\n")
                    if action == "start":
                        state.update(ActiveState="active", InvocationID="a" * 32, MainPID=str(os.getpid()))
                    if action == "stop":
                        state.update(ActiveState="inactive", MainPID="0")

                def assert_off(backend):
                    self.assertEqual((backend, state["ActiveState"]), ("gpu", "inactive"))

                def process_environment(path):
                    self.assertEqual(path, Path(f"/proc/{os.getpid()}/environ"))
                    env_reads.append(state["InvocationID"])
                    if len(env_reads) == 1:
                        if scenario == "replacement-during-exec":
                            state["InvocationID"] = "b" * 32
                        return b""
                    return os.fsencode(f"HOS_HOST_ENV={profile}") + b"\0"

                manage = REPLAY["managed"]
                overrides = {"control": ctl, "service": lambda **_: dict(state), "container_absent": lambda _: None}
                expected = self.assertRaisesRegex(RuntimeError, "unowned") if replaced else contextlib.nullcontext()
                with patch.dict(REPLAY["managed_invocation"].__wrapped__.__globals__, overrides), \
                     patch.dict(os.environ, XDG_RUNTIME_DIR=str(runtime)), \
                     patch.object(Path, "read_bytes", autospec=True, side_effect=process_environment):
                    with expected, manage({"assert_off": assert_off, "ready": lambda _: None}, scratch, SOURCE,
                                          {"HOS_REPLAY_CACHE": str(scratch / "cache")}, container) as invocation:
                        self.assertNotEqual(scenario, "replacement-during-exec")
                        self.assertEqual(invocation, "a" * 32)
                        self.assertTrue(dropin.is_file())
                        self.assertEqual(subprocess.run(guard_command, timeout=2).returncode, 0)
                        if replaced:
                            state["InvocationID"] = "b" * 32
                self.assertEqual(env_reads, ["a" * 32] * (1 if scenario == "replacement-during-exec" else 2))
                self.assertEqual("stop" in calls, not replaced)
                self.assertEqual(dropin.exists(), replaced)
                self.assertEqual((scratch / "released").exists(), not replaced)
                self.assertEqual(subprocess.run(guard_command, timeout=2).returncode, 1)

    def test_startup_pins_new_epoch_even_without_pid_and_rechecks_after_proc_read(self):
        wait = REPLAY["startup_invocation"]
        envfile = self.root / "arm.env"
        initial = {"InvocationID": "a" * 32, "ActiveState": "activating", "MainPID": "0"}
        same = {**initial, "ActiveState": "active", "MainPID": "123"}
        replacement = {**same, "InvocationID": "b" * 32}
        expected = os.fsencode(f"HOS_HOST_ENV={envfile}") + b"\0"
        for states, reads in (([initial, replacement], 0), ([initial, same, replacement], 1)):
            with self.subTest(states=states), patch.dict(wait.__globals__, {"service": lambda **_: states.pop(0)}), \
                    patch.object(Path, "read_bytes", return_value=expected) as environ:
                with self.assertRaisesRegex(RuntimeError, "changed during startup attribution"):
                    wait("0" * 32, envfile)
                self.assertEqual(environ.call_count, reads)

    def test_startup_retries_unreadable_process_environment_on_the_same_epoch(self):
        wait = REPLAY["startup_invocation"]
        envfile = self.root / "arm.env"
        epoch = {"InvocationID": "a" * 32, "ActiveState": "active", "MainPID": "123"}
        expected = os.fsencode(f"HOS_HOST_ENV={envfile}") + b"\0"
        with patch.dict(wait.__globals__, {"service": lambda **_: epoch}), \
             patch.object(Path, "read_bytes", side_effect=[PermissionError(), expected]) as environ:
            self.assertEqual(wait("0" * 32, envfile), epoch["InvocationID"])
        self.assertEqual(environ.call_count, 2)

    def test_controls_wait_for_corroborated_baseline(self):
        for recurrence in (False, True):
            with self.subTest(recurrence=recurrence):
                if recurrence:
                    (self.root / "report" / "run.started").unlink()
                    report = self.root / "report"
                else:
                    report = self.prepare()
                seen = []
                hos = {"require_exclusive_experiment_fds": lambda: None, "host_env": lambda: {},
                       "mem_floor_gib": lambda _: 16}

                def arm(_hos, _root, _source, _plan, name, *_args):
                    seen.append(name)
                    return {"completed": 9, "matched_recurrence": recurrence and name == "watchdog"}

                live = REPLAY["live"]
                with patch.dict(live.__globals__, {"run_arm": arm}), patch.object(runpy, "run_path", return_value=hos), \
                     contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(live(report), 0)
                self.assertEqual(seen, list(REPLAY["ARMS"]) if recurrence else ["watchdog"])

    def test_recurrence_needs_matched_watchdog_and_exit_after_r11(self):
        rows = [{"case": f"r{i}", "complete": True, "error_code": None, "curl_status": 0} for i in range(3, 11)]
        rows.append({"case": "r11", "first_output_s": None, "error_code": "device_lost"})
        native = {"matched_request": True, "native_scheduler_timeout": True, "same_invocation": True,
                  "exit_status": "75", "exit_code": "1", "state": "failed"}
        self.assertTrue(REPLAY["recurred"](rows, native))
        for key in native:
            self.assertFalse(REPLAY["recurred"](rows, {**native, key: None}))
        self.assertFalse(REPLAY["recurred"](rows[:-1], native))
        self.assertFalse(REPLAY["recurred"](rows[:-1] + [{**rows[-1], "first_output_s": 1.1}], native))

    def test_request_and_journal_summaries_only_keep_allowlisted_evidence(self):
        stub = self.root / "curl"
        stub.write_text("#!" + sys.executable + "\n" + textwrap.dedent("""\
            import sys
            assert sys.argv[-1] == "http://127.0.0.1:18080/v1/chat/completions"
            assert sys.stdin.buffer.read() == b"synthetic request"
            sys.stdout.buffer.write(
                b'HTTP/1.1 200 OK\\r\\nX-Request-ID: r7\\r\\nX-Other: hidden\\r\\n\\r\\n'
                b': ping\\n\\ndata: {"prompt_progress":{"processed":10}}\\n\\n'
                b'data: {"choices":[{"delta":{"content":"hidden"}}]}\\n\\ndata: [DONE]\\n\\n'
            )
        """))
        stub.chmod(0o700)
        with patch.dict(os.environ, PATH=str(self.root)):
            row = REPLAY["measure"]("r11", b"synthetic request", 2)
        self.assertEqual((row["request"], row["status"], row["heartbeats"], row["last_prefill_tokens"]),
                         ("r7", 200, 1, 10))
        self.assertTrue(row["complete"])
        self.assertNotIn("hidden", json.dumps(row))
        self.assertNotIn("synthetic request", json.dumps(row))
        epoch = "c" * 32
        trace = ("[http] request=r7 event=received method=POST path=/v1/chat/completions body_bytes=91414\n"
                 "[runtime] event=device_lost remedy=restart reason=scheduler made no progress for 300000 ms hidden\n")
        service = {"InvocationID": epoch, "ExecMainStatus": "75", "ExecMainCode": "1", "ActiveState": "failed"}
        check = REPLAY["loss_evidence"]
        with patch.dict(check.__globals__, service=lambda: service), \
             patch.object(subprocess, "check_output", return_value=trace) as journal:
            evidence = check(epoch, row["request"])
        self.assertTrue(evidence["matched_request"])
        self.assertTrue(evidence["native_scheduler_timeout"])
        self.assertIn("_SYSTEMD_INVOCATION_ID=" + epoch, journal.call_args.args[0])
        self.assertNotIn("hidden", json.dumps(evidence))
