# ADR-0507: A banked magnitude is the 1/12-octave mean

- **Date:** 2026-12-25
- **Status:** Accepted. Amends
  [ADR-0228](0228-rulings-carried-out-of-refactor-tuning-on-its-retirement.md) entry 2 (S3): the
  complex pair a curve banks is now `sample_db` and `phase_deg`.
- **Context:** Each take banks its curves on one grid of 121 points, 1/12 octave apart
  (`evidence_grid.py`). Each point held one FFT bin. In a room, reflections move one bin many dB
  away from the level around it. The room fit, the driver fit and every view of a banked curve read
  that bin as the level. On known-answer takes the bin was up to 8.8 dB from the 1/12-octave level
  (2.9 dB rms at a seat). The code review of 2026-12 read stored seat takes and found the median of
  a set 1.1 to 2.1 dB rms off. Sums of two drivers need the bin itself: magnitude and phase of one
  frequency.
- **Decision:**
  1. `magnitude_db` is the power mean over the 1/12 octave around the bin. Bins outside the band
     that the sweep drove do not enter the mean of a point inside it.
     `smoothing_fractional_octave` is 12.
  2. `sample_db` is the level of the bin. With `phase_deg` it gives the complex value back exactly.
     Only `parse_curve_complex` uses its value.
  3. A curve without `sample_db` holds point samples in `magnitude_db`. `parse_curve_magnitude` and
     `parse_curve_complex` refuse it.
  4. The rear preview reads its level the same way, so a preview and the take it predicts compare.
- **Consequences:**
  - Levels, fits, grades and drawn curves move. Complex sums, delays and polarities do not.
  - The curves in an older take record give no level and no sum to a fit or a view, with one
    exception: the frequency view draws them as stored. Measure again. There is no conversion: the
    record does not hold the bins of the mean.
  - A view that reads the recording or the impulse still reads an older round. The views and the
    packet that such a round filed keep their numbers: a room fit still reads the filed room median.
  - Every curve holds 121 more numbers.
  - The candidate comparison reads the take records only. The frequency view is a copy that holds no
    sample, so it cannot prove what its levels are.
  - Rejected: a wider grid with point samples (more points, same error); `band_db` beside an
    unchanged `magnitude_db` (each reader of `magnitude_db` keeps the error until it is changed).
