# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Ring assets, the plugin's build record, and header/config agreement."""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import TYPE_CHECKING

from jasper.fanin import ring_conf
from jasper.fanin import ring_header
from jasper.output.dac import latency_floor_for
from jasper.active_speaker.graph.ring_wire import resolve_ring_wire
from jasper.platform.env_file import read_env_file_text, read_value
from jasper.platform.json_fields import sha256_file

# lazy: import cost — keep ring asset readers import-cheap.
if TYPE_CHECKING:
    from jasper.output.topology import OutputTopology

# The aarch64 ALSA plugin dir the ioplug ``.so`` installs into
# (``deploy/lib/install/ring-platform.sh``).
RING_ALSA_PLUGIN_DIR = "/usr/lib/aarch64-linux-gnu/alsa-lib"
RING_IOPLUG_SO = "libasound_module_pcm_jts_ring.so"
RING_CONF_D = "/etc/alsa/conf.d/60-jts-ring.conf"
# tmpfs; ``deploy/tmpfiles/jts-ring.conf`` owns its mode and group.
RING_SHM_DIR = "/dev/shm/jts-ring"
# Basenames match the conf.d ``path`` values and the Rust defaults.
RING_A_PROGRAM_FILE = os.path.join(RING_SHM_DIR, "program.ring")
RING_B_CONTENT_FILE = os.path.join(RING_SHM_DIR, "content.ring")
# A THIRD file, never a re-use of Ring B's: the two rings coexist on an armed
# roleful box and carry different programs at different widths.
RING_ACTIVE_CONTENT_FILE = os.path.join(RING_SHM_DIR, "active-content.ring")
# The adjacent lock file whose EXCLUSIVE ``flock`` a C ioplug WRITER holds for
# the life of its mapping — ``JTS_RING_WRITER_LOCK_SUFFIX`` in
# ``c/jts-ring-ioplug/jts_ring_shm.h``.
#
# DISTINCT from ``.open.lock``, a TRANSACTION lock released as soon as
# create-or-attach completes. Only the writer lock answers "does a live writer
# own this ring": the Rust ``RingWriter`` and ``RingReader`` take the
# ``.open.lock`` and never this one, so an fd on a ``.writer.lock`` is a C writer
# and nothing else.
RING_WRITER_LOCK_SUFFIX = ".writer.lock"


def ring_writer_lock_path(ring_path: str) -> str:
    """The writer-lock file that guards ``ring_path``: exactly the inode
    ``acquire_writer_lock`` (``c/jts-ring-ioplug/jts_ring_shm.c``) holds."""
    return f"{ring_path}{RING_WRITER_LOCK_SUFFIX}"


def ring_ioplug_so_path(*, plugin_dir: str | None = None) -> str:
    """Absolute path of the installed ioplug ``.so``.

    ``plugin_dir=None`` resolves :data:`RING_ALSA_PLUGIN_DIR` at CALL time, not
    as a bound default, so a caller that repoints the module constant is honored.
    Every ``None`` default in this module follows that rule.
    """
    return os.path.join(
        RING_ALSA_PLUGIN_DIR if plugin_dir is None else plugin_dir, RING_IOPLUG_SO
    )


@dataclass(frozen=True)
class RingAssetPresence:
    """Which ring-platform assets are present on disk. Presence, not health."""

    so_present: bool
    conf_present: bool
    shm_dir_present: bool

    def missing(self) -> tuple[str, ...]:
        out: list[str] = []
        if not self.so_present:
            out.append(f"ioplug .so absent ({ring_ioplug_so_path()})")
        if not self.conf_present:
            out.append(f"conf.d absent ({RING_CONF_D})")
        if not self.shm_dir_present:
            out.append(f"{RING_SHM_DIR} absent")
        return tuple(out)


def ring_asset_presence(
    *,
    plugin_dir: str | None = None,
    conf_d: str | None = None,
    shm_dir: str | None = None,
) -> RingAssetPresence:
    return RingAssetPresence(
        so_present=os.path.exists(ring_ioplug_so_path(plugin_dir=plugin_dir)),
        conf_present=os.path.exists(RING_CONF_D if conf_d is None else conf_d),
        shm_dir_present=os.path.isdir(RING_SHM_DIR if shm_dir is None else shm_dir),
    )


# The sha256 of the plugin that the last good build installed (ring-platform.sh). A failed
# build deletes the record and leaves the old plugin in place, so a missing or different
# value means that an old plugin stands beside new daemons.
RING_IOPLUG_PROVENANCE = "/var/lib/jasper/ring-ioplug.provenance"
RING_PROVENANCE_SHA_KEY = "JTS_RING_IOPLUG_SHA256"


def recorded_ring_ioplug_sha256() -> str | None:
    """None when no usable record exists."""
    text, _err = read_env_file_text(RING_IOPLUG_PROVENANCE)
    return read_value(text or "", RING_PROVENANCE_SHA_KEY) or None


