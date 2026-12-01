#!/usr/bin/env python3
"""
Logseq vault MCP server — on-demand semantic search and write access.

Exposes six tools:
  search_vault   — semantic similarity search over vault_index.npz
  read_page      — read the full content of a vault page by path
  write_insight  — create a new Logseq insight page mid-session
  list_recent    — list recently modified vault pages by category
  lint_vault     — scan vault for Logseq format violations
  write_codex_insight — write a Codex insight through the shared page contract

The server loads the embedding model once and refreshes a changed index on search.
Set TRANSFORMERS_OFFLINE=1 and HF_DATASETS_OFFLINE=1 in the MCP server
env config to avoid HuggingFace network calls when the model is cached.

Requirements:
    pip install mcp sentence-transformers numpy

Register with each MCP client (Claude Code / Desktop mcpServers, Codex config.toml):
    {
      "mcpServers": {
        "logseq-vault": {
          "command": "python3",
          "args": ["/path/to/logseq_memory_mcp.py"],
          "env": {
            "TRANSFORMERS_OFFLINE": "1",
            "HF_DATASETS_OFFLINE": "1"
          }
        }
      }
    }
"""

import asyncio
import re
import subprocess
import sys
from zipfile import BadZipFile
from datetime import date, datetime
from pathlib import Path

import logseq_memory_shared as shared  # also switches HF offline when the model is cached
import logseq_memory_lint as structure_lint
import logseq_memory_review as review


def _notify(title: str, message: str) -> None:
    """macOS banner for vault activity; a no-op elsewhere and never fatal."""
    if sys.platform != "darwin":
        return
    try:
        _osascript_notify(title, message)
    except OSError:
        pass


def _osascript_notify(title: str, message: str) -> None:
    subprocess.run(
        ["osascript", "-e",
         f'display notification "{message}" with title "{title}"'],
        capture_output=True,
    )

LOGSEQ_PAGES_DIR = shared.DEFAULT_PAGES_DIR
INDEX_PATH = shared.DEFAULT_INDEX_PATH
MODEL_NAME = "all-MiniLM-L6-v2"
MIN_SCORE = 0.38
MAX_FILE_CHARS = 1500
CATEGORIES = {"patterns", "mistakes", "decisions", "context"}
STALENESS_DAYS = {"fresh": 7, "aging": 14, "stale": 30}
# Equal to the Stop hook's own per-category extraction cap (5) — past this,
# a single session's manual write_insight calls have out-produced what a full
# end-of-session batch extraction would ever generate for one category, and
# each further granular file crowds the digest's recency slots for that
# category. Force a consolidation pause instead of silently piling on.
BURST_THRESHOLD = 5

_TYPE_LABEL = {
    "patterns":  "Pattern",
    "mistakes":  "Mistake",
    "decisions": "Decision",
    "context":   "Context",
}
_TYPE_PREFIX = {
    "patterns":  "pattern-",
    "mistakes":  "mistake-",
    "decisions": "decision-",
    "context":   "context-",
}

# ---------------------------------------------------------------------------
# Model loaded once; index refreshed on file changes
# ---------------------------------------------------------------------------

_model = None
_embeddings = None
_paths = None
_index_signature = None


def _index_version():
    stat = INDEX_PATH.stat()
    # Include identity for atomic replacement even if size/mtime are preserved.
    return (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)


def _ensure_loaded() -> bool:
    global _model, _embeddings, _paths, _index_signature
    try:
        signature = _index_version()
    except OSError:
        return False
    if _embeddings is not None and signature == _index_signature:
        return True
    try:
        import numpy as np
        from sentence_transformers import SentenceTransformer
    except ImportError:
        return False
    try:
        # Rebuilds and incremental writers use this same lock. Read both arrays
        # from one completed version, never from a partially rewritten archive.
        with shared.vault_lock():
            signature = _index_version()
            with np.load(INDEX_PATH, allow_pickle=True) as data:
                embeddings = data["embeddings"]
                paths = data["paths"]
            if embeddings.ndim != 2 or paths.ndim != 1 or len(embeddings) != len(paths):
                raise ValueError("Index embeddings and paths have incompatible shapes")
    except (OSError, ValueError, KeyError, EOFError, BadZipFile) as exc:
        # Do not serve stale results or mark this version loaded. Retry on the
        # next search, including after an interrupted writer has repaired it.
        print(f"[logseq-memory] index reload unavailable: {exc}", file=sys.stderr)
        return False
    if _model is None:
        _model = SentenceTransformer(MODEL_NAME)
    _embeddings, _paths, _index_signature = embeddings, paths, signature
    return True


