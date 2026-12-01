"""SessionStart hot note: hand-written focus, newest sessions, newest active decisions."""
import io
import os
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

import install
import logseq_memory_hot as hot


def write(path: Path, text: str, mtime: float | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


def session(root, day, short, project, summary, mtime=None):
    folder = day.replace("-", "_")
    return write(
        root / "sessions" / folder / f"{day}-{short}.md",
        f"title:: Session {day} {short} — {project}\ntype:: [[session]]\n"
        f"date:: [[{day.replace('-', '/')}]]\nproject:: [[{project}]]\n\n"
        f"- ## Summary\n  - {summary}\n\n- ## Insights\n  - [[Pattern: X]]\n",
        mtime,
    )


def decision(root, slug, title, day, summary, status="active", mtime=None):
    extra = f"status:: {status}\n" + (
        "superseded-by:: [[Decision: Newer]]\n" if status == "superseded" else "")
    return write(
        root / "decisions" / f"{slug}.md",
        f"title:: Decision: {title}\ntype:: [[decision]]\ndate:: [[{day}]]\n{extra}\n"
        f"- ## Summary\n  - {summary}\n- ## Detail\n  - d\n",
        mtime,
    )


class HotNoteTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.pages = Path(self.tmp.name)
        self.root = self.pages / "memory"

    def tearDown(self):
        self.tmp.cleanup()

    def test_empty_vault_produces_nothing(self):
        self.assertEqual(hot.build_hot_note(self.pages), "")

    def test_sessions_newest_first_one_line_per_session(self):
        now = time.time()
        session(self.root, "2026-11-29", "aaaa1111", "alpha", "Old work. More detail.", now - 50)
        session(self.root, "2026-11-30", "bbbb2222", "beta", "Did beta things! Then more.", now - 20)
        session(self.root, "2026-12-01", "bbbb2222", "beta", "Continued beta. Later.", now - 10)
        lines = hot.recent_sessions(self.root)
        self.assertEqual(lines, [
            "- 2026-12-01 [beta] Continued beta.",
            "- 2026-11-29 [alpha] Old work.",
        ])

    def test_session_limit(self):
        for i in range(8):
            session(self.root, f"2026-11-{10 + i}", f"id{i:06d}", "p", f"S{i}.")
        lines = hot.recent_sessions(self.root)
        self.assertEqual(len(lines), hot.RECENT_SESSIONS)
        self.assertTrue(lines[0].startswith("- 2026-11-17"))

    def test_decisions_skip_superseded_and_sort_by_date(self):
        now = time.time()
        decision(self.root, "d-old", "Old", "2026/11/01", "Old choice.", mtime=now - 5)
        decision(self.root, "d-gone", "Gone", "2026/11/30", "Replaced.", "superseded", now - 1)
        decision(self.root, "d-new", "New", "2026/11/29", "New choice. Because.", mtime=now - 9)
        self.assertEqual(hot.latest_decisions(self.root), [
            "- 2026-11-29 New: New choice.",
            "- 2026-11-01 Old: Old choice.",
        ])

    def test_focus_file_is_included_first_and_capped(self):
        write(self.root / "hot.md",
              "title:: hot\n\n- Ship the linter allowlist\n- Open: vault in git?\n"
              + "".join(f"- extra {i}\n" for i in range(20)))
        session(self.root, "2026-12-01", "cccc3333", "p", "Work.")
        note = hot.build_hot_note(self.pages)
        self.assertLess(note.index("### Focus"), note.index("### Recent sessions"))
        self.assertIn("- Ship the linter allowlist", note)
        self.assertNotIn("title::", note)
        self.assertEqual(note.count("- extra"), hot.FOCUS_MAX_LINES - 2)
        self.assertIn("digest.md", note)

    def test_long_summary_is_clipped(self):
        session(self.root, "2026-12-01", "dddd4444", "p", "x" * 500)
        (line,) = hot.recent_sessions(self.root)
        self.assertLessEqual(len(line), hot.LINE_CHARS + 30)
        self.assertTrue(line.endswith("…"))

    def test_main_prints_note_and_skips_inside_extractor(self):
        session(self.root, "2026-12-01", "eeee5555", "p", "Work.")
        with mock.patch.object(hot.shared, "DEFAULT_PAGES_DIR", self.pages), \
                mock.patch("sys.stdin", io.StringIO('{"source": "startup"}')):
            out = io.StringIO()
            with redirect_stdout(out), mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("LOGSEQ_EXTRACTOR_RUNNING", None)
                self.assertEqual(hot.main(), 0)
            self.assertIn("[p] Work.", out.getvalue())
        with mock.patch.dict(os.environ, {"LOGSEQ_EXTRACTOR_RUNNING": "1"}):
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(hot.main(), 0)
            self.assertEqual(out.getvalue(), "")

    def test_main_never_fails_the_session(self):
        with mock.patch.object(hot, "build_hot_note", side_effect=RuntimeError("boom")), \
                mock.patch("sys.stdin", io.StringIO("not json")), \
                mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("LOGSEQ_EXTRACTOR_RUNNING", None)
            self.assertEqual(hot.main(), 0)


class InstallRegistersHotNoteTests(unittest.TestCase):
    def test_claude_settings_get_session_start_hook(self):
        with tempfile.TemporaryDirectory() as tmp:
            installer = install.Installer(home=Path(tmp), memory_home=Path(tmp) / ".lm",
                                          pages_dir=Path(tmp) / "pages", out=lambda *_: None)
            data = installer.claude_settings({"hooks": {"SessionStart": [
                {"matcher": "", "hooks": [{"type": "command", "command": "other.sh"}]},
                {"matcher": "", "hooks": [{"type": "command", "command": "python3 /x/logseq_memory_hot.py"}]},
            ]}})
            hooks = [h for g in data["hooks"]["SessionStart"] for h in g["hooks"]]
            self.assertEqual([h.get("command") for h in hooks][0], "other.sh")
            ours = [h for h in hooks if "logseq_memory_hot.py" in str(h.get("args"))]
            self.assertEqual(len(ours), 1)  # replaced, not duplicated
            self.assertEqual(len(hooks), 2)
            self.assertIn("logseq_memory_hot.py", install.SCRIPTS)


if __name__ == "__main__":
    unittest.main()
