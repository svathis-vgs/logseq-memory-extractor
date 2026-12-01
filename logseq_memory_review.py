#!/usr/bin/env python3
"""Periodic, report-only vault review. Deterministic, no LLM, changes nothing.

One page covering what a weekly look at the vault needs:

  activity     pages written and updated in the window, per category
  evidence     verified / relayed / inferred / missing among the new pages
  extraction   ok and failed runs per source in the window, last failure
  structure    structural lint findings (logseq_memory_lint), stale excluded
  stale        active context pages not updated for stale_days, oldest first
  totals       pages per category, active vs superseded decisions

The /vault-review skill (Claude) and $vault-review (Codex) read this through
the vault_review MCP tool and turn it into proposed actions; nothing here
fixes anything.

Usage:
  python3 logseq_memory_review.py [--days 7] [--stale-days 180] [--limit 20] [--json]
"""

import argparse
import json
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

import logseq_memory_lint as lint
import logseq_memory_shared as shared

DEFAULT_DAYS = 7
DEFAULT_STALE_DAYS = 180
DEFAULT_LIMIT = 20


def _in_window(day: date | None, start: date, today: date) -> bool:
    return day is not None and start <= day <= today


def activity(pages: list, start: date, today: date) -> dict:
    new: dict[str, int] = {}
    updated: dict[str, int] = {}
    evidence = {level: 0 for level in shared.EVIDENCE_LEVELS} | {"missing": 0}
    for page in pages:
        if _in_window(page.day("date"), start, today):
            new[page.category] = new.get(page.category, 0) + 1
            # Pages from before provenance existed have no tier by design.
            if page.props.get("date", "").strip("[]") >= lint.PROVENANCE_CUTOVER:
                level = page.props.get("evidence", "").lower()
                evidence[level if level in evidence else "missing"] += 1
        elif _in_window(page.day("last-updated"), start, today):
            updated[page.category] = updated.get(page.category, 0) + 1
    return {"new": new, "updated": updated, "evidence": evidence}


def extraction_runs(start: date, today: date, log_path: Path | None = None) -> dict:
    """Counts per source and status from the run log, plus the newest failure."""
    path = log_path or shared.run_log_path()
    counts: dict[str, dict[str, int]] = {}
    last_failure = None
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return {"counts": {}, "last_failure": None, "log": str(path), "readable": False}
    for line in lines:
        parts = line.split(" ", 3)
        if len(parts) < 3:
            continue
        try:
            day = datetime.fromisoformat(parts[0]).date()
        except ValueError:
            continue
        if not _in_window(day, start, today):
            continue
        source, status = parts[1], parts[2]
        counts.setdefault(source, {})
        counts[source][status] = counts[source].get(status, 0) + 1
        if status in ("failed", "error"):
            last_failure = {"when": parts[0], "source": source, "recovered": False,
                            "message": (parts[3] if len(parts) > 3 else "")[:300]}
        elif status == "ok" and last_failure and last_failure["source"] == source:
            last_failure["recovered"] = True
    return {"counts": counts, "last_failure": last_failure, "log": str(path), "readable": True}


def totals(pages: list) -> dict:
    by_category: dict[str, int] = {}
    decisions = {"active": 0, "superseded": 0}
    for page in pages:
        by_category[page.category] = by_category.get(page.category, 0) + 1
        if page.category == "decisions":
            decisions["superseded" if page.status == "superseded" else "active"] += 1
    return {"pages": by_category, "decisions": decisions}