# ---------------------------------------------------------------------------
# Tool implementations
# ---------------------------------------------------------------------------

def _staleness_label(path: Path) -> str:
    """Age label from last-updated::, falling back to date::.

    Pages write date:: on the line before last-updated::, so the properties
    are looked up by name rather than taking whichever date comes first.
    """
    properties: dict[str, datetime] = {}
    for line in path.read_text(errors="replace", encoding="utf-8").splitlines()[:8]:
        for key in ("last-updated", "date"):
            if line.startswith(f"{key}::"):
                date_str = line.split("::", 1)[1].strip().strip("[]")
                try:
                    properties[key] = datetime.strptime(date_str, "%Y/%m/%d")
                except ValueError:
                    pass
    updated = properties.get("last-updated") or properties.get("date")
    if updated is None:
        return "unknown"
    age = (datetime.now() - updated).days
    if age <= STALENESS_DAYS["fresh"]:
        return "fresh"
    elif age <= STALENESS_DAYS["aging"]:
        return "aging"
    elif age <= STALENESS_DAYS["stale"]:
        return "stale"
    return f"abandoned ({age}d)"


def _search(query: str, top_k: int, category: str | None) -> list[dict]:
    import numpy as np
    if not _ensure_loaded():
        return []
    q = _model.encode([query], normalize_embeddings=True)[0].astype("float32")
    scores = _embeddings @ q
    results = []
    for idx in scores.argsort()[::-1]:
        score = float(scores[idx])
        if score < MIN_SCORE:
            break
        path = Path(str(_paths[idx]))
        if category and path.parent.name != category:
            continue
        if path.exists():
            results.append({
                "path": str(path),
                "score": round(score, 3),
                "staleness": _staleness_label(path),
                "content": path.read_text(errors="replace", encoding="utf-8")[:MAX_FILE_CHARS],
            })
        if len(results) >= top_k:
            break
    return results


# Pages written by this server process without an explicit session, per
# category; drives the burst guard for session-less write_insight calls.
_MANUAL_WRITES: dict[str, list[Path]] = {}


def _read_page(path_str: str) -> str:
    """Read a page inside the Logseq graph (pages/, journals/, ...) only."""
    vault_root = LOGSEQ_PAGES_DIR.parent.resolve()
    p = Path(path_str).expanduser().resolve()
    if not p.is_relative_to(vault_root):
        return f"Refused — read_page only reads files under {vault_root}"
    if not p.is_file():
        return f"File not found: {path_str}"
    return p.read_text(errors="replace", encoding="utf-8")


def _make_slug(title: str) -> str:
    slug = title.lower()
    slug = re.sub(r"[^a-z0-9\s-]", "", slug)
    slug = re.sub(r"\s+", "-", slug.strip())
    return re.sub(r"-+", "-", slug)[:60]


def _format_detail(detail: str) -> str:
    """Convert detail text to Logseq outline block format.

    First line → '  - {line}' (depth-1 block under ## Detail)
    Subsequent lines → '    - {line}' (depth-2 child block)
    Leading '- ' stripped from each line before adding the block prefix.
    """
    lines = [l.strip() for l in detail.strip().splitlines() if l.strip()]
    if not lines:
        return "  - (no detail)"
    result = []
    for i, line in enumerate(lines):
        text = line[2:].strip() if line.startswith("- ") else line
        prefix = "  - " if i == 0 else "    - "
        result.append(f"{prefix}{text}")
    return "\n".join(result)


def _sanitize(text: str) -> str:
    """Sanitize text for Logseq round-trip safety.

    Delegates to the shared implementation so the interactive write_insight
    path and the Stop hook's page_content() path can't drift apart again —
    this used to be a local copy with a `#(\\d)` (single-digit) regex bug.
    """
    return shared.sanitize(text)


def _strip_backtick_spans(line: str) -> str:
    """Remove backtick-wrapped spans so lint doesn't flag escaped content."""
    return re.sub(r'`[^`]+`', '', line)


def _check_line(line: str, lineno: int, is_property_zone: bool) -> list[str]:
    """Check a single line for Logseq format violations."""
    issues = []
    stripped = _strip_backtick_spans(line)
    if re.search(r'#\d', stripped) and not line.startswith("tags::"):
        issues.append(f"line {lineno}: bare #digit (creates phantom tag page)")
    if "{{" in stripped and not line.strip().startswith("```"):
        issues.append(f"line {lineno}: unescaped {{{{ macro")
    if is_property_zone and re.match(r'^(title|type|date|tags|project|session|last-updated|status):(?!:)', line):
        issues.append(f"line {lineno}: single-colon property (should be ::)")
    return issues


