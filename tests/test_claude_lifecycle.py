"""Exercise the Claude hooks with isolated files and no model/network calls."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import logseq_memory_extractor as extractor
import logseq_memory_shared as shared


class ClaudeLifecycleTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.raw = self.root / "example.jsonl"
        self.payload = {"session_id": "example-123", "transcript_path": str(self.raw),
                        "cwd": str(self.root / "example"), "hook_event_name": "Stop"}
        self.state = self.root / "extracted_sessions.json"
        self.env = {"LOGSEQ_EXTRACTION_STATE": str(self.state),
                    "LOGSEQ_LOCK_PATH": str(self.root / "vault.lock"),
                    "LOGSEQ_EXTRACTOR_RUNNING": ""}
        for patch in (mock.patch.dict(os.environ, self.env),
                      mock.patch.object(shared, "MEMORY_HOME", self.root),
                      mock.patch.object(extractor, "LOGSEQ_PAGES_DIR", self.root),
                      mock.patch.object(extractor, "INDEX_PATH", self.root / "index.npz")):
            patch.start()
            self.addCleanup(patch.stop)

    def append(self, text):
        with self.raw.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"type": "assistant", "message": {
                "content": text, "model": "claude-test"}}) + "\n")

    def run_hook(self, event="Stop"):
        with mock.patch.object(sys, "argv", ["extractor", "--worker",
                                            json.dumps(dict(self.payload, hook_event_name=event))]):
            try:
                extractor.main()
            except SystemExit as exc:
                if exc.code != 0:
                    raise

    def test_end_flush_and_same_day_follow_up(self):
        self.append("a" * 4100)
        with mock.patch.object(extractor, "call_claude", side_effect=[
            {"session_summary": "First"}, {"session_summary": "Second"}
        ]) as model, mock.patch.object(extractor, "write_pages", side_effect=[
            ["[[First insight]]"], ["[[First insight]]", "[[Second insight]]"]
        ]) as writer:
            self.run_hook()
            page, = (self.root / "memory/sessions").rglob("*.md")
            with page.open("a") as f:
                f.write("- User note\n")
            self.payload["cwd"] = str(self.root / "other")
            self.append("b" * 300)
            self.run_hook()
            self.assertEqual(model.call_count, 1)
            self.run_hook("SessionEnd")
            self.run_hook("SessionEnd")
            self.assertEqual(model.call_count, 2)
            self.assertEqual(writer.call_args.args[4], writer.call_args_list[0].args[4])
            self.assertNotIn("a" * 100, model.call_args.args[0])
            self.assertIn("b" * 300, model.call_args.args[0])
            for value in ("- First\n", "- Second\n", "[[First insight]]", "[[Second insight]]", "User note"):
                self.assertEqual(page.read_text().count(value), 1)

    def test_timeout_retry_and_write_failure_leave_input_pending(self):
        self.append("x" * 4100)
        timeout = subprocess.TimeoutExpired("claude", 300)
        with mock.patch.object(extractor, "call_claude", side_effect=[timeout, timeout]) as model:
            with self.assertRaises(SystemExit):
                self.run_hook()
            self.assertEqual(model.call_count, 2)
        self.assertFalse(self.state.exists())
        with mock.patch.object(extractor, "call_claude", return_value={"session_summary": "OK"}):
            with mock.patch.object(extractor, "write_digest", side_effect=OSError("disk")):
                with self.assertRaises(OSError):
                    self.run_hook()
            self.assertFalse(self.state.exists())
            self.run_hook()
        self.assertEqual(json.loads(self.state.read_text())["example-123"]["offset"],
                         len(self.raw.read_text()))
        page, = (self.root / "memory/sessions").rglob("*.md")
        self.assertEqual(page.read_text().count("- OK"), 1)

    def test_killed_worker_and_overlapping_end(self):
        self.append("x" * 4100)
        program = """
import sys, time
from pathlib import Path
import logseq_memory_extractor as e
root = Path(sys.argv[1])
mode = sys.argv[2]
e.shared.MEMORY_HOME = e.LOGSEQ_PAGES_DIR = root
e.INDEX_PATH = root / 'index.npz'
def model(text):
    if mode == 'pause':
        print('ready', flush=True)
        time.sleep(30)
    (root / 'model_input').write_text(text)
    return {'session_summary': 'Complete'}