def ring_ioplug_so_sha256(*, plugin_dir: str | None = None) -> str | None:
    try:
        return sha256_file(ring_ioplug_so_path(plugin_dir=plugin_dir))
    except OSError:
        return None


def _load_topology_for_ring_wire(path: str | None) -> tuple[OutputTopology | None, str]:
    """Unreadable topology keeps the shipped stereo wire."""
    from jasper.output.topology import OutputTopologyError  # lazy: test boundary (tests/route/test_audio_runtime_plan.py)
    from jasper.output.topology_store import load_output_topology_strict  # lazy: import cost

    try:
        return load_output_topology_strict(path), "loaded"
    except (OutputTopologyError, OSError, ValueError):
        return None, "topology_unreadable"


def ring_conf_wire_report(
    *,
    profile_id: str,
    conf_d: str = "",
    output_topology: str | None = None,
    topology: OutputTopology | None = None,
) -> dict[str, str]:
    """Render the ring conf.d wire, only on a box with a declared DAC floor."""
    resolved_conf_d = conf_d or RING_CONF_D
    floor = latency_floor_for(profile_id) if profile_id else None
    if floor is None:
        return {
            "result": "skipped",
            "reason": "no_declared_floor",
            "conf": str(resolved_conf_d),
        }
    topology_reason = "loaded"
    if topology is None:
        topology, topology_reason = _load_topology_for_ring_wire(output_topology)
    outcome = ring_conf.render_ring_conf_wire(resolve_ring_wire(topology), conf_d=resolved_conf_d)
    report = {
        "result": "rendered" if outcome.changed else "unchanged",
        "period_frames": str(outcome.period_frames),
    }
    if outcome.previous_period_frames is not None:
        report["previous_period_frames"] = str(outcome.previous_period_frames)
    report["sample_format"] = str(outcome.sample_format)
    report["ring_a_channels"] = str(outcome.ring_a_channels)
    report["ring_b_channels"] = str(outcome.ring_b_channels)
    report["ring_active_channels"] = str(outcome.ring_active_channels)
    report["topology"] = topology_reason
    report["conf"] = str(outcome.conf_d)
    return report


@dataclass(frozen=True)
class RingHeaderCoherence:
    """Whether an ON-DISK ring file's header matches what the ioplug will attach.

    ``present`` is False when there is no coherent ring file to judge — NOT a
    mismatch: the writer reclaims such a file itself. ``ok`` is only meaningful
    when ``present``. ``axis`` names the FIRST axis that disagreed.
    """

    present: bool
    ok: bool = True
    axis: str = ""
    detail: str = ""


def ring_header_matches_conf(
    path: str,
    pcm_name: str,
    *,
    conf_d: str | None = None,
    expected_n_slots: int | None = None,
) -> RingHeaderCoherence:
    """Compare an on-disk ring header against its conf.d block, ALL FOUR axes.

    All four, because the Rust and C attach paths compare every one of
    ``n_slots``/``period_frames``/``sample_format``/``channels``
    field-by-field. A guard reading only slots and period would call a file
    coherent that the ioplug then refuses at arm.

    ``expected_n_slots`` overrides the conf.d's own value for the caller that has
    a better answer. An axis whose EXPECTED value is indeterminate is SKIPPED
    rather than guessed: the file or block could not be read at all, which is not
    evidence of a shear.
    """
    header = ring_header.read_ring_header(path)
    if not header.valid:
        return RingHeaderCoherence(present=False)

    conf_d = RING_CONF_D if conf_d is None else conf_d
    expected_slots = (
        expected_n_slots
        if expected_n_slots is not None
        else ring_conf.ring_conf_n_slots(pcm_name, conf_d)
    )
    expected_period = ring_conf.ring_conf_period_frames(conf_d)
    expected_format = ring_conf.ring_conf_format(pcm_name, conf_d)
    expected_channels = ring_conf.ring_conf_channels(pcm_name, conf_d)

    for axis, on_disk, expected in (
        ("n_slots", header.n_slots, expected_slots),
        ("period_frames", header.period_frames, expected_period),
        ("sample_format", header.sample_format_name, expected_format),
        ("channels", header.channels, expected_channels),
    ):
        if expected is None:
            continue
        if on_disk != expected:
            return RingHeaderCoherence(
                present=True,
                ok=False,
                axis=axis,
                detail=(
                    f"on-disk ring {path} has {axis}={on_disk} != expected "
                    f"{expected} (pcm.{pcm_name})"
                ),
            )
    return RingHeaderCoherence(
        present=True,
        ok=True,
        detail=(
            f"on-disk ring {path} matches pcm.{pcm_name} on n_slots, "
            "period_frames, sample_format and channels"
        ),
    )
