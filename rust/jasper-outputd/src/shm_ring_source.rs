// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

//! The READER half of Ring B, the one central transport from CamillaDSP to the DAC
//! (ADR-0100); the writer is the C ioplug (`c/jts-ring-ioplug/`). outputd calls
//! [`ShmRingSource::read_period`] once per DAC period; it NEVER blocks, because the
//! DAC's blocking write is the pacer.

use std::io;

use anyhow::Result;
use jasper_ring::{
    Geometry, RingMetrics, RingReader, SlotRead, SAMPLE_FORMAT_S16LE, SAMPLE_FORMAT_S32LE,
};

use crate::types::{widen_period, SampleFormat};
use jasper_pcm::ProgramSample;

// One identity check per ~1 s keeps the DAC period loop syscall-free otherwise (#5266).
const LINK_CHECK_INTERVAL_FRAMES: u32 = jasper_pcm::SAMPLE_RATE;

fn link_check_periods(period_frames: u32) -> u32 {
    LINK_CHECK_INTERVAL_FRAMES.div_ceil(period_frames.max(1))
}

/// [`ShmRingSource::read_period`]'s wide path copies the wire's little-endian bytes
/// straight into the program period, which is an identity only on a little-endian host.
// PANIC-AUDITED: const context: a big-endian target fails to build, so this never runs
const _: () = assert!(cfg!(target_endian = "little"), "the ring wire is LE");

/// Which read path a period takes; fixed at attach.
#[derive(Debug, Clone, Copy)]
enum WireKind {
    S16,
    S32,
}

/// Map a declared [`SampleFormat`] onto the ring's format id and read path. No `_ =>`
/// arm: it would silently answer for a width the ring cannot carry.
fn ring_wire(format: SampleFormat) -> io::Result<(u32, WireKind)> {
    match format {
        SampleFormat::S16Le => Ok((SAMPLE_FORMAT_S16LE, WireKind::S16)),
        SampleFormat::S32Le => Ok((SAMPLE_FORMAT_S32LE, WireKind::S32)),
        SampleFormat::S24_3Le => Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "the SHM ring has no S24_3LE wire",
        )),
    }
}

/// The little-endian wire bytes an `S32LE` slot carries.
///
/// **Deliberately monomorphic in [`ProgramSample`]:** an `&mut [i16]` would give a view
/// HALF the slot's length, filled short with every counter still reporting a filled
/// slot.
fn program_bytes_mut(samples: &mut [ProgramSample]) -> &mut [u8] {
    let bytes = std::mem::size_of_val(samples);
    // SAFETY: `ProgramSample` is `i32`: no padding and no invalid bit patterns, so
    // every byte is initialized both ways. The `&mut` borrow lives as long as the view,
    // so nothing aliases it, and the length is the slice's own.
    unsafe { std::slice::from_raw_parts_mut(samples.as_mut_ptr() as *mut u8, bytes) }
}

pub struct ShmRingSource {
    reader: RingReader,
    periods_until_link_check: u32,
    link_recovery_pending: bool,
    samples_per_slot: usize,
    kind: WireKind,
    /// The attached wire, for STATUS; attach refused any ring that differs from it.
    format: SampleFormat,
    channels: u16,
    /// One S16 period, allocated ONCE at construction; empty on a wide ring, because
    /// outputd runs `mlockall`.
    s16_scratch: Vec<i16>,
}

impl ShmRingSource {
    /// Attach to (or create) the ring at `path`. The rate is pinned at 48 kHz; format
    /// and channels are the caller's declaration. Attach compares every geometry field
    /// and refuses a mismatch; the caller maps that to exit 78, so systemd parks
    /// instead of reboot-looping.
    pub fn new(
        path: &str,
        period_frames: u32,
        channels: u16,
        format: SampleFormat,
        n_slots: u32,
    ) -> io::Result<Self> {
        let (sample_format, kind) = ring_wire(format)?;
        let geometry = Geometry {
            rate: jasper_pcm::SAMPLE_RATE,
            channels: u32::from(channels),
            sample_format,
            period_frames,
            n_slots,
        };
        let reader = RingReader::create_or_attach(path, geometry)?;
        let samples_per_slot = geometry.samples_per_slot();
        let s16_scratch = match kind {
            WireKind::S16 => vec![0i16; samples_per_slot],
            WireKind::S32 => Vec::new(),
        };
        Ok(Self {
            reader,
            periods_until_link_check: link_check_periods(period_frames),
            link_recovery_pending: false,
            samples_per_slot,
            kind,
            format,
            channels,
            s16_scratch,
        })
    }

