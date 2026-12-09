# ADR-0457: The historical and research doc folders are deleted

- **Date:** 2026-12-09
- **Status:** Accepted. Supersedes in part
  [ADR-0369](0369-the-gating-v2-and-room-correction-regime-plans-are-archived.md):
  decision 1 ("Both plans move to `docs/historical/`") and the consequences
  "The plans remain in `docs/historical/` as a research record" and "The
  files are archived rather than deleted (ADR-0199's route) because the owner
  chose that." Supersedes in part
  [ADR-0199](0199-the-handoff-doc-corpus-is-deleted.md): its exclusion that
  leaves `docs/historical/**` and `docs/research/**` as-written. ADR-0199's
  and ADR-0228 §11's rejection of "archive instead of delete" stands.
- **Context:** `docs/historical/` (23 files) and `docs/research/` (57 files)
  held 80 Markdown files, 30,569 lines. Each file called itself historical, a
  research artifact or a point-in-time record. No code or test read them as
  files. They still came up in every search, and agents took old plans for
  current fact, the failure ADR-0199 names. They also held the repo to them:
  the link checker has no folder exemption, `docs/doc-map.toml` routed five
  research READMEs, and a test asserted that `docs/historical/` was not empty.
- **Decision:** Both folders are deleted from HEAD. The tag
  `archive/docs-historical-research-2026-12-09` holds the last tree that had
  them; read a file with
  `git show archive/docs-historical-research-2026-12-09:docs/<path>`. Every
  referrer is trued in the same change: live docs drop the link or the
  sentence, the doc-map rows and the not-empty test go, and code and test
  comments drop the path or state the cited fact in one sentence. Twelve ADRs
  had a Markdown link into the folders: 0125, 0145, 0146, 0176, 0192, 0200,
  0201, 0202, 0203, 0204, 0430 and 0435. Each got a one-line repair: the link
  became plain text with "(deleted from HEAD; see tag
  archive/docs-historical-research-2026-12-09)". Code-span mentions in other
  ADRs and in `docs/audits/` stay as written.
- **Consequences:** The archive tier of the docs tree is gone, as the HANDOFF
  tier went in ADR-0199. A future archive goes to a tag, not to a folder. A
  fact that only lived in these files is re-derived at HEAD or read from the
  tag on purpose; it is not trusted as current. Rejected: keeping the folders
  with a status line on each file (ADR-0369's route). The status lines did
  not stop the files from being cited as current.
