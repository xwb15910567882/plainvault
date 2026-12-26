"""V1.3.1 regression: generated starter links must work outside the download."""
from pathlib import Path
import re
import tempfile
import unittest

from ops.governance import run_init, run_check_skills
from ops.lint import run_lint

PACKAGE = Path(__file__).resolve().parents[2]


class StarterNavigationTests(unittest.TestCase):
    def test_both_layouts_have_resolvable_local_agents_navigation(self):
        # A new independent directory, outside the tool package; no user files.
        with tempfile.TemporaryDirectory(prefix="plainvault-init-links-", dir=Path.home()) as work:
            base = Path(work).resolve(strict=True)
            self.assertEqual(base.parent, Path.home().resolve(strict=True))
            for layout in ("legacy", "v2"):
                with self.subTest(layout=layout):
                    target = base / layout
                    target.mkdir()
                    result, code = run_init(str(target), layout=layout)
                    self.assertEqual(code, 0, result)
                    self.assertEqual(result["counts"], {"files_created": 27, "verified": 27})
                    agents = target / "vault" / "AGENTS.md"
                    text = agents.read_text(encoding="utf-8")
                    links = re.findall(r"\[[^\]]+\]\(([^)]+)\)", text)
                    self.assertTrue(links)
                    for relative in links:
                        path = (agents.parent / relative).resolve()
                        self.assertTrue(path.is_relative_to(target), relative)
                        self.assertTrue(path.is_file(), f"{layout} broken starter link: {relative}")
                    self.assertIn("COPY_TO_YOUR_AGENT.md", links)
                    self.assertIn("AI-POLICY.md", links)
                    self.assertIn("../skills/knowledge-system-workflow/SKILL.md", links)
                    self.assertIn("../skills/project-governance-workflow/SKILL.md", links)
                    # The complete guide still exists in the download, not
                    # this isolated template target, and must be labeled so.
                    self.assertIn("\x60docs/workflow.md\x60", text)
                    self.assertIn("原始下载工具包", text)
                    self.assertIn("未复制", text)

    def test_both_starters_keep_template_only_and_preserve_skill_bytes(self):
        source_agents = (PACKAGE / "vault" / "AGENTS.md").read_bytes()
        with tempfile.TemporaryDirectory(prefix="plainvault-init-core-", dir=Path.home()) as work:
            base = Path(work).resolve(strict=True)
            self.assertEqual(base.parent, Path.home().resolve(strict=True))
            for layout in ("legacy", "v2"):
                with self.subTest(layout=layout):
                    target = base / layout
                    target.mkdir()
                    result, code = run_init(str(target), layout=layout)
                    self.assertEqual(code, 0, result)
                    self.assertEqual({x.name for x in target.iterdir()},
                                     {"vault", "skills", "SKILLS-INDEX.md"})
                    skills, code = run_check_skills(str(target))
                    self.assertEqual(code, 0, skills)
                    self.assertEqual(skills["counts"]["verified"], 2)
                    for name in ("knowledge-system-workflow", "project-governance-workflow"):
                        relative = Path("skills") / name / "SKILL.md"
                        self.assertEqual((target / relative).read_bytes(),
                                         (PACKAGE / relative).read_bytes())
                    lint, code = run_lint(str(target / "vault"), gate=True)
                    self.assertEqual(code, 0, lint)
            self.assertEqual((PACKAGE / "vault" / "AGENTS.md").read_bytes(), source_agents)


if __name__ == "__main__":
    unittest.main()
