# ADR-0528: An audit report leaves the tree when nothing cites it

- **Date:** 2026-12-26
- **Status:** Accepted. Amends
  [ADR-0284](0284-audits-are-frozen-reports-and-issues-are-the-ledger.md) decision 1 (a report no
  longer stays in the tree for good) and narrows
  [ADR-0457](0457-the-historical-and-research-doc-folders-are-deleted.md) ("A future archive goes to a
  tag, not to a folder"): an audit report needs no tag.
- **Context:** `docs/audits/` held 17 reports, 7,077 lines, which was two thirds of all documentation
  outside the ADRs. No ADR, document, test or code named ten of them, 4,010 lines. The finding issues
  that they name are closed. A search still returned their old paths and old plans beside current text.
- **Decision:**
  1. A report stays in the tree while it is the current baseline, or while an ADR or another live
     document cites it. When neither holds, the file is deleted. Its text is never edited.
  2. Before the deletion, each open finding in the report has an issue, or a later report states it as
     done.
  3. The row in [the audit index](../audits/README.md) stays. Its report cell then links to the file on
     GitHub at a commit of `main` that still holds it. `main` accepts no force-push, so that commit does
     not go away.
  4. The rest of ADR-0284 stands: one frozen report for each run, issues are the ledger, evidence is not
     committed, one index row for each run.
- **Consequences:** The first ten reports leave with this record. The index still names every run and
  opens every report with one click. A local search no longer finds the old text; `git show
  <commit>:docs/audits/<file>` reads it. Rejected: a tag for each clean-up. The commit is already fixed,
  and a tag is one more thing to push before the merge.
