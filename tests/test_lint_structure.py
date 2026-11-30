"""Structural (deterministic, no LLM) vault lint: links, provenance, status,
overlapping active decisions, stale context."""
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import date
from pathlib import Path
from unittest import mock

import logseq_memory_lint as lint
import logseq_memory_mcp as mcp
import logseq_memory_shared as shared

os.environ.setdefault(
    "LOGSEQ_LOCK_PATH", os.path.join(tempfile.gettempdir(), "logseq-memory-test.lock")
)

try:
    import numpy as np
except ImportError:  # pragma: no cover - numpy is optional at runtime
    np = None

TODAY = date(2026, 12, 1)


def page(root: Path, category: str, slug: str, title: str, *, date_="2026/11/30",
         props: dict | None = None, body: str = "- ## Summary\n  - s\n") -> Path:
    path = root / "memory" / category / f"{slug}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [f"title:: {title}", f"type:: [[{category.rstrip('s')}]]",
             f"date:: [[{date_}]]", "project:: [[demo]]"]
    lines += [f"{k}:: {v}" for k, v in (props or {}).items()]
    path.write_text("\n".join(lines) + "\n\n" + body, encoding="utf-8")
    return path


def checks(report):
    return sorted((f["check"], Path(f["path"]).name) for f in report["findings"])


class PageChecksTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.ok = {"status": "active", "evidence": "verified", "source": "kcat -L"}

    def tearDown(self):
        self.tmp.cleanup()

    def run_lint(self, **kw):
        return lint.lint_structure(self.root, index_path=None, today=TODAY, **kw)

    def test_clean_page_has_no_findings(self):
        page(self.root, "patterns", "pattern-a", "Pattern: A", props=self.ok)
        self.assertEqual(self.run_lint()["findings"], [])

    def test_dangling_insight_link_is_reported_case_insensitively(self):
        page(self.root, "patterns", "pattern-a", "Pattern: A", props=self.ok)
        page(self.root, "patterns", "pattern-b", "Pattern: B", props=self.ok,
             body="- see [[pattern: a]] and [[Decision: Gone]] and [[kafka]] and "
                  "[[Session 2026-11-30 — manual]]\n")
        report = self.run_lint()
        self.assertEqual(checks(report), [("dangling-link", "pattern-b.md")])
        self.assertIn("Decision: Gone", report["findings"][0]["message"])

    def test_provenance_required_only_from_cutover(self):
        page(self.root, "context", "context-old", "Context: Old", date_="2026/11/29")
        page(self.root, "context", "context-new", "Context: New",
             props={"status": "active"})
        self.assertEqual(checks(self.run_lint()), [("missing-provenance", "context-new.md")])

    def test_invalid_evidence_and_status_values(self):
        page(self.root, "patterns", "pattern-a", "Pattern: A",
             props={"status": "maybe", "evidence": "sure", "source": "x"})
        self.assertEqual(checks(self.run_lint()),
                         [("bad-property", "pattern-a.md"), ("bad-property", "pattern-a.md")])

    def test_verified_without_source(self):
        page(self.root, "patterns", "pattern-a", "Pattern: A",
             props={"status": "active", "evidence": "verified"})
        self.assertEqual(checks(self.run_lint()), [("verified-without-source", "pattern-a.md")])

    def test_superseded_without_superseded_by(self):
        page(self.root, "decisions", "decision-a", "Decision: A",
             props={**self.ok, "status": "superseded"})
        self.assertEqual(checks(self.run_lint()), [("superseded-without-target", "decision-a.md")])

    def test_stale_context_uses_last_updated_and_skips_superseded(self):
        page(self.root, "context", "context-old", "Context: Old", date_="2026/07/01")
        page(self.root, "context", "context-refreshed", "Context: Refreshed",
             date_="2026/07/01", props={"last-updated": "[[2026/11/20]]"})
        page(self.root, "context", "context-gone", "Context: Gone", date_="2026/07/01",
             props={"status": "superseded", "superseded-by": "[[Context: Refreshed]]"})
        page(self.root, "patterns", "pattern-old", "Pattern: Old", date_="2026/07/01")
        report = self.run_lint(max_age_days=90)
        self.assertEqual(checks(report), [("stale-context", "context-old.md")])
        self.assertIn("153 days", report["findings"][0]["message"])
        self.assertEqual(self.run_lint()["findings"], [])  # opt-in: off by default

    def test_stale_findings_listed_after_specific_ones(self):
        page(self.root, "context", "context-old", "Context: Old", date_="2026/07/01")
        page(self.root, "patterns", "pattern-a", "Pattern: A", props=self.ok,
             body="- [[Decision: Gone]]\n")
        report = self.run_lint(max_age_days=90, limit=1)
        self.assertEqual(report["findings"][0]["check"], "dangling-link")

    def test_report_counts_and_limit(self):
        for i in range(3):
            page(self.root, "context", f"context-{i}", f"Context: {i}", props={"status": "active"})
        report = self.run_lint(limit=2)
        self.assertEqual(report["scanned"], 3)
        self.assertEqual(report["counts"], {"missing-provenance": 3})
        self.assertEqual(len(report["findings"]), 2)
        self.assertTrue(report["truncated"])

    def test_page_findings_for_single_file(self):
        p = page(self.root, "decisions", "decision-a", "Decision: A", props=self.ok,
                 body="- see [[Decision: Missing]]\n")
        found = lint.page_findings_for(p, self.root)
        self.assertEqual([f.check for f in found], ["dangling-link"])
        clean = page(self.root, "decisions", "decision-b", "Decision: B", props=self.ok)
        with mock.patch.object(lint, "load_pages", side_effect=AssertionError("no full scan")):
            self.assertEqual(lint.page_findings_for(clean, self.root), [])

    def test_cli_exit_code_and_json(self):
        page(self.root, "context", "context-new", "Context: New", props={"status": "active"})
        out = io.StringIO()
        with redirect_stdout(out):
            code = lint.main(["--pages-dir", str(self.root), "--no-index", "--json",
                              "--today", "2026-12-01"])
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out.getvalue())["counts"], {"missing-provenance": 1})


