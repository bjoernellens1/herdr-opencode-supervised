import json

from test_supervisor import SupBase


class SupervisionPolicy(SupBase):
    project = "hos-policy"

    def setUp(self):
        super().setUp()
        self.env.pop("HOS_SUPERVISOR_AUTO_FAILOVER", None)

    def call(self, *args, **kwargs):
        return self.sup_json("--project", self.project, *args, **kwargs)

    def set_policy(self, mode):
        self.env["HOS_SUPERVISOR_POLICY"] = mode

    def test_resolver_default_legacy_explicit_and_invalid(self):
        self.assertEqual(self.call("policy"), {"policy": "cloud-only", "source": "default",
                                                "preferred_holder": "cloud", "quota_activation": False,
                                                "cloud_handback": False, "local_bootstrap": False})
        self.env["HOS_SUPERVISOR_AUTO_FAILOVER"] = "1"
        self.assertEqual(self.call("policy")["source"], "legacy-opt-in")
        self.assertEqual(self.call("policy")["policy"], "auto-failover")
        for mode, preferred, activation in (("cloud-only", "cloud", False), ("auto-failover", "cloud", True),
                                            ("local-first", "local", True), ("local-only", "local", False)):
            self.set_policy(mode)
            with self.subTest(mode=mode):
                self.assertEqual(self.call("policy"), {"policy": mode, "source": "explicit", "preferred_holder": preferred,
                                                        "quota_activation": activation, "cloud_handback": activation,
                                                        "local_bootstrap": preferred == "local"})
        self.set_policy("unknown")
        self.call("policy", expect=2)
        self.call("init", "--holder", "codex", expect=2)

    def test_local_only_excludes_cloud_holder_at_current_authorization_and_transfer(self):
        self.call("init", "--holder", "codex:main")
        self.set_policy("local-only")
        self.call("check", "--holder", "codex:main", "--generation", "1", expect=3)
        self.call("transfer", "--to", "claude", expect=3)
        self.call("handback", "--to", "claude", expect=3)
        self.call("transfer", "--to", "local-qwen4")
        self.call("check", "--holder", "local-qwen4", "--generation", "1", expect=3)
        self.assertEqual(self.call("check", "--holder", "local-qwen4", "--generation", "2")["holder"], "local-qwen4")
        self.set_policy("cloud-only")
        self.call("check", "--holder", "local-qwen4", "--generation", "2", expect=3)

    def test_policy_change_stops_new_activation_without_orphaning_reserved_effects(self):
        self.call("init", "--holder", "codex:main")
        signal = self.call("signal", "--source", "codex", "--kind", "quota_exhausted")
        reserve = ("activation-reserve", "--source", "codex", "--cloud-holder", "codex:main", "--generation", "1",
                   "--local-holder", "local-supervisor", "--signal-id", str(signal["id"]),
                   "--lanes", '{"gpu":{"state":"ready","profile":"q8","qualified":true}}')
        self.call(*reserve, expect=2)
        self.set_policy("local-only")
        self.call(*reserve, expect=2)
        self.set_policy("auto-failover")
        attempt = self.call(*reserve)["attempt"]
        self.set_policy("cloud-only")
        receipt = {key: attempt[key] for key in ("id", "project", "generation", "local_holder", "backend", "profile")}
        self.call("activation-finalize", "--receipt", json.dumps(dict(receipt, outcome="ready", terminal="t9")), expect=2)
        self.assertEqual(self.call("owner")["state"], "activation_pending")
        result = self.call("activation-finalize", "--receipt", json.dumps(dict(receipt, outcome="absent", terminal=None)))
        self.assertEqual(result["state"], "rolled_back")
        self.assertEqual((self.call("owner")["holder"], self.call("owner")["generation"]), ("codex:main", 3))
