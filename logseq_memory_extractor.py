#!/usr/bin/env python3
"""
Claude Code memory extractor — writes structured insights to a Logseq vault.
Claude Code Stop and SessionEnd hooks dispatch a background worker.

Uses the local `claude` CLI (already authenticated via Claude Code Desktop) —
no API key or extra dependencies required.
"""

import json
import os
import re
import shutil
import subprocess
import sys
from datetime import date
from pathlib import Path

import logseq_memory_shared as shared  # also switches HF offline when the model is cached

# ── Config ────────────────────────────────────────────────────────────────────
LOGSEQ_PAGES_DIR = shared.DEFAULT_PAGES_DIR
INDEX_PATH = shared.DEFAULT_INDEX_PATH
CLAUDE_BIN = shared.find_cli("claude")
MAX_TRANSCRIPT_CHARS = 12_000  # ~3k tokens — keeps prompts fast via the claude CLI

EXTRACTION_PROMPT = shared.extraction_prompt("Claude Code")

# ── Transcript ─────────────────────────────────────────────────────────────────

def find_transcript(transcript_path: str | None, project_dir: str, session_id: str) -> str:
    # Prefer explicit path from Stop hook payload
    if transcript_path:
        try:
            return Path(transcript_path).read_text(errors="replace", encoding="utf-8")
        except FileNotFoundError:
            pass

    # Fall back: search ~/.claude/projects/ for a JSONL matching session_id
    projects_dir = Path("~/.claude/projects").expanduser()
    if not projects_dir.exists():
        return ""

    for jsonl in projects_dir.rglob("*.jsonl"):
        if jsonl.stem == session_id:
            try:
                content = jsonl.read_text(errors="replace", encoding="utf-8")
            except FileNotFoundError:
                continue
            if content.strip():
                return content

    # Never substitute another session when the requested transcript is gone.
    return ""


def extract_conversation_title(raw: str) -> str:
    """Return the first user message content from the JSONL transcript,
    truncated to 120 chars — this is what Claude Code shows as the session title."""
    return shared.extract_conversation_title(raw)


def extract_models(raw: str) -> list[str]:
    """Return the distinct assistant model names/versions used in this session,
    in first-seen order, from the JSONL transcript's message.model field."""
    return shared.extract_models(raw)


def parse_transcript(raw: str) -> str:
    """Convert JSONL lines to readable text, keeping last MAX_TRANSCRIPT_CHARS chars."""
    return shared.parse_transcript(raw, MAX_TRANSCRIPT_CHARS)


# ── Claude CLI ─────────────────────────────────────────────────────────────────

def call_claude(transcript_text: str) -> dict:
    """Call the local `claude` CLI via stdin, using the Desktop app's auth.

    Sets LOGSEQ_EXTRACTOR_RUNNING=1 so the Stop hook this subprocess fires on
    exit immediately no-ops — breaking what would otherwise be infinite recursion.
    """
    prompt = EXTRACTION_PROMPT + transcript_text

    # Inherit the environment, set the recursion guard, and strip ALL proxy vars
    # that interfere with the claude CLI's API calls (Teleport socks proxies,
    # HTTP proxies, etc.) plus every CLAUDE_CODE* variable, so `claude -p` runs
    # as a fresh CLI invocation using the Desktop login.
    env = dict(os.environ)
    env["LOGSEQ_EXTRACTOR_RUNNING"] = "1"
    for key in list(env):
        if key.lower().replace("_", "") in (
            "allproxy", "httpproxy", "httpsproxy", "ftpproxy", "grpcproxy",
            "rsyncproxy", "dockerhttpproxy", "dockerhttpsproxy",
        ) or key.startswith("CLOUDSDK_PROXY"):
            env.pop(key, None)
    for key in list(env):
        if key.startswith("CLAUDE_CODE") or key == "CLAUDECODE":
            env.pop(key, None)
    # The interactive login expires and cannot be renewed unattended. A long-lived
    # token from `claude setup-token`, stored in a file (Desktop-launched hooks
    # never read the shell profile), takes precedence when present.
    token = _hook_token()
    if token:
        env["CLAUDE_CODE_OAUTH_TOKEN"] = token

    # JSON Schema enforces structured output at the API level — model cannot return prose.
    schema = json.dumps(shared.extraction_schema())

    result = subprocess.run(
        [CLAUDE_BIN, "-p", "--no-session-persistence", "--output-format", "json", "--json-schema", schema],
        input=prompt,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,  # capture to surface errors; large output is stdout-only so no deadlock
        env=env,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=300,
    )

    if result.returncode != 0:
        # With --output-format json the CLI reports errors (e.g. an expired
        # login) in stdout, not stderr; keep both.
        detail = " | ".join(
            part for part in ((result.stderr or "").strip()[:300], _cli_error_text(result.stdout))
            if part
        )
        raise RuntimeError(f"claude CLI exited with code {result.returncode}" + (f": {detail}" if detail else ""))

    raw = result.stdout.strip()
    # Strip null bytes and BOM that trip up json.loads
    raw = raw.replace("\x00", "").replace("﻿", "").strip()
    if not raw:
        detail = (result.stderr or "").strip()[:300]
        raise RuntimeError("claude CLI returned empty output" + (f" — stderr: {detail}" if detail else ""))

    return shared.parse_extraction_output(raw)


