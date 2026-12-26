// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

//! Core for the JTS outputd final-output owner.
//!
//! outputd writes the final electrical samples to the DAC and publishes bounded
//! monitor/reference taps. On a solo speaker the assistant audio enters in
//! `jasper-fanin`, before CamillaDSP. On the leader of a bonded pair outputd serves the
//! assistant socket itself and runs the same `jasper_tts_protocol::mixer` here, so the
//! voice is mixed after the round trip and does not ride the synced stream.

pub use jasper_daemon::HELPER_STACK_BYTES;

pub mod aec_clock;
pub mod alsa_backend;
pub mod chip_ref;
pub mod chip_ref_stats;
pub mod config;
pub mod content_fill;
pub mod dac_content;
pub mod reference;
pub mod shm_ring_source;
pub mod state;
pub mod types;
