"""CPU-only checks of shared worker dispatch below the scoped MCP approval."""
import contextlib
import hashlib
import json
import os
from types import SimpleNamespace
from unittest.mock import patch

from test_share import ShareBase, hos


class ManagedSharedWorker(ShareBase):
    def setUp(self):
        super().setUp()
        self.worktree()
        self.core = "a" * 32
        self.activation = "b" * 32
        self.head = "c" * 40
        self.rel = "q8/Qwen4-35B-A3B-UD-Q8_K_XL-00001-of-00002.gguf"
        self.payload = {"cwd": str(self.root), "git_common_dir": str(self.root), "expected_head": self.head,
                        "name": "review", "role": "reviewer", "task": "Review the checkout.", "mode": "shared-gpu-q8"}
        self.request = dict(self.payload, project="test-scope", holder="local-supervisor", generation=2,
                            core=self.core, action_id="action-1", parent="t7", activation_id=self.activation)
        path_hash = hashlib.sha256(os.fsencode(self.root)).hexdigest()
        digest = hashlib.sha256(json.dumps(self.payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        self.action = {"id": "action-1", "project": "test-scope", "holder": "local-supervisor", "generation": 2,
                       "kind": "spawn", "target": f"worktree:{self.core}:{path_hash}", "payload_sha256": digest,
                       "state": "applied", "reference": f"{self.core}:t42"}
        self.terminal = {"address": "t42", "pid": os.getpid(), "state": "live", "name": "review", "parent": "t7",
                         "cwd": str(self.root), "labels": {"hos-project": "test-scope", "hos-action": "action-1",
                                                          "hos-worktree": path_hash}}
        self.props = {"model_alias": "hos-qwen4", "model_path": "/models/" + self.rel, "total_slots": 1,
                      "default_generation_settings": {"n_ctx": 262144}}
        self.host = {"GUFO_MODEL_REL": self.rel, "HOS_GPU_QUANTIZATION": "q8", "HOS_GPU_CONTEXT": "262144"}
        self.gateway_owns = False
        self.attempted_cold_ready = []
        self.rebound = False
        os.environ["HC_TERMINAL_ID"] = "t42"

    def fake_git(self, _root, *args):
        if "--show-toplevel" in args or "--git-common-dir" in args:
            return str(self.root)
        if "--verify" in args:
            return self.head
        return ""

    def fake_controller(self, _request, command, *_args):
        if command == "check":
            return {"managed": True, "ok": True}
        if command == "action-status":
            return self.action
        if command == "activation-rebind":
            self.assertEqual((_args[0], _args[2]), ("--proof", "--check-only"))
            if not self.rebound:
                raise RuntimeError("no audited rebind")
            proof = json.loads(_args[1])
            self.assertEqual((proof["launch_generation"], proof["generation"], proof["terminal"]), (2, 3, "t7"))
            return dict(project="test-scope", **{key: proof[key] for key in ("id", "holder", "generation", "terminal", "core")})
        return {"id": self.activation, "project": "test-scope", "local_holder": "local-supervisor", "generation": 2,
                "state": "active", "terminal": "t7", "backend": "gpu", "profile": "q8", "launch_name": "local-native"}

    def fake_hc(self, *args):
        data = {"core": {"id": self.core}} if args[0] == "server" else self.terminal
        if args[:2] == ("get", "t7"):
            data = {"address": "t7", "name": "local-native", "keep": False, "state": "live", "cwd": str(self.root),
                    "labels": {"hos-activation": self.activation}, "argv": ["hos", "agent"]}
        return SimpleNamespace(stdout=json.dumps(data))

    def fake_connection(self, gateway_locks):
        def request(method, route):
            self.assertEqual((method, route), ("GET", "/ready"))
            hos.acquire(gateway_locks, ["gpu"])
            self.gateway_owns = True
            self.attempted_cold_ready.append(route)
        return SimpleNamespace(request=request, close=lambda: None, getresponse=lambda: SimpleNamespace(status=200))

    def shared_fixture(self, stack, runner):
        gateway_locks = stack.enter_context(contextlib.ExitStack())
        patches = {
            "git": self.fake_git, "managed_controller": self.fake_controller, "hc": self.fake_hc,
            "host_env": lambda: self.host, "managed_gpu_status": lambda: {"held": self.gateway_owns},
            "require_opencode_v2": lambda _: "2.5", "ensure_gateway": lambda _: None,
            "port_open": lambda _: self.gateway_owns, "ctl": lambda *_args, **_kw: SimpleNamespace(stdout="active"),
            "gufo_probe": lambda _: (200, json.dumps(self.props).encode()), "ready": lambda *_args: None,
            "mem_available_gib": lambda: 100.0, "require_local_gpu_model": lambda: None,
            "run_child": runner,
        }
        for name, effect in patches.items():
            stack.enter_context(patch.object(hos, name, side_effect=effect))
        stack.enter_context(patch.object(hos.http.client, "HTTPConnection", return_value=self.fake_connection(gateway_locks)))
        return stack.enter_context(patch.object(hos, "stop"))

    def test_cold_managed_gateway_and_real_shared_registry_preserve_supervisor_slot(self):
        self.action["state"] = "reserved"

        def commit_receipt(delay):
            self.assertEqual(delay, 0.1)
            self.assertEqual(self.attempted_cold_ready, [])
            self.assertEqual(hos.shared_names("gpu"), [])
            self.action["state"] = "applied"

        def run(argv, **kwargs):
            self.assertEqual(hos.lease_status("agent-gpu"), "held")
            self.assertEqual(kwargs["fds"], [])
            self.assertEqual(hos.shared_names("gpu"), ["review"])
            self.assertEqual(kwargs["env"]["HOS_SUPERVISOR_PROJECT"], "test-scope")
            self.assertNotIn("HOS_SUPERVISOR_ID", kwargs["env"])
            self.assertNotIn("HOS_SUPERVISOR_GEN", kwargs["env"])
            config = json.loads(kwargs["env"]["OPENCODE_CONFIG_CONTENT"])
            self.assertIn("18090", config["providers"]["hos-gpu"]["settings"]["baseURL"])
            self.assertIn("Review the checkout.", argv[-1])
            return 0
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.dict(os.environ, {"HOS_SUPERVISOR_PROJECT": "other", "HOS_SUPERVISOR_ID": "local-supervisor",
                                                        "HOS_SUPERVISOR_GEN": "2"}))
            hos.acquire(stack, ["agent-gpu"])
            stop = self.shared_fixture(stack, run)
            sleep = stack.enter_context(patch.object(hos.time, "sleep", side_effect=commit_receipt))
            self.assertEqual(hos.managed_worker(json.dumps(self.request)), 0)
            sleep.assert_called_once_with(0.1)
            self.assertEqual(self.attempted_cold_ready, ["/ready"])
            self.assertEqual(hos.shared_names("gpu"), [])
            self.assertEqual(hos.lease_status("agent-gpu"), "held")
            self.assertEqual(hos.lease_status("gpu"), "held")
            stop.assert_not_called()

    def test_mismatch_refuses_before_warming_or_running(self):
        cases = (("expected_head", "d" * 40, "HEAD changed"), ("role", "tester", "no matching reserved action"))
        with contextlib.ExitStack() as stack:
            stop = self.shared_fixture(stack, lambda *_args, **_kwargs: self.fail("worker started"))
            for key, value, message in cases:
                with self.subTest(key=key), self.assertRaisesRegex(RuntimeError, message):
                    hos.managed_worker(json.dumps(dict(self.request, **{key: value})))
            with patch.dict(self.terminal, {"pid": os.getpid() + 1}):
                with self.assertRaisesRegex(RuntimeError, "terminal does not match"):
                    hos.managed_worker(json.dumps(self.request))
            self.assertEqual(self.attempted_cold_ready, [])
            stop.assert_not_called()

    def test_lost_dispatch_receipt_keeps_q8_cold(self):
        self.action["state"] = "reserved"
        readings = iter((self.action, {**self.action, "state": "uncertain"}))

        def controller(request, command, *args):
            if command == "action-status":
                return next(readings)
            return self.fake_controller(request, command, *args)

        with contextlib.ExitStack() as stack:
            stop = self.shared_fixture(stack, lambda *_args, **_kwargs: self.fail("worker started"))
            stack.enter_context(patch.object(hos, "managed_controller", side_effect=controller))
            with self.assertRaisesRegex(RuntimeError, "requires an applied native dispatch receipt"):
                hos.managed_worker(json.dumps(self.request))
            self.assertEqual(self.attempted_cold_ready, [])
            self.assertEqual(hos.shared_names("gpu"), [])
            self.assertEqual(hos.lease_status("gpu"), "free")
            stop.assert_not_called()

    def test_refuses_a_competing_gpu_owner_or_experiment(self):
        with contextlib.ExitStack() as stack:
            hos.acquire(stack, ["gpu"])
            stop = self.shared_fixture(stack, lambda *_args, **_kwargs: self.fail("worker started"))
            with self.assertRaisesRegex(hos.Busy, "cannot be attributed"):
                hos.managed_worker(json.dumps(self.request))
            hos.acquire(stack, ["experiment-gpu"])
            with self.assertRaisesRegex(hos.Busy, "reserved for an experiment"):
                hos.managed_worker(json.dumps(self.request))
            self.assertEqual(self.attempted_cold_ready, [])
            stop.assert_not_called()

    def test_wrong_live_model_is_refused_after_gateway_readiness(self):
        self.props["model_path"] = "/models/other.gguf"
        with contextlib.ExitStack() as stack:
            stop = self.shared_fixture(stack, lambda *_args, **_kwargs: self.fail("worker started"))
            with self.assertRaisesRegex(RuntimeError, "loaded Gufo profile"):
                hos.managed_worker(json.dumps(self.request))
            self.assertEqual(hos.shared_names("gpu"), [])
            stop.assert_not_called()

    def test_worker_generation_requires_the_parent_rebind_audit(self):
        self.request["generation"] = 3
        self.action["generation"] = 3
        with contextlib.ExitStack() as stack:
            hos.acquire(stack, ["agent-gpu"])
            stop = self.shared_fixture(stack, lambda *_args, **_kwargs: 0)
            with self.assertRaisesRegex(RuntimeError, "no audited rebind"):
                hos.managed_worker(json.dumps(self.request))
            self.assertEqual(self.attempted_cold_ready, [])
            self.rebound = True
            self.assertEqual(hos.managed_worker(json.dumps(self.request)), 0)
            stop.assert_not_called()
