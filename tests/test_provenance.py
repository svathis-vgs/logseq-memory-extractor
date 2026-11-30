"""Evidence tiers, transcript quote grounding, and supersession (2026-11-30)."""
import os
import sys
import tempfile
import types
import unittest
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import logseq_memory_mcp as mcp
import logseq_memory_retriever as retriever
import logseq_memory_shared as shared

os.environ.setdefault(
    "LOGSEQ_LOCK_PATH", os.path.join(tempfile.gettempdir(), "logseq-memory-test.lock")
)

try:
    import numpy as np
except ImportError:  # pragma: no cover - numpy is optional at runtime
    np = None

TODAY = date(2026, 11, 30)
TRANSCRIPT = (
    "User: check it\nAssistant: ran kcat -L\n"
    "Tool output: topic payments has 12 partitions\n"
)


class GroundEvidenceTests(unittest.TestCase):
    g = staticmethod(shared.ground_evidence)

    def test_verified_with_verbatim_quote_is_kept(self):
        # Whitespace and case differences still match.
        self.assertEqual(
            self.g({"evidence": "verified", "quote": "topic  payments has 12 PARTITIONS"}, TRANSCRIPT),
            ("verified", "topic  payments has 12 PARTITIONS"),
        )

    def test_curly_quotes_and_dashes_normalised(self):
        transcript = "User: it's the “primary” — not replica\n"
        self.assertEqual(
            self.g({"evidence": "verified", "quote": "it's the \"primary\" - not replica"}, transcript)[0],
            "verified",
        )

    def test_verified_with_fabricated_quote_is_downgraded(self):
        self.assertEqual(
            self.g({"evidence": "verified", "quote": "topic payments has 300 partitions"}, TRANSCRIPT),
            ("inferred", ""),
        )

    def test_verified_with_too_short_quote_is_downgraded(self):
        self.assertEqual(self.g({"evidence": "verified", "quote": "12"}, TRANSCRIPT), ("inferred", ""))

    def test_relayed_without_quote_stays_relayed(self):
        self.assertEqual(self.g({"evidence": "relayed", "quote": ""}, TRANSCRIPT), ("relayed", ""))

    def test_unknown_tier_with_transcript_becomes_inferred(self):
        self.assertEqual(self.g({"evidence": "sure"}, TRANSCRIPT)[0], "inferred")

    def test_missing_tier_without_transcript_stays_unknown(self):
        self.assertEqual(self.g({}, None), (None, ""))


class WritePagesProvenanceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.pages = Path(self.tmp.name) / "pages"

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, items, transcript=TRANSCRIPT):
        shared.write_pages({"context": items}, "demo", "abcdef12", "s", "Session T", ["m"],
                           pages_dir=self.pages, update_index_fn=lambda p: None,
                           today=TODAY, transcript=transcript)
        return shared.memory_root(self.pages) / "context"

    def test_grounded_page_renders_provenance(self):
        ctx = self.write([{
            "slug": "payments-topic-partitions", "summary": "payments has 12 partitions",
            "detail": "Checked live.", "tags": ["kafka"], "evidence": "verified",
            "source": "kcat -L -t payments", "quote": "topic payments has 12 partitions",
        }])
        text = (ctx / "context-payments-topic-partitions.md").read_text(encoding="utf-8")
        self.assertIn(
            "tags:: [[kafka]]\nstatus:: active\nevidence:: verified\n"
            "source:: kcat -L -t payments\n\n- ## Summary\n", text)
        self.assertTrue(text.endswith(
            '- ## Detail\n  - Checked live.\n\n- ## Evidence\n  - "topic payments has 12 partitions"\n'))

    def test_fabricated_quote_page_is_inferred_without_evidence_section(self):
        ctx = self.write([{
            "slug": "fabricated-claim-here", "summary": "x", "detail": "y", "tags": [],
            "evidence": "verified", "source": "", "quote": "never said this anywhere at all",
        }])
        text = (ctx / "context-fabricated-claim-here.md").read_text(encoding="utf-8")
        self.assertIn("\nevidence:: inferred\n", text)
        self.assertNotIn("source::", text)
        self.assertNotIn("## Evidence", text)


class SupersessionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.pages = Path(self.tmp.name) / "pages"
        ctx = shared.memory_root(self.pages) / "context"
        ctx.mkdir(parents=True)
        self.old = ctx / "context-old-fact.md"
        self.old.write_text(shared.page_content(
            "[[context]]", "Context: Old Fact", "old", "body", ["k"], "demo", "Session T",
            ["m"], today=date(2026, 11, 1), evidence="relayed", source="slack"), encoding="utf-8")
        self.other = ctx / "context-other-fact.md"
        self.other.write_text(shared.page_content(
            "[[context]]", "Context: Other Fact", "other", "body", [], "demo", "Session T",
            ["m"], today=date(2026, 11, 1)), encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def test_mark_superseded_rewrites_only_the_property_block(self):
        shared.mark_superseded(self.old, "Context: New A", TODAY)
        shared.mark_superseded(self.old, "Context: New B", TODAY)
        text = self.old.read_text(encoding="utf-8")
        self.assertEqual(shared.page_status(text), "superseded")
        self.assertEqual(text.count("status::"), 1)
        self.assertEqual(text.count("last-updated::"), 1)
        self.assertIn("last-updated:: [[2026/11/30]]\nstatus:: superseded\n"
                      "superseded-by:: [[Context: New A]], [[Context: New B]]\n\n- ## Summary\n", text)
        self.assertIn("evidence:: relayed\nsource:: slack\n", text)
        self.assertTrue(text.endswith("- ## Detail\n  - body\n"))

    def test_page_status_defaults_to_active(self):
        self.assertEqual(shared.page_status("title:: x\ntype:: y\n\n- status:: superseded"), "active")

    def test_digest_omits_superseded_pages(self):
        shared.mark_superseded(self.old, "Context: New A", TODAY)
        shared.write_digest(self.pages, TODAY)
        digest = (shared.memory_root(self.pages) / "digest.md").read_text(encoding="utf-8")
        self.assertNotIn("Old Fact", digest)
        self.assertIn("Other Fact", digest)


class McpSupersedeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.pages = Path(self.tmp.name) / "pages"
        self.patches = [
            mock.patch.object(mcp, "LOGSEQ_PAGES_DIR", self.pages),
            mock.patch.object(mcp, "INDEX_PATH", Path(self.tmp.name) / "missing.npz"),
            mock.patch.object(mcp, "_MANUAL_WRITES", {}),
        ]
        for p in self.patches:
            p.start()
        self.dec = shared.memory_root(self.pages) / "decisions"

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    def write(self, title, **kwargs):
        return mcp._write_insight("decisions", title, "s", "d", "m", **kwargs)

    def test_evidence_and_source_rendered(self):
        self.assertTrue(self.write("Use Redis", evidence="inferred", source="design review")
                        .startswith("Written:"))
        text = (self.dec / "decision-use-redis.md").read_text(encoding="utf-8")
        self.assertIn("tags:: \nstatus:: active\nevidence:: inferred\nsource:: design review\n\n", text)
        self.assertEqual(mcp._verify_page(self.dec / "decision-use-redis.md"), [])

    def test_invalid_evidence_refused(self):
        self.assertTrue(self.write("Use Redis", evidence="maybe").startswith("Invalid evidence"))
        self.assertFalse(self.dec.exists() and any(self.dec.iterdir()))

    def test_unknown_supersedes_target_refused_before_writing(self):
        result = self.write("Use SQS", evidence="verified", supersedes=["decision-nope.md"])
        self.assertTrue(result.startswith("Not written"))
        self.assertFalse((self.dec / "decision-use-sqs.md").exists())

    def test_supersedes_links_both_pages_and_bypasses_dedup(self):
        self.write("Use Redis for job queue", evidence="inferred")
        old = self.dec / "decision-use-redis-for-job-queue.md"
        # Same first three slug words would normally be skipped as a duplicate,
        # and semantic fold-in must not append to the page being replaced.
        with mock.patch.object(shared.SemanticIndex, "find", side_effect=AssertionError("no fold-in")):
            result = self.write("Use Redis for job queue v2", evidence="verified",
                                source="INC-1 postmortem", supersedes=[old.name])
        self.assertIn("Marked superseded:", result)
        new = (self.dec / "decision-use-redis-for-job-queue-v2.md").read_text(encoding="utf-8")
        self.assertIn("supersedes:: [[Decision: Use Redis for job queue]]\n", new)
        old_text = old.read_text(encoding="utf-8")
        self.assertEqual(shared.page_status(old_text), "superseded")
        self.assertIn("superseded-by:: [[Decision: Use Redis for job queue v2]]", old_text)

    def test_supersedes_resolves_by_title_and_rejects_outside_paths(self):
        self.write("Use Redis", evidence="inferred")
        self.assertEqual(mcp._resolve_page("Decision: Use Redis"), self.dec / "decision-use-redis.md")
        self.assertEqual(mcp._resolve_page("[[decision-use-redis]]"), self.dec / "decision-use-redis.md")
        self.assertIsNone(mcp._resolve_page(str(Path(self.tmp.name) / "elsewhere.md")))

    def test_same_filename_as_superseded_page_refused(self):
        self.write("Use Redis", evidence="inferred")
        result = self.write("Use Redis", evidence="verified", supersedes=["decision-use-redis.md"])
        self.assertTrue(result.startswith("Not written"))
        self.assertEqual(shared.page_status(
            (self.dec / "decision-use-redis.md").read_text(encoding="utf-8")), "active")


@unittest.skipIf(np is None, "numpy not installed")
class RetrieverSupersededRankingTests(unittest.TestCase):
    def test_superseded_page_is_down_ranked_and_labelled(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            old = root / "decision-old.md"
            new = root / "decision-new.md"
            old.write_text("title:: Decision: Old\nstatus:: superseded\n\n- ## Summary\n", encoding="utf-8")
            new.write_text("title:: Decision: New\nstatus:: active\n\n- ## Summary\n", encoding="utf-8")
            # Old page scores higher on raw similarity (0.70 vs 0.65); after the
            # 0.85 penalty (0.595) it must rank below the active page.
            q = np.array([1.0, 0.0], dtype="float32")
            def unit(cos):
                return np.array([cos, (1 - cos * cos) ** 0.5], dtype="float32")
            index = root / "index.npz"
            np.savez(index, embeddings=np.stack([unit(0.70), unit(0.65)]),
                     paths=np.array([str(old), str(new)]))
            fake_st = types.ModuleType("sentence_transformers")
            fake_st.SentenceTransformer = lambda name: SimpleNamespace(
                encode=lambda texts, **k: np.stack([q]))
            with (
                mock.patch.dict(sys.modules, {"sentence_transformers": fake_st}),
                mock.patch.object(retriever, "INDEX_PATH", index),
            ):
                results = retriever.retrieve("which queue do we use")
            self.assertEqual([r["path"] for r in results], [new, old])
            self.assertFalse(results[0]["superseded"])
            self.assertTrue(results[1]["superseded"])
            self.assertAlmostEqual(results[1]["score"], 0.70 * retriever.SUPERSEDED_PENALTY, places=4)


if __name__ == "__main__":
    unittest.main()
