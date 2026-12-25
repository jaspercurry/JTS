# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Operator-declared measurement rig geometry.

JTS never measures the first bounce: :mod:`.gating` ends its window at the
bounce this geometry declares, and the entanglement floor is DERIVED from it
(#3502).
:meth:`DeclaredGeometry.save` is the single writer of :data:`DEFAULT_PATH`
(``jts-tune setup geometry set`` and the speaker page's placement form call it);
consumers read it at the point of use and never cache it.
"""
from __future__ import annotations

import json
import math
from dataclasses import asdict, dataclass, fields
from pathlib import Path
from typing import Any, Iterable, Mapping

from .gating import ENTANGLEMENT_SOURCE_DECLARED, f_entanglement_floor_hz
from .null_walk import DEFAULT_SOUND_SPEED_M_S
from jasper.platform.atomic_io import atomic_write_json
from jasper.platform.json_fields import finite_float

DEFAULT_PATH = "/var/lib/jasper/measurement_geometry.json"

#: 1 international inch, exactly.
METERS_PER_INCH = 0.0254

MIN_HEIGHT_M = 0.1
MAX_HEIGHT_M = 3.0
MIN_DISTANCE_M = 0.15
MAX_DISTANCE_M = 3.0
MAX_CEILING_M = 6.0
MIN_WALL_M = 0.05
MAX_WALL_M = 10.0
#: A cabinet size typed in millimetres is refused here, not computed from.
MAX_CABINET_M = 3.0

#: Each field's lowest and highest value, and its unit; a cabinet size is also above 0.
_RANGES = {
    "speaker_height_m": (MIN_HEIGHT_M, MAX_HEIGHT_M, "m"), "mic_height_m": (MIN_HEIGHT_M, MAX_HEIGHT_M, "m"),
    "distance_m": (MIN_DISTANCE_M, MAX_DISTANCE_M, "m"), "ceiling_height_m": (MIN_HEIGHT_M, MAX_CEILING_M, "m"),
    "side_wall_m": (MIN_WALL_M, MAX_WALL_M, "m"), "cabinet_back_wall_m": (0.0, MAX_WALL_M, "m"),
    "cabinet_depth_m": (0.0, MAX_CABINET_M, "m"), "cabinet_width_m": (0.0, MAX_CABINET_M, "m"),
    "cabinet_height_m": (0.0, MAX_CABINET_M, "m"), "toe_in_degrees": (-90.0, 90.0, "degrees"),
}

#: The fields that place the speaker and the microphone: without all of them no first bounce is derived.
PLACEMENT_FIELDS = ("speaker_height_m", "mic_height_m", "distance_m")

#: The one code every reader reports an unreadable declaration under. See ADR-0388.
DECLARED_GEOMETRY_UNREADABLE = "declared_geometry_unreadable"

#: A retired file's values that ``jts-tune setup geometry set`` takes again, each as ``--<field>``.
_REDECLARED_FIELDS = ("speaker_height_m", "mic_height_m", "distance_m", "ceiling_height_m", "side_wall_m")

#: How far below the direct sound one wall's quarter-wave null may be reported.
#: A rigid wall's null is unbounded; a real wall absorbs and diffuses, so the
#: measured dip has a floor.
BOUNDARY_PRIOR_NULL_FLOOR_DB = -20.0

_NULL_FLOOR_MAGNITUDE = 10.0 ** (BOUNDARY_PRIOR_NULL_FLOOR_DB / 20.0)


class GeometryFieldError(ValueError):
    """A refusal that names the offending field as data, not only as prose."""

    def __init__(self, field: str, message: str, *, declared: Mapping[str, float] | None = None) -> None:
        super().__init__(message)
        self.field = field
        #: The refused file's values its fix declares again, so none is lost unseen (ADR-0388).
        self.declared = dict(declared or {})


def _require_range(name: str, value: object, lo: float, hi: float, unit: str) -> None:
    number = finite_float(value)
    if number is None:
        raise GeometryFieldError(name, f"{name} must be a finite number (got {value!r})")
    if not (lo <= number <= hi):
        raise GeometryFieldError(
            name, f"{name} must be within [{lo:g}, {hi:g}] {unit} (got {number:g})"
        )


@dataclass(frozen=True)
class DeclaredGeometry:
    """Operator-declared rig geometry: two heights, a distance, the room around it.

    Every field is ``None`` when nothing was declared, never ``0``: an
    undeclared ceiling or wall then has no bounce in :meth:`first_bounce_s`'s
    minimum, and an undeclared wall is absent from :func:`boundary_prior`. The
    cabinet alone, with no height and no distance, is a declaration too (ADR-0509).
    ``cabinet_back_wall_m`` is perpendicular from rear-panel centre to the wall
    behind it. Depth joins rear/front panel centres; width and height are the
    cabinet's outside sizes across the front panel; toe-in is relative to the
    wall normal (zero faces straight away). ``side_wall_m`` is speaker to the
    nearest side wall. See ADR-0317 and ADR-0388.
    """

    speaker_height_m: float | None = None
    mic_height_m: float | None = None
    distance_m: float | None = None
    ceiling_height_m: float | None = None
    side_wall_m: float | None = None
    cabinet_back_wall_m: float | None = None
    cabinet_depth_m: float | None = None
    cabinet_width_m: float | None = None
    cabinet_height_m: float | None = None
    toe_in_degrees: float | None = None

    def __post_init__(self) -> None:
        for name, (lo, hi, unit) in _RANGES.items():
            if (value := getattr(self, name)) is not None:
                _require_range(name, value, lo, hi, unit)
        for name in ("cabinet_depth_m", "cabinet_width_m", "cabinet_height_m"):
            if getattr(self, name) == 0.0:
                raise GeometryFieldError(name, f"{name} must be positive")
        for name in ("speaker_height_m", "mic_height_m"):
            height = getattr(self, name)
            if self.ceiling_height_m is not None and height is not None and self.ceiling_height_m <= height:
                raise GeometryFieldError(
                    "ceiling_height_m",
                    f"ceiling_height_m ({self.ceiling_height_m:g}) must be greater than {name} ({height:g})",
                )

    def first_bounce_s(self, distance_m: float | None = None) -> float | None:
        """Excess time-of-arrival of the earliest room reflection, over direct;
        ``None`` when either height, or the distance, is undeclared.

        ``distance_m`` evaluates this rig at ONE capture's own speaker-to-mic
        distance; ``None`` alone falls back to the declared :attr:`distance_m`,
        while a non-finite or non-positive override raises
        :class:`GeometryFieldError`. The two heights are the DECLARED ones at
        every elevation -- nothing in a round measures where the capsule
        actually ended up.
        """
        if distance_m is None:
            distance = self.distance_m
        else:
            distance = float(distance_m)
            if not math.isfinite(distance) or distance <= 0.0:
                raise GeometryFieldError(
                    "distance_m",
                    f"distance_m must be a positive finite length (got {distance_m!r})",
                )
        if self.speaker_height_m is None or self.mic_height_m is None or distance is None:
            return None
        rise_m = self.speaker_height_m - self.mic_height_m
        direct_m = math.hypot(distance, rise_m)
        # Each path runs from the speaker's image in one surface to the microphone,
        # which sits on the speaker's axis, turned by the toe-in from the wall
        # normal. The toe's direction is undeclared, so the side wall's image keeps
        # the microphone as far from that wall as the speaker. See ADR-0427.
        bounce_paths_m = [
            math.hypot(distance, self.speaker_height_m + self.mic_height_m),
        ]
        if self.ceiling_height_m is not None:
            bounce_paths_m.append(
                math.hypot(
                    distance,
                    (self.ceiling_height_m - self.speaker_height_m)
                    + (self.ceiling_height_m - self.mic_height_m),
                )
            )
        walls, _ = self.boundary_walls()
        if "front" in walls and self.toe_in_degrees is not None:
            toe = math.radians(self.toe_in_degrees)
            bounce_paths_m.append(math.hypot(
                2.0 * walls["front"] + distance * math.cos(toe), distance * math.sin(toe), rise_m))
        if "side" in walls:
            bounce_paths_m.append(math.hypot(distance, 2.0 * walls["side"], rise_m))
        return (min(bounce_paths_m) - direct_m) / DEFAULT_SOUND_SPEED_M_S

    def entanglement_floor_hz(self, distance_m: float | None = None) -> float | None:
        """This rig's entanglement floor, from :meth:`first_bounce_s`."""
        bounce_s = self.first_bounce_s(distance_m)
        return None if bounce_s is None else f_entanglement_floor_hz(bounce_s)

    def boundary_walls(self) -> tuple[dict[str, float], str]:
        """Baffle-reference distances for the advisory prior, :meth:`first_bounce_s` and the rear views;
        never a measured calibration.

        The derived front distance is to the front-panel centre, not an assumed
        acoustic centre for every driver. A directivity fit needs source geometry.
        """
        walls = {} if self.side_wall_m is None else {"side": self.side_wall_m}
        if self.cabinet_back_wall_m is not None:
            if self.cabinet_depth_m is None or self.toe_in_degrees is None:
                return walls, "front_baffle_geometry_undeclared"
            walls["front"] = self.cabinet_back_wall_m + self.cabinet_depth_m * math.cos(
                math.radians(self.toe_in_degrees)
            )
        return walls, "" if walls else "walls_undeclared"

    def to_dict(self) -> dict[str, float]:
        """The banked shape. An undeclared field is ABSENT, never null."""
        return {
            name: value
            for name, value in asdict(self).items()
            if value is not None
        }

    @classmethod
    def from_dict(cls, doc: Mapping[str, Any]) -> "DeclaredGeometry":
        """:meth:`to_dict`'s inverse, through the constructor's own refusals."""
        if "front_wall_m" in doc:
            declared = {name: number for name in _REDECLARED_FIELDS
                        if (number := finite_float(doc.get(name))) is not None}
            flags = "".join(f" --{name.replace('_', '-')} {number:g}" for name, number in declared.items())
            raise GeometryFieldError("front_wall_m", (
                f"front_wall_m is no longer read. Declare the rig again: jts-tune setup geometry set{flags} "
                "--cabinet-back-wall-mm GAP --cabinet-depth-mm DEPTH --toe-in-degrees ANGLE. "
                "A round banked with this file stays unreadable."), declared=declared)
        return cls(**{field.name: doc[field.name] for field in fields(cls) if doc.get(field.name) is not None})

    def save(self, path: str | Path = DEFAULT_PATH) -> None:
        atomic_write_json(
            Path(path), {**self.to_dict(), "source": ENTANGLEMENT_SOURCE_DECLARED}
        )

    @classmethod
    def load(cls, path: str | Path = DEFAULT_PATH) -> "DeclaredGeometry":
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        if not isinstance(data, Mapping):
            raise ValueError("the declared geometry is not a JSON object")
        return cls.from_dict(data)

    def facts(self) -> dict[str, Any]:
        """The declared lengths, and what the gate derives from them at the declared distance."""
        bounce_s = self.first_bounce_s()
        derived: dict[str, Any] = {} if bounce_s is None else {
            "first_bounce_ms": round(bounce_s * 1000, 3),
            "entanglement_floor_hz": round(f_entanglement_floor_hz(bounce_s), 1)}
        if self.cabinet_back_wall_m is not None:
            front = self.boundary_walls()[0].get("front")
            derived["front_panel_to_wall_m"] = None if front is None else round(front, 4)
        return {"declared": self.to_dict(), "derived_at_declared_distance": derived}


def boundary_prior(
    freqs_hz: Iterable[float], *, walls: Mapping[str, float]
) -> dict[str, Any]:
    """Advisory boundary gain over ``freqs_hz`` for the declared walls.

    Per wall at distance ``d`` the reflected path exceeds the direct one by
    ``2d``; the rigid image-source pressure sum ``|1 + exp(-j 2*pi*f * 2d/c)|``
    is +6 dB as ``f -> 0`` (2*pi loading) and nulls at ``c / (4 d)``.
    ``f_half_gain_hz`` is where the rise is at +3 dB.

    Summing the per-wall dB curves IS the rigid corner image-source sum, not
    an independence approximation: adding logs multiplies the magnitudes, and
    ``(1 + exp(-j th_front))(1 + exp(-j th_side))`` expands to exactly the
    four sources -- direct, one image per wall, and the corner image. What it
    does approximate is equal image amplitudes (no ``1/r`` spreading loss) and
    perpendicular rigid walls; each wall's curve is then clamped at
    :data:`BOUNDARY_PRIOR_NULL_FLOOR_DB`, which the product no longer models.

    No declared wall is not a flat 0 dB claim, it is no claim: the returned
    grid and curve are then empty.
    """
    speed = DEFAULT_SOUND_SPEED_M_S
    grid = [float(hz) for hz in freqs_hz]
    declared: dict[str, dict[str, float]] = {}
    curves: list[list[float]] = []
    for key, distance in walls.items():
        _require_range(f"walls.{key}", distance, MIN_WALL_M, math.inf, "m")
        metres = float(distance)
        declared[key] = {
            "distance_m": metres,
            "f_null_hz": speed / (4.0 * metres),
            "f_half_gain_hz": speed / (8.0 * metres),
        }
        curves.append([
            20.0 * math.log10(max(
                abs(2.0 * math.cos(2.0 * math.pi * float(hz) * metres / speed)),
                _NULL_FLOOR_MAGNITUDE,
            ))
            for hz in grid
        ])
    return {
        "sound_speed_m_s": speed,
        "sound_speed_source": "default",
        "walls": declared,
        "freqs_hz": grid if curves else [],
        "prior_db": [sum(wall_db) for wall_db in zip(*curves)],
    }


def load_declared_geometry(path: str | Path | None = None) -> DeclaredGeometry | None:
    """The declared rig at ``path`` or :data:`DEFAULT_PATH`, or ``None`` when the operator has declared none.

    Nothing declared is the ORDINARY state; a file that EXISTS and does not
    parse raises instead. Wizard-owned and rewritten from a separate process,
    so a long-lived daemon must never cache what it returns.
    """
    try:
        return DeclaredGeometry.load(DEFAULT_PATH if path is None else path)
    except FileNotFoundError:
        return None


def read_declared_geometry(path: str | Path | None) -> tuple[DeclaredGeometry | None, Exception | None]:
    """A round's declared rig at ``path``, and the error when that file exists and does not parse.

    ``(None, None)`` is the ordinary undeclared state: no path, or no file. Each reader decides what an
    unreadable file means to it.
    """
    if path is None:
        return None, None
    try:
        return load_declared_geometry(path), None
    except (OSError, ValueError) as exc:
        return None, exc
