# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check the published converter die figures against a completed layout check."""
from checks.mixed.wire_loads import CLAMP_FF
from generators.klayout.release import kit_version


def analog_wire_table(analog):
    lines = ['| Wire | M1 length (µm) | Other metal and length (µm) | Estimated wire load (fF) | Margin below pad load (fF) |',
             '| --- | ---: | --- | ---: | ---: |']
    for pin in ('vin', 'vramp'):
        wire = analog[pin]
        lengths = wire['length_um']
        (metal, length), = ((metal, length) for metal, length in lengths.items() if metal != 'metal1')
        lines.append(f"| {pin.upper()} | {lengths['metal1']:.4f} | M{metal[5:]}, {length:.3f} | "
                     f"{wire['wire_ff']:.3f} | {wire['margin_ff']:.3f} |")
    return '\n'.join(lines)


def analog_wire_summary(analog):
    vin, ramp = (analog[pin] for pin in ('vin', 'vramp'))
    return (f"VIN and VRAMP wire estimates are {vin['wire_ff']:.3f} and {ramp['wire_ff']:.3f} fF. "
            f"These are {vin['margin_ff']:.3f} and {ramp['margin_ff']:.3f} fF below the "
            f"{CLAMP_FF:.3f} fF lower bound for each simulated pair of clamp junctions.")


def require_published_layout(result, readme, limits, *, release_50):
    devices = result['devices']
    mosfets = devices['nfet_core'] + devices['pfet_core']
    diodes = devices['dio_np'] + devices['dio_pn']
    assert mosfets + diodes == result['layout_devices'], 'Unexpected device type on the converter die'
    violations = result['drc_violations'] or 'zero'
    shared = [f"{result['die_width_um']:g} × {result['die_height_um']:g} µm die has "
              f"{result['die_instances']} top-level instances, including {result['pad_slots']} pads.",
              f"Whole-die DRC found {violations} violations and {result['density_warnings']} density warnings."]
    release = '4.5'
    if release_50:
        release = '6.0' if kit_version() >= (6, 0) else '5.0'
    prefix = f'With the {release} controller,'
    device_counts = f'Both LVS comparisons matched {mosfets} MOSFETs and {diodes} clamp diodes.'
    for name, document, wire_figures in (
            ('README', readme, analog_wire_table(result['analog'])),
            ('limits', limits, analog_wire_summary(result['analog']))):
        paragraphs = [' '.join(paragraph.split()) for paragraph in document.split('\n\n')]
        matching = [paragraph for paragraph in paragraphs if paragraph.startswith(prefix)]
        assert len(matching) == 1 and device_counts in matching[0], (
            f'Stale converter device count in {name} for {release}. Expected {device_counts}')
        prose = ' '.join(document.split())
        die = prose if release == '4.5' else matching[0]
        wires = matching[0] if release == '6.0' and name == 'limits' else prose
        for figures, section in ((shared[0], die), (shared[1], die), (wire_figures, wires)):
            assert ' '.join(figures.split()) in section, f'Stale converter die figures in {name}: {figures}'