def hook_token_path() -> Path:
    return Path(
        os.environ.get("LOGSEQ_CLAUDE_TOKEN_FILE", str(shared.MEMORY_HOME / "claude_oauth_token"))
    ).expanduser()


def _hook_token() -> str | None:
    """Return the long-lived OAuth token for `claude -p`, or None to use the login."""
    try:
        token = hook_token_path().read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return token or None


def _cli_error_text(stdout: str | None) -> str:
    """The human-readable part of a failed `claude -p --output-format json` run.

    The CLI reports failures as a JSON result object whose message sits in
    "result" (or "error"/"message"); fall back to the raw text.
    """
    text = (stdout or "").strip()
    try:
        data = json.loads(text)
    except ValueError:
        return text[:500]
    if isinstance(data, dict):
        for key in ("result", "error", "message"):
            value = data.get(key)
            if value:
                return str(value)[:500]
    return text[:500]


# ── Helpers ───────────────────────────────────────────────────────────────────

def logseq_date() -> str:
    """Return today as a Logseq journal link: [[yyyy/MM/dd]]"""
    return shared.logseq_date(date.today())


# ── Logseq page writers ────────────────────────────────────────────────────────

def _page_content(type_: str, title: str, summary: str, detail: str, tags: list,
                  project: str, session_title: str, models: list[str] | None = None,
                  creator: str = "claude") -> str:
    return shared.page_content(
        type_,
        title,
        summary,
        detail,
        tags,
        project,
        session_title,
        models,
        creator=creator,
        today=date.today(),
    )


def _index_extract_text(path: Path) -> str:
    """Extract title + summary for embedding; same rule as logseq_memory_index.extract_text (a separate copy, keep both in sync)."""
    return shared.index_extract_text(path)


def _update_vault_index(new_paths: list[Path]) -> None:
    """Incrementally append newly written insight pages to the semantic index.
    No-op if the index hasn't been built yet or if sentence-transformers is absent."""
    shared.update_vault_index(new_paths, INDEX_PATH)


def write_pages(insights: dict, project_name: str, session_id: str, session_slug: str, session_title: str,
                models: list[str] | None = None, creator: str = "claude",
                transcript: str | None = None) -> list[str]:
    """Write one page per insight. Returns list of [[namespace/links]]."""
    return shared.write_pages(
        insights,
        project_name,
        session_id,
        session_slug,
        session_title,
        models,
        pages_dir=LOGSEQ_PAGES_DIR,
        update_index_fn=_update_vault_index,
        creator=creator,
        today=date.today(),
        index_path=INDEX_PATH,
        transcript=transcript,
    )


_DAYFLOW_KEYWORDS = shared.DAYFLOW_KEYWORDS


def _is_dayflow_session(conversation_title: str, session_summary: str) -> bool:
    """Return True if this session looks like a Dayflow screen-recording analysis."""
    return shared.is_dayflow_session(conversation_title, session_summary)


def write_session(insights: dict, project_name: str,
                  session_id: str, session_slug: str, written_links: list[str],
                  conversation_title: str = "", models: list[str] | None = None,
                  creator: str = "claude") -> None:
    shared.write_session(
        insights,
        project_name,
        session_id,
        session_slug,
        written_links,
        conversation_title,
        models,
        pages_dir=LOGSEQ_PAGES_DIR,
        creator=creator,
        today=date.today(),
    )


def write_digest() -> None:
    """Regenerate a plain-text digest of all insights so Claude can read it at session start."""
    shared.write_digest(LOGSEQ_PAGES_DIR, date.today())


def update_index() -> None:
    """Keep the index fresh by updating its updated:: date. Sessions and
    insights are discovered automatically via Logseq queries — no manual
    listing needed."""
    shared.update_index(LOGSEQ_PAGES_DIR, date.today())


# ── Main ───────────────────────────────────────────────────────────────────────

