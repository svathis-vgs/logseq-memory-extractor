"""Report-only vault review: activity, evidence mix, extraction runs, structure, stale."""
import json
import tempfile
import unittest
from datetime import date
from pathlib import Path

import install
import logseq_memory_review as review

TODAY = date(2026, 12, 1)


def page(root: Path, category: str, slug: str, title: str, day: str, **props) -> Path:
    path = root / "memory" / category / f"{slug}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [f"title:: {title}", f"type:: [[{category.rstrip('s')}]]", f"date:: [[{day}]]",
             "project:: [[demo]]"] + [f"{k.replace('_', '-')}:: {v}" for k, v in props.items()]
    path.write_text("\n".join(lines) + "\n\n- ## Summary\n  - s\n", encoding="utf-8")
    return path


class VaultReviewTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.log = self.root / "extractor.log"

    def tearDown(self):
        self.tmp.cleanup()

    def run_review(self, **kw):
        return review.vault_review(self.root, None, today=TODAY, log_path=self.log, **kw)

    def test_activity_counts_new_and_updated_in_window(self):
        page(self.root, "patterns", "p-new", "Pattern: New", "2026/11/30",
             status="active", evidence="verified", source="x")
        page(self.root, "patterns", "p-pre", "Pattern: Pre", "2026/11/26")  # before cutover
        page(self.root, "decisions", "d-upd", "Decision: Upd", "2026/10/01", last_updated="[[2026/11/29]]")
        page(self.root, "decisions", "d-old", "Decision: Old", "2026/10/01")
        act = self.run_review()["activity"]
        self.assertEqual(act["new"], {"patterns": 2})
        self.assertEqual(act["updated"], {"decisions": 1})
        self.assertEqual(act["evidence"], {"verified": 1, "relayed": 0, "inferred": 0, "missing": 0})

    def test_extraction_runs_in_window_and_recovery(self):
        self.log.write_text(
            "2026-11-01T10:00:00 claude failed old\n"
            "2026-11-28T10:00:00 claude ok session=a\n"
            "2026-11-29T10:00:00 claude failed session=b login expired\n"
            "2026-11-29T11:00:00 codex ok session=c\n"
            "garbage line\n", encoding="utf-8")
        ext = self.run_review()["extraction"]
        self.assertEqual(ext["counts"], {"claude": {"ok": 1, "failed": 1}, "codex": {"ok": 1}})
        self.assertFalse(ext["last_failure"]["recovered"])
        self.assertIn("login expired", ext["last_failure"]["message"])
        with self.log.open("a") as handle:
            handle.write("2026-11-30T09:00:00 claude ok session=d\n")
        self.assertTrue(self.run_review()["extraction"]["last_failure"]["recovered"])
        self.assertIn("recovered since", review.format_review(self.run_review()))

    def test_missing_log_is_reported_not_raised(self):
        report = self.run_review()
        self.assertFalse(report["extraction"]["readable"])
        self.assertIn("Run log not readable", review.format_review(report))

    def test_stale_split_from_structural_findings(self):
        page(self.root, "context", "c-old", "Context: Old", "2026/01/01")
        page(self.root, "context", "c-new", "Context: New", "2026/11/30", status="active")
        report = self.run_review(stale_days=180)
        self.assertEqual(report["structure"]["counts"], {"missing-provenance": 1})
        self.assertEqual(report["stale"]["count"], 1)
        self.assertEqual(Path(report["stale"]["oldest"][0]["path"]).name, "c-old.md")
        self.assertIn("overlapping-decisions", report["structure"]["skipped"])

    def test_totals_and_format(self):
        page(self.root, "decisions", "d-a", "Decision: A", "2026/10/01")
        page(self.root, "decisions", "d-b", "Decision: B", "2026/10/01",
             status="superseded", superseded_by="[[Decision: A]]")
        report = self.run_review()
        self.assertEqual(report["totals"]["decisions"], {"active": 1, "superseded": 1})
        text = review.format_review(report)
        self.assertTrue(text.startswith("# Vault review 2026-11-25 to 2026-12-01 (7 days)"))
        self.assertIn("Decisions: 1 active, 1 superseded", text)

    def test_limit_truncates_lists_not_counts(self):
        for i in range(4):
            page(self.root, "context", f"c-{i}", f"Context: {i}", "2026/11/30", status="active")
        st = self.run_review(limit=2)["structure"]
        self.assertEqual(st["counts"], {"missing-provenance": 4})
        self.assertEqual(len(st["findings"]), 2)
        self.assertTrue(st["truncated"])

    def test_cli_json(self):
        import io
        from contextlib import redirect_stdout
        out = io.StringIO()
        with redirect_stdout(out):
            code = review.main(["--pages-dir", str(self.root), "--no-index", "--json",
                                "--today", "2026-12-01", "--days", "3"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out.getvalue())["window"], {"start": "2026-11-29", "days": 3})


class InstallReviewTests(unittest.TestCase):
    def test_installs_claude_command_and_codex_skill(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            installer = install.Installer(home=home, memory_home=home / ".lm",
                                          pages_dir=home / "pages", out=lambda *_: None)
            installer.install_claude(desktop=False)
            installer.install_codex()
            command = home / ".claude" / "commands" / "vault-review.md"
            self.assertIn("vault_review", command.read_text(encoding="utf-8"))
            skill = home / ".codex" / "skills" / "vault-review"
            self.assertTrue((skill / "SKILL.md").exists())
            self.assertTrue((skill / "agents" / "openai.yaml").exists())
            self.assertTrue((home / ".codex" / "skills" / "extract-memory" / "SKILL.md").exists())
            installer.install_claude(desktop=False, remove=True)
            installer.install_codex(remove=True)
            self.assertFalse(command.exists())
            self.assertFalse(skill.exists())
            self.assertIn("logseq_memory_review.py", install.SCRIPTS)


if __name__ == "__main__":
    unittest.main()