def _verify_page(filepath: Path) -> list[str]:
    """Post-write verification — check a single file for format violations."""
    issues = []
    text = filepath.read_text(errors="replace", encoding="utf-8")
    lines = text.splitlines()

    backtick_count = text.count("`")
    if backtick_count % 2 != 0:
        issues.append("odd backtick count (unclosed inline code)")

    for i, line in enumerate(lines, 1):
        issues.extend(_check_line(line, i, is_property_zone=(i <= 8)))

    return issues


def _lint_vault(category: str | None, limit: int) -> list[dict]:
    """Scan vault files for Logseq format violations."""
    dirs = (
        [shared.memory_root(LOGSEQ_PAGES_DIR) / category] if category
        else [shared.memory_root(LOGSEQ_PAGES_DIR) / c for c in CATEGORIES]
    )
    if category and category not in CATEGORIES:
        return [{"error": f"Unknown category '{category}'"}]

    findings: list[dict] = []
    scanned = 0
    for d in dirs:
        if not d.exists():
            continue
        for p in sorted(d.glob("*.md")):
            scanned += 1
            text = p.read_text(errors="replace", encoding="utf-8")
            lines = text.splitlines()
            issues = []

            backtick_count = text.count("`")
            if backtick_count % 2 != 0:
                issues.append("odd backtick count (unclosed inline code)")

            has_title = False
            has_type = False
            has_date = False
            for i, line in enumerate(lines, 1):
                if line.startswith("title::"):
                    has_title = True
                if line.startswith("type::"):
                    has_type = True
                if line.startswith("date::"):
                    has_date = True
                issues.extend(_check_line(line, i, is_property_zone=(i <= 8)))

            if not has_title:
                issues.append("missing title:: property")
            if not has_type:
                issues.append("missing type:: property")
            if not has_date:
                issues.append("missing date:: property")

            if issues:
                findings.append({
                    "path": str(p),
                    "name": p.name,
                    "issues": issues,
                })
            # No early break on `limit` — that used to stop the scan itself,
            # not just the reported list, so a low limit silently left most
            # of the vault unchecked while `scanned` looked like a full count.
            # Always scan everything in scope; only the returned list is capped.

    return [{
        "scanned": scanned,
        "findings_count": len(findings),
        "findings": findings[:limit],
        "truncated": len(findings) > limit,
    }]


