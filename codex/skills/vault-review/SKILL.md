---
name: vault-review
description: Report-only review of the shared Logseq memory vault. Use when the user invokes $vault-review or asks for a vault health check, weekly vault review, or what needs cleaning up in the vault. Proposes fixes; changes nothing.
---

# Vault Review

Review the shared Logseq memory vault through the `logseq_vault` MCP server and
propose fixes. Never change anything during the review.

## Workflow

1. Call the `vault_review` tool. Set `days` from the user's request (default 7);
   leave `stale_days` and `limit` at their defaults unless asked.
2. Write a short review, in this order, leaving out empty sections:
   - Extraction health first. If the last failure is `STILL FAILING`, lead with it,
     its error, and the fix it names. If no runs were logged but sessions happened,
     say extraction is not running.
   - Structural findings, one line each, with the fix you would make:
     - `dangling-link`: repoint to the right page (find it with `search_vault`) or unlink.
     - `missing-provenance`, `verified-without-source`, `bad-property`: the property to add or correct.
     - `superseded-without-target`: the replacing page, if `search_vault` finds one.
     - `overlapping-decisions`: read both pages with `read_page`; say which to keep if
       they agree, which is current if they disagree, or that they are distinct on purpose.
   - Evidence mix of the new pages: note if `inferred` dominates or `missing` is non-zero.
   - Stale context: the count, plus at most 5 of the oldest pages worth rechecking
     first (prefer live-system facts: clusters, tokens, versions, limits).
   - Totals in one line.
3. End with a numbered list of proposed actions, most important first, and ask which
   to apply.

## Rules

- Report only: no `write_codex_insight`, page edits, or index rebuilds during the review.
  Apply a fix only after the user picks it.
- Keep it under about 40 lines.
- The report's numbers are verified (deterministic scan); judgments about which page is
  current are inferred until both pages have been read.
