import hashlib
import runpy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
BUILD = runpy.run_path(str(ROOT / "context/mods/agent-chat/build.py"))
SOURCE = (
    'import { View, div, svg, image } from "gpui-kit";\n'
    "export default class AgentChat extends View {\n"
    "  init(_props, cx) {\n    const p = props();\n    this.terminal = resolveTerminal();\n  }\n"
    "  render(cx) {\n    const t = theme();\n  }\n}\n"
)


class ManagedAgentChatAssetTests(unittest.TestCase):
    def setUp(self):
        private = tempfile.TemporaryDirectory()
        self.addCleanup(private.cleanup)
        root = Path(private.name)
        self.source = root / "stock"
        self.source.mkdir()
        self.main = self.source / "main.js"
        self.main.write_text(SOURCE)
        self.output = root / "agent-chat"
        self.client = root / "hos-managed-chat"
        self.client.write_text("#!/bin/sh\nexit 1\n")
        self.client.chmod(0o700)
        self.digest = hashlib.sha256(
            b"main.js\x00" + hashlib.sha256(self.main.read_bytes()).digest(),
        ).hexdigest()

    def build(self):
        builder = BUILD["build"]
        with patch.dict(builder.__globals__, MOD_TREE_SHA256=self.digest):
            builder(self.source, self.client, self.output)

    def test_explicit_opt_in_stages_distinct_view_and_fixed_client(self):
        self.build()
        result = (self.output / "main.js").read_text()
        self.assertIn('if (p && Object.hasOwn(p, "hosManagedWorker"))', result)
        self.assertLess(result.index("initHosManaged(this"), result.index("this.terminal = resolveTerminal()"))
        self.assertIn("if (this.hosManaged) return renderHosManaged(this)", result)
        self.assertNotIn(str(self.client), result)
        self.assertIn(str(self.client), (self.output / "hos-managed-config.js").read_text())
        self.assertEqual(self.main.read_text(), SOURCE)
        with self.assertRaisesRegex(ValueError, "destination already exists"):
            self.build()

    def test_imported_file_change_cannot_stage(self):
        (self.source / "parser.js").write_text("export const changed = true;")
        with self.assertRaisesRegex(ValueError, "pinned source tree"):
            self.build()
        self.assertFalse(self.output.exists())

    def test_symlink_cannot_stage(self):
        (self.source / "parser.js").symlink_to(self.client)
        with self.assertRaisesRegex(ValueError, "unsupported Agent Chat entry"):
            self.build()
        self.assertFalse(self.output.exists())
