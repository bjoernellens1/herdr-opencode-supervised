import re, unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TEMPLATES = sorted((ROOT / "herdr/templates").glob("*.md"))

def front(path):
    m = re.match(r"---\n(.*?)\n---\n", path.read_text(), re.S)
    assert m, path
    return dict(line.split(": ", 1) for line in m.group(1).splitlines())

class Templates(unittest.TestCase):
    def test_expected_templates_exist(self):
        names = {p.stem for p in TEMPLATES}
        self.assertEqual(names, {"implementer", "tester", "reviewer", "explorer", "triage", "documenter",
                                 "local-chat", "supervisor-claude", "supervisor-codex"})

    def test_frontmatter_matches_filename_and_command(self):
        for path in TEMPLATES:
            meta = front(path)
            self.assertEqual(meta["name"], path.stem)
            self.assertTrue(meta["description"] and meta["command"])
            self.assertRegex(meta["name"], r"^[a-z0-9][a-z0-9-]*$")

    def test_worker_templates_use_valid_roles_and_backends(self):
        import importlib.machinery, importlib.util
        loader = importlib.machinery.SourceFileLoader("hos_t", str(ROOT / "scripts/hos"))
        spec = importlib.util.spec_from_loader("hos_t", loader); hos = importlib.util.module_from_spec(spec); loader.exec_module(hos)
        for path in TEMPLATES:
            cmd = front(path)["command"]
            if not cmd.startswith("hos agent"):
                continue
            role = re.search(r"--role (\S+)", cmd).group(1)
            backend = re.search(r"--backend (\S+)", cmd).group(1)
            self.assertIn(role, hos.ROLES)
            self.assertIn(backend, ("auto", "gpu", "npu"))
            if backend in ("auto", "npu"):
                self.assertIn(role, hos.NPU_ROLES, path.name)
            self.assertNotIn("--name", cmd)  # unique names come from the launcher, not the template

if __name__ == "__main__":
    unittest.main()
