#!/usr/bin/env python3
"""Structural lint for the agent-memory vault. Deterministic, no LLM, report only.

Complements lint_vault (Logseq format) with checks on what the pages claim and
how they relate:

  dangling-link              [[Pattern|Mistake|Decision|Context: ...]] names no existing page
  missing-provenance         page dated on/after PROVENANCE_CUTOVER has no evidence::
  bad-property               status:: or evidence:: holds an unknown value
  verified-without-source    evidence:: verified but no source::
  superseded-without-target  status:: superseded but no superseded-by::
  overlapping-decisions      two active decisions in one project are semantically close
                             (embedding cosine >= threshold). Calibrated 2026-11-30 on
                             8,849 pages: 23 pairs at 0.88, nearly all duplicates that
                             agree; similarity cannot tell agreement from conflict
  stale-context              (opt-in) active context page not updated for max_age_days.
                             Off by default: at 90 days it flagged 1,586 pages, which
                             buried every other finding

Usage:
  python3 logseq_memory_lint.py [--json] [--limit N] [--max-age-days N]
                                [--overlap-threshold F] [--no-index]
Exit code 0 when clean, 1 when there are findings.
"""

import argparse
import json
import re
import sys
from dataclasses import asdict, dataclass
from datetime import date
from pathlib import Path

import logseq_memory_shared as shared

PROVENANCE_CUTOVER = "2026/11/30"
STATUSES = ("active", "superseded")
DEFAULT_MAX_AGE_DAYS = None  # stale-context is opt-in; see module docstring
DEFAULT_OVERLAP_THRESHOLD = 0.88
DEFAULT_LIMIT = 50

INSIGHT_LINK = re.compile(r"\[\[((?:Pattern|Mistake|Decision|Context): [^\[\]]+)\]\]")
LOGSEQ_DATE = re.compile(r"(\d{4})/(\d{2})/(\d{2})")


@dataclass
class Finding:
    check: str
    path: str
    message: str


@dataclass
class Page:
    path: Path
    category: str
    props: dict
    text: str

    @property
    def status(self) -> str:
        return self.props.get("status", "active").lower()

    def day(self, key: str) -> date | None:
        m = LOGSEQ_DATE.search(self.props.get(key, ""))
        return date(int(m[1]), int(m[2]), int(m[3])) if m else None


def read_props(text: str) -> dict:
    props: dict[str, str] = {}
    for line in text.splitlines():
        if not line.strip() or not re.match(r"^[A-Za-z][\w-]*::", line):
            break
        key, _, value = line.partition("::")
        props[key.strip()] = value.strip()
    return props


def load_page(path: Path) -> Page:
    text = path.read_text(errors="replace", encoding="utf-8")
    return Page(path, path.parent.name, read_props(text), text)


def load_pages(pages_dir: Path) -> list[Page]:
    root = shared.memory_root(pages_dir)
    return [
        load_page(p)
        for category in shared.CATEGORIES
        if (root / category).is_dir()
        for p in sorted((root / category).glob("*.md"))
    ]


def page_checks(page: Page, titles: set[str] | None) -> list[Finding]:
    """Checks that need only this page (plus the set of known titles)."""
    out: list[Finding] = []
    p = str(page.path)
    if titles is not None:
        for target in dict.fromkeys(INSIGHT_LINK.findall(page.text)):
            if target.strip().lower() not in titles:
                out.append(Finding("dangling-link", p, f"[[{target}]] names no existing page"))
    evidence = page.props.get("evidence")
    if evidence is None:
        if page.props.get("date", "").strip("[]") >= PROVENANCE_CUTOVER:
            out.append(Finding("missing-provenance", p, "no evidence:: on a page written after provenance was introduced"))
    elif evidence.lower() not in shared.EVIDENCE_LEVELS:
        out.append(Finding("bad-property", p, f"evidence:: {evidence} is not one of {', '.join(shared.EVIDENCE_LEVELS)}"))
    elif evidence.lower() == "verified" and not page.props.get("source"):
        out.append(Finding("verified-without-source", p, "evidence:: verified but no source::"))
    if page.status not in STATUSES:
        out.append(Finding("bad-property", p, f"status:: {page.props['status']} is not one of {', '.join(STATUSES)}"))
    elif page.status == "superseded" and not page.props.get("superseded-by"):
        out.append(Finding("superseded-without-target", p, "status:: superseded but no superseded-by::"))
    return out


def stale_context(pages: list[Page], today: date, max_age_days: int) -> list[Finding]:
    out = []
    for page in pages:
        if page.category != "context" or page.status != "active":
            continue
        last = page.day("last-updated") or page.day("date")
        if last is None:
            continue
        age = (today - last).days
        if age > max_age_days:
            out.append(Finding("stale-context", str(page.path),
                               f"not updated for {age} days (last {last.isoformat()}); recheck or supersede"))
    out.sort(key=lambda f: int(re.search(r"for (\d+) days", f.message)[1]), reverse=True)
    return out