    pub fn path(&self) -> &str {
        self.reader.path()
    }

    pub fn metrics(&self) -> RingMetrics {
        self.reader.metrics()
    }

    pub fn wire_format(&self) -> SampleFormat {
        self.format
    }

    pub fn channels(&self) -> u16 {
        self.channels
    }

    fn check_linked_path(&mut self) {
        if self.periods_until_link_check > 1 {
            self.periods_until_link_check -= 1;
            return;
        }
        self.periods_until_link_check = link_check_periods(self.reader.geometry().period_frames);

        match self.reader.owns_linked_path() {
            Ok(true) => {
                if self.link_recovery_pending {
                    log::info!(
                        "event=outputd.shm_ring.link_restored path={} action=keep_reader",
                        self.reader.path()
                    );
                    self.link_recovery_pending = false;
                }
            }
            Ok(false) => {
                let replacement =
                    RingReader::try_attach_existing(self.reader.path(), self.reader.geometry());
                match replacement {
                    Ok(reader) => {
                        self.reader = reader;
                        self.link_recovery_pending = false;
                        log::info!(
                            "event=outputd.shm_ring.reattached path={} action=read_current_inode",
                            self.reader.path()
                        );
                    }
                    Err(error) => self.note_link_failure(&error),
                }
            }
            Err(error) => self.note_link_failure(&error),
        }
    }

    fn note_link_failure(&mut self, error: &io::Error) {
        if self.link_recovery_pending {
            return;
        }
        self.link_recovery_pending = true;
        log::warn!(
            "event=outputd.shm_ring.reattach_pending path={} action=retry error={error}",
            self.reader.path()
        );
    }