@unittest.skipIf(np is None, "numpy not installed")
class OverlappingDecisionsTests(unittest.TestCase):
    def test_close_active_decisions_in_same_project_are_paired(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ok = {"status": "active", "evidence": "inferred"}
            a = page(root, "decisions", "decision-a", "Decision: Use Redis", props=ok)
            b = page(root, "decisions", "decision-b", "Decision: Use SQS", props=ok)
            c = page(root, "decisions", "decision-c", "Decision: Old Redis",
                     props={"status": "superseded", "evidence": "inferred",
                            "superseded-by": "[[Decision: Use Redis]]"})
            d = page(root, "decisions", "decision-d", "Decision: Other project", props=ok)
            d.write_text(d.read_text().replace("[[demo]]", "[[other]]"))
            e = page(root, "decisions", "decision-e", "Decision: Far", props=ok)
            near = np.array([1.0, 0.0], dtype="float32")
            close = np.array([0.95, (1 - 0.95 ** 2) ** 0.5], dtype="float32")
            index = root / "index.npz"
            np.savez(index, embeddings=np.stack([near, close, near, near,
                                                 np.array([0.0, 1.0], dtype="float32")]),
                     paths=np.array([str(a), str(b), str(c), str(d), str(e)]))
            report = lint.lint_structure(root, index_path=index, today=TODAY, overlap_threshold=0.9)
            self.assertEqual(checks(report), [("overlapping-decisions", "decision-a.md")])
            self.assertIn("decision-b.md", report["findings"][0]["message"])
            self.assertIn("0.95", report["findings"][0]["message"])

    def test_missing_index_skips_overlap_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            report = lint.lint_structure(Path(tmp), index_path=Path(tmp) / "none.npz", today=TODAY)
            self.assertIn("overlapping-decisions", report["skipped"])


class WriteInsightLintTests(unittest.TestCase):
    def test_write_insight_reports_dangling_link(self):
        with tempfile.TemporaryDirectory() as tmp:
            pages = Path(tmp) / "pages"
            with (
                mock.patch.object(mcp, "LOGSEQ_PAGES_DIR", pages),
                mock.patch.object(mcp, "INDEX_PATH", Path(tmp) / "missing.npz"),
                mock.patch.object(mcp, "_MANUAL_WRITES", {}),
            ):
                result = mcp._write_insight(
                    "decisions", "Use SQS", "s", "See [[Decision: Nonexistent Thing]].", "m",
                    evidence="inferred")
            self.assertTrue(result.startswith("Written:"))
            self.assertIn("dangling-link", result)
            self.assertIn("Decision: Nonexistent Thing", result)


if __name__ == "__main__":
    unittest.main()
