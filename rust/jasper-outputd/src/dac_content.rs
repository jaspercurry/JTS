// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

//! An armed bonded member's return ring (ADR-0220): snapclient writes through the C
//! ioplug, outputd reads one DAC period at a time. Starvation emits silence, with no
//! replay or fallback.
//!
//! The DAC write is the sole pacer: each period makes one non-blocking try-consume.
//!
//! Channel selection happens here: `mono` averages (the L+R sum at −6.02 dB, as
//! `jasper.camilla.emit.MONO_SUM_GAIN_DB`).

use std::io;

use anyhow::Result;

use crate::shm_ring_source::ShmRingSource;
use crate::types::SampleFormat;
use jasper_pcm::ProgramSample;

/// Which channel of the shared stereo program this speaker plays.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ChannelPick {
    Stereo,
    Left,
    Right,
    Mono,
}

impl ChannelPick {
    /// Stable wire name for STATUS/logs.
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Stereo => "stereo",
            Self::Left => "left",
            Self::Right => "right",
            Self::Mono => "mono",
        }
    }

    /// Unknown values are a configuration error: playing the WRONG channel is a silent
    /// failure.
    pub fn parse(raw: &str) -> Result<Self, String> {
        match raw.trim().to_ascii_lowercase().as_str() {
            "" | "stereo" => Ok(Self::Stereo),
            "left" => Ok(Self::Left),
            "right" => Ok(Self::Right),
            "mono" => Ok(Self::Mono),
            other => Err(format!(
                "JASPER_OUTPUTD_DAC_CONTENT_CHANNEL must be one of \
                 stereo|left|right|mono, got {other:?}"
            )),
        }
    }

    /// (L+R)/2 in i64: two i32 samples sum past the i32 rail, and a wrap there turns a
    /// loud correlated pair into full-scale opposite polarity.
    #[inline]
    fn mono_avg(frame: &[ProgramSample]) -> ProgramSample {
        (((frame[0] as i64) + (frame[1] as i64)) / 2) as ProgramSample
    }

    fn apply(self, period: &mut [ProgramSample]) {
        match self {
            Self::Stereo => {}
            Self::Left => {
                for frame in period.chunks_exact_mut(2) {
                    frame[1] = frame[0];
                }
            }
            Self::Right => {
                for frame in period.chunks_exact_mut(2) {
                    frame[0] = frame[1];
                }
            }
            Self::Mono => {
                for frame in period.chunks_exact_mut(2) {
                    let avg = Self::mono_avg(frame);
                    frame[0] = avg;
                    frame[1] = avg;
                }
            }
        }
    }
}

#[derive(Debug, Clone, Copy, Default)]
pub struct DacContentMetrics {
    /// True when the lane filled the LAST period with real audio. The name is the
    /// STATUS key that Python reads (`jasper.multiroom.state`,
    /// `jasper.control.grouping_supervisor`): "bytes are flowing", NOT "sample lock
    /// proven".
    pub serving_fifo: bool,
    /// Periods the lane filled with real audio.
    pub fifo_periods: u64,
}

/// Owned by the DAC loop; all I/O is non-blocking. Reads through the central hop's
/// reader, [`ShmRingSource`].
pub struct DacContentSource {
    reader: ShmRingSource,
    channel: ChannelPick,
    served_periods: u64,
    last_period_served: bool,
    logged_first_starvation: bool,
}

impl DacContentSource {
    /// Attach (or create) the return ring. The wire is S16LE stereo by contract
    /// (snapclient decodes to the snapserver-pinned `48000:16:2`); a writer that
    /// disagrees on any field is refused with `InvalidData`, which parks the daemon.
    pub fn ring(
        path: &str,
        channel: ChannelPick,
        period_frames: u32,
        n_slots: u32,
    ) -> io::Result<Self> {
        let reader = ShmRingSource::new(path, period_frames, 2, SampleFormat::S16Le, n_slots)?;
        Ok(Self {
            reader,
            channel,
            served_periods: 0,
            last_period_served: false,
            logged_first_starvation: false,
        })
    }

    /// Fill `out` with this lane's period: real audio, or SILENCE when the producer did
    /// not keep up. Never blocks.
    ///
    /// `Err` means `out` is not exactly one slot. Publish [`Self::metrics`] before
    /// propagating it, so `/state`'s last sample stays honest.
    pub fn fill_period(&mut self, out: &mut [ProgramSample]) -> Result<()> {
        let served = self.reader.read_period(out)? > 0;
        self.last_period_served = served;
        if served {
            self.served_periods += 1;
        } else if !self.logged_first_starvation {
            // Once per process, so a dry producer cannot spam the journal.
            log::warn!(
                "event=outputd.dac_content.starved transport=ring action=emit_silence \
                 detail=D4: the return lane has no fallback source"
            );
            self.logged_first_starvation = true;
        }
        self.channel.apply(out);
        Ok(())
    }