def vault_review(
    pages_dir: Path,
    index_path: Path | None = shared.DEFAULT_INDEX_PATH,
    *,
    today: date | None = None,
    days: int = DEFAULT_DAYS,
    stale_days: int = DEFAULT_STALE_DAYS,
    limit: int = DEFAULT_LIMIT,
    log_path: Path | None = None,
) -> dict:
    today = today or date.today()
    start = today - timedelta(days=days - 1)
    pages = lint.load_pages(pages_dir)
    structure = lint.lint_structure(
        pages_dir, index_path, today=today, max_age_days=stale_days, limit=10**9)
    specific = [f for f in structure["findings"] if f["check"] != "stale-context"]
    stale = [f for f in structure["findings"] if f["check"] == "stale-context"]
    return {
        "today": today.isoformat(),
        "window": {"start": start.isoformat(), "days": days},
        "activity": activity(pages, start, today),
        "extraction": extraction_runs(start, today, log_path),
        "structure": {
            "counts": {k: v for k, v in structure["counts"].items() if k != "stale-context"},
            "findings": specific[:limit],
            "truncated": len(specific) > limit,
            "skipped": structure["skipped"],
        },
        "stale": {"days": stale_days, "count": len(stale), "oldest": stale[:limit]},
        "totals": totals(pages),
    }


def _counts(mapping: dict) -> str:
    return ", ".join(f"{k} {v}" for k, v in sorted(mapping.items())) or "none"


def format_review(report: dict) -> str:
    w = report["window"]
    act, ext, st, stale, tot = (report[k] for k in ("activity", "extraction", "structure", "stale", "totals"))
    lines = [f"# Vault review {w['start']} to {report['today']} ({w['days']} days)", ""]

    lines += ["## Activity",
              f"- New pages: {_counts(act['new'])}",
              f"- Updated pages: {_counts(act['updated'])}",
              f"- Evidence on new pages since {lint.PROVENANCE_CUTOVER}: {_counts(act['evidence'])}", ""]

    lines.append("## Extraction runs")
    if not ext["readable"]:
        lines.append(f"- Run log not readable: {ext['log']}")
    elif not ext["counts"]:
        lines.append("- No runs logged in the window. If you had sessions, extraction is not running.")
    else:
        lines += [f"- {source}: {_counts(statuses)}" for source, statuses in sorted(ext["counts"].items())]
    if ext.get("last_failure"):
        f = ext["last_failure"]
        state = "recovered since" if f["recovered"] else "STILL FAILING"
        lines.append(f"- Last failure ({state}): {f['when']} {f['source']}: {f['message']}")
    lines.append("")

    lines.append("## Structure")
    if not st["counts"]:
        lines.append("- No structural findings.")
    else:
        lines.append(f"- Counts: {_counts(st['counts'])}")
        lines += [f"- [{f['check']}] {Path(f['path']).name}: {f['message']}" for f in st["findings"]]
        if st["truncated"]:
            lines.append("- (list truncated; raise limit to see more)")
    if st["skipped"]:
        lines.append(f"- Skipped (no index or numpy): {', '.join(st['skipped'])}")
    lines.append("")

    lines += [f"## Stale context (not updated for over {stale['days']} days)",
              f"- {stale['count']} active context pages"]
    lines += [f"- {Path(f['path']).name}: {f['message']}" for f in stale["oldest"]]
    lines.append("")

    lines += ["## Totals",
              f"- Pages: {_counts(tot['pages'])}",
              f"- Decisions: {tot['decisions']['active']} active, {tot['decisions']['superseded']} superseded"]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--pages-dir", type=Path, default=shared.DEFAULT_PAGES_DIR)
    ap.add_argument("--index", type=Path, default=shared.DEFAULT_INDEX_PATH)
    ap.add_argument("--no-index", action="store_true", help="skip the overlapping-decisions check")
    ap.add_argument("--days", type=int, default=DEFAULT_DAYS)
    ap.add_argument("--stale-days", type=int, default=DEFAULT_STALE_DAYS)
    ap.add_argument("--limit", type=int, default=DEFAULT_LIMIT)
    ap.add_argument("--today", type=date.fromisoformat, default=None)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    report = vault_review(
        args.pages_dir, None if args.no_index else args.index, today=args.today,
        days=args.days, stale_days=args.stale_days, limit=args.limit,
    )
    print(json.dumps(report, indent=2) if args.json else format_review(report), end="")
    return 0


if __name__ == "__main__":
    sys.exit(main())
