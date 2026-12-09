# ADR-0458: There is one audio input path

- **Date:** 2026-12-09
- **Status:** Accepted
- **Context:** After ADR-0450 the chip is the only echo canceller, but the
  reconciler still read a stored profile choice from
  `/var/lib/jasper/aec_mode.env` (`JASPER_AUDIO_INPUT_PROFILE`: `auto`,
  `xvf_chip_aec`, `direct_mic`, `custom`; `JASPER_AEC_MODE=disabled`; the
  `JASPER_WAKE_LEG_*` booleans). Since the `/aec` page lost its controls, no
  code writes that file. Every choice except `auto` gave the same speaker a
  worse or a lab-only path, and the fixed 150°/210° chip beams could be sent
  to extra wake detectors only through `custom`.
- **Decision:** There is no audio input choice. `jasper-aec-reconcile` picks
  the path from the hardware alone: a 6-channel XVF3800 with a validated beam
  plan runs chip AEC (`xvf_chip_aec`); a 2-channel XVF, an XVF with no beam
  plan, or another microphone runs direct; no microphone keeps the existing
  ADR-0340 marker path. The reconciler does not read `aec_mode.env`,
  `JASPER_AEC_MODE` or `JASPER_AUDIO_INPUT_PROFILE`, and does not write
  `JASPER_MIC_DEVICE_RAW`, `_DTLN` or `_CHIP_AEC_150/210`. `jasper-aec-bridge`
  sends only the primary chip beam (`on`), plus the USB-host and `raw0` legs;
  it still reads and drains both beams of the chip plan, and the plan keeps
  both legs. The chip-AEC alignment record has no selection stamp. `/aec`
  `audio_profile` keeps `active`, `state`, `reason`, `action` and
  `commission_recommended`; `requested`, `mode` and the profile vocabulary go.
- **Consequences:** Supersedes ADR-0170 in full (profiles, `custom`, and the
  per-profile leg sets are gone). Supersedes in part ADR-0132: the sentence
  that lists "the XVF fixed ASR beams" as wake chains no longer holds, because
  the bridge never sends them; the OR gate itself stays. Stated behavior
  change: a box whose stored choice was `custom`, `direct_mic` or
  `JASPER_AEC_MODE=disabled` now runs chip AEC on a 6-channel XVF, and a
  hand-set `JASPER_AEC_MIC_DEVICE` on such a box is re-derived. The old keys
  stay on disk, unread; install does not delete the file. There is no
  off switch: to roll back, deploy the previous build. The reconciler logs
  `reason=no_chip_aec` where it logged `not_6_channel` (stored `custom`) or
  `aec_disabled` (no managed XVF). Rejected: keeping a hidden env override for
  lab work (a second path to test for one owner who does not use it).