    pub fn metrics(&self) -> DacContentMetrics {
        DacContentMetrics {
            serving_fifo: self.last_period_served,
            fifo_periods: self.served_periods,
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::time::{SystemTime, UNIX_EPOCH};

    /// One S16 wire sample at the program spine's scale.
    fn w(sample: i16) -> ProgramSample {
        jasper_pcm::widen_i16_to_i32(sample)
    }

    fn wv(samples: &[i16]) -> Vec<ProgramSample> {
        samples.iter().copied().map(w).collect()
    }

    #[test]
    fn channel_pick_parses_the_channel_split_vocabulary() {
        assert_eq!(ChannelPick::parse(""), Ok(ChannelPick::Stereo));
        assert_eq!(ChannelPick::parse("stereo"), Ok(ChannelPick::Stereo));
        assert_eq!(ChannelPick::parse("LEFT"), Ok(ChannelPick::Left));
        assert_eq!(ChannelPick::parse("right"), Ok(ChannelPick::Right));
        assert_eq!(ChannelPick::parse("mono"), Ok(ChannelPick::Mono));
        assert!(ChannelPick::parse("sub").is_err());
        assert!(ChannelPick::parse("both").is_err());
    }

    #[test]
    fn channel_pick_left_right_duplicate_and_mono_averages_clip_safe() {
        let mut p = wv(&[100, -200, 1000, 2000]);
        ChannelPick::Left.apply(&mut p);
        assert_eq!(p, wv(&[100, 100, 1000, 1000]));

        let mut p = wv(&[100, -200, 1000, 2000]);
        ChannelPick::Right.apply(&mut p);
        assert_eq!(p, wv(&[-200, -200, 2000, 2000]));

        let mut p = wv(&[100, -200, i16::MAX, i16::MAX]);
        ChannelPick::Mono.apply(&mut p);
        assert_eq!(p[0], w(-50));
        assert_eq!(p[1], w(-50));
        // Full-scale L==R averages back to full scale, no overflow.
        assert_eq!(p[2], w(i16::MAX));
        assert_eq!(p[3], w(i16::MAX));

        let mut p = wv(&[1, 2, 3, 4]);
        ChannelPick::Stereo.apply(&mut p);
        assert_eq!(p, wv(&[1, 2, 3, 4]));
    }

    #[test]
    fn mono_average_cannot_overflow_at_the_spine_rails() {
        // An i32 sum would wrap a correlated full-scale pair to OPPOSITE polarity.
        let mut p = [ProgramSample::MAX, ProgramSample::MAX];
        ChannelPick::Mono.apply(&mut p);
        assert_eq!(p, [ProgramSample::MAX, ProgramSample::MAX]);

        let mut p = [ProgramSample::MIN, ProgramSample::MIN];
        ChannelPick::Mono.apply(&mut p);
        assert_eq!(p, [ProgramSample::MIN, ProgramSample::MIN]);

        let mut p = [ProgramSample::MAX, ProgramSample::MIN];
        ChannelPick::Mono.apply(&mut p);
        assert_eq!(p, [0, 0]);
    }

    use jasper_ring::{Geometry, TestRingWriter, SAMPLE_FORMAT_S16LE, SAMPLE_FORMAT_S32LE};

    /// 4-frame periods keep the byte math tiny: 16 bytes per period.
    const TEST_PERIOD_FRAMES: u32 = 4;

    fn temp_ring_path(tag: &str) -> std::path::PathBuf {
        let nonce = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap()
            .as_nanos();
        let dir = std::env::temp_dir().join(format!(
            "jts-dac-content-ring-{tag}-{}-{nonce}",
            std::process::id()
        ));
        std::fs::create_dir_all(&dir).unwrap();
        dir.join("dac-content.ring")
    }

    struct TempRing {
        path: std::path::PathBuf,
    }

    impl TempRing {
        fn create(tag: &str) -> Self {
            Self {
                path: temp_ring_path(tag),
            }
        }

        fn path_str(&self) -> &str {
            self.path.to_str().unwrap()
        }
    }

    impl Drop for TempRing {
        fn drop(&mut self) {
            let _ = std::fs::remove_file(&self.path);
            if let Some(p) = self.path.parent() {
                let _ = std::fs::remove_dir(p);
            }
        }
    }

    fn ring_geometry(period_frames: u32, n_slots: u32) -> Geometry {
        Geometry {
            rate: jasper_pcm::SAMPLE_RATE,
            channels: 2,
            sample_format: SAMPLE_FORMAT_S16LE,
            period_frames,
            n_slots,
        }
    }

    fn ring_source(ring: &TempRing, channel: ChannelPick) -> DacContentSource {
        DacContentSource::ring(ring.path_str(), channel, TEST_PERIOD_FRAMES, 2).unwrap()
    }

    #[test]
    fn ring_consumes_exactly_one_slot_per_period() {
        let ring = TempRing::create("one-slot");
        let mut src = ring_source(&ring, ChannelPick::Stereo);
        let mut writer =
            TestRingWriter::create_or_attach(ring.path_str(), ring_geometry(TEST_PERIOD_FRAMES, 2))
                .unwrap();

        assert!(writer.try_publish_slot(&[1i16; 8]));
        assert!(writer.try_publish_slot(&[2i16; 8]));

        let mut out = vec![0 as ProgramSample; 8];
        src.fill_period(&mut out).unwrap();
        assert_eq!(out, vec![w(1); 8], "first period must take the first slot");
        src.fill_period(&mut out).unwrap();
        assert_eq!(
            out,
            vec![w(2); 8],
            "second period must take the second slot"
        );

        let m = src.metrics();
        assert_eq!(m.fifo_periods, 2);
        assert!(m.serving_fifo);
    }

    #[test]
    fn ring_starvation_is_silence_and_counts() {
        let ring = TempRing::create("starve");
        let mut src = ring_source(&ring, ChannelPick::Stereo);
        let mut writer =
            TestRingWriter::create_or_attach(ring.path_str(), ring_geometry(TEST_PERIOD_FRAMES, 2))
                .unwrap();
        assert!(writer.try_publish_slot(&[i16::MAX; 8]));

        let mut out = vec![0 as ProgramSample; 8];
        src.fill_period(&mut out).unwrap();
        assert_eq!(out, vec![w(i16::MAX); 8]);
        assert!(src.metrics().serving_fifo);

        // No replay of the loud period just served.
        for i in 1..=3 {
            src.fill_period(&mut out).unwrap();
            assert_eq!(
                out,
                vec![0 as ProgramSample; 8],
                "period {i} must be silent"
            );
            let m = src.metrics();
            assert!(!m.serving_fifo);
            assert_eq!(m.fifo_periods, 1);
        }
    }

    /// `main` maps this class to a park (exit 78).
    #[test]
    fn ring_geometry_mismatch_is_refused_typed() {
        let cases: [(&str, Geometry); 3] = [
            ("period", ring_geometry(TEST_PERIOD_FRAMES * 2, 2)),
            ("slots", ring_geometry(TEST_PERIOD_FRAMES, 4)),
            (
                "format",
                Geometry {
                    sample_format: SAMPLE_FORMAT_S32LE,
                    ..ring_geometry(TEST_PERIOD_FRAMES, 2)
                },
            ),
        ];
        for (label, written) in cases {
            let ring = TempRing::create(&format!("mismatch-{label}"));
            let _writer =
                jasper_ring::RingWriter::create_or_attach(ring.path_str(), written).unwrap();
            let err = match DacContentSource::ring(
                ring.path_str(),
                ChannelPick::Stereo,
                TEST_PERIOD_FRAMES,
                2,
            ) {
                Ok(_) => panic!("{label} mismatch must be refused"),
                Err(e) => e,
            };
            assert_eq!(err.kind(), io::ErrorKind::InvalidData, "{label}");
        }
    }

    #[test]
    fn the_pick_reaches_the_dac_through_the_ring() {
        let wire: [i16; 8] = [100, -200, 3000, -4000, i16::MAX, i16::MIN, 0, 7];
        for pick in [
            ChannelPick::Stereo,
            ChannelPick::Left,
            ChannelPick::Right,
            ChannelPick::Mono,
        ] {
            let ring = TempRing::create(&format!("pick-{}", pick.as_str()));
            let mut src = ring_source(&ring, pick);
            let mut writer = TestRingWriter::create_or_attach(
                ring.path_str(),
                ring_geometry(TEST_PERIOD_FRAMES, 2),
            )
            .unwrap();
            assert!(writer.try_publish_slot(&wire));

            let mut out = vec![0 as ProgramSample; 8];
            src.fill_period(&mut out).unwrap();
            assert!(src.metrics().serving_fifo, "{}", pick.as_str());

            let mut expected = wv(&wire);
            pick.apply(&mut expected);
            assert_eq!(out, expected, "pick {}", pick.as_str());
        }
    }

    #[test]
    fn a_starved_period_replaces_the_callers_buffer_with_silence() {
        let ring = TempRing::create("starved-silence");
        let mut src = ring_source(&ring, ChannelPick::Stereo);
        let mut out = vec![w(12_345); (TEST_PERIOD_FRAMES as usize) * 2];
        src.fill_period(&mut out).unwrap();
        assert_eq!(out, vec![0 as ProgramSample; 8]);
        let m = src.metrics();
        assert!(!m.serving_fifo);
        assert_eq!(m.fifo_periods, 0);
    }
}
