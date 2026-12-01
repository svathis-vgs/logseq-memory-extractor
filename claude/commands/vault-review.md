Run a report-only review of the Logseq memory vault and propose what to fix. Change nothing.

Arguments (optional): a window in days, e.g. `/vault-review 30`. Default 7.

## Steps

1. Call `mcp__logseq-vault__vault_review` with `days` set from the argument (default 7).
   Leave `stale_days` and `limit` at their defaults unless the user asked otherwise.
2. Read the report and write a short review for the user, in this order:
   - **Extraction health first.** If the last failure is `STILL FAILING`, say so in the
     first line with the error and the fix it names (for an expired login:
     `claude auth login`). If no runs were logged but sessions happened, say extraction
     is not running.
   - **Structural findings**, one line each, with the fix you would make:
     - `dangling-link`: repoint to the right page (find it with `search_vault`) or unlink.
     - `missing-provenance` / `verified-without-source` / `bad-property`: the property to add or correct.
     - `superseded-without-target`: the page that replaced it, if `search_vault` finds one.
     - `overlapping-decisions`: read both pages with `read_page`. If they agree, say which
       one to keep. If they disagree, say which one is current and propose superseding
       the other. If they are distinct on purpose, say so and leave them.
   - **Evidence mix** of the new pages: point out if `inferred` dominates or `missing` is non-zero.
   - **Stale context**: give the count and name at most 5 of the oldest pages worth
     rechecking first (prefer ones about live systems: clusters, tokens, versions,
     limits). Do not propose rechecking all of them.
   - **Totals** in one line.
3. End with a numbered list of proposed actions, most important first, and ask which
   ones to apply.

## Rules

- Report only. Do not call `write_insight`, edit pages, or rebuild the index during the review.
  Apply a fix only after the user picks it, in a later turn.
- Keep the review under about 40 lines. Leave out empty sections.
- Tier claims: the report's numbers are verified (deterministic scan). Your judgments
  about which page is current are inferred until you have read both pages.
