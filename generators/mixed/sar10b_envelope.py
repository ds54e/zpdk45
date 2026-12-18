# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Observe the SAR sampling switch and nominal ramp span."""

from pathlib import Path
import re
from tempfile import TemporaryDirectory

import numpy as np

from generators.digital.liberty.config import corner_conditions
from generators.mixed import v45_sar10b as sar
from tools.strict_io import Spice

CORE_TERMINAL_LIMIT_V = 1.1


def observation_deck(corner, stimulus='sine', fault=None, start=0, count=1, *,
                     kit_version=None, historical_models=False):
    """Append the sampling-switch probes to the original save directive."""
    circuit = sar.deck(corner, stimulus, fault, start, count,
                       kit_version=kit_version, historical_models=historical_models)
    circuit, saves = re.subn(r'(?m)^\.save [^\r\n]*',
                            lambda match: match[0] + ' v(gate) v(vin)', circuit)
    if saves != 1:
        raise ValueError('expected exactly one .save directive in the SAR deck')
    return circuit


def terminal_pair_peaks(wave, count, *, limit_v=CORE_TERMINAL_LIMIT_V):
    """Measure six absolute terminal-pair peaks from native SPICE samples."""
    if isinstance(count, bool) or not isinstance(count, (int, np.integer)) or count < 1:
        raise ValueError('expected a positive frame count')
    limit_v = float(limit_v)
    if not np.isfinite(limit_v) or limit_v < 0:
        raise ValueError('expected a finite nonnegative voltage limit')
    vectors = []
    for name in ('time', 'v(gate)', 'v(vin)', 'v(held)'):
        values = np.asarray(wave.get(name))
        if (values.ndim != 1 or values.dtype.kind not in 'fiu'
                or not np.isfinite(values).all()):
            raise ValueError(f'expected a finite {name} waveform vector')
        vectors.append(values.astype(float, copy=False))
    time, gate, vin, held = vectors
    time = time * 1e9  # Native transient time is in seconds.
    bounds = (sar.FRAME, (int(count) + 1) * sar.FRAME)
    # Converting seconds to ns can place a boundary sample one float away.
    lower, upper = np.nextafter(bounds, -np.inf), np.nextafter(bounds, np.inf)
    if (time.size < 2 or not np.isfinite(time).all()
            or time[0] > upper[0] or time[-1] < lower[1]
            or np.any(time[1:] <= time[:-1])):
        raise ValueError('incomplete or unordered transient time axis')
    if any(values.shape != time.shape for values in (gate, vin, held)):
        raise ValueError('terminal vectors must match the transient time axis')
    measured = (lower[0] <= time) & (time <= upper[1])
    if not measured.any():
        raise ValueError('no transient samples in the measured frames')
    gate, vin, held = (values[measured] for values in (gate, vin, held))
    vgs, vgd, vds, vgb, vdb, vsb = (
        float(np.max(np.abs(pair)))
        for pair in (gate - vin, gate - held, held - vin, gate, held, vin)
    )
    channel_peak = max(vgs, vgd, vds)
    return dict(vgs=vgs, vgd=vgd, vds=vds, vgb=vgb, vdb=vdb, vsb=vsb,
                max_channel_pair_v=channel_peak, limit_v=limit_v,
                within_core_envelope=channel_peak <= limit_v)


def measure_terminal_envelope(corner, stimulus='sine', fault=None, start=0, count=1, *,
                              kit_version=None, historical_models=False, work_dir=None):
    """Measure the resolved SAR codes and switch voltages in one transient."""
    circuit = observation_deck(corner, stimulus, fault, start, count,
                               kit_version=kit_version, historical_models=historical_models)
    vdd, temp, _ = corner_conditions(corner)
    with TemporaryDirectory(dir=work_dir) as directory:
        sim = Spice(Path(directory))
        if sim.version != '44.2':
            raise ValueError('SAR bench requires ngspice-44.2')
        sim.run(circuit)
        wave = sim.raw('sar.raw')
        peaks = terminal_pair_peaks(wave, count)
        codes, kickback, droop = sar.observe(wave, count, vdd)
    return dict(corner=corner, vdd_v=vdd, temp_c=temp, stimulus=stimulus, start=start,
                count=count, codes=codes, kickback_mv=kickback, vref_droop_mv=droop,
                sample_switch_peaks_v=peaks)


def nominal_span_coverage(codes):
    """Report nominal code coverage and endpoint-fit linearity from a guarded ramp.

    A ramp that never reaches code 1023 has no upper endpoint for the fit.
    """
    stop = sar.GUARD + sar.RAMP
    data = sar.code_record(codes, sar.RAMP + 2 * sar.GUARD, 'ramp')
    hist = sar.ramp_histogram(codes)
    nominal = np.unique(data[sar.GUARD:stop])
    top_index = top_overdrive = inl = dnl = None
    if hist[-1]:
        top_index = int(data.searchsorted(1023))
        top_overdrive = (top_index - stop + 0.5) / (sar.RAMP / 1024)
        inl, dnl = sar.linearity(hist)
    return dict(nominal_span_distinct_codes=len(nominal),
                nominal_span_missing_codes=np.setdiff1d(np.arange(1024), nominal).tolist(),
                top_code_first_index=top_index, top_code_overdrive_lsb=top_overdrive,
                inl_lsb=inl, dnl_lsb=dnl)
