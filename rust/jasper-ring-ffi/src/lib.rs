// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

//! SPIKE: the ring protocol of `jasper-ring` behind the C ABI declared in
//! `c/jts-ring-ioplug/jts_ring_rs.h`.
//!
//! Panic policy: no entry point may unwind into the ALSA host process. Every
//! length and pointer the crate would assert on is checked here first and
//! returned as `-EINVAL`; the workspace release profile is `panic = "abort"`,
//! and since Rust 1.81 an unwind out of an `extern "C"` fn aborts.

use std::ffi::{c_char, c_int, c_void, CStr};
use std::io;

use jasper_ring::{Geometry, PublishOutcome, RingReader, RingWriter, SlotRead};

#[repr(C)]
pub struct JtsRsGeometry {
    pub rate: u32,
    pub channels: u32,
    pub sample_format: u32,
    pub period_frames: u32,
    pub n_slots: u32,
}

#[repr(C)]
pub struct JtsRsWriterCounters {
    pub published_slots: u64,
    pub drop_no_reader: u64,
    pub full_waits: u64,
    pub stuck_reader_drops: u64,
}

#[repr(C)]
pub struct JtsRsReaderCounters {
    pub frames_read_slots: u64,
    pub empty_reads: u64,
    pub startup_empty_reads: u64,
    pub reader_resyncs: u64,
    pub epoch_resets: u64,
}

pub struct JtsRsWriter {
    inner: RingWriter,
    slot_bytes: usize,
}

pub struct JtsRsReader {
    inner: RingReader,
    slot_bytes: usize,
}

fn neg_errno(e: &io::Error) -> c_int {
    -e.raw_os_error().unwrap_or(libc::EINVAL)
}

/// # Safety
/// `path` is NUL-terminated or null; `g` is valid or null.
unsafe fn open_args(
    path: *const c_char,
    g: *const JtsRsGeometry,
) -> Result<(String, Geometry, usize), c_int> {
    if path.is_null() || g.is_null() {
        return Err(-libc::EINVAL);
    }
    let path = CStr::from_ptr(path)
        .to_str()
        .map_err(|_| -libc::EINVAL)?
        .to_owned();
    let g = &*g;
    let geometry = Geometry {
        rate: g.rate,
        channels: g.channels,
        sample_format: g.sample_format,
        period_frames: g.period_frames,
        n_slots: g.n_slots,
    };
    geometry.validate_self().map_err(|e| neg_errno(&e))?;
    let slot_bytes = geometry.slot_bytes().map_err(|e| neg_errno(&e))?;
    Ok((path, geometry, slot_bytes))
}

/// 0 or -errno; `*out` is set on 0.
///
/// # Safety
/// `path` is NUL-terminated; `g` and `out` are valid.
#[no_mangle]
pub unsafe extern "C" fn jts_rs_writer_open(
    path: *const c_char,
    g: *const JtsRsGeometry,
    out: *mut *mut JtsRsWriter,
) -> c_int {
    if out.is_null() {
        return -libc::EINVAL;
    }
    let (path, geometry, slot_bytes) = match open_args(path, g) {
        Ok(v) => v,
        Err(rc) => return rc,
    };
    match RingWriter::create_or_attach_exclusive(&path, geometry) {
        Ok(inner) => {
            *out = Box::into_raw(Box::new(JtsRsWriter { inner, slot_bytes }));
            0
        }
        Err(e) => neg_errno(&e),
    }
}

/// 0 published, 1 dropped (no live reader, or a stuck one), -EINVAL on a
/// buffer that is not one slot.
///
/// # Safety
/// `w` came from `jts_rs_writer_open`; `slot` holds `len` bytes.
#[no_mangle]
pub unsafe extern "C" fn jts_rs_writer_publish(
    w: *mut JtsRsWriter,
    slot: *const c_void,
    len: usize,
) -> c_int {
    let Some(w) = w.as_mut() else {
        return -libc::EINVAL;
    };
    if slot.is_null() || len != w.slot_bytes {
        return -libc::EINVAL;
    }
    let payload = std::slice::from_raw_parts(slot as *const u8, len);
    match w.inner.publish_bytes(payload) {
        PublishOutcome::Published => 0,
        _ => 1,
    }
}

/// # Safety
/// `w` came from `jts_rs_writer_open`.
#[no_mangle]
pub unsafe extern "C" fn jts_rs_writer_occupancy_slots(w: *const JtsRsWriter) -> u64 {
    w.as_ref().map_or(0, |w| w.inner.occupancy_slots())
}

/// # Safety
/// `w` came from `jts_rs_writer_open`.
#[no_mangle]
pub unsafe extern "C" fn jts_rs_writer_reader_is_live(w: *const JtsRsWriter) -> c_int {
    w.as_ref()
        .map_or(0, |w| c_int::from(w.inner.reader_liveness().live))
}

