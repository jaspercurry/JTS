# ADR-NNNN: A declaration key with no reader is dropped on read

- **Date:** 2026-12-25
- **Status:** Accepted. Supersedes (partial)
  [ADR-0379](0379-a-stored-driver-declaration-in-a-retired-shape-refuses-by-its-field.md)'s "no tolerant
  reader" for the keys below, [ADR-0384](0384-the-speaker-is-its-declared-components.md) §4's "which the
  sealed single-radiator check reads", and the "provenance badges" of
  [ADR-0323](0323-speaker-setup-binds-by-driver-computes-on-read.md) §2. The rest of each record stays.
- **Context:** The driver declaration computed and stored facts that no page, tool or graph reads: the
  sealed single-radiator verdict of a cabinet and its two inputs, the per-field provenance and unknowns of
  a research reply, and `do_not_test_below_hz`. The keys were legal until now, so the stored draft of a
  speaker holds them. A refusal by field (ADR-0379) would stop its setup and its tuning for a key that
  changes nothing.
- **Decision:**
  1. The computed facts and the check are deleted. The research prompt does not ask for the keys. A
     researcher names its estimates and missing facts in `notes`.
  2. A read accepts `do_not_test_below_hz`, `unknowns`, `field_provenance`, and the cabinet keys
     `radiator_count`, `baffle_width_mm` and `lf_reconstruction_capability`, and drops them. Nothing is
     computed from them. The next save writes the draft without them.
  3. A retired shape that carries a driver limit or a binding still refuses by its field: ADR-0379 §1 to §5
     do not change.
- **Consequences:** A saved draft loads after the update with the same bands, limits, protection filters,
  fingerprints and issues. A drop is only correct for a key that no code reads; a key that some reader used
  takes ADR-0379's refusal. Rejected: a refusal by field for these keys, which asks a person to import
  research again for no gain.