def _write_insight_unlocked(
    insight_type: str,
    title: str,
    summary: str,
    detail: str,
    model: str,
    tags: list[str] | None = None,
    project: str | None = None,
    session: str | None = None,
    force: bool = False,
    evidence: str | None = None,
    source: str = "",
    supersedes: list[str] | None = None,
) -> str:
    if insight_type not in CATEGORIES:
        return f"Invalid type '{insight_type}'. Must be one of: {', '.join(sorted(CATEGORIES))}"
    if evidence is not None and evidence not in shared.EVIDENCE_LEVELS:
        return f"Invalid evidence '{evidence}'. Must be one of: {', '.join(shared.EVIDENCE_LEVELS)}"

    # Resolve superseded pages up front so a typo fails before anything is written.
    old_pages: list[Path] = []
    for ref in supersedes or []:
        found = _resolve_page(ref)
        if found is None:
            return f"Not written — supersedes target not found: {ref}"
        old_pages.append(found)

    prefix = _TYPE_PREFIX[insight_type]
    slug = _make_slug(title)
    subdir = shared.memory_root(LOGSEQ_PAGES_DIR) / insight_type
    subdir.mkdir(parents=True, exist_ok=True)
    session_str = session or f"Session {datetime.now().strftime('%Y-%m-%d')} — manual"
    # Every session-less write on a given day shares the "manual" marker, so
    # counting pages by marker would pool unrelated sessions. Count this server
    # process's own writes instead (one process per client session).
    session_files = (
        shared.find_session_entries(subdir, session_str)
        if session
        else list(_MANUAL_WRITES.get(insight_type, []))
    )

    # Near-match dedup: exact slug, or the same first three slug words.
    # A superseding page naturally resembles the page it replaces, so the
    # dedup checks must not fold it into (or skip it because of) that page.
    existing = shared.find_slug_duplicate(subdir, prefix, slug)
    if existing is not None and existing not in old_pages:
        return f"Skipped — similar page already exists: {existing.name}"
    if existing is not None and existing == subdir / f"{prefix}{slug}.md":
        return (
            f"Not written — new title has the same file name as the page it "
            f"supersedes ({existing.name}); choose a different title."
        )

    # Same meaning, different wording: fold into the existing page instead of
    # adding a near-duplicate file. force=true writes a separate page anyway.
    type_label = _TYPE_LABEL[insight_type]
    if not force and not old_pages:
        match = shared.SemanticIndex(INDEX_PATH).find(
            subdir, shared.embedding_text(f"{type_label}: {title}", summary)
        )
        if match is not None:
            shared.append_update(match, summary, detail, session_str)
            return (
                f"Appended as update to similar page: {match}\n"
                "If this is a genuinely different insight, call again with force=true."
            )

    # Burst guard: this session has already written BURST_THRESHOLD+ separate
    # entries to this category. Adding another narrow one silently would just
    # crowd the digest with one session's play-by-play — push back and ask for
    # a consolidated entry instead, unless the caller explicitly forces it.
    if not force:
        if len(session_files) >= BURST_THRESHOLD:
            listing = "\n".join(f"  - {p.name}" for p in session_files)
            return (
                f"Held — this session already has {len(session_files)} {insight_type} "
                f"entries (session: {session_str}):\n{listing}\n\n"
                "Consider folding these into one consolidated entry that captures the "
                "investigation arc (root cause → options tried → final decision), "
                "rather than adding another narrow one — narrow entries pile up and "
                "crowd the digest's recent-entries slot for this category. "
                "If this is a genuinely unrelated decision, call again with force=true."
            )

    filepath = subdir / f"{prefix}{slug}.md"
    today = datetime.now().strftime("%Y/%m/%d")
    tags_str = ", ".join(f"[[{t}]]" for t in (tags or []))
    project_str = project or "VGS"

    title_safe = _sanitize(title)
    summary_safe = _sanitize(summary.strip())
    detail_safe = _sanitize(detail)

    content = (
        f"title:: {type_label}: {title_safe}\n"
        f"type:: [[{type_label.lower()}]]\n"
        f"date:: [[{today}]]\n"
        f"last-updated:: [[{today}]]\n"
        f"project:: [[{project_str}]]\n"
        f"session:: [[{session_str}]]\n"
        f"creator:: {shared.logseq_link('claude')}\n"
        f"model:: {shared.logseq_links([_sanitize(model)])}\n"
        f"tags:: {tags_str}\n"
        + "".join(
            f"{line}\n"
            for line in shared.provenance_properties(
                evidence, source, [shared.page_title(p) for p in old_pages]
            )
        )
        + f"\n"
        f"- ## Summary\n"
        f"  - {summary_safe}\n"
        f"\n"
        f"- ## Detail\n"
        f"{_format_detail(detail_safe)}\n"
    )
    filepath.write_text(content, encoding="utf-8", newline="\n")
    new_title = f"{type_label}: {title_safe}"
    for old in old_pages:
        shared.mark_superseded(old, new_title)
    shared.update_vault_index([filepath], INDEX_PATH)
    if not session:
        _MANUAL_WRITES.setdefault(insight_type, []).append(filepath)

    note = "".join(f"\nMarked superseded: {p}" for p in old_pages)
    verify_issues = _verify_page(filepath)
    try:
        structure = structure_lint.page_findings_for(filepath, LOGSEQ_PAGES_DIR)
    except Exception:  # lint must never fail a write that already succeeded
        structure = []
    if structure:
        note += "\n⚠️ Structure: " + "; ".join(f"[{f.check}] {f.message}" for f in structure)
    if verify_issues:
        return f"Written: {filepath}{note}\n⚠️ Post-write issues: {'; '.join(verify_issues)}"
    return f"Written: {filepath}{note}"


def _resolve_page(ref: str) -> Path | None:
    """Find a vault insight page by path, file name (with or without .md), or title."""
    ref = ref.strip().strip("[]").strip()
    root = shared.memory_root(LOGSEQ_PAGES_DIR)
    p = Path(ref).expanduser()
    if p.is_absolute():
        try:
            p.resolve().relative_to(root.resolve())
        except ValueError:
            return None
        return p if p.is_file() else None
    name = ref if ref.endswith(".md") else f"{ref}.md"
    for category in CATEGORIES:
        candidate = root / category / name
        if candidate.is_file():
            return candidate
    for category in CATEGORIES:
        candidate = root / category / f"{_TYPE_PREFIX[category]}{_make_slug(ref.split(':', 1)[-1])}.md"
        if candidate.is_file() and shared.page_title(candidate) == ref:
            return candidate
    return None