/// 1 if a publish would not wait: there is space, or no live reader.
///
/// # Safety
/// `w` came from `jts_rs_writer_open`.
#[no_mangle]
pub unsafe extern "C" fn jts_rs_writer_can_accept(w: *const JtsRsWriter) -> c_int {
    let Some(w) = w.as_ref() else {
        return 0;
    };
    let space = w.inner.occupancy_slots() < u64::from(w.inner.geometry().n_slots);
    c_int::from(space || !w.inner.reader_liveness().live)
}

/// # Safety
/// `w` came from `jts_rs_writer_open`; `out` is valid.
#[no_mangle]
pub unsafe extern "C" fn jts_rs_writer_counters(
    w: *const JtsRsWriter,
    out: *mut JtsRsWriterCounters,
) {
    let (Some(w), Some(out)) = (w.as_ref(), out.as_mut()) else {
        return;
    };
    let m = w.inner.metrics();
    *out = JtsRsWriterCounters {
        published_slots: m.published_slots,
        drop_no_reader: m.drop_no_reader,
        full_waits: m.full_waits,
        stuck_reader_drops: m.stuck_reader_drops,
    };
}

/// # Safety
/// `w` came from `jts_rs_writer_open` and is not used again.
#[no_mangle]
pub unsafe extern "C" fn jts_rs_writer_close(w: *mut JtsRsWriter) {
    if !w.is_null() {
        drop(Box::from_raw(w));
    }
}

/// 0 or -errno; `*out` is set on 0.
///
/// # Safety
/// `path` is NUL-terminated; `g` and `out` are valid.
#[no_mangle]
pub unsafe extern "C" fn jts_rs_reader_open(
    path: *const c_char,
    g: *const JtsRsGeometry,
    out: *mut *mut JtsRsReader,
) -> c_int {
    if out.is_null() {
        return -libc::EINVAL;
    }
    let (path, geometry, slot_bytes) = match open_args(path, g) {
        Ok(v) => v,
        Err(rc) => return rc,
    };
    match RingReader::create_or_attach(&path, geometry) {
        Ok(inner) => {
            *out = Box::into_raw(Box::new(JtsRsReader { inner, slot_bytes }));
            0
        }
        Err(e) => neg_errno(&e),
    }
}

/// 1 filled, 0 empty (`out` zeroed), -EINVAL on a buffer that is not one slot.
///
/// # Safety
/// `r` came from `jts_rs_reader_open`; `out` holds `len` bytes.
#[no_mangle]
pub unsafe extern "C" fn jts_rs_reader_consume(
    r: *mut JtsRsReader,
    out: *mut c_void,
    len: usize,
) -> c_int {
    let Some(r) = r.as_mut() else {
        return -libc::EINVAL;
    };
    if out.is_null() || len != r.slot_bytes {
        return -libc::EINVAL;
    }
    let buf = std::slice::from_raw_parts_mut(out as *mut u8, len);
    match r.inner.try_consume_slot_bytes(buf) {
        SlotRead::Filled => 1,
        SlotRead::Empty => 0,
    }
}

/// # Safety
/// `r` came from `jts_rs_reader_open`.
#[no_mangle]
pub unsafe extern "C" fn jts_rs_reader_resync_if_overrun(r: *mut JtsRsReader) -> c_int {
    r.as_mut()
        .map_or(0, |r| c_int::from(r.inner.resync_if_overrun()))
}

/// # Safety
/// `r` came from `jts_rs_reader_open`.
#[no_mangle]
pub unsafe extern "C" fn jts_rs_reader_occupancy_slots(r: *const JtsRsReader) -> u64 {
    r.as_ref().map_or(0, |r| r.inner.occupancy_slots())
}

/// # Safety
/// `r` came from `jts_rs_reader_open`.
#[no_mangle]
pub unsafe extern "C" fn jts_rs_reader_writer_is_live(r: *mut JtsRsReader) -> c_int {
    r.as_mut()
        .map_or(0, |r| c_int::from(r.inner.writer_is_live()))
}

/// # Safety
/// `r` came from `jts_rs_reader_open`; `out` is valid.
#[no_mangle]
pub unsafe extern "C" fn jts_rs_reader_counters(
    r: *const JtsRsReader,
    out: *mut JtsRsReaderCounters,
) {
    let (Some(r), Some(out)) = (r.as_ref(), out.as_mut()) else {
        return;
    };
    let m = r.inner.metrics();
    *out = JtsRsReaderCounters {
        frames_read_slots: m.frames_read_slots,
        empty_reads: m.empty_reads,
        startup_empty_reads: m.startup_empty_reads,
        reader_resyncs: m.reader_resyncs,
        epoch_resets: m.epoch_resets,
    };
}

/// # Safety
/// `r` came from `jts_rs_reader_open` and is not used again.
#[no_mangle]
pub unsafe extern "C" fn jts_rs_reader_close(r: *mut JtsRsReader) {
    if !r.is_null() {
        drop(Box::from_raw(r));
    }
}