    /// Try to consume one slot into `out`. Returns the frame count; an empty ring
    /// zero-fills and returns 0. Never blocks. Once per ~1 s the reader checks whether
    /// its mapping still owns the linked path and attempts one immediate existing-file
    /// attach.
    ///
    /// `Err` is a caller fault only: `out` is not one slot. It is a `bail!`, not a
    /// `debug_assert`, because `copy_slot_bytes` clamps to the shorter side and would
    /// give a short or stale period with every counter still reporting a filled slot.
    ///
    /// An S16LE slot widens by `<< 16` through [`widen_period`]; an S32LE slot is
    /// already [`ProgramSample`], so it is copied unchanged.
    pub fn read_period(&mut self, out: &mut [ProgramSample]) -> Result<usize> {
        if out.len() != self.samples_per_slot {
            anyhow::bail!(
                "outputd ring period is {} samples but the slot is {}; writing \
                 that would emit a short or stale period",
                out.len(),
                self.samples_per_slot
            );
        }
        self.check_linked_path();
        let read = match self.kind {
            WireKind::S16 => {
                let read = self.reader.try_consume_slot(&mut self.s16_scratch);
                widen_period(&self.s16_scratch, out)?;
                read
            }
            WireKind::S32 => self.reader.try_consume_slot_bytes(program_bytes_mut(out)),
        };
        Ok(match read {
            SlotRead::Filled => self.reader.geometry().period_frames as usize,
            SlotRead::Empty => 0,
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use jasper_ring::{PublishOutcome, RingWriter, TestRingWriter};
    use std::sync::atomic::{AtomicU64, Ordering};

    static SEQ: AtomicU64 = AtomicU64::new(0);

    fn tmp_path() -> String {
        let dir = std::env::temp_dir().join(format!(
            "outputd-shm-ring-{}-{}",
            std::process::id(),
            SEQ.fetch_add(1, Ordering::Relaxed)
        ));
        std::fs::create_dir_all(&dir).unwrap();
        dir.join("content.ring").to_string_lossy().into_owned()
    }

    fn cleanup(path: &str) {
        let _ = std::fs::remove_file(path);
        if let Some(p) = std::path::Path::new(path).parent() {
            let _ = std::fs::remove_dir(p);
        }
    }

    fn narrow(path: &str) -> ShmRingSource {
        ShmRingSource::new(path, 128, 2, SampleFormat::S16Le, 2).unwrap()
    }

    /// `TestRingWriter` publishes only S16 samples, so a wide ring needs the product
    /// writer's byte entry point.
    fn byte_writer(path: &str, geometry: Geometry) -> RingWriter {
        RingWriter::create_or_attach(path, geometry).unwrap()
    }

    #[test]
    fn empty_ring_is_silence_with_startup_counter() {
        let path = tmp_path();
        let mut src = narrow(&path);
        let mut out = vec![5 as ProgramSample; 256];
        assert_eq!(src.read_period(&mut out).unwrap(), 0);
        assert!(out.iter().all(|&s| s == 0));
        assert_eq!(src.metrics().startup_empty_reads, 1);
        assert_eq!(src.metrics().empty_reads, 0);
        cleanup(&path);
    }

    #[test]
    fn consumes_a_published_slot() {
        let path = tmp_path();
        let mut src = narrow(&path);
        let mut writer = TestRingWriter::create_or_attach(&path, src.reader.geometry()).unwrap();
        let payload: Vec<i16> = (0..256).map(|i| i as i16).collect();
        assert!(writer.try_publish_slot(&payload));

        let mut out = vec![0 as ProgramSample; 256];
        assert_eq!(src.read_period(&mut out).unwrap(), 128);
        let widened: Vec<ProgramSample> = payload
            .iter()
            .map(|&s| (s as ProgramSample) << 16)
            .collect();
        assert_eq!(out, widened);
        assert_eq!(src.metrics().frames_read, 128);
        // Next period is empty again -> steady-state empty counter.
        assert_eq!(src.read_period(&mut out).unwrap(), 0);
        assert_eq!(src.metrics().empty_reads, 1);
        cleanup(&path);
    }

    #[test]
    fn follows_a_replaced_ring_after_ready_missing_or_invalid_successors() {
        #[derive(Debug, Clone, Copy)]
        enum Successor {
            Ready,
            Missing,
            Invalid,
        }

        for successor in [Successor::Ready, Successor::Missing, Successor::Invalid] {
            let path = tmp_path();
            let mut src = narrow(&path);
            let geometry = src.reader.geometry();
            let mut old_writer = byte_writer(&path, geometry);
            let old_wire = vec![1u8; geometry.slot_bytes().unwrap()];
            let new_wire = vec![2u8; geometry.slot_bytes().unwrap()];
            let periods = link_check_periods(geometry.period_frames);

            std::fs::remove_file(&path).unwrap();
            let mut successor_writer = match successor {
                Successor::Ready => Some(byte_writer(&path, geometry)),
                Successor::Missing => None,
                Successor::Invalid => Some(byte_writer(
                    &path,
                    Geometry {
                        period_frames: geometry.period_frames / 2,
                        ..geometry
                    },
                )),
            };

            let mut out = vec![0 as ProgramSample; geometry.samples_per_slot()];
            for period in 0..periods {
                assert_eq!(
                    old_writer.publish_bytes(&old_wire),
                    PublishOutcome::Published,
                    "{successor:?} period {period}"
                );
                let read = src.read_period(&mut out).unwrap();
                if matches!(successor, Successor::Ready) && period + 1 == periods {
                    assert_eq!(read, 0, "{successor:?}");
                } else {
                    assert_eq!(read, geometry.period_frames as usize, "{successor:?}");
                }
            }

            if !matches!(successor, Successor::Ready) {
                assert_eq!(
                    old_writer.reader_liveness().pid,
                    u64::from(std::process::id()),
                    "{successor:?} must keep the valid old mapping"
                );
                drop(successor_writer.take());
                if std::path::Path::new(&path).exists() {
                    std::fs::remove_file(&path).unwrap();
                }
                successor_writer = Some(byte_writer(&path, geometry));

                for period in 0..periods {
                    assert_eq!(
                        old_writer.publish_bytes(&old_wire),
                        PublishOutcome::Published,
                        "{successor:?} recovery period {period}"
                    );
                    let read = src.read_period(&mut out).unwrap();
                    if period + 1 == periods {
                        assert_eq!(read, 0, "{successor:?}");
                    } else {
                        assert_eq!(read, geometry.period_frames as usize, "{successor:?}");
                    }
                }
            }

            let mut successor_writer = successor_writer.unwrap();
            assert!(src.reader.owns_linked_path().unwrap(), "{successor:?}");
            assert_eq!(old_writer.reader_liveness().pid, 0, "{successor:?}");
            assert_eq!(src.metrics().frames_read_slots, 0, "{successor:?}");
            assert_eq!(src.metrics().startup_empty_reads, 1, "{successor:?}");
            let successor_liveness = successor_writer.reader_liveness();
            assert_eq!(
                successor_liveness.pid,
                u64::from(std::process::id()),
                "{successor:?}"
            );
            assert!(successor_liveness.live, "{successor:?}");
            assert_eq!(
                successor_writer.publish_bytes(&new_wire),
                PublishOutcome::Published,
                "{successor:?}"
            );
            assert_eq!(
                src.read_period(&mut out).unwrap(),
                geometry.period_frames as usize,
                "{successor:?}"
            );
            assert_eq!(src.metrics().frames_read_slots, 1, "{successor:?}");
            cleanup(&path);
        }
    }

    #[test]
    fn occupancy_visible_in_metrics() {
        let path = tmp_path();
        let mut src = narrow(&path);
        let mut writer = TestRingWriter::create_or_attach(&path, src.reader.geometry()).unwrap();
        let payload = vec![1i16; 256];
        assert!(writer.try_publish_slot(&payload));
        assert!(writer.try_publish_slot(&payload));
        let mut out = vec![0 as ProgramSample; 256];
        src.read_period(&mut out).unwrap();
        assert_eq!(src.metrics().occupancy, 1); // 2 written, 1 read
        cleanup(&path);
    }

    #[test]
    fn geometry_mismatch_is_a_hard_error() {
        let path = tmp_path();
        let g = Geometry {
            rate: jasper_pcm::SAMPLE_RATE,
            channels: 2,
            sample_format: SAMPLE_FORMAT_S16LE,
            period_frames: 128,
            n_slots: 2,
        };
        let _writer = TestRingWriter::create_or_attach(&path, g).unwrap();
        let err = match ShmRingSource::new(&path, 256, 2, SampleFormat::S16Le, 2) {
            Ok(_) => panic!("geometry mismatch must be a hard error"),
            Err(e) => e,
        };
        assert_eq!(err.kind(), io::ErrorKind::InvalidData);
        cleanup(&path);
    }

    /// The two rings differ from their reader on NOTHING except the wire width; without
    /// the field-by-field compare the reader would take the writer's bytes at the wrong
    /// stride.
    #[test]
    fn a_format_mismatch_refuses_to_attach_in_either_direction() {
        for (ring_format, declared) in [
            (SAMPLE_FORMAT_S16LE, SampleFormat::S32Le),
            (SAMPLE_FORMAT_S32LE, SampleFormat::S16Le),
        ] {
            let path = tmp_path();
            let g = Geometry {
                rate: jasper_pcm::SAMPLE_RATE,
                channels: 2,
                sample_format: ring_format,
                period_frames: 128,
                n_slots: 2,
            };
            let _writer = byte_writer(&path, g);
            let err = match ShmRingSource::new(&path, 128, 2, declared, 2) {
                Ok(_) => panic!("format mismatch must be a hard error (ring={ring_format})"),
                Err(e) => e,
            };
            // `main` maps this class to exit 78.
            assert_eq!(err.kind(), io::ErrorKind::InvalidData, "ring={ring_format}");
            cleanup(&path);
        }
    }

    /// Pins the `<< 16` shift, both rails and the sign, NOT the byte order: writer and
    /// reader share the crate's S16-typed view, so a swap would be symmetric.
    #[test]
    fn golden_s16_slot_reaches_the_spine_left_justified() {
        let path = tmp_path();
        let mut src = ShmRingSource::new(&path, 4, 2, SampleFormat::S16Le, 2).unwrap();
        let mut writer = TestRingWriter::create_or_attach(&path, src.reader.geometry()).unwrap();
        // Both rails, both signs, and values a truncation or a half-shift would move.
        let payload: Vec<i16> = vec![i16::MAX, i16::MIN, 1, -1, 0, 0x0100, 0x3412, 0x00FF];
        assert!(writer.try_publish_slot(&payload));

        let mut out = vec![0 as ProgramSample; 8];
        assert_eq!(src.read_period(&mut out).unwrap(), 4);
        assert_eq!(
            out,
            vec![
                0x7FFF_0000u32 as ProgramSample,
                i32::MIN,
                0x0001_0000,
                0xFFFF_0000u32 as ProgramSample,
                0x0000_0000,
                0x0100_0000,
                0x3412_0000,
                0x00FF_0000,
            ]
        );
        cleanup(&path);
    }

    /// The S32 wire's samples arrive as written, with no shift.
    #[test]
    fn golden_s32_slot_bytes_reach_the_spine_unshifted() {
        let path = tmp_path();
        let mut src = ShmRingSource::new(&path, 4, 2, SampleFormat::S32Le, 2).unwrap();
        let geometry = src.reader.geometry();
        let mut writer = byte_writer(&path, geometry);
        let period: Vec<ProgramSample> = vec![
            0x7FFF_0000u32 as ProgramSample,
            i32::MIN,
            0x0001_0000,
            0xFFFF_0000u32 as ProgramSample,
            0x0000_0000,
            0x0100_0000,
            0x3412_0000,
            0x00FF_0000,
        ];
        // Spelled as literal little-endian bytes: derived from `period` they would
        // agree with a byte-swapped reader.
        let wire: Vec<u8> = vec![
            0x00, 0x00, 0xFF, 0x7F, // 0x7FFF_0000
            0x00, 0x00, 0x00, 0x80, // i32::MIN
            0x00, 0x00, 0x01, 0x00, // 0x0001_0000
            0x00, 0x00, 0xFF, 0xFF, // 0xFFFF_0000
            0x00, 0x00, 0x00, 0x00, // 0
            0x00, 0x00, 0x00, 0x01, // 0x0100_0000
            0x00, 0x00, 0x12, 0x34, // 0x3412_0000
            0x00, 0x00, 0xFF, 0x00, // 0x00FF_0000
        ];
        assert_eq!(wire.len(), geometry.slot_bytes().unwrap());
        assert_eq!(writer.publish_bytes(&wire), PublishOutcome::Published);

        let mut out = vec![0 as ProgramSample; 8];
        assert_eq!(src.read_period(&mut out).unwrap(), 4);
        assert_eq!(out, period);
        cleanup(&path);
    }

    /// Both directions of wrong on each wire, in release too. See `read_period`.
    #[test]
    fn a_destination_that_is_not_one_slot_is_an_error_on_either_wire() {
        for (format, label) in [(SampleFormat::S16Le, "S16"), (SampleFormat::S32Le, "S32")] {
            let path = tmp_path();
            // 4 frames x 2 ch = 8 samples per slot.
            let mut src = ShmRingSource::new(&path, 4, 2, format, 2).unwrap();

            for wrong in [7usize, 9] {
                let mut out = vec![0 as ProgramSample; wrong];
                let err = match src.read_period(&mut out) {
                    Ok(_) => panic!("{label} wire must refuse a {wrong}-sample destination"),
                    Err(e) => e,
                };
                let text = err.to_string();
                assert!(
                    text.contains(&format!("ring period is {wrong} samples")),
                    "{label}: {text}"
                );
                assert!(text.contains("the slot is 8"), "{label}: {text}");
            }

            let mut out = vec![0 as ProgramSample; 8];
            assert_eq!(src.read_period(&mut out).unwrap(), 0, "{label}");
            cleanup(&path);
        }
    }

    /// outputd runs `mlockall`, so an unused staging would stay resident on every wide
    /// box.
    #[test]
    fn the_narrow_staging_is_one_period_and_a_wide_ring_carries_none() {
        let narrow_path = tmp_path();
        let narrow = ShmRingSource::new(&narrow_path, 128, 2, SampleFormat::S16Le, 2).unwrap();
        assert_eq!(narrow.s16_scratch.len(), 256);
        assert_eq!(narrow.wire_format(), SampleFormat::S16Le);
        assert_eq!(narrow.channels(), 2);
        cleanup(&narrow_path);

        let wide_path = tmp_path();
        let wide = ShmRingSource::new(&wide_path, 128, 6, SampleFormat::S32Le, 2).unwrap();
        assert!(wide.s16_scratch.is_empty());
        assert_eq!(wide.s16_scratch.capacity(), 0);
        assert_eq!(wide.wire_format(), SampleFormat::S32Le);
        assert_eq!(wide.channels(), 6);
        cleanup(&wide_path);
    }
}