def _write_insight(
    insight_type: str,
    title: str,
    summary: str,
    detail: str,
    model: str,
    tags: list[str] | None = None,
    project: str | None = None,
    session: str | None = None,
    force: bool = False,
    evidence: str | None = None,
    source: str = "",
    supersedes: list[str] | None = None,
) -> str:
    """Preserve the existing Claude MCP writer while serializing vault writes."""
    with shared.vault_lock():
        return _write_insight_unlocked(
            insight_type,
            title,
            summary,
            detail,
            model,
            tags,
            project,
            session,
            force,
            evidence,
            source,
            supersedes,
        )


def _write_codex_insight(
    insight_type: str,
    title: str,
    summary: str,
    detail: str,
    session: str,
    models: list[str],
    tags: list[str] | None = None,
    project: str | None = None,
    evidence: str | None = None,
    source: str = "",
) -> str:
    """Write one Codex insight through Claude's automatic page contract."""
    if evidence is not None and evidence not in shared.EVIDENCE_LEVELS:
        return f"Invalid evidence '{evidence}'. Must be one of: {', '.join(shared.EVIDENCE_LEVELS)}"
    if insight_type not in CATEGORIES:
        return (
            f"Invalid type '{insight_type}'. Must be one of: "
            f"{', '.join(sorted(CATEGORIES))}"
        )
    ordered_models: list[str] = []
    for raw in models:
        value = str(raw).strip()
        if value and value not in ordered_models:
            ordered_models.append(value)
    if not ordered_models:
        return "Codex writes require at least one originating task model"
    if not session.startswith("Session "):
        return "Codex writes require a canonical Session title"

    item_slug = _make_slug(title)
    candidate = {
        "slug": item_slug,
        "summary": summary,
        "detail": detail,
        "tags": tags or [],
        "evidence": evidence,
        "source": source,
    }
    category = insight_type.rstrip("s")
    subdir = shared.memory_root(LOGSEQ_PAGES_DIR) / insight_type
    expected = subdir / f"{category}-{item_slug}.md"
    current = date.today()

    with shared.vault_lock():
        before = set(subdir.glob("*.md")) if subdir.exists() else set()
        report: list = []
        shared.write_pages(
            {insight_type: [candidate]},
            project or "VGS",
            "manual",
            "manual",
            session,
            ordered_models,
            pages_dir=LOGSEQ_PAGES_DIR,
            update_index_fn=lambda paths: shared.update_vault_index(
                paths, INDEX_PATH
            ),
            creator="codex",
            today=current,
            index_path=INDEX_PATH,
            report=report,
        )
        appended = [path for action, path in report if action == "appended"]
        if appended:
            return f"Appended as update to similar page: {appended[0]}"
        after = set(subdir.glob("*.md")) if subdir.exists() else set()
        new_paths = after - before
        if new_paths:
            shared.update_index(LOGSEQ_PAGES_DIR, current)
            shared.write_digest(LOGSEQ_PAGES_DIR, current)
            written = expected if expected in new_paths else sorted(new_paths)[0]
            return f"Written: {written}"

        duplicate = shared.find_slug_duplicate(subdir, f"{category}-", item_slug)
        return (
            f"Skipped — similar page already exists: {duplicate.name}"
            if duplicate
            else "Skipped — no page written"
        )


def _list_recent(category: str | None, limit: int) -> list[dict]:
    dirs = (
        [shared.memory_root(LOGSEQ_PAGES_DIR) / category] if category
        else [shared.memory_root(LOGSEQ_PAGES_DIR) / c for c in CATEGORIES]
    )
    if category and category not in CATEGORIES:
        return [{"error": f"Unknown category '{category}'"}]

    files = []
    for d in dirs:
        if d.exists():
            files.extend(d.glob("*.md"))
    files.sort(key=lambda p: p.stat().st_mtime, reverse=True)

    results = []
    for p in files[:limit]:
        mtime = datetime.fromtimestamp(p.stat().st_mtime).strftime("%Y-%m-%d %H:%M")
        title = p.stem
        try:
            for line in p.read_text(errors="replace", encoding="utf-8").splitlines()[:5]:
                if line.startswith("title::"):
                    title = line.split("::", 1)[1].strip()
                    break
        except OSError:
            pass
        results.append({"path": str(p), "title": title, "modified": mtime})
    return results


# ---------------------------------------------------------------------------
# MCP server
# ---------------------------------------------------------------------------

