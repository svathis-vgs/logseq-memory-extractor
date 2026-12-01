#!/usr/bin/env python3
"""SessionStart hook: inject a short "hot" note so every session starts oriented.

The digest is long and only read if the agent remembers to; this hook puts a
few lines in front of the agent every time, with no LLM and no index:

  - Focus: the hand-written memory/hot.md, when it exists (current focus, open
    questions). Optional; nothing writes it but you.
  - Recent sessions: the newest session pages, one line each.
  - Latest decisions: the newest active (not superseded) decisions.

Built at session start from the pages themselves, so it always reflects writes
from Claude, Codex and the MCP server alike. Prints plain text, which Claude
Code and Codex both add to the session context. Never fails the session.
"""

import json
import os
import re
import sys
from pathlib import Path

import logseq_memory_shared as shared

RECENT_SESSIONS = 5
LATEST_DECISIONS = 3
DECISION_CANDIDATES = 30  # newest files by mtime, scanned for active ones
FOCUS_MAX_LINES = 12
LINE_CHARS = 180
HOT_FILENAME = "hot.md"

_SESSION_ID_RE = re.compile(r"^Session \S+ (\S+)")


def _properties(text: str) -> dict[str, str]:
    props: dict[str, str] = {}
    for line in text.splitlines():
        if not line.strip():
            break
        if "::" in line and not line.startswith("-"):
            key, _, value = line.partition("::")
            props[key.strip()] = value.strip()
    return props


def _summary(text: str) -> str:
    lines = iter(text.splitlines())
    for line in lines:
        if line.strip() == "- ## Summary":
            for rest in lines:
                stripped = rest.strip()
                if stripped.startswith("- ##"):
                    return ""
                if stripped.startswith("- "):
                    return stripped[2:].strip()
    return ""


def _first_sentence(text: str) -> str:
    match = re.match(r"(.+?[.!?])(\s|$)", text)
    return _clip(match.group(1) if match else text)


def _clip(text: str, limit: int = LINE_CHARS) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _date(props: dict[str, str]) -> str:
    return props.get("date", "").strip("[]").replace("/", "-")


def _read(path: Path) -> str:
    try:
        return path.read_text(errors="replace", encoding="utf-8")
    except OSError:
        return ""


def recent_sessions(root: Path, limit: int = RECENT_SESSIONS) -> list[str]:
    """One line per session, newest first; a session that spans several days
    has a page per day, and only its newest one is listed."""
    sessions = root / "sessions"
    if not sessions.is_dir():
        return []
    day_dirs = sorted((d for d in sessions.iterdir() if d.is_dir()), reverse=True)
    lines: list[str] = []
    seen: set[str] = set()
    for day in day_dirs:
        for path in sorted(day.glob("*.md"), key=lambda p: p.stat().st_mtime, reverse=True):
            text = _read(path)
            props = _properties(text)
            title = props.get("title", path.stem)
            match = _SESSION_ID_RE.match(title)
            session_id = match.group(1) if match else path.stem
            if session_id in seen:
                continue
            seen.add(session_id)
            project = props.get("project", "").strip("[]") or "?"
            summary = _first_sentence(_summary(text)) or props.get("description", "")
            lines.append(f"- {_date(props) or day.name} [{project}] {_clip(summary)}")
            if len(lines) >= limit:
                return lines
    return lines


def latest_decisions(root: Path, limit: int = LATEST_DECISIONS) -> list[str]:
    decisions = root / "decisions"
    if not decisions.is_dir():
        return []
    paths = sorted(decisions.glob("*.md"), key=lambda p: p.stat().st_mtime, reverse=True)
    found: list[tuple[str, str]] = []
    for path in paths[:DECISION_CANDIDATES]:
        text = _read(path)
        if shared.page_status(text) == "superseded":
            continue
        props = _properties(text)
        title = props.get("title", path.stem).removeprefix("Decision: ")
        found.append((_date(props), f"{title}: {_first_sentence(_summary(text))}"))
    found.sort(key=lambda item: item[0], reverse=True)
    return [f"- {day} {_clip(line)}" for day, line in found[:limit]]


def focus(root: Path) -> list[str]:
    path = root / HOT_FILENAME
    if not path.is_file():
        return []
    lines = [line.rstrip() for line in _read(path).splitlines() if line.strip()]
    lines = [line for line in lines if "::" not in line or line.lstrip().startswith("-")]
    return [_clip(line, 240) for line in lines[:FOCUS_MAX_LINES]]


def build_hot_note(pages_dir: Path) -> str:
    root = shared.memory_root(pages_dir)
    sections = [
        ("Focus (memory/hot.md)", focus(root)),
        ("Recent sessions", recent_sessions(root)),
        ("Latest active decisions", latest_decisions(root)),
    ]
    body = [f"### {name}\n" + "\n".join(lines) for name, lines in sections if lines]
    if not body:
        return ""
    return "\n\n".join([
        "## Vault hot note (session start)",
        *body,
        f"Full recent context: {(root / 'digest.md').as_posix()}",
    ]) + "\n"


def main() -> int:
    if os.environ.get("LOGSEQ_EXTRACTOR_RUNNING"):
        return 0  # the extractor's own claude -p subprocess
    try:
        json.loads(sys.stdin.read() or "{}")  # drain the payload; contents unused
    except (ValueError, OSError):
        pass
    try:
        note = build_hot_note(shared.DEFAULT_PAGES_DIR)
    except Exception:
        return 0  # never block a session start
    if note:
        sys.stdout.write(note)
    return 0


if __name__ == "__main__":
    sys.exit(main())