e.call_claude = model
sys.argv = ['extractor', '--worker', sys.argv[3]]
e.main()
"""
        def worker(mode, event):
            return subprocess.Popen(
                [sys.executable, "-c", program, str(self.root), mode,
                 json.dumps(dict(self.payload, hook_event_name=event))],
                cwd=Path(extractor.__file__).parent, stdout=subprocess.PIPE, text=True)
        with worker("pause", "Stop") as first:
            self.assertEqual(first.stdout.readline().strip(), "ready")
            self.assertFalse(self.state.exists())
            self.append("y" * 300)
            with worker("finish", "SessionEnd") as second:
                try:
                    with self.assertRaises(subprocess.TimeoutExpired):
                        second.wait(timeout=0.4)
                finally:
                    first.kill()
                self.assertEqual(second.wait(timeout=10), 0)
        text = (self.root / "model_input").read_text()
        self.assertIn("x" * 4100, text)
        self.assertIn("y" * 300, text)

    def test_detach_omits_response_and_guards_recursion(self):
        with mock.patch.object(sys, "argv", ["extractor", "--detach"]), \
                mock.patch("sys.stdin.read", return_value=json.dumps(
                    dict(self.payload, last_assistant_message="private content"))), \
                mock.patch.object(subprocess, "Popen") as spawn:
            extractor.main()
            self.assertEqual(json.loads(spawn.call_args.args[0][-1]), self.payload)
            with mock.patch.dict(os.environ, {"LOGSEQ_EXTRACTOR_RUNNING": "1"}):
                with self.assertRaises(SystemExit):
                    extractor.main()
            spawn.assert_called_once()

    def test_missing_after_checkpoint_warns_without_advancing_or_retrying(self):
        shared.commit_transcript(self.payload["session_id"], 100)
        before = self.state.read_bytes()
        with mock.patch.dict(os.environ, {"HOME": str(self.root), "USERPROFILE": str(self.root)}), \
                mock.patch.object(extractor, "call_claude") as model:
            self.run_hook("SessionEnd")
            model.assert_not_called()
        self.assertEqual(self.state.read_bytes(), before)
        self.assertIn("claude warning session=example-", shared.run_log_path().read_text())
        self.assertEqual(shared.extraction_failure_notice(), "")

    def test_missing_without_exact_checkpoint_still_alerts(self):
        shared.commit_transcript("example-other", 100)
        with mock.patch.dict(os.environ, {"HOME": str(self.root), "USERPROFILE": str(self.root)}):
            with self.assertRaises(FileNotFoundError):
                self.run_hook("SessionEnd")
        notice = shared.extraction_failure_notice()
        self.assertIn("missing transcript for session example-", notice)
        self.assertNotIn("New sessions are not being saved", notice)

    def test_legacy_missing_follow_up_only_ignored_after_matching_success(self):
        shared.log_run("claude", "ok", "session=example- insights=7")
        shared.log_run("codex", "failed", "timeout")
        shared.log_run("claude", "error", "FileNotFoundError: missing transcript for session "
                       "example- (at logseq_memory_extractor.py:314)")
        notice = shared.extraction_failure_notice()
        self.assertIn("codex", notice)
        self.assertNotIn("claude", notice)
        shared.log_run("claude", "error", "FileNotFoundError: missing transcript for session "
                       "other-id (at logseq_memory_extractor.py:314)")
        shared.log_run("claude", "warning", "session=example- transcript missing after checkpoint")
        self.assertIn("other-id", shared.extraction_failure_notice())

    def test_missing_transcript_never_substitutes_another_session(self):
        project = self.root / ".claude/projects/example"
        project.mkdir(parents=True)
        (project / "other.jsonl").write_text("unrelated")
        with mock.patch.object(Path, "home", return_value=self.root), \
                mock.patch.dict(os.environ, {"HOME": str(self.root), "USERPROFILE": str(self.root)}):
            self.assertEqual(extractor.find_transcript(None, "example", "missing"), "")