def overlapping_decisions(pages: list[Page], index_path: Path, threshold: float) -> list[Finding] | None:
    """Pairs of active decisions in one project above threshold; None if unavailable."""
    try:
        import numpy as np
        data = np.load(index_path, allow_pickle=True)
        embeddings, paths = data["embeddings"], [str(p) for p in data["paths"]]
    except Exception:
        return None
    active = {
        str(p.path): p for p in pages
        if p.category == "decisions" and p.status == "active"
    }
    rows = [i for i, p in enumerate(paths) if p in active]
    if len(rows) < 2:
        return []
    vecs = embeddings[rows].astype("float32")
    sims = vecs @ vecs.T
    out = []
    for a in range(len(rows)):
        pa = active[paths[rows[a]]]
        for b in range(a + 1, len(rows)):
            if sims[a, b] < threshold:
                continue
            pb = active[paths[rows[b]]]
            if pa.props.get("project") != pb.props.get("project"):
                continue
            first, second = sorted((pa, pb), key=lambda pg: pg.path.name)
            out.append(Finding(
                "overlapping-decisions", str(first.path),
                f"similar to {second.path.name} (cosine {sims[a, b]:.2f}); "
                "merge if they agree, supersede the outdated one if they disagree",
            ))
    return out


def lint_structure(
    pages_dir: Path,
    index_path: Path | None = shared.DEFAULT_INDEX_PATH,
    *,
    today: date | None = None,
    max_age_days: int | None = DEFAULT_MAX_AGE_DAYS,
    overlap_threshold: float = DEFAULT_OVERLAP_THRESHOLD,
    limit: int = DEFAULT_LIMIT,
) -> dict:
    pages = load_pages(pages_dir)
    titles = {p.props.get("title", "").lower() for p in pages}
    findings: list[Finding] = []
    for page in pages:
        findings += page_checks(page, titles)
    skipped = []
    overlaps = overlapping_decisions(pages, index_path, overlap_threshold) if index_path else None
    if overlaps is None:
        skipped.append("overlapping-decisions")
    else:
        findings += overlaps
    # Last, so a long stale list never truncates the more specific findings.
    if max_age_days is not None:
        findings += stale_context(pages, today or date.today(), max_age_days)
    counts: dict[str, int] = {}
    for f in findings:
        counts[f.check] = counts.get(f.check, 0) + 1
    return {
        "scanned": len(pages),
        "counts": counts,
        "findings": [asdict(f) for f in findings[:limit]],
        "truncated": len(findings) > limit,
        "skipped": skipped,
    }


def page_findings_for(path: Path, pages_dir: Path) -> list[Finding]:
    """Per-page checks for one file; loads the vault's titles only if it links to insights."""
    page = load_page(path)
    titles = None
    if INSIGHT_LINK.search(page.text):
        titles = {p.props.get("title", "").lower() for p in load_pages(pages_dir)}
    return page_checks(page, titles)


def format_report(report: dict) -> str:
    if not report["counts"]:
        text = f"Scanned {report['scanned']} pages — no structural issues."
    else:
        summary = ", ".join(f"{k}: {v}" for k, v in sorted(report["counts"].items()))
        lines = [f"Scanned {report['scanned']} pages — {summary}"]
        lines += [f"- [{f['check']}] {Path(f['path']).name}: {f['message']}" for f in report["findings"]]
        if report["truncated"]:
            lines.append("(list truncated; raise limit to see more)")
        text = "\n".join(lines)
    if report["skipped"]:
        text += f"\nSkipped (no index/numpy): {', '.join(report['skipped'])}"
    return text


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--pages-dir", type=Path, default=shared.DEFAULT_PAGES_DIR)
    ap.add_argument("--index", type=Path, default=shared.DEFAULT_INDEX_PATH)
    ap.add_argument("--no-index", action="store_true", help="skip the overlapping-decisions check")
    ap.add_argument("--limit", type=int, default=DEFAULT_LIMIT)
    ap.add_argument("--max-age-days", type=int, default=DEFAULT_MAX_AGE_DAYS,
                    help="enable stale-context for context pages older than N days")
    ap.add_argument("--overlap-threshold", type=float, default=DEFAULT_OVERLAP_THRESHOLD)
    ap.add_argument("--today", type=date.fromisoformat, default=None)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    report = lint_structure(
        args.pages_dir, None if args.no_index else args.index, today=args.today,
        max_age_days=args.max_age_days, overlap_threshold=args.overlap_threshold, limit=args.limit,
    )
    print(json.dumps(report, indent=2) if args.json else format_report(report))
    return 1 if report["counts"] else 0


if __name__ == "__main__":
    sys.exit(main())
