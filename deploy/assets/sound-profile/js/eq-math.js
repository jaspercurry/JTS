// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

// RBJ Audio EQ Cookbook biquad magnitude response (https://www.w3.org/TR/audio-eq-cookbook/),
// the same digital biquad family CamillaDSP realises.
//
// DOM-free: shared by the /sound/ graph and scripts/check-peq-parity.mjs. It MUST stay
// equivalent to jasper/platform/biquad.py (biquad_coeffs / filter_response_db): both are
// checked against tests/fixtures/peq_response_fixture.json.

// Must match jasper.platform.biquad.RESPONSE_SAMPLE_RATE_HZ, CamillaDSP's pipeline rate.
export var RESPONSE_SAMPLE_RATE_HZ = 48000;

export var GAINLESS_TYPES = ['Highpass', 'Lowpass', 'Notch'];

// Every shelf is drawn AND emitted at this one Butterworth (non-resonant) Q, so Q is not a user
// control for shelves. The Python twin is jasper.platform.biquad.SHELF_Q.
var SHELF_Q = 1.0 / Math.sqrt(2.0);

// Un-normalised. Returns [b0,b1,b2,a0,a1,a2].
export function biquadCoeffs(type, freq, gainDb, q) {
  var w0 = 2.0 * Math.PI * Math.max(freq, 1e-6) / RESPONSE_SAMPLE_RATE_HZ;
  var cw = Math.cos(w0), sw = Math.sin(w0);
  var effQ = (type === 'Lowshelf' || type === 'Highshelf') ? SHELF_Q : Math.max(q, 1e-4);
  var alpha = sw / (2.0 * effQ);
  if (type === 'Lowpass') {
    return [(1 - cw) / 2, 1 - cw, (1 - cw) / 2, 1 + alpha, -2 * cw, 1 - alpha];
  }
  if (type === 'Highpass') {
    return [(1 + cw) / 2, -(1 + cw), (1 + cw) / 2, 1 + alpha, -2 * cw, 1 - alpha];
  }
  if (type === 'Notch') {
    return [1.0, -2 * cw, 1.0, 1 + alpha, -2 * cw, 1 - alpha];
  }
  var amp = Math.pow(10.0, gainDb / 40.0);
  if (type === 'Lowshelf') {
    var bl = 2.0 * Math.sqrt(amp) * alpha;
    return [
      amp * ((amp + 1) - (amp - 1) * cw + bl),
      2 * amp * ((amp - 1) - (amp + 1) * cw),
      amp * ((amp + 1) - (amp - 1) * cw - bl),
      (amp + 1) + (amp - 1) * cw + bl,
      -2 * ((amp - 1) + (amp + 1) * cw),
      (amp + 1) + (amp - 1) * cw - bl
    ];
  }
  if (type === 'Highshelf') {
    var bh = 2.0 * Math.sqrt(amp) * alpha;
    return [
      amp * ((amp + 1) + (amp - 1) * cw + bh),
      -2 * amp * ((amp - 1) + (amp + 1) * cw),
      amp * ((amp + 1) + (amp - 1) * cw - bh),
      (amp + 1) - (amp - 1) * cw + bh,
      2 * ((amp - 1) - (amp + 1) * cw),
      (amp + 1) - (amp - 1) * cw - bh
    ];
  }
  // Peaking (default).
  return [1 + alpha * amp, -2 * cw, 1 - alpha * amp,
          1 + alpha / amp, -2 * cw, 1 - alpha / amp];
}

// Cascading is exact in dB (|H1·H2| = |H1|·|H2|), so callers sum per-band results.
export function magnitudeDb(type, freq, gainDb, q, atFreq) {
  var c = biquadCoeffs(type, freq, gainDb, q);
  var w = 2.0 * Math.PI * Math.max(atFreq, 1e-6) / RESPONSE_SAMPLE_RATE_HZ;
  var c1 = Math.cos(w), s1 = Math.sin(w);
  var c2 = Math.cos(2.0 * w), s2 = Math.sin(2.0 * w);
  var nre = c[0] + c[1] * c1 + c[2] * c2;
  var nim = -(c[1] * s1 + c[2] * s2);
  var dre = c[3] + c[4] * c1 + c[5] * c2;
  var dim = -(c[4] * s1 + c[5] * s2);
  var num = nre * nre + nim * nim;
  var den = dre * dre + dim * dim;
  return den > 0.0 ? 10.0 * Math.log10(Math.max(num / den, 1e-12)) : 0.0;
}
