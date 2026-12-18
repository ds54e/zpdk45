# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Report terminal voltage peaks during the constant-supply SRAM bit reads."""

from . import bench
from .measure import window


CORE_LIMIT_V = 1.1  # Project core voltage limit.
PEAK_VECTORS = (*bench.STORAGE, "v(wl)")


def measure_read_peaks(spice, work, corner):
    """Measure storage voltages and all six gate-to-source magnitudes."""
    vdd = bench.CORNERS[corner][0]
    time, nodes = bench.simulate(
        spice, work, corner, f"{corner}-terminal-peaks", bench.transient(vdd, None),
        f"tran 1p {bench.STOP_PS}p 0 1p", PEAK_VECTORS, "time", 0, bench.STOP_PS * 1e-12,
    )
    time_ps = [sample * 1e12 for sample in time]
    max_q_v = max_qb_v = max_vgs_v = 0.0
    for _, _, (start, stop) in bench.CYCLES:
        # Match the functional read window, including word-line edges and recovery.
        q, qb, wl = (window(time_ps, nodes[node], start - 5, stop + 100) for node in PEAK_VECTORS)
        max_q_v = max(max_q_v, max(q))
        max_qb_v = max(max_qb_v, max(qb))
        read_vgs = max(
            max(abs(a), abs(b), abs(a - vdd), abs(b - vdd), abs(gate - a), abs(gate - b))
            for a, b, gate in zip(q, qb, wl, strict=True)
        )
        max_vgs_v = max(max_vgs_v, read_vgs)
    return dict(max_q_v=max_q_v, max_qb_v=max_qb_v, max_vgs_v=max_vgs_v,
                limit_v=CORE_LIMIT_V, within_core_envelope=max_vgs_v <= CORE_LIMIT_V)


def run(work, spice):
    """Add terminal peaks to the functional bench report for each corner."""
    result = bench.run(work, spice)
    for corner, row in result["measurements"]["corners"].items():
        row["terminal_peaks"] = measure_read_peaks(spice, work, corner)
    return result
