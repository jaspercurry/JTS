# ADR-0518: One legal content format is a constant

- **Date:** 2026-12-25
- **Status:** Accepted. Supersedes the park class of
  [ADR-0220](0220-the-dac-content-marker-is-served-and-its-contradiction-parks.md) and its row in
  the closed list of [ADR-0178](0178-every-shape-the-ring-cannot-serve-parks-under-its-own-name.md),
  and the `JASPER_OUTPUTD_SINK` line of [ADR-0500](0500-the-owner-rulings-of-2026-12-20.md)
  (ruling 1).
- **Context:** Three `outputd.env` keys had one legal value each: `JASPER_OUTPUTD_SINK`
  (`single_alsa`), `JASPER_OUTPUTD_CONTENT_BRIDGE` (`shm_ring`) and `JASPER_OUTPUTD_CONTENT_FORMAT`
  (`S32_LE`: CamillaDSP and the ring PCMs write nothing else, and the ring attach refuses a reader at
  another width). Each could only be wrong. The daemon parsed them and refused a contradiction, the
  hardware reconcile wrote them, and the doctor, the route plan and the transport park compared them
  with the constant they came from. The unset format was `S16_LE`, a value that cannot attach.
- **Decision:** A value with one legal setting is a constant in the daemon that uses it.
  - `jasper-outputd` reads none of the three keys. `config::CONTENT_FORMAT` is `S32_LE`. The
    content source is the central ring, or the bonded return ring when
    `JASPER_OUTPUTD_DAC_CONTENT_LANE` is armed; no other source has a name.
  - The transport shapes are three. "Off the ring" is not a shape, because no key can say it.
  - The park class `dac_content_marker_beside_bridge` is deleted. The closed list of ADR-0178 has
    two classes: `mono_full_range` and `roleful_active_endpoint_unconverged`.
  - The installer drops the three old lines after it has installed the new `jasper-outputd`. No
    reconciler drops them: an older daemon beside newer Python, as after an install that stopped
    halfway, reads an unset format as `S16_LE` and cannot attach. That step goes when every speaker
    has taken one install.
- **Consequences:**
  - A line with one of these keys in `jasper.env` or `outputd.env` has no effect. Before, a wrong
    value parked outputd (exit 78).
  - The doctor still fails when the loaded graph does not write a ring, and when the ring path lags
    the endpoint marker. Both can still occur.
  - Before the first attach, STATUS names `S32_LE` as the content format, which is the width the
    reader asks for.
  - The bonded return ring stays `S16_LE` (ADR-0261); its reader keeps its S16 path.