def main() -> None:
    # Break recursion: the claude -p subprocess we spawn also fires the Stop hook.
    # When that happens, LOGSEQ_EXTRACTOR_RUNNING is set in its environment — exit immediately.
    if os.environ.get("LOGSEQ_EXTRACTOR_RUNNING"):
        sys.exit(0)
    try:
        _run()
    except SystemExit:
        raise
    except BaseException as exc:  # hook stderr is discarded: record it, then fail
        import traceback

        where = traceback.extract_tb(exc.__traceback__)[-1]
        shared.log_run("claude", "error",
                       f"{type(exc).__name__}: {exc} (at {Path(where.filename).name}:{where.lineno})")
        raise


def _run() -> None:
    if sys.argv[1:2] == ["--worker"]:
        payload = json.loads(sys.argv[2])
    else:
        payload = json.loads(sys.stdin.read() or "{}")
    session_id = payload.get("session_id")
    if not session_id:
        raise ValueError("missing Claude session_id")
    if sys.argv[1:2] == ["--detach"]:
        # SessionEnd has a short shutdown budget. Pass only lookup metadata,
        # never transcript contents, tool inputs or the assistant response.
        metadata = {k: payload[k] for k in (
            "session_id", "cwd", "project_dir", "transcript_path", "hook_event_name"
        ) if k in payload}
        options = ({"creationflags": subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP}
                   if os.name == "nt" else {"start_new_session": True})
        subprocess.Popen(
            [sys.executable, str(Path(__file__).resolve()), "--worker", json.dumps(metadata)],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            close_fds=True, **options,
        )
        return

    # Read the file only after acquiring the lock: even out-of-order workers
    # see the newest snapshot. No vault lock is held during the model call.
    lock = shared.extraction_state_path().with_suffix(".worker.lock")
    with shared.vault_lock(lock):
        project_dir = payload.get("cwd") or payload.get("project_dir") or os.getcwd()
        raw = find_transcript(payload.get("transcript_path"), project_dir, session_id)
        if not raw.strip():
            if payload.get("transcript_path") and not Path(payload["transcript_path"]).exists():
                if shared.checkpoint_offset(session_id) > 0:
                    shared.log_run("claude", "warning",
                                   f"session={session_id[:8]} transcript missing after checkpoint; "
                                   "final changes may be unsaved")
                    return
                raise FileNotFoundError(f"missing transcript for session {session_id[:8]} without checkpoint")
            return
        flush = payload.get("hook_event_name") == "SessionEnd"
        text = shared.pending_transcript(
            session_id, raw, shared.FLUSH_MIN_CHARS if flush else None, parse=parse_transcript,
        )
        if text is None:
            sys.exit(0)
        _extract_and_write(session_id, project_dir, text, extract_conversation_title(raw),
                           extract_models(raw), len(raw))


def _extract_and_write(
    session_id: str,
    project_dir: str,
    transcript_text: str,
    conversation_title: str,
    models: list[str],
    offset: int,
) -> None:
    try:
        try:
            insights = call_claude(transcript_text)
        except subprocess.TimeoutExpired:
            shared.log_run("claude", "retry", f"session={session_id[:8]} timeout")
            insights = call_claude(transcript_text)
    except Exception as e:
        print(f"[logseq-memory] extraction failed: {e}", file=sys.stderr)
        shared.log_run("claude", "failed", f"session={session_id[:8]} {e}")
        sys.exit(1)

    project_name = Path(project_dir).name or "unknown"
    today = date.today().isoformat()
    session_short = (session_id or "unknown")[:8]
    session_slug = f"{today}-{session_short}"
    session_title = f"Session {today} {session_short} — {project_name}"

    with shared.vault_lock():
        # Follow-up messages may run from a different working directory.
        # Link new insights to the title already on disk for this session.
        page = (shared.memory_root(LOGSEQ_PAGES_DIR) / "sessions"
                / today.replace("-", "_") / f"{session_slug}.md")
        if page.exists():
            session_title = shared.page_title(page)
        written_links = write_pages(
            insights,
            project_name,
            session_short,
            session_slug,
            session_title,
            models,
            transcript=transcript_text,
        )
        write_session(
            insights,
            project_name,
            session_short,
            session_slug,
            written_links,
            conversation_title,
            models,
        )
        update_index()
        write_digest()
        shared.commit_transcript(session_id, offset)

    print(
        f"[logseq-memory] {len(written_links)} insight(s) → {shared.memory_root(LOGSEQ_PAGES_DIR)}/",
        file=sys.stderr,
    )
    shared.log_run("claude", "ok", f"session={session_short} project={project_name} insights={len(written_links)}")


if __name__ == "__main__":
    main()
