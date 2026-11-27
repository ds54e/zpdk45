# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Directed Manhattan segments for the inductance estimate, in metres.

This module uses only the standard library so that the layout generators,
which also run inside KLayout's Python, can build the segment list that
``generators.inductor.segments`` evaluates.
"""

from dataclasses import dataclass
import math


NM_TO_M = 1e-9


def _finite(value, name):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number")
    try:
        value = float(value)
    except OverflowError as error:
        raise ValueError(f"{name} must be a finite number") from error
    if not math.isfinite(value):
        raise ValueError(f"{name} must be a finite number")
    return value


def _positive(value, name):
    value = _finite(value, name)
    if value <= 0:
        raise ValueError(f"{name} must be positive")
    return value


@dataclass(frozen=True)
class Segment:
    """One in-plane Manhattan segment, directed from start to end.

    The endpoints are (x, y) points in metres and z is the layer midplane.
    Width is in the transverse in-plane direction and thickness is along z.
    """

    start_m: tuple[float, float]
    end_m: tuple[float, float]
    z_m: float
    width_m: float
    thickness_m: float

    def __post_init__(self):
        for name in ("start_m", "end_m"):
            point = getattr(self, name)
            if not isinstance(point, (tuple, list)) or len(point) != 2:
                raise ValueError(f"{name} must be an (x, y) point")
            object.__setattr__(self, name, tuple(_finite(coordinate, name) for coordinate in point))
        object.__setattr__(self, "z_m", _finite(self.z_m, "z_m"))
        for name in ("width_m", "thickness_m"):
            object.__setattr__(self, name, _positive(getattr(self, name), name))
        if sum(a != b for a, b in zip(self.start_m, self.end_m)) != 1:
            raise ValueError("expected a nonzero Manhattan segment")
        _positive(self.length_m, "segment length")

    @property
    def axis(self):
        """Return the coordinate index of the segment's longitudinal axis."""
        return int(self.start_m[0] == self.end_m[0])

    @property
    def length_m(self):
        return abs(self.end_m[self.axis] - self.start_m[self.axis])
