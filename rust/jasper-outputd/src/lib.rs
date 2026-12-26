// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

//! Core for the JTS outputd final-output owner.
//!
//! outputd writes the final electrical samples to the DAC and publishes bounded
//! monitor/reference taps. `jasper-fanin` owns SOLO assistant/TTS ingress
//! (pre-CamillaDSP). On a BONDED multiroom member, outputd serves the TTS socket itself
//! (`tts`), so the member's own assistant voice mixes locally, after the round trip,
//! and does not ride the synced stream.

pub use jasper_daemon::HELPER_STACK_BYTES;

pub mod aec_clock;
pub mod alsa_backend;
pub mod assistant_source;
pub mod chip_ref;
pub mod chip_ref_stats;
pub mod config;
pub mod content_fill;
pub mod core;
pub mod dac_content;
pub mod ledger;
pub mod mixer;
pub mod reference;
pub mod shm_ring_source;
pub mod state;
pub mod tts;
pub mod types;