async def serve() -> None:
    from mcp.server import Server
    from mcp.server.stdio import stdio_server
    import mcp.types as types

    server = Server("logseq-vault")

    @server.list_tools()
    async def list_tools() -> list[types.Tool]:
        return [
            types.Tool(
                name="search_vault",
                description=(
                    "Semantic similarity search over the Logseq vault. Returns the most "
                    "relevant insight pages (patterns, mistakes, decisions, context). "
                    "Use mid-conversation when the topic shifts or you need a targeted query."
                ),
                inputSchema={
                    "type": "object",
                    "properties": {
                        "query": {
                            "type": "string",
                            "description": "Search query — be specific for better results",
                        },
                        "top_k": {
                            "type": "integer",
                            "default": 5,
                            "description": "Maximum number of results to return",
                        },
                        "category": {
                            "type": "string",
                            "enum": ["patterns", "mistakes", "decisions", "context"],
                            "description": "Restrict search to a single category (optional)",
                        },
                    },
                    "required": ["query"],
                },
            ),
            types.Tool(
                name="read_page",
                description="Read the full content of a vault page by its file path.",
                inputSchema={
                    "type": "object",
                    "properties": {
                        "path": {
                            "type": "string",
                            "description": "Absolute path to the .md file (from a search_vault result)",
                        },
                    },
                    "required": ["path"],
                },
            ),
            types.Tool(
                name="write_insight",
                description=(
                    "Create a new Logseq insight page in the vault immediately, "
                    "without waiting for the session to end. Use this to capture "
                    "a non-obvious learning, fix, or decision as it happens."
                ),
                inputSchema={
                    "type": "object",
                    "properties": {
                        "type": {
                            "type": "string",
                            "enum": ["patterns", "mistakes", "decisions", "context"],
                            "description": "Insight category",
                        },
                        "title": {
                            "type": "string",
                            "description": "Short descriptive title — becomes the file slug",
                        },
                        "summary": {
                            "type": "string",
                            "description": "One-sentence summary of the insight",
                        },
                        "detail": {
                            "type": "string",
                            "description": (
                                "Full explanation. First line is the intro sentence; "
                                "each subsequent line becomes a child bullet in Logseq outline format. "
                                "Example: 'Context sentence.\\n- Step one\\n- Step two'"
                            ),
                        },
                        "tags": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "Logseq tags (optional)",
                        },
                        "project": {
                            "type": "string",
                            "description": "Project name (default: VGS)",
                        },
                        "model": {
                            "type": "string",
                            "description": (
                                "Exact model name/version of the calling session "
                                "(e.g. 'claude-opus-4-6'), so the page records what wrote it."
                            ),
                        },
                        "force": {
                            "type": "boolean",
                            "default": False,
                            "description": (
                                "Bypass the burst guard. Once this session has already "
                                "written 5+ entries to the same category, the tool holds "
                                "further writes and asks you to consolidate them into one "
                                "entry instead — pass force=true only when this really is "
                                "a distinct, unrelated insight."
                            ),
                        },
                        "evidence": {
                            "type": "string",
                            "enum": ["verified", "relayed", "inferred"],
                            "description": (
                                "How the claim was established. verified = checked a "
                                "primary source this session (command output, code, live "
                                "data); relayed = secondhand (Slack, Jira, Confluence, docs, "
                                "a person, a code comment) and not checked; inferred = "
                                "reasoning. When unsure, pick the weaker tier."
                            ),
                        },
                        "source": {
                            "type": "string",
                            "description": (
                                "The primary source in a few words: command, file:line, "
                                "URL, ticket key, or 'user statement'."
                            ),
                        },
                        "supersedes": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": (
                                "Vault pages this insight replaces (file name such as "
                                "'decision-foo.md', absolute path, or exact title). Each is "
                                "marked status:: superseded with superseded-by:: pointing "
                                "here, and is then down-ranked by retrieval and dropped from "
                                "the digest. Use when a decision is reversed or a fact "
                                "turns out wrong or stale; this bypasses the similarity "
                                "fold-in that would otherwise append to the old page."
                            ),
                        },
                    },
                    "required": ["type", "title", "summary", "detail", "model", "evidence"],
                },
            ),
            types.Tool(
                name="list_recent",
                description="List recently modified vault pages, optionally filtered by category.",
                inputSchema={
                    "type": "object",
                    "properties": {
                        "category": {
                            "type": "string",
                            "enum": ["patterns", "mistakes", "decisions", "context"],
                            "description": "Filter to a single category (optional)",
                        },
                        "limit": {
                            "type": "integer",
                            "default": 20,
                            "description": "Maximum number of pages to return",
                        },
                    },
                },
            ),
            types.Tool(
                name="lint_vault",
                description=(
                    "Scan vault files for Logseq format violations: odd backtick counts, "
                    "bare #digits (phantom tag pages), unescaped {{ macros, single-colon "
                    "properties, and missing required properties (title, type, date)."
                ),
                inputSchema={
                    "type": "object",
                    "properties": {
                        "category": {
                            "type": "string",
                            "enum": ["patterns", "mistakes", "decisions", "context"],
                            "description": "Restrict scan to a single category (optional)",
                        },
                        "limit": {
                            "type": "integer",
                            "default": 50,
                            "description": (
                                "Maximum number of files with issues to include in the "
                                "response. The scan itself always covers every file in "
                                "scope regardless of this value — only the returned list "
                                "is capped, so `scanned`/`findings_count` are always the "
                                "true totals, not truncated by a low limit."
                            ),
                        },
                    },
                },
            ),
            types.Tool(
                name="lint_structure",
                description=(
                    "Report-only structural check of vault content, no LLM: dangling "
                    "[[Pattern/Mistake/Decision/Context: ...]] links, pages missing or "
                    "misusing evidence::/status::, verified claims without source::, "
                    "superseded pages without superseded-by::, active decisions in one "
                    "project that are semantically close (candidates to supersede), and "
                    "active context pages not updated for max_age_days."
                ),
                inputSchema={
                    "type": "object",
                    "properties": {
                        "limit": {
                            "type": "integer",
                            "default": structure_lint.DEFAULT_LIMIT,
                            "description": "Maximum findings returned; counts always cover the whole vault.",
                        },
                        "max_age_days": {
                            "type": "integer",
                            "description": (
                                "Optional. Also report active context pages not updated "
                                "for this many days (off when omitted; 90 days flags ~1,600 pages)."
                            ),
                        },
                    },
                },
            ),
            types.Tool(
                name="vault_review",
                description=(
                    "Report-only periodic review of the vault, no LLM, changes nothing: "
                    "pages written and updated in the last `days`, their evidence tiers, "
                    "extraction runs and failures, structural lint findings, the oldest "
                    "stale context pages, and totals. Backs the vault-review skill."
                ),
                inputSchema={
                    "type": "object",
                    "properties": {
                        "days": {"type": "integer", "default": review.DEFAULT_DAYS,
                                 "description": "Window size in days, ending today."},
                        "stale_days": {"type": "integer", "default": review.DEFAULT_STALE_DAYS,
                                       "description": "Context pages not updated for longer count as stale."},
                        "limit": {"type": "integer", "default": review.DEFAULT_LIMIT,
                                  "description": "Maximum findings and stale pages listed; counts are always complete."},
                    },
                },
            ),
            types.Tool(
                name="write_codex_insight",
                description=(
                    "Create one Codex-authored insight using the automatic Claude "
                    "page schema and slug/semantic deduplication contract."
                ),
                inputSchema={
                    "type": "object",
                    "properties": {
                        "type": {
                            "type": "string",
                            "enum": [
                                "patterns",
                                "mistakes",
                                "decisions",
                                "context",
                            ],
                            "description": "Insight category",
                        },
                        "title": {
                            "type": "string",
                            "description": "Short descriptive title",
                        },
                        "summary": {
                            "type": "string",
                            "description": "One-sentence summary",
                        },
                        "detail": {
                            "type": "string",
                            "description": "Concrete reusable explanation",
                        },
                        "session": {
                            "type": "string",
                            "description": "Canonical Session title from resolve-session",
                        },
                        "models": {
                            "type": "array",
                            "items": {"type": "string"},
                            "minItems": 1,
                            "description": "Ordered original task model identifiers",
                        },
                        "tags": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "Logseq tags (optional)",
                        },
                        "project": {
                            "type": "string",
                            "description": "Project name (default: VGS)",
                        },
                        "evidence": {
                            "type": "string",
                            "enum": ["verified", "relayed", "inferred"],
                            "description": (
                                "verified = checked a primary source this session; "
                                "relayed = secondhand and unchecked; inferred = reasoning."
                            ),
                        },
                        "source": {
                            "type": "string",
                            "description": "Primary source: command, file:line, URL, ticket key.",
                        },
                    },
                    "required": [
                        "type",
                        "title",
                        "summary",
                        "detail",
                        "session",
                        "models",
                    ],
                },
            ),
        ]

    @server.call_tool()
    async def call_tool(name: str, arguments: dict) -> list[types.TextContent]:
        if name == "search_vault":
            results = _search(
                query=arguments["query"],
                top_k=int(arguments.get("top_k", 5)),
                category=arguments.get("category"),
            )
            if not results:
                _notify("🔍 Logseq Vault", "search_vault — no matches")
                text = "No matches above similarity threshold."
            else:
                _notify("🔍 Logseq Vault", f"search_vault — {len(results)} match(es)")
                parts = [
                    f"### {Path(r['path']).stem} ({int(r['score'] * 100)}%) [{r['staleness']}]\n"
                    f"**Path:** {r['path']}\n\n{r['content']}"
                    for r in results
                ]
                text = "\n\n---\n\n".join(parts)
            return [types.TextContent(type="text", text=text)]

        elif name == "read_page":
            return [types.TextContent(type="text", text=_read_page(arguments["path"]))]

        elif name == "write_insight":
            result = _write_insight(
                insight_type=arguments["type"],
                title=arguments["title"],
                summary=arguments["summary"],
                detail=arguments["detail"],
                model=arguments["model"],
                tags=arguments.get("tags"),
                project=arguments.get("project"),
                force=bool(arguments.get("force", False)),
                evidence=arguments.get("evidence"),
                source=arguments.get("source") or "",
                supersedes=arguments.get("supersedes"),
            )
            skipped = result.startswith("Skipped") or result.startswith("Held")
            icon = "⏭️" if skipped else "✍️"
            _notify(f"{icon} Logseq Vault", f"write_insight — {arguments['title'][:50]}")
            return [types.TextContent(type="text", text=result)]

        elif name == "write_codex_insight":
            result = _write_codex_insight(
                insight_type=arguments["type"],
                title=arguments["title"],
                summary=arguments["summary"],
                detail=arguments["detail"],
                session=arguments["session"],
                models=arguments["models"],
                tags=arguments.get("tags"),
                project=arguments.get("project"),
                evidence=arguments.get("evidence"),
                source=arguments.get("source") or "",
            )
            skipped = result.startswith("Skipped")
            icon = "⏭️" if skipped else "✍️"
            _notify(
                f"{icon} Logseq Vault",
                f"write_codex_insight — {arguments['title'][:50]}",
            )
            return [types.TextContent(type="text", text=result)]

        elif name == "list_recent":
            items = _list_recent(
                category=arguments.get("category"),
                limit=int(arguments.get("limit", 20)),
            )
            if not items or (len(items) == 1 and "error" in items[0]):
                text = items[0].get("error", "No pages found.") if items else "No pages found."
            else:
                lines = [
                    f"- {r['modified']}  {r['title']}\n  {r['path']}"
                    for r in items
                ]
                text = "\n".join(lines)
            return [types.TextContent(type="text", text=text)]

        elif name == "lint_vault":
            results = _lint_vault(
                category=arguments.get("category"),
                limit=int(arguments.get("limit", 50)),
            )
            if results and "error" in results[0]:
                text = results[0]["error"]
            else:
                info = results[0]
                if info["findings_count"] == 0:
                    text = f"Scanned {info['scanned']} files — no issues found."
                else:
                    lines = [f"Scanned {info['scanned']} files — {info['findings_count']} with issues:\n"]
                    for f in info["findings"]:
                        lines.append(f"**{f['name']}**")
                        for issue in f["issues"]:
                            lines.append(f"  - {issue}")
                    if info["truncated"]:
                        lines.append(
                            f"\n…showing {len(info['findings'])} of {info['findings_count']} — "
                            "raise `limit` to see the rest."
                        )
                    text = "\n".join(lines)
            _notify("🔍 Logseq Vault", f"lint_vault — {results[0].get('findings_count', '?')} files with issues")
            return [types.TextContent(type="text", text=text)]

        elif name == "lint_structure":
            report = structure_lint.lint_structure(
                LOGSEQ_PAGES_DIR,
                INDEX_PATH,
                max_age_days=(
                    int(arguments["max_age_days"]) if arguments.get("max_age_days") is not None else None
                ),
                limit=int(arguments.get("limit", structure_lint.DEFAULT_LIMIT)),
            )
            _notify("🔍 Logseq Vault", f"lint_structure — {sum(report['counts'].values())} findings")
            return [types.TextContent(type="text", text=structure_lint.format_report(report))]

        elif name == "vault_review":
            report = review.vault_review(
                LOGSEQ_PAGES_DIR,
                INDEX_PATH,
                days=int(arguments.get("days", review.DEFAULT_DAYS)),
                stale_days=int(arguments.get("stale_days", review.DEFAULT_STALE_DAYS)),
                limit=int(arguments.get("limit", review.DEFAULT_LIMIT)),
            )
            _notify("🔍 Logseq Vault", "vault_review")
            return [types.TextContent(type="text", text=review.format_review(report))]

        return [types.TextContent(type="text", text=f"Unknown tool: {name}")]

    async with stdio_server() as (read_stream, write_stream):
        await server.run(
            read_stream,
            write_stream,
            server.create_initialization_options(),
        )


if __name__ == "__main__":
    asyncio.run(serve())
