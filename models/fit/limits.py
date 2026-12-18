# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Generate the user-facing missed-target table from targets and expected measurements."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from env.python_requirement import require_python
if __name__ == '__main__':
    require_python()

import json
import math
import re
from collections import Counter
from generators.klayout.release import Projection
from generators.sram.timing.stimulus import Point
from checks.digital.harvest_replay import v50_receipts as v50_receipts
from models.fit import compact_cell_limits

ROOT=Path(__file__).resolve().parents[2]
IMPLICATIONS={
    'N-L-05':'Drain voltage lowers nMOS threshold more than the project bound; allow for extra drain-bias dependence in long devices.',
    'P-L-02':'The pMOS threshold magnitude drops too far at high drain bias; do not assume the linear-bias threshold is preserved.',
    'P-L-05':'The pMOS drain-bias sensitivity exceeds the project bound; account for it in bias and leakage estimates.',
    'P-L-06':'The pMOS subthreshold current changes more slowly with gate voltage than the accepted band allows; weak-inversion gain and leakage estimates inherit this limitation.'}


def ldo_lines(root):
    from examples.analog.ldo.bench import SPEC_PATH, load_spec

    spec = load_spec(root/SPEC_PATH.relative_to(ROOT))
    interface, dc = spec['interface'], spec['dc']
    drop, ac, step, paired = (spec[name] for name in ('dropout', 'ac', 'transient', 'matched'))

    def samples(values, scale=1):
        return ', '.join(f'{value*scale:g}' for value in values)

    points = ', '.join(f"{row['corner'].upper()} at {row['temperature_c']} °C" for row in spec['cases'])
    selected = ', '.join(f"`{row['routed_rc']}`" for row in spec['cases'])
    return [
        '## Low-dropout regulator', '',
        f"The [regulator example](guide/ldo.md) uses {interface['vss_v']:g} V ground, "
        f"{interface['vref_v']:.3f} V at `VREF` and {interface['bias_a']*1e6:g} µA of external bias.",
        f"The output has one external {interface['output_cap_f']*1e12:g} pF capacitor in series",
        f"with {interface['output_series_ohm']:g} Ω. Model junction capacitance is included in",
        'both views. The extracted view also includes wire resistance and capacitance.', '',
        f"The checked transistor and temperature points are {points}. The corresponding",
        f"wire selections in the bench specification are {selected}. The check also",
        'compares schematic and extracted results for all three wire selections at every point.', '',
        '| Measurement | Sampled conditions | Project acceptance |', '| --- | --- | --- |',
        f"| DC output and quiescent current | VIN {samples(dc['vin_v'])} V at "
        f"{samples(dc['load_a'], 1e6)} µA | Output within ±{dc['accuracy_v']*1e3:g} mV of the "
        f"voltage at `VREF`, line and load spans ≤{dc['line_span_v']*1e3:g} and ≤{dc['load_span_v']*1e3:g} mV, "
        f"quiescent current {dc['iq_a'][0]*1e6:g}–{dc['iq_a'][1]*1e6:g} µA |",
        f"| Dropout | VIN from {drop['vin_start_v']:.2f} to {drop['vin_stop_v']:.2f} V in "
        f"{abs(drop['vin_step_v'])*1e3:g} mV steps at {drop['load_a']*1e6:g} µA | Starts in "
        f"the DC band and stays below {drop['threshold_v']:.3f} V once it drops out. Headroom "
        f"at the last regulated point ≤{drop['headroom_v']*1e3:g} mV |",
        f"| Feedback loop | VIN {ac['vin_v']:.2f} V, {samples(ac['load_a'], 1e6)} µA, "
        f"{ac['frequency_hz'][0]:g} Hz to {ac['frequency_hz'][1]/1e9:g} GHz at "
        f"{ac['points_per_decade']} points per decade | Negative feedback, low-frequency gain "
        f">{ac['low_frequency_gain_v_v_exclusive_min']:g} V/V, one downward unity-gain crossing, "
        f"phase margin ≥{ac['phase_margin_deg']:g}° |",
        f"| Load steps | VIN {step['vin_v']:.2f} V with {samples(step['load_a'], 1e6)} µA "
        f"load, {step['ramp_duration_s']*1e9:g} ns ramps starting at {samples(step['ramp_start_s'], 1e6)} µs "
        f"in a {step['stop_s']*1e6:g} µs trace with a maximum step of {step['max_step_s']*1e9:g} ns | "
        f"Starts within ±{step['recovery_v']*1e3:g} mV "
        f"of `VREF`, excursion ≤{step['excursion_v']*1e3:g} mV, then back within "
        f"±{step['recovery_v']*1e3:g} mV within {step['recovery_s']*1e6:g} µs after each ramp |",
        f"| Paired change | Same bench drives, models and temperature | DC output change "
        f"≤{paired['dc_v']*1e3:g} mV and phase margin change ≤{paired['phase_margin_deg']:g}° |", '',
        'Every absolute band applies to both views. These are predictive simulations',
        'at the listed points, with project values for the bench and its limits.', '',
    ]


def analog_lines(root=ROOT):
    from examples.analog.report import comparator_lines

    analog = json.loads((Path(root)/'checks/examples/expected.json').read_text())
    failures = [(bench, failure) for bench, outcomes in analog['outcomes'].items() for failure in outcomes]
    descriptions = {'inv_not_nonincreasing': 'The inverter fails the strict non-increasing DC transfer criterion near the rails.'}
    if (('inv_dc', 'inv_not_nonincreasing') not in failures or
            any(failure not in descriptions for _, failure in failures)):
        raise ValueError('analog expected outcomes must record the known inverter monotonicity failure')
    if analog['conditions'] != dict(corner='tt', temperature_c=27):
        raise ValueError('analog project bounds apply only at the typical corner and 27 °C')
    upturn = analog['measured']['inv_dc']['maximum_upturn_v']
    if not math.isfinite(upturn) or upturn <= 0:
        raise ValueError('analog known failure requires a positive measured output step')
    total = len(analog['outcomes'])
    passing = sum(not outcomes for outcomes in analog['outcomes'].values())
    return ['## Analog examples', '',
            'The inverter, current mirror, five-transistor OTA and comparator have',
            f'{passing} of {total} passing pre-layout bench outcomes at the typical corner and 27 °C.',
            'The OTA includes a sixth transistor that supplies its bias.', '',
            *[descriptions[failure] for _, failure in failures],
            'This criterion permits no positive step; its bound is a project value.',
            'The recorded maximum positive output step is '+f'{upturn:.12g} V'+',',
            'with a 5 mV input step. This small reversal is a known failure.',
            'The check fails if any recorded typical bench outcome changes class', 'in either direction.', '',
            'All functional bounds are project values and apply only at the typical',
            'corner and 27 °C. Switching voltage, delays, mirror ratio, OTA gain,',
            'unity-gain frequency and phase margin are descriptive measurements',
            'with no performance bounds. A separate set reports the five transistor',
            'corners at −40, 27 and 125 °C. Finite data and the sampling grids are',
            'required for these additional measurements; their functional classifications',
            'are reported separately. These results do not qualify performance across',
            'corners. Density warnings remain separate from layout rule violations.',
            'Post-layout simulation is not covered here.', '',
            *comparator_lines(analog)]


def converter_lines(root=ROOT, *, release_50=False):
    from checks.mixed import converter, corners
    from examples.mixed.converter.supply_budget import (
        RECORD, io_pad_drops, io_pad_lines, output_wire_lines, recorded_currents,
        supply_drops, supply_lines,
    )
    record, currents = recorded_currents(Path(root)/RECORD.relative_to(ROOT))
    pads = record['pad_paths']
    return ['## Four-bit converter simulation', '',
            'The pre-layout transistor simulation connects the comparator, mapped ramp',
            'controller and IO pads with ideal wires. It checks the conversion code and',
            f'completion cycle at selected inputs from {converter.LO:g} to {converter.HI:g} V at the typical',
            f'corner and {converter.TEMPERATURE_C:g} °C, with an ideal shared {converter.SUPPLY_V} V supply.',
            f'Each output pad drives {converter.PAD_LOAD_PF:g} pF. The ramp, bias, input and clock use ideal',
            f'external sources. The bench uses one ramp slope of {converter.SLOPE_V_NS * 1000:g} mV/ns and',
            f'one {converter.PERIOD_PS / 1000:g} ns clock. The controller timing constraint is 2 ns.', '',
            'At typical, this ramp and clock can give codes 3 through 14',
            'and timeout code 15 (at or above range). The timeout region starts at about',
            f'{converter.TIMEOUT_REGION_V:g} V and includes the {converter.HI:g} V end point.', '',
            'These conversions establish no linearity, noise or speed specification.',
            'Extracted wiring and synchronizer metastability are outside the simulation.', '',
            '### Slow and fast corners', '',
            f'The {converter.PERIOD_PS / 1000:g} ns clock and ramp settings were chosen at typical.',
            f'The same ten inputs, ramp, clock, pad loads and {converter.SUPPLY_V} V supply were used',
            'at the slow transistor corner (125 °C) and fast transistor corner (−40 °C).',
            'The table gives the pad code and completion edge (start is edge 0). The delay',
            'uses the first rising crossing of ramp equality and of 0.5 V at the comparator',
            'output. A negative delay means the comparator crossed first.',
            'The pad readings use samples three quarters of a cycle after each buffered',
            'clock edge. Code 15 with `done` asserted counts as a completion. A dash',
            'marks a missing observation. The corner measurements are descriptive.', '',
            *corners.published_table(root, release_50=release_50), '',
            '### Converter die layout', '',
            *(['With the 5.0 controller, the 480 × 300 µm die has 24 top-level instances,',
               'including 14 pads. Whole-die DRC found zero violations and 433 density warnings.',
               'Both LVS comparisons matched 722 MOSFETs and 24 clamp diodes.', '',
               'The [5.0 current record](../examples/mixed/converter/currents-v50.toml) uses',
               'the routed controller netlist and the wire loads for this die.', ''] if release_50 else []),
            'With the 4.5 controller, the 480 × 300 µm die has 24 top-level instances, including 14 pads.',
            'Whole-die DRC found zero violations and 433 density warnings.',
            'Both LVS comparisons matched 672 MOSFETs and 24 clamp diodes.',
            'LVS checked the die against the hand-written schematic and the generated CDL.',
            'In one four-process run on the project’s machine, DRC took 10.687 s and',
            '439024 KiB peak RSS. Assembly and LVS against the schematic',
            'took 4.764 s and 436728 KiB. LVS against the generated CDL alone took', '4.595 s and 436532 KiB.', '',
            'The check verifies pad slots and rejects a missing comparator supply via,',
            'exchanged comparator inputs and a rotated controller. Exchanging the analog',
            'pad routes pairs vin with vramp at the named plates and fails LVS against',
            'the independent schematic. Both exchanged layouts match their generated CDL.',
            'Replacing the ground pad with a second power pad fails the schematic pad count.', '',
            *output_wire_lines(record), '',
            *supply_lines(supply_drops(currents, record['top_paths'], pads)),
            'Both top wires land at the centre of the 14.24 µm contacts. The pad estimates',
            'use the actual overlaps and include both block currents with the routed controller.', '',
            *io_pad_lines(io_pad_drops(currents, pads)), '',
            'VIN and VRAMP wire estimates are 2.563 and 2.640 fF. These are 1.453',
            'and 1.376 fF below the 4.016 fF lower bound for each simulated pair of',
            'clamp junctions. The wire adds to that load. Top wires have no extracted',
            'parasitics. The cmp wire runs beside the ramp wire, and the bias wire beside',
            'the input wire. The estimate omits their coupling and via capacitance.',
            'Die-level post-layout simulation, ESD and bonding qualification are outside',
            'the scope of the 480 × 300 µm die.',
            'The [converter example](../examples/mixed/converter/README.md) gives',
            'wire lengths, currents, route resistances and verification resources.', '']


def dual_domain_converter_lines():
    return ['## Dual-domain converter limits in release 1.7', '',
            'The extracted 720 × 600 µm four-rail converter with slew-conditioned IO',
            'was simulated at all ten bench inputs using the typical transistor (`tt`)',
            'and wire RC (`typ`) corners at 25 °C, with 1.0 V on `VDDC` and 1.8 V on',
            '`VDDIO`. The converter ramp uses a behavioral source.', '',
            'Only 0.550 V and 0.625 V passed, returning codes 7 and 9, respectively.',
            'In the pre-layout single-supply converter simulations, both slow and fast',
            'corners returned codes 3 and 5 at the same inputs. The passing slice used',
            '`--vin-slice 0/5 --pex-corners typ`. The other eight inputs failed',
            'in the full sweep (`--vin-slice 0/1 --pex-corners typ`), which exited with',
            'status 1. At 0.70 V and 0.775 V the core reached codes 11 and 14,',
            'respectively, but `pad_done` had an unsettled logic level at 65.5 ns.',
            'At 0.93 V and 0.95 V the core reached code 15 and `pad_done` failed the',
            'same logic-level check at 65.5 ns.', '',
            'The ramp enable reached 0.9 V at the pad 26,062.67 ps into the run, about',
            '10.6 ns (four clocks) after the start edge. The ramp started at that crossing.',
            'The delay put ramp equality after the last countable clock edge at',
            '0.85, 0.8577, 0.875 and 0.91 V. The simulation timed out at code 15 at',
            'all four inputs, failing the timeout criterion for inputs below 0.92 V.', '',
            'The converter-local output pad series resistor was lengthened from 40 µm',
            'to 46 µm to move the comparator transition off the sampling edge at 0.550 V.',
            'The extracted output pad tested on its own had 24 ns rise and 19 ns fall', 'times into 2 pF.', '',
            'The full die drew 1.98 mA from `VDDIO` at idle. Current through the',
            'slew-control circuits causes voltage drops across the on-die supply and',
            'return resistances. The local IO and core grounds differed by 0.21–0.28 V DC',
            'with both ground pads held at 0 V. Local `VDDIO` was 1.67–1.70 V and',
            'the `IO_UP` output-low level was 0.24–0.31 V.', '',
            'The IO slew-control resistors and bias dividers account for 42.3 mm of poly',
            'across 1,734 resistor bodies.', 'The simulation includes resistor values and extracted wiring parasitics.',
            'It omits capacitance to the substrate from all 1,737 poly resistor bodies',
            '(42.9 mm of poly) and a conductive substrate path between the ground domains.', '',
            'The extracted full-die core clock peaked at 0.86–0.96 V and had 20–80% rise',
            'times of 654–884 ps. Static timing analysis assumed an 80 ps rise time at',
            'the core clock input and an 8 fF load at each controller output. Extracted',
            'wire capacitance touching each controller output is 32–41 fF, including', 'mutual capacitance.', '',
            'The earlier comparator layout placed its transistors in a single row.',
            'In the separate extracted comparator check, it had a',
            'rising-trip offset of 43.530–46.529 mV across three wire RC corners at',
            '`tt`, 27 °C, 1.0 V, 0.75 V input and 10 µA bias, exceeding the rising-trip', 'limit of 25 mV.', '',
            'The compact two-row layout used in the dual-domain die met the 25 mV',
            'rising-trip limit at all 27 checked points. The check combined three',
            'transistor corner and temperature pairs (`tt` at 27 °C, `ss` at 125 °C,',
            '`ff` at −40 °C) with inputs of 0.55, 0.75 and 0.95 V and low, typical and',
            'high wire RC, all at a 1.0 V supply and 10 µA bias. The maximum rising-trip',
            'offset magnitude was 21.794 mV. The falling-trip offset magnitude reached',
            '25.703 mV. Both peaks occurred at `ss`, 125 °C, 0.55 V input and high wire RC.', '']


def single_die_supply_lines():
    return '''### Single-die assembly and supply-grid limits in release 2.0

Stage 1 checks design rules and bus connectivity on a separate abstract
480 × 480 µm banked IO floorplan with placeholder block outlines. Stage 2
checks the assembled 1200 × 600 µm die with DRC and LVS.

Stages 3 and 4 use a separate representative 480 × 255 µm supply grid with
wide metal9/metal10 trunks and via arrays. Stage 3 checks the grid at three
wire resistance corners. Stage 4 uses the grid's high-corner resistance
estimates and the kit's stand-alone extracted regulator layout at the high
wire RC corner.

The assembled die uses 0.14 µm minimum-width metal5/metal6 and single-cut vias
for its top-level supply wiring. The table compares high-resistance corner
estimates. The die column covers top-level routes only, including the 18
level-shifter pins on each core rail.

| Supply path | Routed die (Ω) | Representative grid (Ω) |
| --- | ---: | ---: |
| `VDD_ANALOG` from regulator output to comparator supply | ≈537 | 0.66 |
| `VDDC` core supply | 1,159–2,418 at block supply pins and 805–2,709 at level-shifter pins | 4.17 |
| `VSSC` core return | 1,047–2,310 at block supply pins and 791–2,599 at level-shifter pins | 3.07 |
| `VDDIO` IO supply | 936–2,110 at level-shifter pins | 2.87 |
| `VSSIO` IO return | 1,016–2,000 at level-shifter pins | 2.84 |

The routed die's supply paths are about 0.5 to 2.7 kΩ and are too resistive
to carry the assumed supply currents. The controller has the lowest-resistance
block supply and return paths, which give more than 2 V of calculated drop at
an illustrative 1 mA core load. No IR-drop or coupled-regulator result applies
to the routed die.

The grid's project-assumed peak currents are 5 mA core, 10 mA IO and 0.5 mA analog,
with respective IR-drop budgets of 50 mV, 90 mV and 10 mV. The coupled regulator
simulation uses a constant 5 mA core background load, a 20 mV DC error limit
at the comparator supply pin relative to local `VSS`, and a 200 pF external
output capacitor floor. The [coupled regulator check](../checks/top/v20_ldo_ir_signoff.py)
is predictive only. Manufacturing sign-off is outside its scope.

[Release 2.0 verification flow](release-notes.md#20)
'''.split('\n')


def orientation_lines():
    return ['In release 6.0 the capacitance extraction of routed digital designs (`tools/field_rc.py`)',
            'still adds up all capacitance of one pair of nets, or of one net to ground, and puts',
            'the whole sum on the node nearest the largest single contribution. It slices wire',
            'shapes along horizontal bands, so a route turned by 90 degrees is sliced differently.',
            'On a symmetric metal1 route this can move ground capacitance from the middle to one',
            'end while the total stays the same, so the RC delay depends on the routing direction.',
            'The `zprobe pex-audit` check `check_orientation_invariance` compares SPEF files of a',
            'route and its 90-degree turn and reports `orientation_anisotropy` and',
            '`single_node_aggregation`. It is a Python function in `generators/zprobe/pex_audit.py`,',
            'not yet a `zprobe` command, and needs one driver and one receiver on each net with',
            'resistors. It does not see a misplacement that both directions share. A spatial 3D',
            'or 2.5D replacement of this placement is planned for release 7.0.', '']


def pex_lines(root=ROOT, *, orientation=False):
    expected = json.loads((Path(root)/'checks/pex/expected.json').read_text())['coupons']
    coupons = json.loads((Path(root)/'generators/pex/coupons.json').read_text())['coupons']
    from checks.pex.expectations import assess
    errors, families = assess(coupons, expected, dict(coupons=expected))
    if errors:
        raise ValueError('Invalid extraction measurements')
    count = sum(row['run'] for row in families.values())
    passing = sum(row['passing'] for row in families.values())
    failures = sum(row['known_failures'] for row in families.values())
    wires = [r for r in expected if r['kind'] == 'wire_resistance']
    analytic = {c['id']: c for c in coupons}
    errors_percent = [100*(r['measured']/analytic[r['id']]['expected']-1) for r in wires]
    lo, hi = min(errors_percent), max(errors_percent)
    excess = f'{hi:.6g}%' if f'{lo:.6g}' == f'{hi:.6g}' else f'{lo:.6g}–{hi:.6g}%'
    return ['## Parasitic extraction', '',
            f'The native checks run {count} analytic test structures: {passing} pass and {failures} have known failures.',
            'All ten via and contact chains pass. Their resistance per cut comes',
            'from the same table as the expected number, so these checks verify',
            'the number of cuts and the geometry, not physical via accuracy.',
            'Two older substrate test structures remain unevaluable because sourced',
            'field-oxide depth and permittivity are missing. Wire capacitance instead',
            'uses the project assumptions described below.', '',
            'The eleven test wires measure one extra square of resistance. The extraction tool',
            'uses the centres of the square end ports, making the measured length',
            'L + W instead of the wire body length L.',
            'The extra square is a larger share of the resistance on shorter wires.',
            f'For these 50-square test wires the recorded excess is {excess}, against the unchanged 1% comparison',
            'tolerance (a project value). No correction is applied. The check passes',
            'only when each test structure keeps its recorded pass or failure outcome',
            'and its measured value within 1e-9 relative (a project value);',
            'the pinned native extraction is deterministic for these fixed layouts.',
            'A failure becoming a pass also requires a deliberate update.', '',
            'The command-line SPICE writer is checked on metal1, metal2 and via1',
            'in the flat inverter, current mirror and five-transistor OTA layouts.',
            'It requires the matching design data and rectangular device placements.',
            'It is not a general layout device recognizer. Higher routing layers are',
            'mapped but are not covered by these circuit checks. Separate test structures',
            'exercise poly and metal1–metal10 wires, contact and via1–via9 chains,',
            'and all 45 metal plate pairs.', '',
            'Device terminal ports sit at the centres of their metal1 connection pads.',
            'Resistance from each pad centre to its connecting wire is included,',
            'adding up to half the pad length divided by its width in squares.',
            'Nothing below those ports is extracted: no poly, contact,',
            'active or well resistance. Same-net capacitances are omitted.',
            'These results are predictive only, with no silicon validation,',
            'manufacturing or sign-off use.', '',
            *(orientation_lines() if orientation else []), *wire_capacitance_lines(root)]


def layout_rc_lines():
    return ['### Wire extraction for a saved user layout', '',
            'Kit 1.4 can extract wire resistance and capacitance for flat core MOS',
            'drawings with explicit one-finger device and tap landings, metal1 through',
            'metal3 routes, and via1 and via2 cuts. Supply a matching guarded SPICE',
            'subcircuit, placements and one label per net. Low, typical and high wire',
            'corners use project factors at 27 °C. Device capacitance stays in the', 'guarded transistor models.', '',
            'The electrical checks compare an isolated 100 µm minimum-width metal1',
            'lead extension against sheet resistance within 1% and against the',
            'nominal per-length substrate capacitance within 15% (project values).',
            'The isolated lead is the scope of the 15% comparison. The dense and',
            'stacked routing limits above apply to saved user layouts too.',
            'The command refuses widths outside the wire model range.',
            'See the [inverter recipe](../generators/pex/layout_rc_USAGE.md).', '']


def thkox_rc_lines():
    return ['### Wire extraction for thick-oxide IO units', '',
            'Kit 1.4 also extracts on-grid rectangular thick-oxide units in isolated',
            'wells with metal1, metal2 and via1 routes. It checks the ordered terminal',
            'connections with routed LVS and keeps the drawn junction area and',
            'perimeter represented by the installed guarded wrapper.',
            'Wire coupling and capacitance to the field substrate (VSS) are included.',
            'The transistor models supply channel and junction capacitance.', '',
            'At all three wire corners, extensions 20 and 70 times the minimum metal1 width',
            'check the resistance increment within 1% of sheet resistance times',
            'the added squares and the positive capacitance increment within 5%',
            'of the same wire without devices. A single series via1 is checked',
            'within 1% of its selected cut resistance. These are project values.', '',
            'The body-tied DC comparison covers the zero drain-to-source voltage',
            'point at the typical model corner, 1.8 V and 27 °C, with the gate at',
            'the opposite rail. It checks local terminal voltages and drawn device',
            'geometry at that point. The wire-model limits above apply.',
            'See the [thick-oxide wiring guide](guide/thick-oxide.md#extract-wire-resistance-and-capacitance).', '']


def wire_capacitance_lines(root=ROOT):
    from checks.pex.multiwire import limits_lines as multiwire_lines
    from checks.pex.qualification import load_record
    record=load_record(Path(root)/'generators/pex/qualification.json.gz',root)
    summary=record['summary']
    stack=json.loads((Path(root)/'tech/stack.json').read_text())
    oxide=stack['field_oxide_reference']
    depth=oxide['depth_nm']['value'];epsilon=oxide['eps_r']['value']
    def environment(row):
        return row['layer']+' over '+row['lower']+', '+('open above' if row['upper']=='open' else row['upper']+' above')
    at=summary['array_total'];am=summary['array_mutual']
    fc=summary['flanked_centre'];fo=summary['flanked_outer'];fm=summary['flanked_mutual']
    in_range_exceptions=sum(not row['mutual_pass'] and all(row['predicted_adjacent'])
                            for group in record['classes'] for row in group['flanked'])
    tail=summary['tail']
    analog=record['analog']
    solves=sum(r['report']['section_solves'] for r in analog['circuits'])
    seconds=sum(r['report']['solve_seconds'] for r in analog['circuits'])
    cli={r['name']:r for r in analog['cli']}
    def solve_time(name):
        row=cli[name]
        return f"{row['section_solves']} solves and {row['solve_seconds']:.2f} seconds"
    cli_wall=sum(r['wall_seconds'] for r in cli.values())
    formula_error=max(abs(ratio-1)*100 for row in record['solver_verification']['coupons'] for ratio in row['ratios'].values())
    lines=[
        'Wire capacitance includes plate area, edge fringe, nearest same-layer',
        'neighbours and a field-region substrate plane. Drawn poly connects',
        'through contacts and shields lower conductors, including on the same net.',
        'Capacitors connect net pin or label nodes. The substrate endpoint is the',
        'single net shared by every nMOS body; ambiguous body nets are refused.',
        'Routed metal over diffusion has neither a substrate nor a junction term.',
        'Device models retain their capacitances over drawn active regions.',
        'Device poly remains a conductor and shield.', '',
        'The kit solves two-dimensional rectangular sections directly with its',
        'finite-volume solver at 24 mesh divisions and extent 32, with at most six',
        'processes within the allocated budget (project settings). Excited terminals',
        'share one sparse factorization. A named section store can reuse', 'solved matrices across extractions.',
        'No coefficient interpolation or precomputed extraction tables are used.',
        'The default limit is 5,000 distinct sections (project value); raise it',
        'with `--section-limit`. The report gives solves, time, clamps and width notices.',
        f'Extracting the three analog layouts together took {solves} solves and {seconds:.2f} seconds',
        f"of solve time in the recorded batch with {analog['jobs']} processes sharing solved sections.",
        f"The command extracts one layout at a time. With {analog['jobs']} processes and no named store,",
        f"the inverter took {solve_time('inv')} of solve time,",
        f"the current mirror {solve_time('mirror')}, and the OTA {solve_time('ota5t')}.",
        f'The three separate commands took {cli_wall:.2f} seconds of wall time in total.',
        'Cost depends on geometry and hardware.', '',
        'Conductors on different layers couple only where their projections overlap.',
        'There is no fringe coupling between non-overlapping projections. Projection',
        'boundaries divide area and edge intervals. Each visible conductor is treated',
        'locally as a plane, and uncovered portions see the next conductor.', '',
        *multiwire_lines(root), '',
        'End faces carry no edge term. An end-on neighbour receives half the lateral',
        'term. Same-layer wires shield more distant neighbours.',
        'Pair corrections share each edge with its fringe term.',
        'With neighbours on both sides, negative combined plane charge is clamped',
        'to zero and counted; lateral terms remain the pair mutuals.', '',
        'Uniform minimum-pitch arrays of three and five wires on metal1, metal4',
        'and metal7, with adjacent or poly lower planes and open or adjacent upper',
        'planes, meet 10% wire-total and 15% adjacent-mutual bounds (project values).',
        f"The worst total error is {100*abs(at['error']):.4f}% ({environment(at['case'])});",
        f"the worst adjacent-mutual error is {100*abs(am['error']):.4f}% ({environment(am['case'])}).",
        f"Dense arrays far from the lower conductor overestimate the inner mutual by up to {100*abs(am['error']):.4f}%.",
        f"Omitted outer-pair coupling reaches {100*summary['array_omitted']['omitted_outer_relative']:.4f}% of the outer wire total.", '',
        f"The {summary['flanked_cases']:,} unequal-width flanked sections meet a separate 15% wire-total bound (project value).",
        f"Worst centre error is {100*abs(fc['error']):.4f}% ({environment(fc['case'])});",
        f"worst outer error is {100*abs(fo['error']):.4f}% ({environment(fo['case'])}).",
        f"The largest in-range adjacent-mutual error is {100*abs(fm['error']):.4f}% ({environment(fm['case'])}).",
        f"There are {summary['flanked_mutual_exceptions']:,} mutual exceptions among {summary['flanked_cases']:,} cases.",
        f"Of these, {in_range_exceptions:,} exceed the 20% bound within the cut-off. The rest omit a term beyond it.",
        f"There are {summary['clamped_cases']} clamped cases. Omitted outer-pair coupling reaches",
        f"{100*summary['flanked_omitted']['omitted_outer_relative']:.4f}% of an outer total.", '',
        'Lateral terms beyond 32 H are omitted, with H the larger of thickness',
        'and the nearer plane gap (the lower gap for an open top). At that cut-off,',
        f"the largest measured mutual is {100*tail['fine']['relative']:.4f}% of the smaller isolated total",
        f"({tail['environment'].replace('/', ' / ')}), over one to 64 minimum widths.",
        'This does not bound the tail for arbitrarily wider wires.', '',
        'Above 64 minimum widths, edge coefficients continue linearly in log width',
        'from direct solves at 32 and 64 minimum widths; plate area stays analytic.',
        'Continuation was verified at two, four and eight times that endpoint for',
        'isolated and paired metal1 wires over poly, with an open top or metal2 above.',
        'Other environments are outside that verification.',
        'Worst edge errors at those multiples are '+', '.join(f"{100*summary['extrapolation_worst_edges'][str(m)]:.4f}%" for m in (2,4,8))+'.',
        'The larger pair edge errors are accepted exceptions; every checked total',
        'stays within 1%. Beyond eight times the endpoint extraction continues', 'unverified and reports a notice.', '',
        f'The field oxide is {depth:g} nm deep with relative permittivity {epsilon:g}:',
        'unsourced project values, not measured process data. The plane lies below',
        'the silicon surface and does not shift the documented metal stack above it.',
        'Minimum-width isolated totals change as follows when only the named',
        'field-oxide quantity changes (project sensitivity observations):', '',
        '| Variation | Poly total (fF/um) | Poly change | Metal1 total (fF/um) | Metal1 change |',
        '| --- | ---: | ---: | ---: | ---: |']
    sensitivity={r['layer']:r['observations'] for r in record['substrate_sensitivity']}
    for poly,metal in zip(sensitivity['poly'],sensitivity['metal1']):
        lines.append(f"| {poly['name']} | {poly['total_F_per_m']*1e9:.8f} | {100*poly['relative_change']:+.4f}% | {metal['total_F_per_m']*1e9:.8f} | {100*metal['relative_change']:+.4f}% |")
    lines += ['',
        'Above metal10 the medium continues homogeneously with relative permittivity',
        '2.5; physical passivation remains missing.',
        'Exact plate and coaxial checks, mesh/domain refinement, charge balance and',
        'reciprocity verify the solver; all 30 fixed published-formula comparisons',
        f'stay within 15%, with worst difference {formula_error:.4f}% (project criterion).',
        'This verifies a predictive calculation, not silicon accuracy.',
        'The digital flow uses a separate per-length wire estimate described under',
        '[OpenROAD platform](#openroad-platform). There are no well/junction',
        'substrate coupling networks, inductance, frequency dependence or additional',
        'three-dimensional end/corner terms. Non-Manhattan geometry is refused.', '']
    return lines



def fill_lines():
    from generators.fill import MAX_INPUT_RECTS
    from generators.fill.gds import MAX_SIDE_NM, MAX_FILE_BYTES, MAX_SHAPES
    return ['## Metal fill', '',
            'The GDS command adds isolated fill on metal1 through metal10 using',
            'a greedy geometric method. It preserves drawn shapes and reports',
            'every remaining deficient or overfull density window. A remaining',
            'deficit does not prove that a different placement cannot meet density.',
            'Fill keeps only minimum spacing to wide wires: no generated tile',
            'reaches a wide-spacing run-length threshold. Wide spacing is judged',
            'per facing shape pair; a row of separate tiles is not one long neighbour.',
            'Explicit keepouts can prevent filling a window. DRC counts drawing',
            'and fill together for width, spacing, grid and density. Density checks',
            'report warnings. Use metal fill to meet the limits. The rule data still',
            'lists an unused schedule for errors from v0.8. Fill touching',
            'drawn metal is a separate error. LVS refuses fill touching drawn metal,',
            'a contact cut or a via cut, and otherwise excludes fill from conductors.',
            'Parasitic extraction ignores fill and does not include its capacitance.', '',
            'The command accepts one flat cell with rectangular geometry and the',
            'technology database unit. Hierarchy, paths, nonrectangular polygons,',
            'unknown purposes and existing fill are refused. The density domain',
            'is the drawing bounding box; undrawn die margins are not included.',
            f'Project resource limits are {MAX_SIDE_NM/1000:g} µm per axis',
            f'({(MAX_SIDE_NM/1000)**2:g} µm²), {MAX_INPUT_RECTS:,} selected input rectangles',
            f'plus keepouts, {MAX_SHAPES:,} total input shapes and {MAX_FILE_BYTES//(1024*1024)} MiB of input.',
            'With the pinned tools, filling all ten layers took about 0.7 seconds on',
            'a 10 µm by 10 µm test layout with 100 rectangles and about 21 seconds',
            'on a 100 µm by 100 µm layout with 10,000 rectangles. Fill uses one process.',
            'Use `--timeout SECONDS` to set a time limit for fill.',
            'A refusal prints one sentence and publishes no partial GDS.', '',
            'Fill inside place-and-route is not part of this command. Technology',
            'LEF and the OpenROAD platform need no separate fill purpose.', '']


def grid_lines(root=ROOT):
    from checks.models.grid.facts import near_zero_facts, gate_sweep_summary
    record = json.loads((Path(root)/'checks/models/grid/measured.json').read_text())
    accuracy = record['default_accuracy']
    measurements = near_zero_facts(record)
    sweep = gate_sweep_summary(record)
    growth = ', '.join(f'{a:g}–{b:g} V' for a,b in sweep['growing_intervals_v'])
    sweep_lines = [
        'The table is taken at |Vgs| = 1 V. A separate one-finger sweep at zero',
        'drain bias records |Vgs| = 0 to 1.1 V in 0.1 V steps (project values) for these geometries.',
        f'Both ratios grow at every sampled step within {growth} in every recorded case.'
        if growth else 'No sampled interval has both ratios growing in every recorded case.']
    for polarity, row in sweep['maxima'].items():
        p = row['point']
        sweep_lines.append(f"The largest recorded {polarity}MOS terminal-total ratio is {row['ratio']:.3g}, "
                           f"at W/L = {p['w']:g}/{p['l']:g} µm and |Vgs| = {row['gate_magnitude_v']:g} V.")
    if sweep['opposite_signs']:
        sweep_lines.append('The two gate shares have opposite signs at some recorded gate voltages.')
    junction = json.loads((Path(root)/'checks/models/junction/facts.json').read_text())
    lobe = junction['contact_lobe_width_nm']
    worst = max(junction['rows'], key=lambda row: row['maximum_relative_shortfall'])
    def interval(bounds):
        return f'{1000*bounds[0]:g}–{1000*bounds[1]:g}'
    table = []
    for row in measurements:
        p = row['point']
        table.append(f"| {p['polarity']}MOS | {p['w']:g}/{p['l']:g} | {row['gate_ratio']:.3g} | "
                     f"{row['terminal_ratio']:.3g} | {interval(row['crossings_v']['gate'])} | "
                     f"{interval(row['crossings_v']['terminal'])} |")
    capacitance = [
        '### Terminal capacitances', '',
        'The four source and drain capacitance parameter pairs are equal. For', 'one finger, the',
        'two body-junction capacitances agree at zero bias, and exchanging the',
        'channel terminals preserves capacitances seen by the circuit at nonzero',
        'drain bias. The check covers |Vds| = 10 mV, 100 mV and 1 V, with',
        '|Vgs| = 0 and 1 V, within a relative 1e-6 (a project allowance).', 'LVS accepts either orientation.', '',
        'With the channel on, near zero drain bias, the compact model divides',
        'the gate share, the body share and the capacitance seen looking into',
        'each channel terminal unequally between the two terminals. A body',
        'share can be negative. The table gives larger-to-smaller ratios for',
        'the gate shares and terminal totals at Vds = 0 and |Vgs| = 1 V, with',
        'the other terminals AC-grounded. It also gives the measured intervals',
        'of |Vds| where those shares become equal as the drain bias grows.', '',
        '| Device | W/L (µm) | Gate ratio | Terminal-total ratio | Gate crossing (mV) | Terminal-total crossing (mV) |',
        '| --- | ---: | ---: | ---: | ---: | ---: |',
        *table, '',
        'Near zero, the larger gate share and terminal total follow the channel',
        'node at the higher voltage for nMOS, or the lower voltage for pMOS.',
        'The shares exchange abruptly when the sign of Vds changes. The drawn',
        'orientation decides their assignment only at exactly zero drain bias.',
        'The sign step is resolved between −1 pV and +1 pV, with identical',
        'results in both sweep directions. The near-zero imbalance fades as',
        '|Vds| grows towards the crossings above; farther away, the shares',
        'continue to vary with bias and need not stay equal. The sums over',
        'both terminals are continuous through zero. A transistor used with',
        'source and drain tied together is not affected by this split. It',
        'matters for a switch or pass transistor that is on and simulated',
        'around Vds = 0. At zero drain bias, separate one-finger measurements',
        'at |Vgs| = 0 and 1 V excite the gate, the body, and source and drain',
        'together. The complex currents at the two channel terminals agree',
        'within the relative 1e-6 allowance for each excitation. In these',
        'measurements the unequal division acts on source–drain voltage only.', '',
        *sweep_lines, '',
        'Changing `xpart` to 0.5 or 1 did not remove the step. Changing `capmod`',
        "to 0 or 1 retained an on-state step and changed the model's target measurements.",
        'The shipped `capmod` and `xpart` remain unchanged.', '',
        'These are project measurements with pinned ngspice 44.2, at the',
        'typical corner and 27 °C, at the four geometry range corners and',
        'W=1 µm, L=0.2 µm, using 1 MHz AC excitation (a project value).',
        'The checked transistor subcircuits compute source and drain diffusion',
        'area and perimeter from the drawn geometry, including shared diffusions',
        'and narrow contact lobes. Source gets both outer diffusions for an even',
        'finger count; each terminal gets one for an odd count. LVS treats source',
        'and drain as interchangeable: a layout with its outer diffusions on the',
        "schematic's drain passes LVS while simulation assigns the two unequal",
        'junction capacitances to the opposite nets.',
        'For a transistor whose diffusions differ from the stand-alone transistor',
        'layout, such as one inside a standard cell, give `as`, `ad`, `ps` and `pd`:',
        'all four or none; the checked subcircuits refuse a partial set. The values are',
        'totals over all fingers, areas in m² and perimeters in m including the gate edge.',
        'The kit does not check supplied values against any layout. The LVS netlist reader',
        'accepts these terms on direct and checked instances, including a partial set',
        'that the simulator refuses on a checked subcircuit.',
        'At W=1 µm per finger, NF=2, zero bias and 27 °C, the measured source/drain',
        'junction-capacitance ratios are '+', '.join(
            f"{r['source_drain_ratio']:.3g} for {r['polarity']}MOS" for r in junction['two_finger_ratios'])+'.', '',
        'Unchecked direct model instances without explicit areas and perimeters',
        f'use rectangular diffusion distances. At per-finger widths of {lobe:g} nm',
        f'and above they reproduce the transistor layout. Below {lobe:g} nm',
        'they omit the contact lobes: zero-bias junction capacitance is low by',
        f"up to {100*worst['maximum_relative_shortfall']:.1f}% at {worst['width_nm']:g} nm (project measurements). Checked subcircuits and",
        'instances with explicit areas and perimeters do not have this omission.',
        'An instance that supplies only some of AS, AD, PS and PD gets the other',
        "terms from the card's distances; give all four or none.", '',
        'Generated cell netlists carry explicit AS, AD, PS and PD from their drawn',
        'diffusions. Shared areas and isolation edges are divided between terminals;',
        'each terminal keeps its gate edge. Exact per-net geometry checks and',
        'zero-bias junction-capacitance checks at the typical corner and 27 °C cover',
        'all generated cells. LVS checks connectivity and transistor dimensions,',
        'but does not compare diffusion areas or perimeters. These areas describe',
        'the generated cells; hand-edited cell netlists have no such guarantee.', '',
        'Only zero-bias junction capacitance at 27 °C is checked against the drawing.',
        'Its dependence on bias, the absence of a temperature dependence, and the',
        "junction leakage current come from the compact model's defaults and are", 'not project values.', '']
    leakage = ['## Leakage currents', '',
        "Ngspice's default absolute current tolerance is 1 pA at any current.",
        'This absolute error matters for currents of the order of 1 pA to tens',
        'of pA. Set a smaller `abstol` when leakage currents matter, for example:', '',
        '```spice', '.options reltol=1e-9 abstol=1e-18 vntol=1e-12', '```', '',
        f"In the {accuracy['planned_points']:,}-point project run, the two orientations of a transistor",
        f"differed by more than the exchange allowance at {accuracy['tightened_points']} points.",
        'At those points, tighter options changed the default source current by up to '+
        f"**{100*accuracy['max_relative']['relative_error']:.6g} %** of the tightened current",
        f"and the largest absolute change was **{accuracy['max_absolute']['absolute_error']:.6g} A**.",
        'The largest relative change occurred on a default current of about '+
        f"{abs(accuracy['max_relative']['default_current'])*1e12:.2g} pA;",
        'the largest absolute change occurred on about '+
        f"{abs(accuracy['max_absolute']['default_current'])*1e12:.2g} pA.",
        'Points where the orientations agreed were not compared with tighter options.',
        'These observed differences are project measurements, not error bounds.', '']
    return capacitance, leakage



def liberty_lines(root=None, *, release_15=None, release_50=False):
    from checks.liberty.history import release_sample
    from generators.digital.liberty.config import CORNERS
    root = Path(root) if root is not None else ROOT
    if release_15 is None:
        tech = root/'tech'
        # A standalone Liberty directory has no release selection of its own.
        selection = Projection(tech) if tech.is_dir() else Projection()
        release_15 = selection.version >= (1, 5)
    record = root/'liberty/record.json'
    stored = json.loads(record.read_text())
    grid = stored['grid']
    slews = ', '.join(f'{v:g}' for v in grid['slews_ps'])
    loads = ', '.join(f'{v:g}' for v in grid['loads_ff'])
    corners = ', '.join(f'{key} at {v:g} V and {temp} °C' for key, (v, temp, _) in CORNERS.items())
    cell_count = len(stored['cell_set']['cells'])
    history = stored['method']['history']
    checks = stored['checks']
    independent = checks['independent']
    ordering = checks['ordering']
    max_files = {info['corner']: filename for filename, info in stored['files'].items()
                 if info['view'] == 'max'}
    points = sum(len(release_sample((record.parent/filename).read_text(), corner)[2]) for corner, filename in max_files.items())
    # Ordering counts the delays shared by all corners once per view.
    # Each delay has a transition entry and each sample checks both views.
    entries = 2 * len(max_files) * sum(view['checked']['delay'] for view in ordering.values())
    independent_counts = f"{independent['passed']:,} of {independent['entries']:,} independent entries matched"
    min_exceptions = len(ordering['min']['exceptions'])
    max_exceptions = len(ordering['max']['exceptions'])
    verdict = ('passed the full independent simulation comparison and corner ordering'
               if independent['entries'] == independent['passed'] and not (min_exceptions or max_exceptions)
               else 'had failures in the independent simulation comparison or corner ordering')
    summary = checks['interpolation']
    relative = summary['relative_difference']
    absolute = summary['absolute_difference_ns']
    library = (
        'This section describes the 4.5 library. For 5.0, see the '
        '[compact standard-cell timing limits](#release-50-compact-standard-cells).\n\n'
        if release_50 else '')
    lines = f'''## Liberty characterization

{library}The {cell_count}-cell library has two Liberty files at each of three corners.
Use the minimum library for early paths (hold and removal) and the
maximum library for late paths (setup and recovery). See the
[loading commands for OpenSTA and OpenROAD](guide/digital-flow.md#load-the-timing-libraries).
The two libraries share constraint tables, leakage and one input
capacitance per pin.

Characterization uses cell netlists with checked transistor subcircuits
and drawn diffusion geometry. Results are pre-layout and predictive.
The seven-by-seven characterization grid uses project values. Input slews are
{slews} ps. Loads are {loads} fF.
The project corners are {corners}.
These are timing corners. None is a worst-case leakage corner.
Fast process at high temperature is not characterized.
Input slew is the 20% to 80% time of a linear ramp. Output transition
uses the same thresholds. The load is one capacitor to ground.
Delay uses input and output 50% crossings. Each sensitizing side-input
state has its own conditional arc.
Constraint tables use data and clock slew, with a 4 fF load, a 512 ps
partner margin and a 20% delay-increase boundary (project values).
Setup, hold, recovery and removal are bracket midpoints with resolution ±0.5 ps.
The default limits for output transition (160 ps) and capacitance (16 fF)
are the upper ends of the measured range. The transition limit can be
reached before the capacitance limit. For a 10 ps input transition,
interpolating the maximum-library tables gives a 160 ps output transition
on the slowest edge of `NAND2_X1` at about 14.5 fF at the typical corner
and 10.4 fF at the slow corner. For `NOR4_X1` the corresponding loads
are 4.6 fF and 2.9 fF. At 16 fF, the longest output transitions of
`INV_X1` are 173 ps at typical and 238 ps at slow. The larger `BUF_X8`
drives 16 fF with transitions of at most 24 ps at typical and 34 ps at
slow, rounded to the nearest ps. For a drive like this, 16 fF is the
end of the measured range even though the output still meets the
transition limit. Check both slew and capacitance at every corner.
Behavior outside the grid is uncharacterized.
The simulator aborted eleven setup probes with a time step too small:
eight at the slow corner (`DFFR_X1`, `DFFR_X2`, `DLH_X1` and `SDFF_X1`)
and three at the typical corner (`SDFF_X1`). They completed at half the
time step.

For each input edge and grid point, the minimum library holds the fastest
delay and shortest transition. The maximum library holds the slowest delay
and longest transition. For combinational arcs, the measurements cover
every reachable earlier input state, including the start from a DC operating
point. A history launch starts at least {history['initial_dwell_ps']} ps after the previous
input edge with the output within {1e3*history['launch_tolerance_v']:g} mV of its DC level.
The wait grows in {history['dwell_step_ps']} ps increments as needed, up to {history['maximum_dwell_ps']} ps.
These are project values.
The resulting entries are measured extremes. Real circuits can fall outside them.
Sequential arcs use only the DC start. Clock-to-output delays and
transitions and all constraint tables are identical in both libraries.

The table gives the largest differences from the DC start in each corner,
with their signs. The minimum delay in the exclusive-or and multiplexer
group differs most at `XNOR2_X1` input `B` with a 160 ps input transition
and 1 fF load. The group with no floating node has its largest delay
difference at `NOR4_X1` input `A`. Where no internal node floats before
launch, maximum delay equals the DC-start delay. Median delay differences
in magnitude are below 0.15 ps in each group and corner. The largest
transition differences are at input `B` of `XOR2_X1` or `XNOR2_X1` with
a 160 ps input transition.

| Entry minus DC-start value (ps) | Fast | Slow | Typical |
| --- | ---: | ---: | ---: |
| Minimum delay, floating node in XOR, XNOR or multiplexer | −7.9 | −11.4 | −10.2 |
| Minimum delay, floating node in another cell | −0.8 | −0.9 | −1.2 |
| Minimum delay, no floating node | −1.1 | −1.7 | −1.6 |
| Maximum delay, all groups | +1.15 | +1.02 | +1.25 |
| Minimum transition, all groups | −6.9 | −10.5 | −9.0 |
| Maximum transition, all groups | +3.1 | +5.0 | +4.6 |

At the fast corner, 7.0 ps of the 7.9 ps delay difference on that
`XNOR2_X1` edge remains 100 ns after the previous edge. At the slow
corner, the 11.2 ps difference on `XOR2_X1` input `B` at 160 ps slew
and 0.5 fF falls to 10.4, 8.9, 6.6, 3.4, 0.3 and 0.0 ps after 1, 2, 4,
8, 16 and 32 ns, respectively. The typical-corner measurements give the
table gaps above at the characterization dwell. The longer-period sweep
covered the fast and slow corners.

In a simulated flip-flop–gate–flip-flop path with a 500 ps period and
nominal loads, analysis with the DC-start table put the arrival through
`XOR2_X1` input `B` later than the fastest history by 2.9 ps (4.7%) at
fast, 5.2 ps (4.5%) at slow and 4.0 ps (4.8%) at typical. After removing
the offset on the same path with a DC start, the fastest histories arrived
earlier than the minimum-library arrival by the amounts below. The capture
clock was low throughout the data transition. In the heavy-load NOR4
fixtures, the next capture edge was 1 ns after launch at fast and slow
and 1.5 ns at typical.

| Arrival before the minimum-library prediction after DC correction (ps) | Fast | Slow | Typical |
| --- | ---: | ---: | ---: |
| `XOR2_X1` input `B`, nominal load | 0.05 | 0.14 | 0.07 |
| `NOR4_X1` input `A`, nominal load | 0.05 | 0.21 | 0.10 |
| `NOR4_X1` input `A`, 16 fF fast and typical, 8 fF slow | 0.15 | 1.42 | 1.05 |

The timing tables describe cells whose nets have finished their previous
transition. Keep each net’s 20% to 80% transition time below one sixth of
the shortest interval between its edges. For data nets, use one sixth of
the clock period as the `set_max_transition` limit. With a 160 ps
transition on the launching flip-flop output, its clock-to-output delay
was 16.5 ps shorter at the fast corner and 22.7 ps shorter at the slow
corner than the settled start at 500 ps between edges. At 750 ps the
differences were 1.5 and 3.2 ps, and at 1000 ps they were 0.1 and 0.4 ps.

The libraries give a flip-flop data pin its capacitance with the clock low
(about 1.1 to 1.2 fF). With the clock high the pin loads its net with about
0.23 fF. The flip-flop decides its own hold check while its latch is
still open, when the low-clock capacitance applies. Other cells on the
same net can see the edge earlier while that clock is high. With an X1
driver and about 2 fF of other load, the edge was 5.0 ps earlier at the
fast corner, 8.2 ps at the slow corner and 6.3 ps at the typical corner
compared with the clock-low simulation. Allow for this in the hold margin
of those other cells. On the routed setup slices at the typical corner
with ideal pin clocks, the final arc was 11.6 ps faster with the capture
clock high than low on the counter (an `XNOR2_X1` driver) and 10.1 ps
faster on the fractional-N controller (an `AOI31_X1` driver). The
controller slice uses one stable assignment per cut side net. Its
sequential reachability was not established.

Input capacitance is charge into the pin during a 40 ps edge divided
by the voltage step, with the output switching into 4 fF. This includes
charge coupled from the output.
For a pin with sensitizing states, only its first sensitizing state is measured.
Clock and latch-gate capacitance initializes storage low for rising edges
and high for falling edges.
Leakage is supply current times supply voltage only. It covers binary input
vectors after sampling the data input. Other storage histories at the same
input vector may give different leakage.
Fillers and the tap cell have supply pins and areas. Their models give no
signal timing, capacitance or leakage.
Internal power is not characterized. Sequential timing has no external
measured-device or silicon comparison.

`make check` checks file and input identities, structure, sequential state
and corner ordering, and tests whether it detects deliberate faults.
OpenSTA reads every library and checks cells, pins and directions. For each
library it compares 12 grid values from six arc classes covering inverter,
buffer and NAND delays and flip-flop clock-to-output, setup and hold.
At each corner the paired conditional-path run uses the minimum library for
early paths and the maximum for late paths. The minimum library has no
separate conditional-path run of its own. The check times pins with multiple
conditions in every sensitizing state using tie cells and case analysis.
It checks that the possible input edge uses the condition’s table and that
the other input edge gives no path for that output edge. With free side
inputs it checks the fastest and slowest conditional path delays.
Yosys compares combinational truth tables and sequential next states.
An independent state check requires the exact timing groups for each
sequential cell kind, including related pins and edges. Removing the latch
data arc tests that the check detects the fault.
The scan flip-flop and the cells drawn by the seeded simulation sample
have their netlist terminal order checked against the library pins.
The independent simulation sample draws eight entries per corner and
library view, one of each measurement kind, with a different selection per corner.
The benches share cell circuits, model libraries, corner voltage and
temperature, measurement conventions and the Liberty reader. Each bench
uses its own simulator decks, waveform capture and searches.
The history replay samples {4 * points:,} of the {entries:,} minimum and maximum delay
and transition entries across the three corners. It repeats the history
measurement at {points:,} seeded combinational grid points and requires the measured
extremes to agree with the tables within 0.002 ps absolute. When the check’s
launch error is within 0.001 mV of the settling limit, it allows either that
dwell or the next one for that start.
The published files {verdict}.
The record shows {independent_counts}.
Corner ordering exceptions total {min_exceptions:,} for the minimum view and {max_exceptions:,} for the maximum view.

With the capture clock low, all five routed setup measurements at the
typical corner arrived later than the maximum-library prediction.
SPICE was 0.5 to 4.4 ps later on the counter and divider and 21.7 ps
later on the fractional-N controller. The differences were 0.2% to 1.2%
of the predicted late arrival. The maximum library gives measured
extremes, and setup arrivals can exceed its prediction. The project
guidance is to keep setup slack of at least 2% of the data arrival.
The standalone comparison allows 10% of each STA arrival at that end
of the interval.

| Example | Early-to-late interval width (ps) | Early-end allowance (ps) | Late-end allowance (ps) |
| --- | ---: | ---: | ---: |
| Counter | 6.5 | 23.0 | 23.7 |
| Divider | 4.6 | 36.5 | 37.0 |
| Fractional-N | 142.4 | 215.8 | 230.0 |

The counter and divider measurements cover ideal pin clocks and their
shared clock trees. The divider uses the worst path with reachable,
stable side inputs. The fractional-N slice uses one stable assignment
per cut side net. Its sequential reachability was not established.
With ideal pin clocks it gave arrivals of 2311.5 ps with the capture
clock high and 2321.6 ps with it low, against STA arrivals of 2157.6 ps
(early) and 2299.9 ps (late).
[Routed setup measurements](../checks/digital/paths/README.md#results-with-the-published-libraries)

Timing arcs are measured with one input switching. In isolated gate
simulations for the v0.5 preview at the fast corner with 10 ps input
slew and 1 fF load, the delay was up to 6.5 ps shorter with two inputs
switching at once and up to 7.6 ps shorter with four, compared with the
fastest preview table arc. With 5, 10 and 20 ps between two inputs, the
largest gains were 4.1, 1.9 and 0.0 ps, respectively. The command
`sh checks/digital/paths/compare.sh --cells` produces the cell table.

The routed hold comparisons use the published libraries, 75 µm signal
and 60 µm clock wire targets, and post-clock global placement in the
fractional-N core. With side inputs held, the counter register margins
in SPICE were 0.5 ps smaller than STA at typical and fast. The
fractional-N register margin was 20.985 ps in SPICE versus 21.485 ps in
STA at typical, and 14.933 ps versus 16.433 ps at fast. The divider's
SPICE margins with side inputs held were 1.5 to 2.5 ps larger than
STA. In the separate modulus-change sweep, the smallest sampled SPICE
margins on the divider's input path were 32.024 ps at typical and
24.183 ps at fast, against overall STA slacks of 43.452 and 32.268 ps.
The divider expects a modulus held constant between resets.
[Routed hold comparisons](../checks/digital/paths/README.md#hold-measurements)

In {summary['samples']} seeded delay and transition comparisons, bilinear interpolation
of the seven-by-seven DC-start tables was compared with independent
simulation at slew and load points between adjacent grid indices.
These descriptive results have no acceptance bound. Relative differences
use simulation as the denominator.
The largest relative difference is {100*relative['maximum']:.6g}%. The median is {100*relative['median']:.6g}%.
The largest absolute difference is {1000*absolute['maximum']:.6g} ps. The median is {1000*absolute['median']:.6g} ps.
'''.splitlines()
    for view in stored['views']:
        facts = ordering[view]
        names = sorted({row['key'][0] for row in facts['leakage_minority_states'] if row['ss'] <= row['tt']})
        cells = ', '.join(f'`{name}`' for name in names) or 'none'
        role = {'min': 'minimum', 'max': 'maximum'}[view]
        lines += [
            f"In the {role} libraries, the slow corner has higher leakage than typical in "
            f"{facts['leakage_slow_above_typical']} of {facts['checked']['leakage']} states.",
            f"The fast corner has higher leakage than typical in {facts['leakage_fast_above_typical']} states.",
            f'The cells with states at or below typical at the slow corner are {cells}.']
    lines += ['', 'These are descriptive counts, with no leakage ordering criterion.', 'All leakage values must be finite and positive.', '']
    if not release_15:
        return lines
    lines += [
        '### State-dependent digital power', '',
        'In the 1.5 digital power evaluation, the pinned OpenSTA 3.1.0 reader',
        'gives equal weight to multiple `when` internal-power tables for the',
        'same combinational input-to-output arc. The Liberty tables retain the',
        'energy measured for each input state. At 20 ps input slew and 4 fF load,',
        'the equal-weight mean of rise-plus-fall energy differs from each state’s',
        'own energy across TT, SS and FF by −41% to +39% for `OAI31_X1` input `B`,',
        '−39% to +37% for `AOI31_X1` input `B`, −34% to +36% for `OAI221_X1`',
        'input `C`, −33% to +34% for `AOI221_X1` input `C`, and up to +27% for',
        '`XNOR2_X1` input `B`. Over the full characterized 7×7 grid, deviations',
        'reach −42% and +43% for `OAI31_X1` input `B`.', '',
        'For `MUX2_X1` with `A=0, B=1`, toggling select gave OpenSTA internal',
        'power up to +21.35% at TT, +18.38% at SS and +15.09% at FF compared',
        'with the connected ngspice circuit. The power check records this',
        'difference separately when independent replay of both edges of every',
        'contributing table agrees within 3% or 0.02 fJ, whichever is larger,',
        'at the measured slew and load, the reported power matches the',
        'equal-weight mean within rounding tolerance, and the exercised state’s',
        'table power agrees with the circuit measurement within 15% or 5 nW,', 'whichever is larger.', '',
    ]
    return lines


def platform_lines():
    from generators.digital.platform import choices
    from generators.digital.platform.routing import signal_layers
    signals = signal_layers()
    from checks.digital.platform.fixture import routing_layers
    coverage = routing_layers()
    metals, cuts = coverage['routing_metals_used'], coverage['routing_cuts_used']
    return ['## OpenROAD platform', '',
            'The generated platform uses the kit site, cell GDS and LEF, technology LEF',
            'and the typical maximum Liberty library for routing. Placement packs cells',
            'in site order with one abutting tap per logic cell, in separated', 'unmirrored rows. Every separate',
            'well island receives a tap; a cell wider than the tap-distance contract',
            'or a design exceeding the available rows is refused.',
            f'The default floorplan has {choices.CORE_SITES} sites across and '
            f'{choices.usable_rows()} usable rows. These are project choices.',
            'Power straps use project choices expressed as multiples of the kit row',
            'height and minimum metal widths in `generators/digital/platform/choices.py`.',
            f'The track offset is a project choice of {choices.TRACK_OFFSET_GRID_STEPS}',
            'manufacturing grid step, keeping tracks off the cell boundary; other',
            'on-grid offsets can also route. Pitch and pin directions follow technology LEF.',
            f'The signal routing range is a project choice: {signals[0]} through {signals[-1]}.',
            'If detailed routing leaves any design-rule violations, the flow stops',
            'before writing the routed layout and database.',
            'Two OpenROAD test designs cover the 34 original and 15 added signal cells.',
            'The platform check covers placement legality,',
            'power vias, geometric continuity of every supply rail and cell supply pin,',
            'global and detailed routing, and the merged layout under the full kit DRC',
            'deck. Density results are reported separately. Both well-tap rules must pass.',
            'Wrong track alignment, omitted taps, wrong layer resistance, missing RC',
            'units and omitted via connectivity are deliberate controls. The track',
            'control tests grid alignment only. This adds routing coverage to',
            'the separate cell and technology-LEF checks described above.',
            f'The fixture uses {metals[0]} through {metals[-1]} and {cuts[0]} through {cuts[-1]} for routing',
            'and power; it does not establish routed DRC coverage of upper metals or cuts.',
            'Supply terminals are declared on the top strap metal. OpenROAD',
            '`check_power_grid` passes connectivity for VDD and VSS, in addition to',
            'the geometric check. Removing supply via1 connections fails both checks.',
            'Voltage drop and current capacity are not analysed: no activity or source', 'model is provided.',
            'Nominal layer resistance comes from the technology stack. The kit field',
            'solver gives area and fringe capacitance per length for a minimum-width',
            'isolated wire over a full plane at the next conductor below, open above.',
            'This geometry is a project choice for estimating wire load.',
            'All ten metals and ten cuts are read back from OpenROAD within a', 'relative allowance of 1e-6.',
            'Command units are explicitly ohms, picofarads and micrometres, independent',
            'of the Liberty resistance unit. Explicit coupling between neighbours,',
            'wire RC variation and an OpenRCX rule file are outside this platform.',
            'The platform check itself includes no clock tree, timing repair, fill,',
            'routed LVS or timing closure.', '']


def flow_lines():
    from generators.digital.flow import choices
    from generators.digital.platform.routing import ANTENNA_REPAIR_MARGIN_PERCENT
    return ['## RTL to routed layout', '',
            'The kit command synthesizes synchronous designs with the typical maximum',
            'Liberty library. It then runs floorplan, tapped placement, clock tree, hold',
            'repair, power-grid connectivity, routing, GDS layout assembly, routed CDL', 'and static timing.', '',
            f'The floorplan target is {choices.TAPPED_UTILIZATION:.0%} of the unmirrored row area,',
            'including the area of an abutting tap for each cell. This is a project',
            'value. Designs that fit this target keep the installed floorplan and',
            'packing. Larger designs get a roughly square core with the installed',
            'margins, rounded to whole sites and pairs of rows. OpenROAD places and',
            'legalizes the cells, reserving space for taps. It repairs slew and',
            'capacitance using the slow maximum library with kit data buffers and a project',
            f'repair margin of {choices.ELECTRICAL_MARGIN_PERCENT}% on the electrical limits.',
            f'The placement-based wire-length targets are {choices.WIRE_REPAIR_LENGTH_UM:g} µm',
            f'for signal nets in all cores and {choices.CLOCK_WIRE_REPAIR_LENGTH_UM:g} µm for clock nets in larger cores.',
            'Both are project values in `generators/digital/flow/choices.py`.',
            'OpenROAD warns that a target below its delay optimum can increase wire delay.',
            'The flow uses the typical maximum library for the clock tree and repeats',
            'signal repair with the slow maximum library after clock-buffer legalization',
            'with a fresh placement estimate. In larger cores, if repair changes cells,',
            'OpenROAD globally places every movable cell again with tap padding before',
            'detailed placement. This includes flip-flops and clock buffers. Clock nets',
            'receive no further electrical repair. A later release may repair', 'clock nets after this step.', '',
            'Across the five fractional-N runs with this placement step, the peak',
            'clock-buffer load at typical was 12.3 to 14.7 fF (16 fF limit), the peak',
            'clock slew at slow was 127.0 to 158.3 ps (160 ps limit), and typical setup',
            'skew was 132.3 to 137.3 ps. At the same nominal 75 µm signal and 60 µm clock',
            'targets without the step, these were 10.4 fF, 113.8 ps and 126.3 ps.',
            'Dedicated clock buffers peaked at 9.7 fF in that run.',
            'In the matched run with the step, they were 14.1 fF, 127.0 ps and 133.0 ps.', '',
            'OpenROAD can repair violations flagged on the global routing guides by',
            'moving part of a wire to a higher layer. During repair it suspends the',
            f'n-diffusion exemption and applies a project margin of {ANTENNA_REPAIR_MARGIN_PERCENT}%',
            'to the per-metal limit of 300:1. The library has no antenna diode cell.',
            'The routed check uses the full limit and the n-diffusion exemption.',
            'The detailed router ignores the antenna rules, so if it moves a net to a',
            'higher layer and causes a violation, the routed check stops the flow.',
            'The flow writes `antennas.rpt`. To remedy a violation, change a placement',
            'or routing setting and rerun the flow.',
            'In the v0.5 preview, the fractional-N controller’s worst checked ratio',
            'in the kit’s DRC was 231.78:1 on metal2. Nets that reach n-diffusion',
            'are exempt from that check and can have higher ratios. The example checks',
            'apply the kit’s DRC to the merged layout.',
            'The stricter DRC also counts top-level port metal (up to about',
            '0.25 ratio units in the preview examples) and cell pin metal on metal1, below',
            'the signal routing layers.', '',
            'The grid connects each unmirrored row with metal1 rails, metal4 vertical',
            'straps and metal3 horizontal straps. Larger cores use a project value of',
            f'{choices.SCALED_STRAP_PITCH_MULTIPLIER} times the installed strap pitch with the',
            'installed widths, offsets, spacing within each pair and via stack.',
            'The connectivity checks cover VDD and VSS.', '',
            'Project clock-buffer choices are '+', '.join(choices.CLOCK_BUFFERS)+',',
            'with root '+choices.CLOCK_ROOT+' and clock-tree options',
            '`'+' '.join(choices.CTS_OPTIONS)+'`. Hold repair uses propagated clocks, nominal',
            'placement RC and '+', '.join(choices.HOLD_BUFFERS)+'. With the fast minimum library',
            f'it repairs to an estimate of at least +{choices.DIRECT_HOLD_MARGIN_NS:.3f} ns for a flip-flop output wired',
            f'directly to a flip-flop data input and +{choices.HOLD_MARGIN_NS:.3f} ns for other paths.',
            'The flow checks both margins after legalization.',
            'Both are project values. Designs can protect named synthesized nets from',
            'hold repair. The fractional-N controller protects the net between its reset',
            'flip-flops. Routing and later timing can give different slack.',
            f'Global routing uses {choices.CRITICAL_NETS_PERCENTAGE}% critical nets, a project value.',
            'With two jobs and the pinned tools, the whole flow took about 8.1–9.1 seconds',
            'for the counter, 19–20 seconds for the ramp controller, 45.4–48.0 seconds for the',
            'programmable divider and 4–5 minutes for the fractional-N controller.',
            'The flow lets each stage finish by default. Add `--timeout SECONDS`',
            'to set a time limit for each stage.', '',
            'The counter, programmable divider, fractional-N controller and ramp',
            'controller checks require zero routing and antenna violations, zero',
            'unwired nets, zero non-density DRC markers and a routed LVS match.',
            'They require non-negative setup and hold slack and zero total negative',
            'slack at the typical, slow and fast Liberty corners.',
            'Timing reports read the minimum library for early paths',
            'and the maximum library for late paths at each corner.',
            'OpenROAD propagates the clocks before estimating',
            'placement-based wire resistance and capacitance, so the same nominal',
            'SPEF covers clock and signal nets at all corners.',
            'Typical timing requires zero slew and capacitance violations. Slow and fast',
            'timing report these violations without enforcing those electrical limits.',
            'A violation can put a timing lookup outside the characterized grid.',
            'Each corner result records the violation counts and the largest checked', 'slew and capacitance.',
            'The flow writes timing paths, slacks and skew for each corner.',
            'After the last placement, the flow reports slew and capacitance without',
            'repairing or enforcing their limits. Post-routing electrical violations and',
            'negative setup or hold slack do not cause the flow command to fail.',
            'The example checks enforce the timing criteria above.',
            'After each run, review the placement logs and the antenna count in',
            '`antennas.rpt`. Read the slew and capacitance in each corner timing report,',
            'including the values on clock nets.', '',
            '### Routed example measurements', '',
            'All four examples passed with the published library pairs. The',
            'fractional-N controller uses a 4 ns clock. The other examples use 2 ns.',
            'Both periods are project values. The table uses the placement-based wire',
            'estimates. The flow added four hold buffers to the divider, two to the',
            'fractional-N controller, one to the ramp controller and none to the', 'counter.', '',
            '| Example | Corner | Worst setup slack (ns) | Worst hold slack (ns) | '
            'Slew violations | Peak slew (ps) | Capacitance violations | Peak capacitance (fF) |',
            '| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |',
            '| Counter | Typical | 1.799156 | 0.088580 | 0 | 84.695 | 0 | 7.537 |',
            '| Counter | Slow | 1.710477 | 0.123558 | 0 | 115.227 | 0 | 7.471 |',
            '| Counter | Fast | 1.853337 | 0.067400 | 0 | 64.588 | 0 | 7.605 |',
            '| Divider | Typical | 1.633865 | 0.043452 | 0 | 110.233 | 0 | 6.079 |',
            '| Divider | Slow | 1.477194 | 0.063219 | 0 | 159.043 | 0 | 6.053 |',
            '| Divider | Fast | 1.731423 | 0.032268 | 0 | 79.055 | 0 | 6.106 |',
            '| Fractional-N | Typical | 1.931553 | 0.021485 | 0 | 120.302 | 0 | 14.309 |',
            '| Fractional-N | Slow | 1.031623 | 0.031600 | 1 | 164.427 | 0 | 14.270 |',
            '| Fractional-N | Fast | 2.487383 | 0.016433 | 0 | 91.280 | 0 | 14.350 |',
            '| Ramp controller | Typical | 1.707980 | 0.038786 | 0 | 97.761 | 0 | 11.141 |',
            '| Ramp controller | Slow | 1.583933 | 0.055684 | 0 | 132.497 | 0 | 10.911 |',
            '| Ramp controller | Fast | 1.786654 | 0.029587 | 0 | 74.864 | 0 | 11.380 |', '',
            'The five runs cover one design, the 2,907-cell fractional-N controller,',
            'in a roughly 227 µm square core. The clock tree and repair buffers raised',
            'tapped utilization from 55% to about 75%. OpenROAD reported 78.4% to 80.4%',
            'use of the available placement area during post-clock global placement.',
            'The floorplan stays fixed as buffers are added. The wire-length and',
            'utilization targets are flow settings with no command-line options.',
            'The full fractional-N check passed with the default settings and with',
            'wire capacitance scaled to 97% and 103% of nominal. It also passed at',
            'signal wire targets of 70 and 80 µm with the default clock target.',
            'All five routes had zero antenna violations. They reached 15.50 fF of',
            'capacitance at typical (16 fF limit), 168.1 ps of slew at slow (160 ps',
            'limit), and 158.3 ps of clock slew at slow. One slow-corner slew violation',
            'remained at nominal settings, at 103% capacitance and at the 70 µm', 'signal target.',
            '[Placement and routing trials](../generators/digital/README.md#rtl-to-routed-layout)', '',
            'The fractional-N check also requires typical setup slack of at',
            f'least {choices.FRACN_SETUP_SLACK_FRACTION:.0%} of the period and limits peak resident memory to '
            f'{choices.FRACN_PEAK_RSS_LIMIT_BYTES / 10**9:g} GB per process.',
            f'It caps each process at {choices.FRACN_ADDRESS_SPACE_BYTES / 1024**3:g} GiB of address space. These are project values.',
            'With two jobs and the pinned tools, DRC and LVS each took about four',
            'seconds on the inverter. Use `--timeout SECONDS` with either',
            'command to limit each tool invocation. A KLayout timeout gives',
            '`KLayout application could not run` (exit 2).',
            'The registered fractional-N check used up to 1.01 GB of resident memory',
            'per process with eight jobs. Routed LVS on the v0.5 preview controller',
            'used up to 0.609 GB per process with two jobs.',
            'See the [routed LVS limits](#routed-lvs) for the effect of slanted shapes.', '',
            "The divider's active-low reset `rst_n` asserts asynchronously and uses",
            'an ideal source with a project input delay of 0.0 ns against `clk`.',
            'The source has no input transition, driving cell, synchronizer or reset',
            'tree. The check covers recovery and removal on reset release. The',
            'resulting slack applies to this ideal source. The flow treats',
            '`clk_out` as a data output and defines no generated clock for it. Timing',
            'analysis excludes logic clocked by `clk_out`.', '',
            'The fractional-N controller samples its reset and serial inputs through two',
            'flops and emits a synchronous clock enable.', '',
            'The ramp controller uses a 2 ns clock and samples reset and the',
            'comparator output through two flip-flops each. Timing excludes the paths',
            'from those pins to the first stages. The flow protects the two wires',
            'between sampling stages from hold repair. The controller returns a',
            'four-bit code and holds it until the next accepted start or reset.',
            'A comparator transition near a rising edge can shift the result by one',
            'code away from the range ends. The logic check exercises both capture',
            'times. Metastability, the analog ramp and comparator, and the accuracy',
            'of the complete converter need separate analysis.', '',
            '[Ramp controller](../examples/digital/ramp_ctrl/README.md)', '',
            'Across 290 timed flip-flop inputs in the v0.5 preview fractional-N controller,',
            'placement-based slack minus slack using wire RC estimated from routed centerlines',
            'ranged from −11.1 to +7.4 ps for fast-corner hold, with worst slacks of',
            '29.2 ps and 29.5 ps respectively. For slow-corner setup the difference',
            'ranged from −27.7 to +25.7 ps, with worst slacks of 1,130.3 ps and 1,158.1 ps.', '',
            'The placement estimate uses the resistance and capacitance of the',
            'lowest permitted signal layer. Routed-geometry extraction, explicit',
            'coupling between neighbours, wire RC variation, setup optimization, fill,',
            'voltage drop, current capacity and power analysis are outside this flow. The results are',
            'predictive and establish no silicon, manufacturing or sign-off validation.', '']


# Registered SS slow read at 160 ps / 4 fF, recorded to 0.001 ps. The
# crossings for each consecutive read are in DOUT[0], DOUT[1] order.
SRAM_SS_READ = dict(clock_slew_ps=160, load_ff=4, period_ps=Point().period_ps,
                    target_crossings_ps=(671.269, 643.033),
                    neighbor_crossings_ps=(644.490, 669.909))


def sram_receiver_setup_ps(root=ROOT):
    from generators.digital.liberty.config import CORNERS
    from generators.digital.liberty.writer import read_values
    view_maxima = []
    for _, _, label in CORNERS.values():
        path = Path(root) / 'liberty' / f'zpdk45_std__{label}__max.lib'
        values = read_values(path.read_text())
        setup = [value for key, value in values.items() if key[:4] == ('DFF_X1', 'CLK', 'D', 'setup_rising')]
        if not setup:
            raise ValueError(f'{path.name}: missing DFF_X1 CLK-to-D setup data')
        view_maxima.append(max(setup))
    return 1000 * max(view_maxima)


def sram_lines(root=ROOT):
    from generators.digital.liberty.config import CORNERS
    from generators.sram.contract import CONTRACT_PATH, load_contract
    from generators.sram.timing.stimulus import (
        ARRIVAL_MARGIN_PS, QUALIFIED_CYCLE_PS, READBACK_OPEN_PS, RECEIVER_SETUP_PS,
        SETTLED_HIGH, SETTLED_LOW, ports_by_role,
    )
    from generators.sram.timing.sweep import (
        CONSTRAINT_LOAD_FF, EXTENDED_PERIOD_PS, FOLLOWUP_CLOCK_PS, GRID, PAIRS, ROWS, max_load_ff,
    )
    contract = load_contract(Path(root) / CONTRACT_PATH.relative_to(ROOT))
    receiver_setup = sram_receiver_setup_ps(root)
    view_count = len(CORNERS)
    view_count_text = {1: 'one', 2: 'two', 3: 'three'}.get(view_count, str(view_count))
    view_noun = 'library' if view_count == 1 else 'libraries'
    pin = ports_by_role(contract)['read_data']['name']
    limit = max_load_ff(contract)
    slew_count = len(GRID.slews_ps)
    legal_loads = tuple(load for load in GRID.loads_ff if load <= limit)
    overloads = tuple(load for load in GRID.loads_ff if load > limit)
    slew_axis = ', '.join(f'{slew:g}' for slew in GRID.slews_ps)
    load_axis = ', '.join(f'{load:g}' for load in GRID.loads_ff)
    near_row, far_row = ROWS
    near_neighbor, far_neighbor = near_row ^ 1, far_row ^ 1
    pairs = ', '.join(f'({clock}, {data})' for clock, data in PAIRS)
    read = SRAM_SS_READ
    latest = max(max(read['target_crossings_ps']), max(read['neighbor_crossings_ps']))
    margin = READBACK_OPEN_PS - latest
    target_crossings = ' and '.join(f'{time:.3f}' for time in read['target_crossings_ps'])
    neighbor_crossings = ' and '.join(f'{time:.3f}' for time in read['neighbor_crossings_ps'])
    above_limit = ' and '.join(f'{load:g}' for load in overloads)
    overload_lines = [
        f'Each bit of {pin} supports at most {limit:g} fF of combined wire and receiver load.',
        f'The {above_limit} fF points use a {EXTENDED_PERIOD_PS:,} ps read cycle to measure delays and',
        'transitions beyond that limit.', '',
    ] if overloads else []
    return ['## SRAM read timing', '',
            f"The routed {contract.data['words']}-word, {contract.data['bits_per_word']}-bit SRAM samples on the "
            f"{contract.data['sample']['edge']} clock edge. The",
            'predictive simulations include resistance and capacitance estimated from',
            'the routed wires and a capacitive load on each output bit. In the tests,',
            f'row {near_row} represents addresses near the column periphery and',
            f'row {far_row} represents addresses at the far end. Their adjacent words are in rows',
            f'{near_neighbor} and {far_neighbor}, respectively.',
            'The write flips the target word from binary 01 to 10 or from 10 to 01.',
            'The next two edges read the target and neighbor. The neighbor has either',
            'the same new word or its complement, so consecutive reads can switch',
            'between 01 and 10 in both directions.', '',
            f'At legal loads, each bit of both words must stay at or below {SETTLED_LOW:g} VDD',
            f'for low or at or above {SETTLED_HIGH:g} VDD for high, from {READBACK_OPEN_PS} ps after its',
            'launching CLK 50% crossing until the next rising edge. The window comes',
            f'from the {QUALIFIED_CYCLE_PS} ps cycle used to qualify the core. It reserves {RECEIVER_SETUP_PS} ps for',
            f'DFF_X1 setup, rounded up from {receiver_setup:g} ps across the {view_count_text} maximum timing {view_noun}.',
            f'It also reserves {ARRIVAL_MARGIN_PS} ps for clock and data uncertainty (project value).', '',
            f'The first sampled load is {min(GRID.loads_ff):g} fF.',
            'There is no lower load check. At zero load, the capacitance check reports',
            '`MET` and the read tables extrapolate to a shorter delay than at the first sampled load.',
            f'Each {pin} bit supports a maximum load of {limit:g} fF. Liberty stores the limit',
            f'as `max_capacitance`. For a larger load, put a buffer after {pin} and keep',
            'the wire and buffer input within that limit.',
            f'The read-window requirement applies at loads up to {limit:g} fF.', '',
            f"In the SS pilot with {read['period_ps']:,.0f} ps between edges, row {far_row} read 10 and",
            f'row {far_neighbor} read 01. In {pin}[0], {pin}[1] order, the rail crossings were',
            f'{target_crossings} ps after the target launch and', f'{neighbor_crossings} ps after the neighbor launch.',
            f"At SS with {read['clock_slew_ps']:g} ps clock slew and {read['load_ff']:g} fF load, "
            f'the settling margin is {margin:.1f} ps.', '',
            f'The propagation tables cross clock slews of {slew_axis} ps with',
            f'output loads of {load_axis} fF. The read grid has',
            f'{slew_count * len(GRID.loads_ff)} combinations per corner, with {slew_count * len(legal_loads)} legal'
            f' and {slew_count * len(overloads)} overload points.',
            f'Keep CLK and input slews at the macro pins within {min(GRID.slews_ps):g}–{max(GRID.slews_ps):g} ps.',
            'OpenSTA extrapolates the read tables without a warning. Compare the pin',
            'reports with both ends of the measured range even when STA reports a path.',
            'The example uses `set_max_transition` to check the upper bound on data pins',
            'and propagated clocks. For an ideal clock, compare the `Slew` column at',
            '`mem/CLK` with the measured range by hand.', 'STA gives no diagnostic below the first sampled slew.',
            '[Inspect pin slews in the read example](guide/digital-flow.md#use-an-explicit-sram-instance).', '',
            'The early and late bounds are selected independently for each bit,',
            'polarity and quantity. Delay runs from CLK 50% to DOUT 50%. Output',
            'transitions run from 20% to 80% on a rise and 80% to 20% on a fall.', '',
            *overload_lines,
            'A stronger output stage could raise the load limit in a later release.',
            'Measure write timing again, including cases in which a stronger output',
            'stage also changes the routing or the write path.', '',
            f'Setup and hold measurements use {len(PAIRS)} slew pairs, with clock slew first',
            f'and input slew second, in ps. The sampled pairs are {pairs}.',
            f'The other {slew_count ** 2 - len(PAIRS)} combinations of the seven clock and seven input slews',
            'were left unmeasured.',
            f'Both outputs carry {CONSTRAINT_LOAD_FF:g} fF during these measurements. The follow-up reads',
            f'use {FOLLOWUP_CLOCK_PS:g} ps clock slew. Each setup or hold value in Liberty is the largest',
            'signed passing requirement across the sampled pairs for that pin, mode',
            'and input edge. Address checks apply in read and write, data checks on',
            'writes, WE checks when CS is high, and CS checks in all modes. Both',
            'timing views use the same scalar values, including negative hold times.',
            'Changing the pin slew leaves these scalar requirements unchanged.', '']


def selected_thkox_layout(selection):
    from generators.klayout.release import LAYOUT_OPTION, read
    path = selection.directory.parent / LAYOUT_OPTION
    if path.is_file():
        declaration = read(path)
        if selection.includes(LAYOUT_OPTION, declaration):
            return declaration
    return None


def selected_loaded_range(selection, devices):
    if not selection.oxide:
        return None
    from checks.models.thkox.loaded import DECLARATION, read_range
    path = selection.directory.parent / DECLARATION
    if not path.exists() or not selection.includes(DECLARATION):
        return None
    contracts = {name: contract for name, contract in devices.items() if 'bench' in contract}
    declaration = read_range(path, contracts)
    return declaration if selection.includes(DECLARATION, declaration) else None


def loaded_dc_conditions(declaration, bench):
    from checks.models.thkox.loaded_bench import ARM_OHM, TERMINATION_OHM
    return [
        f"The predictive models cover {declaration['mode']} at {bench['supply_V']} V",
        f"and {bench['temperature_C']} °C in the `tt` section. The checks solve both",
        'polarities of a resistive load with a 0 V or 1 V latch input.',
        f'Each of the two settled states uses both {ARM_OHM} Ω arms and the',
        f'{TERMINATION_OHM} Ω differential termination.',
        f'The {ARM_OHM} Ω arms alone, disabled output and start-up remain unverified.',
    ]


def loaded_bias_ranges(bounds):
    def signed(value):
        return f'{value:+}'.removesuffix('.0').replace('-', '−') if value else '0'
    labels = {'VSB_V': 'V_SB', 'VGB_V': 'V_GB', 'VDB_V': 'V_DB'}
    return tuple(f"`{labels[key]}` [{signed(bounds[key][0])}, {signed(bounds[key][1])}] V" for key in labels)


def loaded_range_scope(modes, *, ac_selected=False, fitted_body_note=False):
    from checks.models.thkox.loaded import expected_vsb_reach
    reach = expected_vsb_reach(ac_selected)
    nmos = f"{reach['n']:+.3f}"
    pmos = f"{reach['p']:+.3f}".replace('-', '−')
    body_note = (
        'In the release 1.3 AC cards, `k1` is fitted to the reverse-bias rows at `V_SB` = '
        '0, +0.325 and +0.65 V for nMOS (`k1` = 0.13626) and 0, −0.375 and −0.75 V for pMOS '
        '(`k1` = 0.20212), with `k2` fixed at 0.'
        if ac_selected and fitted_body_note else 'Body-effect values are unfitted BSIM4 defaults.'
    )
    lines = [f'The loaded circuit reaches only `V_SB` = {nmos} V for nMOS and {pmos} V',
        'for pMOS. Only the low-drain threshold sweep reaches the declared endpoints.',
        'Under reverse bias, the sweep checked only the direction and monotonicity of',
        'the threshold shift, the sign of the body current and an upper bound on',
        f'its magnitude. {body_note}',
        'The simulator’s minimum conductance sets the body current seen in the sweep,',
        'so these results give no leakage value.']
    if 'separate' not in modes:
        lines.extend(['', 'An off-rail source can be simulated. In layout, S is strapped to the body tap.'])
    return lines


def selected_loaded_ac_range(selection, loaded, layout):
    from generators.klayout.release import AC_RANGE, LOADED_RANGE
    root = selection.directory.parent
    path = Path(AC_RANGE)
    if loaded is None or layout is None or not selection.includes(path) or not (root/path).is_file():
        return None
    from checks.models.thkox import ac_criteria
    declaration = json.loads(ac_criteria.verify_manifest(root, files={path})[path])
    try:
        # Changing the DC declaration leaves its own text editable, but
        # the frozen AC result applies only to the original electrical bounds.
        ac_criteria.verify_manifest(root, files={Path(LOADED_RANGE)})
    except ac_criteria.Refusal:
        return None
    return declaration


THKOX_AC_ANCHOR = 'thick-oxide-loaded-ac-in-release-13'
THKOX_BANK_ANCHOR = 'checked-bank-sizing-example'


def loaded_ac_guidance(ac):
    if ac is None:
        return []
    temperatures = ac['temperatures_C']
    return [
        f"Release {ac['release']} covers settled small-signal checks at {temperatures['fit']} °C in `tt`.",
        f"Use {temperatures['nominal']} °C for qualified DC. The two checks use distinct operating points.",
        f"See the [loaded AC limits](../../limits.md#{THKOX_AC_ANCHOR}) and",
        f"[checked bank-sizing example](../../limits.md#{THKOX_BANK_ANCHOR}).", '',
    ]


def loaded_ac_frequency_list(ac):
    samples = [f'{f/1e6:g} MHz' if f >= 1e6 else f'{f/1e3:g} kHz' for f in ac['frequency']['samples_Hz']]
    return ', '.join(samples[:-1]) + ' and ' + samples[-1]


def loaded_ac_lines(root, ac, grid_step_nm, *, include_banked_io_note):
    from checks.models.thkox import ac_criteria, ac_replay
    from checks.models.thkox.loaded_bench import ARM_OHM, TERMINATION_OHM
    frozen = ac_criteria.verify_manifest(root)
    counts = Counter()
    holdouts = {}
    for polarity in ac_criteria.POLARITY_SIGN:
        for use in ('fit', 'holdout'):
            path = ac_criteria.table_path(polarity, use)
            rows = json.loads(frozen[path])['rows']
            counts.update((polarity, row['key'][0]) for row in rows)
            if use == 'holdout':
                holdouts[polarity] = len(rows)
    geometry = ac['geometry']
    width, holdout = geometry['width_fit_nm'], geometry['width_holdout_nm']
    interior = ' and '.join(f'{value:g} nm' for value in geometry['interior']['widths_nm'])
    lengths = ' or '.join(f'{value:g} nm' for value in geometry['lengths_nm'])
    fit_temp, dc_temp = (ac['temperatures_C'][key] for key in ('fit', 'nominal'))
    load = ac['drain_load']
    gate_end = ac['gate_window']['end_abs_VGB_V']
    currents = ', '.join(map(str, ac['currents_uA']))
    lines = [
        f'<a name="{THKOX_AC_ANCHOR}"></a>', f"### Thick-oxide loaded AC in release {ac['release']}", '',
        f'Qualification of the predictive nMOS and pMOS in `tt` is at **{fit_temp} °C (loaded AC)** and',
        f'**{dc_temp} °C (DC)** only, with no temperature sweep, process corners or mismatch. The',
        f'{dc_temp} °C AC remeasurements serve only as holdout evidence for the paired difference screen.',
        'Transients, noise, reliability, layout coupling and silicon accuracy are outside this qualification.',
    ]
    if include_banked_io_note:
        lines += [
            'Release 1.6 banked-IO switching checks and predictive 25 °C IO Liberty evaluate this loaded-AC '
            'model in bounded',
            '25 °C transients under a separate scope decision in [Product decisions](decisions.md); '
            'that decision does not', 'alter the 1.2–1.4 device-level DC or small-signal AC qualification bounds.',
        ]
    lines += ['',
        f'An outside-scope full-drive simulation of the W = {width:g} nm, L = 180 nm pMOS at 85 °C gives 43%',
        f'of its {dc_temp} °C current magnitude with no simulator warning. Its effective `vsat` reaches',
        'zero near 98.5 °C. Ngspice aborts the DC analysis at 98.5 °C and at 99 °C.', '',
        f'The guarded units allow `W` from {width:g} to {holdout:g} nm on a {grid_step_nm:g} nm grid,',
        f"`L` of {lengths}, `NF={geometry['NF']}` and `M={geometry['M']}`. Only four widths were checked.",
        f'The AC fit used W = {width/1000:g} µm at {fit_temp} °C alongside the frozen oxide and DC targets.',
        f'The held-out samples include {dc_temp} °C, W = {holdout/1000:g} µm and the interior widths',
        f'{interior}. Use the checked points only. Interpolation across widths,',
        'biases, temperatures or frequencies has no qualification.', '',
        f"The drain sees **{load['resistance_ohm']:g} Ω ∥ {load['capacitance_F']*1e12:g} pF** to a",
        f"{load['return_DC_V']:g} V return held at AC ground. The ideal drain clamp sets the DC",
        'bias and supplies the DC balance. This AC load and the discrete electrical samples are project',
        f'values. The separate loaded DC bench uses two {ARM_OHM} Ω arms and a {TERMINATION_OHM} Ω',
        f'differential termination. The AC checks sample {loaded_ac_frequency_list(ac)} only.', '',
        f'Bank drain current magnitudes are {currents} µA. Current into D is positive',
        'for nMOS and negative for pMOS. Keep nMOS B at ground and pMOS B at the 1.8 V IO rail.',
        'Use the declared count for the selected geometry, bias and bank current. Divide the bank',
        'current by that count to find the current for each unit.',
        f'Re-bias the gate at each temperature for the same signed current, from `V_GS = 0` toward',
        f'`V_GB = +{gate_end:g} V` for nMOS or `−{gate_end:g} V` for pMOS. Preserve the signed',
        '`V_GB = V_GS + V_SB` and `V_DB = V_DS + V_SB` bounds in the loaded DC table above.',
        'The table below lists the checked drain and reverse body biases. Tied B follows S and requires zero',
        '`V_SB`. Separate B stays at its own AC return during a source drive.', '',
        '| Device | Body modes | `V_SB` (V) | Checked `V_DS` (V) |', '| --- | --- | --- | --- |',
    ]
    for name, device in ac['devices'].items():
        bias_groups = {}
        for bias in device['biases']:
            body = ', '.join(f'`{mode}`' for mode in bias['body_modes'])
            vsb = bias['VSB_V']
            key = body, f'{vsb:+g}'.replace('-', '−') if vsb else '0'
            bias_groups.setdefault(key, []).append(f"{bias['VDS_V']:+.2f}".replace('-', '−'))
        polarity = 'nMOS' if name == 'nfet_thkox' else 'pMOS'
        lines.extend(f"| {polarity} | {body} | {vsb} | {', '.join(vds)} |" for (body, vsb), vds in bias_groups.items())
    lines += [
        '', 'A terminal admittance is the AC current into the sensed terminal divided by the applied',
        'AC voltage. Hold the other terminals at AC ground for each terminal reading. The tied circuit',
        'uses a common S and B drive. The separate four-terminal readings still drive each pin independently.', '',
        '| Quantity | Terminal reading | Band per bank | Absolute floor |', '| --- | --- | --- | --- |',
    ]
    descriptions = {
        'gm': 'Drive G and take the real part of the D current response',
        'gds': 'Real part of D response to D drive, after subtracting the external load',
        'Cgs': 'Minus imaginary G response to S drive, divided by angular frequency',
        'Cgd': 'Minus imaginary G response to D drive, divided by angular frequency',
        'Cdb': 'Drive D and extract the drain-junction capacitance from the D response',
    }
    for name, spec in ac_criteria.OBSERVABLES.items():
        floor = f'{spec.floor*1e9:g} nS' if spec.unit == 'S' else f'{spec.floor*1e15:g} fF'
        lines.append(f'| `{name}` | {descriptions[name]} | ±{spec.relative:.0%} | {floor} |')
    per_group, = set(counts.values())
    exception_counts = {polarity: len(rows) for polarity, rows in ac_replay.HOLDOUT_LIMITS.items()}
    limit, = {bound for rows in ac_replay.HOLDOUT_LIMITS.values() for bound in rows.values()}
    lines += [
        '', 'For each row, use the larger of the percentage of the target magnitude and the floor',
        'as the inclusive half-width. The analytical targets and bands are project values.',
        'The installed check extracts junction `Cdb` by subtracting the intrinsic drain and',
        'gate-overlap capacitances from the device’s imaginary drain admittance divided by angular',
        'frequency, after removing the external load. It also scores the off-state',
        '`B←D` reading, obtained by driving D and taking minus the imaginary part of the B',
        f"response divided by angular frequency at `V_GS = {ac_criteria.CDB_REFERENCE['VGS_V']} V`.",
        'Keep the instance, drain-to-source, source-to-body and drain-to-body voltages, temperature',
        'and frequency matched. The on-state body reading can include channel charge below saturation.', '',
        f"All **{sum(counts.values()):,}** installed loaded AC rows ({per_group:,} per polarity and temperature)",
        'passed the strict per-row, frequency-spread and saturation on/off `Cdb` bounds (each normalized',
        'residual magnitude ≤ 1.0). All 138 of 138 nominal DC evaluations passed.',
        f'The frequency-spread half-width is the larger of {ac_criteria.FREQUENCY_RELATIVE:.0%} of the',
        f'{ac["frequency"]["samples_Hz"][1]/1e3:g} kHz target magnitude and one-fifth of its absolute floor.',
        'For saturation on/off `Cdb`, the half-width is the larger of',
        f'{ac_criteria.CDB_SATURATION_RELATIVE:.0%} of the target magnitude and the `Cdb` floor.', '',
        f'The paired {dc_temp} °C minus {fit_temp} °C difference is measured after re-biasing at each point.',
        'Subtract the project target difference from the measured difference and divide by the half-width.',
        f'The half-width is the larger of {ac_criteria.TEMPERATURE_RELATIVE:.0%} of the larger target magnitude',
        'and one-fifth of the observable’s floor. The 2026-11-30 allowance is two-sided',
        f'(`|residual| ≤ {limit:g}`) for exactly {sum(exception_counts.values())} `gds` rows above 1.0.',
        'They all use a 3000 µA bank current magnitude, `V_SB = 0`, both body modes and all', 'three frequencies.', '',
        f"- nMOS, {exception_counts['n']} of {holdouts['nmos']:,} holdout rows, at W = 1000 nm, L = 1800 nm",
        '  and `V_DS = +0.90 V`. Residual +1.030512 comes from default `ute` near the sharp saturation knee.',
        f"- pMOS, {exception_counts['p']} of {holdouts['pmos']:,} holdout rows, at L = 180 nm and `V_DS = −0.90 V`.",
        '  The W = 1000 nm residual is +1.025716 and the W = 1010 nm residual is +1.003725.',
        '  Default `at` acts on the fitted short-channel `vsat` of 7,859 m/s.', '',
        'Every other observable and unlisted row stays at a strict residual magnitude ≤ 1.0.',
        'The pair screens for large inconsistencies and establishes no temperature trend.', '',
        'Outside the checked AC points, a separate-terminal probe at 25 °C and 300 kHz with',
        '`V_GS = V_SB = V_DS = 0 V` gives small negative `Cgs` with the fitted `noff`.',
        'For W = 1000 nm and L = 1800 nm, it reads −0.71 fF for nMOS and −0.31 fF for pMOS.',
        'At `V_DS = 0 V`, `Cgs` stays negative through weak inversion up to',
        '`|V_GS|` ≈ 0.48 V for nMOS and 0.31 V for pMOS. The most negative values are',
        '−1.36 fF at `|V_GS| = 0.26 V` for nMOS and −0.50 fF at `|V_GS| = 0.16 V` for pMOS.',
        'At `|V_DS| = 20 mV`, `Cgs` is positive for both devices from `|V_GS| = 0` to 0.48 V.', '',
        'The [operating points and bank counts](../devices/thkox/ac_range.json),',
        '[analytical bands](../checks/models/thkox/ac_criteria.py) and',
        '[frozen project targets](../models/targets/thkox/ac13/) define these comparisons.', '',
        *loaded_ac_bank_lines(ac), '',
    ]
    return lines


def loaded_ac_bank_lines(ac):
    geometry = ac['geometry']
    width, length = geometry['width_fit_nm'], min(geometry['lengths_nm'])
    bias = next(b for b in ac['devices']['nfet_thkox']['biases']
                if b['VDS_V'] == max(ac['drain_magnitudes_V']) and 'tied' in b['body_modes'])
    total = max(ac['currents_uA'])
    count = bias['banks'][str(length)]['N'][str(total)]
    ac_temp, dc_temp = (ac['temperatures_C'][key] for key in ('fit', 'nominal'))
    return [
        f'<a name="{THKOX_BANK_ANCHOR}"></a>', '#### Checked bank-sizing example', '',
        f"At `V_DS = +{bias['VDS_V']:.2f} V` and `V_SB = {bias['VSB_V']:g} V`,",
        f"a tied nMOS bank with W = {width:g} nm, L = {length:g} nm and N = {count}",
        f'conducted **+{total:g} µA for the bank** and **+{total/count:g} µA per unit** (rounded).',
        'Use one guarded X instance per unit, each with its own well, transistor island and',
        'contacted body tap. Join corresponding terminals in metal. Terminal currents',
        'and small-signal capacitances add linearly at identical per-unit bias. The bench',
        'omits layout coupling between units.', '',
        '| Point | Measured gate-to-source voltage | Gate headroom |', '| --- | --- | --- |',
        f'| {ac_temp} °C loaded AC | +1.558 V | 0.192 V |',
        f'| {dc_temp} °C separately re-biased holdout | +1.564 V | 0.186 V |', '',
        f"Headroom is the distance to the `|V_GB| = {ac['gate_window']['end_abs_VGB_V']:g} V` bench endpoint.",
        'With this tie, B follows S during a source drive. With separate wiring, B instead',
        'stays at its own AC return during that drive. The independently driven body’s',
        "`D←B` current is a separate transfer response. At 25 °C and 300 kHz, the bank's junction",
        '`Cdb` is 4.34 fF and the bank’s drain admittance has a total capacitive term of',
        '5.14 fF. The drain node sees that admittance plus the external parallel R and C.',
        f'The bank was sampled at {loaded_ac_frequency_list(ac)} only.',
    ]


def thkox_layout_scope(layout):
    if layout is None:
        return [
            'Each thick-oxide PCell has one well, one transistor island and one contacted',
            'body tap. B lands on the tap’s metal1. The default layout straps S to B.',
        ]
    unit = layout['unit']
    default = layout['default']
    landing = unit['B'].removeprefix('tap ')
    lines = [
        f"Each unit has {unit['wells']} well, {unit['transistor_islands']} transistor island "
        f"and {unit['contacted_taps']} contacted body tap.",
        f"Connect parallel units in {unit['parallel_connections']}. B lands on the tap’s `{landing}`.",
        f"In the default `body={default}` layout, the tap-side source is {layout['source'][default]}.",
    ]
    for mode in layout['options']:
        lines.extend([
            f"With `body={mode}`, the strap is absent. Route S and B independently.",
            f"Keep the {layout['source'][mode]} of the gate so mixed LVS can identify S.",
        ])
    return lines


def sram_period_lines(collection=None):
    from generators.sram.timing.stimulus import READBACK_OPEN_PS
    from generators.sram.timing.sweep import CORNERS_ORDER
    lines = ['At each corner, the Liberty minimum period uses the longest measured passing',
             f'bound among access pairs that include a read. It preserves the {READBACK_OPEN_PS} ps',
             'readback window. Write-only minimum periods are reported separately as',
             'measurements. STA checks the Liberty period and the high and low pulse',
             'widths against the clock waveform.', '']
    if collection is None:
        return lines
    if collection['complete'] is not True:
        raise ValueError('SRAM minimum periods require a complete checked collection')
    bounds = collection['bounds']
    published = {row['point'][0]: row['most_restrictive'] for row in bounds['minimum_period']}
    lines += ['| Corner | Liberty minimum (ps) | Limiting access pair | Write-only minimum (ps) |', '| --- | ---: | --- | ---: |']
    for corner in CORNERS_ORDER:
        read = published[corner]
        write = max(row['most_restrictive']['value'] for row in bounds['write_only_periods'] if row['point'][0] == corner)
        lines.append(f'| {corner.upper()} | {read["value"]:.12g} | {read["case"]["mode"]} | {write:.12g} |')
    return [*lines, '']


def sram_clock_failures(evidence, contract):
    from generators.sram.timing.sweep import UnsettledReadbackWord, settled_word
    failures = []
    for cycle, expected in sorted(evidence['expected_words'].items(), key=lambda item: int(item[0])):
        levels = evidence['readback'].get(cycle)
        if levels is None:
            reason = 'read window closed'
        else:
            try:
                observed = settled_word(contract, levels, f'cycle {cycle}')
            except UnsettledReadbackWord:
                reason = 'unsettled'
            else:
                if observed == expected:
                    continue
                reason = f'observed `{observed:02b}`'
        failures.append(f'cycle {cycle}, expected `{expected:02b}` ({reason})')
    if evidence['clipped_clock_edges']:
        failures.append('clock missed its 20–80% swing')
    return ', '.join(failures)


def sram_clock_lines(record, contract):
    from generators.sram.timing.sweep import CORNERS_ORDER, GRID, max_load_ff
    bounds = record['bounds']
    widths = ('min_pulse_width_high', 'min_pulse_width_low')
    limits = {
        (corner, axis): max((row['most_restrictive'] for row in bounds['clock_limits']
                             if tuple(row['point'][:2]) == (corner, axis)),
                            key=lambda winner: winner['value'])
        for corner in CORNERS_ORDER for axis in widths
    }
    periods = {row['point'][0]: row['most_restrictive'] for row in bounds['minimum_period']}
    writes = {tuple(row['point']): row['most_restrictive']
              for row in bounds['write_only_periods']}
    lines = [
        '### Clock measurements', '',
        f'Clock pulse widths and periods were measured with {max_load_ff(contract):g} fF on each output. For',
        'each high or low width, both Liberty views use the largest passing value',
        'across clock slews, rows, histories and the four ordered read/write pairs.', '',
        '| Corner | Minimum high width (ps) | Minimum low width (ps) |', '| --- | ---: | ---: |',
    ]
    for corner in CORNERS_ORDER:
        high, low = (limits[corner, axis]['value'] for axis in widths)
        lines.append(f'| {corner.upper()} | {high:.12g} | {low:.12g} |')
    lines += [
        '', 'The write/write measurements below give the passing minimum period for', 'each clock slew.', '',
        '| CLK slew (ps) | ' + ' | '.join(f'{corner.upper()} (ps)' for corner in CORNERS_ORDER) + ' |',
        '| ---: |' + ' ---: |' * len(CORNERS_ORDER),
    ]
    for slew in GRID.slews_ps:
        cells = [f'{writes[corner, "minimum_period", slew]["value"]:.12g}' for corner in CORNERS_ORDER]
        lines.append(f'| {slew:g} | ' + ' | '.join(cells) + ' |')
    lines += [
        '', 'After stressing two consecutive accesses at cycles 5 and 6, the clock',
        'tests read back the priming, target and neighbor words at normal spacing',
        'in cycles 7 through 9. An unsettled or wrong follow-up word fails the',
        'trial. The limits use the passing endpoint of each fail/pass bracket.',
        'Simulator errors, invalid rail readings and unreadable initial priming',
        'reads are excluded from these endpoints.', '',
        'The table gives the endpoints for the high and low pulse widths, the',
        'read-inclusive periods and the longest write/write period at each corner.', '',
        '| Corner | Limit | Access pair | CLK slew (ps) | Target row | Failed (ps) | Passing (ps) | What failed |',
        '| --- | --- | --- | ---: | ---: | ---: | ---: | --- |',
    ]
    for corner in CORNERS_ORDER:
        longest_write = max((writes[corner, 'minimum_period', slew] for slew in GRID.slews_ps), key=lambda winner: winner['value'])
        for label, winner in (
            ('High width', limits[corner, widths[0]]), ('Low width', limits[corner, widths[1]]),
            ('Read-inclusive period', periods[corner]), ('Write/write period', longest_write),
        ):
            case = winner['case']
            bracket = record['brackets'][winner['piece']]
            failed = record['clock_endpoints'][bracket['fail_piece']]
            failure = sram_clock_failures(failed, contract)
            lines.append(f'| {corner.upper()} | {label} | {case["mode"]} | {case["clock_ps"]:g} '
                         f'| {case["row"]} | {bracket["fail_ps"]:.12g} | {winner["value"]:.12g} | {failure} |')
    return [*lines, '']


def sram_power_lines(bounds, contract):
    from generators.digital.liberty.config import GRID_LOADS_FF
    from generators.sram.timing.sweep import CORNERS_ORDER
    pins = [pin for port in contract.data['ports_in_order'] if port['direction'] == 'input'
            for pin in contract.port_bits[port['name']]]
    power = bounds['power']
    lines = [
        '### Input capacitance and standby leakage', '',
        'Input capacitance is the measured charge divided by the voltage step.',
        'For each pin and edge, both Liberty views use the maximum across the',
        'seven measured slews. The pin capacitance is the larger of the two', 'edge values.', '',
        '| Input | ' + ' | '.join(f'{corner.upper()} rise / fall (fF)' for corner in CORNERS_ORDER) + ' |',
        '| --- |' + ' ---: |' * len(CORNERS_ORDER),
    ]
    clock_caps = []
    for pin in pins:
        cells = []
        for corner in CORNERS_ORDER:
            rise, fall = (max(row['evidence']['capacitance_ff'] for row in power
                              if row['case']['corner'] == corner and row['case']['pin'] == pin
                              and row['case']['direction'] == direction)
                          for direction in ('rise', 'fall'))
            cells.append(f'{rise:.12g} / {fall:.12g}')
            if pin == contract.data['sample']['pin']:
                clock_caps.append(max(rise, fall))
        lines.append(f'| `{pin}` | ' + ' | '.join(cells) + ' |')
    standard_limit = max(GRID_LOADS_FF)
    if all(cap > standard_limit for cap in clock_caps):
        clock_loads = ', '.join(f'{cap:.2f} fF at {corner.upper()}' for corner, cap in zip(CORNERS_ORDER, clock_caps, strict=True))
        lines += ['', f'`CLK` loads its driver by about {round(max(clock_caps))} fF ({clock_loads}),',
                  f'above the {standard_limit:g} fF maximum for standard-cell outputs with characterized drive.',
                  'The constant outputs `TIEHI/Y` and `TIELO/Y` lack both a load rating and',
                  'switching timing arcs and cannot drive a clock. Release 1.1 has no',
                  'characterized kit driver for this load.']
    lines += [
        '', 'Standby is an average over 1 ns in idle with all four rows set to the same word.',
        'Both Liberty views store the largest standby power among the four word',
        'patterns at each corner as `cell_leakage_power` in µW.', '',
        '| Corner | Maximum standby power (µW) | Supply current (µA) | Stored word |', '| --- | ---: | ---: | --- |',
    ]
    for corner in CORNERS_ORDER:
        row = max((row for row in power if row['case']['kind'] == 'standby' and row['case']['corner'] == corner),
                  key=lambda row: row['evidence']['leakage_uw'])
        leakage, current = (row['evidence'][key] for key in ('leakage_uw', 'standby_ua'))
        lines.append(f'| {corner.upper()} | {leakage:.12g} | {current:.12g} | `{row["case"]["word"]:02b}` |')
    return [*lines, '']


def sram_energy_lines(bounds):
    from generators.sram.timing.sweep import CORNERS_ORDER, EXTENDED_PERIOD_PS, PERIOD_PS
    ranges = {tuple(row['point']): row for row in bounds['access_energy']}
    lines = [
        '### Supply energy per access', '',
        'The `bounds.access_energy` entries give gross energy in the measurement',
        'record. Each range covers both target rows, both neighbor histories,',
        'both target words and the measured slew/load points. Energy is the time',
        'integral of power drawn from VDD over one access cycle,',
        'including standby and output load. The write interval updates the',
        'target to the word shown. The read interval is the next access, which',
        f'reads the updated target. Each interval is {PERIOD_PS:,.0f} ps at legal loads',
        f'and {EXTENDED_PERIOD_PS:,} ps at overloads.', '[Measurement record](../sram/liberty/record.json).', '',
        '| Corner | Operation | Output load | Range (fJ/access) | Minimum measured with | Maximum measured with |',
        '| --- | --- | --- | ---: | --- | --- |',
    ]
    def conditions(row):
        case = row['case']
        history = 'matching' if case['history'] else 'complementary'
        return f'{case["load_ff"]:g} fF, {case["clock_ps"]:g} ps, row {case["row"]}, {history}, word `{case["word"]:02b}`'
    for corner in CORNERS_ORDER:
        for operation in ('read', 'write'):
            for group in ('legal', 'overload'):
                entry = ranges[corner, operation, group]
                low, high = entry['minimum'], entry['maximum']
                lines.append(
                    f'| {corner.upper()} | {operation} | {group.title()} | '
                    f'{low["energy_fj"]:.12g}–{high["energy_fj"]:.12g} | {conditions(low)} | {conditions(high)} |')
    return [*lines, '']


def sram_measured_lines(record, contract):
    from generators.sram.timing.stimulus import READBACK_OPEN_PS
    bounds = record['bounds']
    floor = {}
    for row in bounds['minimum_period']:
        winner = row['most_restrictive']
        bracket = record['brackets'][winner['piece']]
        failed = record['clock_endpoints'][bracket['fail_piece']]
        if bracket['fail_ps'] == READBACK_OPEN_PS and '5' not in failed['readback']:
            floor.setdefault(winner['value'], []).append(row['point'][0].upper())
    floor_lines = [
        f'The {period:.3f} ps {"/".join(sorted(corners, reverse=True))} read period reflects the '
        f'{READBACK_OPEN_PS:g} ps readback-window floor, and faster operation is unmeasured.'
        for period, corners in floor.items()
    ]
    cases = record.get('cases', {})
    coverage = []
    if cases.get('provisional') is True:
        coverage = ['The timing was measured in circuit simulations. The provisional flag only',
                    'marks that the raw data file was written during collection.', '']
    if cases:
        coverage += [
            f'The timing check runs {len(cases["verified_replay_bounds"]):,} independent electrical replay decks',
            f'from the original collection of {cases["completed_cases"]:,} cases. The samples check',
            f'verifies that inventory, the compact record’s {cases["verified_decks"]:,} deck receipts',
            'and its stored evidence, including the replay references, without running', 'electrical decks.',
            '[Run the timing and samples checks](guide/digital-flow.md#use-an-explicit-sram-instance).', '',
        ]
    return [
        *sram_period_lines(dict(complete=True, bounds=bounds)),
        *floor_lines, *([''] if floor_lines else []),
        *coverage,
        *sram_clock_lines(record, contract),
        *sram_power_lines(bounds, contract),
        *sram_energy_lines(bounds),
    ]


def sram_timing_lines(root, collection=None):
    from generators.sram.contract import CONTRACT_PATH, load_contract
    from generators.sram.liberty_release import MEASURED, _read_bytes, _unique_fields, regenerate_release
    lines = sram_lines(root)
    if collection is not None:
        return lines + sram_period_lines(collection)
    path = root / 'sram/liberty/record.json'
    if not path.exists() and not path.is_symlink():
        return lines + ['Release timing remains unqualified.', ''] + sram_period_lines()
    record = json.loads(_read_bytes(path), object_pairs_hook=_unique_fields)
    if record.get('provenance') != MEASURED:
        raise ValueError(f'{path.name}: SRAM timing limits require measured provenance')
    contract = load_contract(root / CONTRACT_PATH.relative_to(ROOT))
    regenerate_release(record, contract=contract)
    return lines + sram_measured_lines(record, contract)



def v45_lines(root):
    """Quote the simulation receipts installed with release 4.5."""
    folder = root / 'models/lib/v45_receipts'
    sar, sram, substrate = (json.loads((folder / f'{name}_summary.json').read_text())
                            for name in ('sar10b', 'sram_kib', 'dnwell_sub'))
    lines = ['## Release 4.5 circuit benches', '',
        'These are predictive pre-layout simulations in ngspice 44.2. The tables quote the sealed',
        'records in `models/lib/v45_receipts/`; building this page does not rerun them.',
        'The converter and SRAM benches use the base model libraries in `models/lib/`,',
        'not the 4.0 libraries in `models/lib/v40/`.', '',
        '### 10-bit SAR converter bench', '',
        '| Corner | Supply, temperature | ENOB (bit) | SFDR (dB) | Max INL / DNL (LSB) '
        '| Held-input kickback (mV) | DAC supply droop (mV) | ENOB with fault (bit) |',
        '| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |']
    for row in sar['reports']:
        lines.append(
            f"| {row['corner']} | {row['vdd_v']:g} V, {row['temp_c']:g} °C | {row['enob_bits']:.2f} "
            f"| {row['sfdr_db']:.1f} | {row['inl_max_lsb']:.2f} / {row['dnl_max_lsb']:.2f} "
            f"| {row['kickback_mv']:.2f} | {row['vref_droop_mv']:.1f} | {row['fault_enob_bits']:.2f} |")
    steps = [440 * row['vdd_v'] / 1024 for row in sar['reports']]
    lines += ['',
        'One conversion takes 56 ns. The input range is 0.44 times the supply, so one code is',
        f'{min(steps):.2f} to {max(steps):.2f} mV.'
        + (' The kickback exceeds one code at every corner.'
           if all(row['kickback_mv'] > step for row, step in zip(sar['reports'], steps)) else ''),
        'ENOB and SFDR come from one coherent record of 128 samples without noise or',
        'mismatch. Values near or above 10 bits reflect that setup and are',
        'not an achievable converter performance. The ramp takes four samples per code, so INL',
        'and DNL are resolved in steps of about 0.25 LSB; 0.00 does not mean an ideal converter.',
        'Switches, clocks, bit storage and conversion logic are idealized. The sampling',
        'transistor, comparator transistors and capacitor models are simulated. The fault',
        'control inverts the connection of the largest capacitor.', '',
        '### Banked SRAM core probe', '',
        '| Size (words × bits) | Row enable to far wordline (ps) | Row enable to read differential (ps) '
        '| Row enable to write crossing (ps) | Read noise margin (mV) | Standby leakage (µA) |',
        '| --- | ---: | ---: | ---: | ---: | ---: |']
    for row in sram['simulate']:
        value = row['metrics']
        lines.append(
            f"| {row['size'].replace('x', ' × ')} | {value['t_wl_ps']:.2f} | {value['t_aa_ps']:.2f} "
            f"| {value['t_write_ps']:.2f} | {value['rsnm_mv']:.2f} | {value['i_leak_ua']:.2f} |")
    lines += ['',
        'The probe covers the typical corner at 1.0 V and 27 °C. The read differential is 50 mV.',
        'Address decoding, bank selection, precharge and write drivers are idealized, and the',
        'core has no sense amplifier, layout, LEF or Liberty view. These delays are not a',
        'memory access time. Leakage counts the cells, their bitlines and the row drivers.',
        'Both sizes reject a tenfold wordline capacitance and a weakened write driver.', '',
        '### Substrate isolation coupon', '']
    reports = substrate['reports']
    good = [row for row in reports if row['fault'] == 'none']
    nominal = good[0]
    faults = {row['fault']: row for row in reports if row['fault'] != 'none'}
    lines += ['| Path | Minimum isolation, 10 MHz to 1 GHz (dB) | Peak switching disturbance (mV) |', '| --- | ---: | ---: |']
    for key, label in (('psub', 'p-substrate'), ('guard', 'Guard ring with Kelvin return'), ('dnwell', 'Deep n-well')):
        lines.append(f"| {label} | {nominal[f'isolation_{key}_db']:.2f} | {nominal['path_peak_mv'][key]:.2f} |")
    def span(key):
        values = [row[key] for row in good]
        return f'{min(values):.2f} to {max(values):.2f}'
    lines += ['',
        f"The table is at {nominal['psub_v']:g} V substrate and {nominal['dnwell_v']:g} V well bias.",
        f'Across {len(good)} bias points, deep n-well isolation is {span("isolation_dnwell_db")} dB and its',
        f'switching peak is {span("victim_peak_mv")} mV. The guard ring has the smaller switching peak,',
        'although the deep n-well has the higher AC isolation. Removing the deep n-well leaves',
        f"{faults['dnwell_removed']['dnwell_gain_db']:.2f} dB of gain, below the 12 dB minimum. " 'Shorting the Kelvin return gives',
        f"{faults['kelvin_return_shorted']['guard_gain_db']:.2f} dB guard-ring gain. Both fault controls fail.",
        'The coupon is a lumped circuit of project values. It is not extracted from a layout',
        'and does not predict the isolation of a particular design.', '']
    return lines


def v50_lines(root):
    return compact_cell_limits.v50_lines(v50_receipts(root))

def v21_temp_lines(root):
    receipt = json.loads((root / 'models/fit/v21_temp/publication-receipt.json').read_text())
    devices = receipt['devices']
    first = next(iter(devices.values()))
    dense = first['dense_sweep']
    cold, hot = (point['temperature_c'] for point in first['endpoint_ratios'])
    nominal = receipt['nominal_temperature_c']
    rows = len(first['contract_temperatures_c'])
    fit, holdout = (len(first[key]) for key in ('fit_temperatures_c', 'holdout_temperatures_c'))
    delta = max(row['nominal_27c_max_rel_delta'] for row in devices.values())
    spice = receipt['tool_versions']['ngspice']
    lines = [f'## Version {receipt["model_release"]} typical-corner temperature models', '',
        'The predictive high-threshold and thick-oxide model libraries are published',
        f'separately for version {receipt["model_release"]}. The installed libraries for earlier releases',
        'retain their existing operating limits.', '',
        '`models/fit/v21_temp/zpdk45_hvt.lib` qualifies the bare `nfet_hvt` and',
        '`pfet_hvt` models directly. The `_x` subcircuits in `models/lib/zpdk45_hvt_x.lib`',
        'embed their own model cards and continue to use them even when the version 2.1',
        'temperature library is loaded. The `nfet_thkox_x` and `pfet_thkox_x` subcircuits in',
        '`models/fit/v21_temp/zpdk45_thkox.lib` use that library’s updated temperature cards.', '',
        f'All {len(devices)} devices passed the {rows}-point contract and diagnostic checks in',
        f'ngspice {spice} using {fit} fit temperatures and {holdout} held-out temperatures.',
        f'At {nominal:g} °C, the maximum relative change in on-current, off-current and',
        f'threshold voltage was {delta:.1f}. All {dense["points"]} points from {dense["low_c"]:g} to',
        f'{dense["high_c"]:g} °C converged. On-current and threshold magnitude decreased',
        'and off-current increased at every step.', '',
        f'Current ratios use each device’s value at {nominal:g} °C.',
        'The default ngspice minimum conductance (`gmin = 1e-12 S`) sets the',
        f'off-current floor for `nfet_thkox` and `pfet_thkox` at {cold:g} °C.',
        'The calculated saturation-velocity zero temperature is an extrapolation.', '',
        f'| Device | On {cold:g} °C | On {hot:g} °C | Off {cold:g} °C | Off {hot:g} °C | Vsat zero (°C) |',
        '| --- | ---: | ---: | ---: | ---: | ---: |']
    for device, row in devices.items():
        low, high = row['endpoint_ratios']
        lines.append(
            f'| `{device}` | {low["ion_ratio"]:.6g} | {high["ion_ratio"]:.6g} | '
            f'{low["ioff_ratio"]:.6g} | {high["ioff_ratio"]:.6g} | {row["t_vsat_zero_c"]:.6g} |'
        )
    lines += ['', 'The high-threshold inverter uses the bare devices. The thick-oxide inverter',
              'uses the subcircuits in the published thick-oxide library. The switching voltage',
              'is the point where the input and output voltages are equal.',
              '', '| Family | Supply (V) | Temperature (°C) | Switching voltage (V) |',
              '| --- | ---: | ---: | ---: |']
    for family, label in (('hvt', 'High-threshold'), ('thkox', 'Thick-oxide')):
        inverter = receipt['inverters'][family]
        for point in inverter['switching_thresholds']:
            lines.append(f'| {label} | {inverter["supply_v"]:g} | {point["temperature_c"]:g} | {point["vm_v"]:.9g} |')
    lines += ['', 'These checks cover one nominal geometry per family at the typical corner.',
              'The table below gives the drawn size and supply of the individual devices.',
              '', '| Device | Length (nm) | Width (nm) | Supply (V) |', '| --- | ---: | ---: | ---: |']
    for device, row in devices.items():
        lines.append(f'| `{device}` | {row["length_nm"]:g} | {row["width_nm"]:g} | {row["supply_v"]:g} |')
    return lines + ['', '[Model libraries and checksums](../models/fit/v21_temp/SHA256SUMS)', '']


# One row per evidence card: page label, its case id, its domain and what a record does not cover.
V55_CARDS = (
    ('Common-centroid pair matching', r'diff_pair_cc', 'analog',
     'DC offset from a linear threshold gradient only; random mismatch is not included.'),
    ('Current mirror layout pair', r'current_mirror_cc', 'analog',
     'Layout readback and DC at the typical corner and 27 °C; no design rule, LVS or extraction result.'),
    ('Cascode layout pair', r'cascode_pair', 'analog',
     'Layout readback and DC at the typical corner and 27 °C; no design rule, LVS or extraction result.'),
    ('Mixed-signal fault robustness', r'ms-robustness', 'mixed_signal', 'The 20 faults of a calibration matrix; other faults are not covered.'),
    ('Variation and crosstalk timing tables', r'sta-audit(-tables|:.+)', 'digital',
     'The audit covers 1 routed-SI case (`metal1 L50 tt`) and 1 sequential LVF case (`DLH_X1 tt`). The current consumer excludes 71 of 106 LVF records, all combinational, including 4 with negative values tracked for 6.0.'),
)
V55_VERDICTS = {label: ('PASS',) for label, *_ in V55_CARDS}
V55_VERDICTS['Mixed-signal fault robustness'] = ('PASS', 'INCONCLUSIVE', 'UNSUPPORTED')

# Fields that classify a record or name its source. Prose such as `summary` is not one of them.
V55_CLASS_FIELDS = (r'((evidence|evaluation)_)?(mode|kind|class)|classification|source|provenance'
                    r'|(source_)?case_id(_\d+)?')


def v55_synthetic(value, classifies=False):
    """True if a classifying field, at any depth, names synthetic-fixture."""
    if type(value) is dict:
        return any(v55_synthetic(item, bool(re.fullmatch(V55_CLASS_FIELDS, key.lower()))) for key, item in value.items())
    if type(value) is list:
        return any(v55_synthetic(item, classifies) for item in value)
    return classifies and type(value) is str and 'synthetic-fixture' in value.lower()


def v55_lines(root, *, development=False):
    """Describe compact-model limits and quote the validated release 5.5 records."""
    from checks.digital.harvest_replay import body_digest, inexact_numbers
    from checks.evidence_schema import validate_receipt
    from tools.strict_io import parse_strict_json
    registry = parse_strict_json((root / 'models/capabilities.json').read_bytes(), 'capability registry')
    folder = root / 'models/lib/v55_receipts'
    preview = development and not folder.exists() and not folder.is_symlink()
    rows, tables, rob = {label: [] for label, *_ in V55_CARDS}, set(), None
    for path in sorted(folder.glob('*.json')):
        name = path.name
        if folder.is_symlink() or path.is_symlink() or not path.is_file():
            raise ValueError(f'{name}: expected a regular file')
        raw = path.read_bytes()
        record = validate_receipt(parse_strict_json(raw, name), registry)
        label = next((label for label, case, domain, _ in V55_CARDS
                      if re.fullmatch(case, record['case_id']) and record['domain'] == domain), None)
        controls = record['negative_controls']
        digests = [record[key] for key in ('source_card_sha256', 'source_sha256') if key in record]
        retained = record['metrics'].get('waveform_bytes_retained')
        body = {key: value for key, value in record.items() if key != 'sha256'}
        for refused, reason in (
                (not re.fullmatch(r'[A-Za-z0-9._-]+', name), 'unsupported record name'),
                (label is None, 'not a record of a release 5.5 evidence card'),
                (v55_synthetic(record), 'synthetic-fixture evidence is not a measurement'),
                (type(retained) is not int or retained != 0, 'waveform_bytes_retained must be the integer 0'),
                (not controls or not all(control['passed'] for control in controls),
                 'needs at least one negative control, and every one must pass'),
                (not digests or not all(type(value) is str and re.fullmatch('[0-9a-fA-F]{64}', value) for value in digests),
                 'expected a 64-hex source_card_sha256 or source_sha256'),
                (record['verdict'] not in V55_VERDICTS.get(label, ()),
                 f"a {record['verdict']} verdict cannot be quoted for this card"),
                (inexact_numbers(raw) or record.get('sha256') != body_digest(body),
                 'sha256 must be present and match the exact record body')):
            if refused:
                raise ValueError(f'{name}: {reason}')
        if label == 'Mixed-signal fault robustness':
            rob = record
            if (not isinstance(sar_rtl := rob.get('sar_rtl_verification'), dict)
                    or sar_rtl.get('passed') is not True or sar_rtl.get('verified_by') != 'icarus-verilog'
                    or sar_rtl.get('codes_verified') != 1024):
                raise ValueError(f'{name}: invalid SAR RTL verification')
            required = {'held_out_above_limit_outside_range', 'above_limit_trials', 'above_limit_cells',
                        'unsupported_trials', 'missed_above_limit_trials', 'false_alarm_rate',
                        'detection_rate', 'indistinguishable_fault_pairs'}
            if absent := required - rob['metrics'].keys():
                raise ValueError(f'{name}: missing robustness metrics {sorted(absent)}')
        if label == V55_CARDS[-1][0]:
            timing = {control['control_id']: control['observed'] for control in controls
                      if control['control_id'] in ('lvf_table', 'si_table')}
            sources = [(record.get(f'source_case_id{index}'), record.get(f'source_sha256{index}'))
                       for index in (('',) if len(timing) == 1 else ('_0', '_1'))]
            if not timing or not all(type(case) is str and case.strip() and type(digest) is str
                                     and re.fullmatch('[0-9a-fA-F]{64}', digest) for case, digest in sources):
                raise ValueError(f'{name}: a timing record needs a collected source for every table it carries')
            tables.update(kind for kind, observed in timing.items() if observed == 'PASS')
        rows[label].append(f"| {label} | `{name}` | {record['verdict']} | {len(controls)} | `{digests[0]}` |")
    missing = [label for label, found in rows.items() if not found] + [f'{kind} result' for kind in ('lvf_table', 'si_table') if kind not in tables]
    if missing and not preview:
        raise ValueError(f'models/lib/v55_receipts: missing {", ".join(missing)}')
    evidence = ['The development kit has no published 5.5 evidence-card receipts yet.', ''] if preview else [
        'The tables quote the records in `models/lib/v55_receipts/`. Building this page checks',
        'their form, verdict, body digest and negative controls, and that they kept no waveform data.',
        'It does not rerun them or compare a source hash with its file. A verdict applies only to the',
        'inputs of its record. No record is a foundry qualification or a release timing sign-off.', '']
    results = [] if preview else ['| Evidence card | Record | Verdict | Negative controls passed | Source SHA-256 |',
        '| --- | --- | --- | ---: | --- |', *(row for found in rows.values() for row in found), '']
    if not preview:
        metrics = rob['metrics']
        held_out, trials, cells = (metrics[key] for key in ('held_out_above_limit_outside_range', 'above_limit_trials', 'above_limit_cells'))
        unsupported, missed = metrics['unsupported_trials'], metrics['missed_above_limit_trials']
        alarms = f"a {metrics['false_alarm_rate']:.2%} false-alarm rate" if metrics['false_alarm_rate'] else 'zero false alarms'
        misses = f'{missed:,} threshold misses' if missed else 'zero threshold misses'
        results += [
            f'In the zero-margin leave-one-seed-out check, {held_out:,} of {trials:,} trials exceeded their own fault’s `[min, max]` calibration interval across {cells:,} corner–fault cells. Of those {held_out:,}, {unsupported:,} fell outside every fault’s interval and the other {held_out - unsupported:,} fell inside another fault’s interval. The record’s verdict is {rob["verdict"]}.',
            f'Detection was {metrics["detection_rate"]:.2%} ({trials - unsupported - missed:,}/{trials:,}), with {alarms} and {misses}. All {len(rob["negative_controls"]):,} negative controls passed, as did Icarus Verilog cycle parity on all {sar_rtl["codes_verified"]:,} codes. The current stimuli left {metrics["indistinguishable_fault_pairs"]:,} fault pairs indistinguishable.',
            'Release 6.0 plans to correct the leave-one-seed-out margin and remeasure with stimuli that distinguish those pairs.', '']
    return ['### Release 5.5 evidence cards' if preview else '## Release 5.5 evidence cards', '',
        'Frozen v4.0 (`liberty/v40/`) and v5.0 (`liberty/v50/`) tables retain an internal-power settling-window artifact',
        'at 128 fF (SS 0.90 V, 125 °C). The original calculation subtracted unfinished load charging as after-state leakage',
        'in cells with long transistor stacks, such as `NOR4_X1` on a rising output. The characterizer measures static DC',
        'leakage separately, extends settling and rejects unsettled arcs. Corrected tables are scheduled to be resealed in v6.0.', '',
        *evidence, '| Evidence card | Not covered or limited to |', '| --- | --- |',
        *(f'| {label} | {scope} |' for label, _, _, scope in V55_CARDS), '',
        *results, '### Compact-model limits', '', 'Typical corner at 27 °C.', '',
        '- The core fit lacks a reverse-body-bias monotonicity constraint. With the base cards at `W = 1 µm`,',
        '  `L = 50 nm`, `NF = 1` and `|V_DS| = 1 V`, 0.36 V of reverse bias lowers the threshold magnitude.',
        '  From `|V_SB|` = 0 to 1 V at `|V_GS| = 1 V`, `Ion` rises by 31% for nMOS and 63% for pMOS.',
        '  Release 4.0 nMOS drive falls by 1.3% in that sweep. At `|V_GS| = 0.1 V`, base pMOS subthreshold',
        '  drain current rises 5× from `|V_SB|` = 0 to 0.36 V. At `L = 1 µm` with the same width and drain bias,',
        '  base pMOS threshold magnitude rises 4.2 mV from 0 to 0.5 V, then falls 0.8 mV from 0.75 to 1 V of reverse bias.',
        '  This can affect stacked logic, cascodes and source followers. Release 7.0 plans a constrained refit and new Liberty and SRAM checks.',
        '- At `L = 180 nm`, the release 1.3 thick-oxide AC cards have negative effective `pvag`',
        '  (`pvag + lpvag / L_um` is about −0.10). At `W = 1 µm`, `V_SB = 0` and `|V_DS| = 1.8 V`, saturation current',
        '  steepens near the top of the gate sweep. The nMOS `gm` rises 2.7× as `|V_GS|` goes from 1.0 to 1.8 V.',
        '  Release 7.0 plans a refit that keeps effective `pvag` nonnegative and new IO checks.',
        '- Before release 6.0, direct `nfet_hvt` and `pfet_hvt` omit `dmcg` and `dmci`, leaving zero default source and drain area.',
        '  With the base cards at `W = 1 µm`, `L = 50 nm` and `NF = 1`, omitting `AS/AD/PS/PD` gives 43–44% lower zero-bias',
        '  drain junction capacitance than in checked `*_hvt_x` instances. Release 6.0 fixes the direct defaults without changing DC.',
        '- BSIM4 defaults `K3 = 80` and `W0 = 2.5 µm` (explicit in release 4.0) shift threshold and current per unit width.',
        '  Core and high-threshold widths span 90 nm to 20 µm. Thick-oxide widths span 1–1.25 µm with one finger.',
        '  For base `nfet_core` (`L = 50 nm`, `NF = 1`, `V_DS = 50 mV`, `V_SB = 0`), the linear threshold',
        '  at `|I_S| = 100 nA × W/L` crosses below the `N-S-01` band near `W = 3.7 µm`. At the same length and body',
        '  bias with `V_GS = 0`, `V_DS = 1 V` and 8 µm total width, `NF = 40` gives 0.33× the source leakage of `NF = 1`.',
        '  Release 7.0 plans to calibrate the width effect of shallow trench isolation and refit.', '',
        '### Additional simulation and layout limits', '',
        '- **MOS body bias, capacitance and noise.** At `L = 50 nm`, base high-threshold MOS and optional `v40`',
        '  `pfet_core` and `pfet_hvt` reverse the expected body-effect sign under reverse bias. Off-current rises',
        '  5.6× for `pfet_hvt_x` and 23.7× for `v40` `pfet_core`. At the typical corner and 27 °C with',
        '  `W = L = 1 µm`, `NF = 1`, `V_GS = V_DS = 1 V` and `V_SB = 0`, `v40` `nfet_core` (`k2 = +0.206`)',
        '  gives `Cgb ≈ −0.22 × Cgg` at 1 MHz. `nfet_hvt` (`k2 = +0.0775`) gives `Cgb ≈ −0.087 × Cgg`.',
        '  Both give `Cgs > Cgg` there. At `V_DS = 0` and `|V_GS| = 0.35 V`, `v40` drain noise is 12–16% above `4kT × Re(Ydd)`.',
        '  The [default dominance ledger](../models/lib/v40/default_dominance_ledger.json) audits only `L = 1 µm`.',
        '  Undeclared `drout = 0.56` has sensitivity 0.809 at 50 nm. Before 6.0, `length=1u` silently selects `L = 50 nm`.',
        '  Release 6.0 plans audits at more lengths and rejection of unknown wrapper parameters. Release 7.0 plans a refit.',
        '  The gm/Id lookup reports `ft = gm/(2πCgg)`, 12–15% below the short-circuit unity current-gain frequency.',
        '- **Diode temperature and capacitance.** Before 6.0, level-3 `dio_np` and `dio_pn` use default `EG = 1.11 eV`',
        '  and a different junction potential temperature law. The diode-to-BSIM4 drain junction ratio of saturation-current',
        '  temperature multipliers from 27 °C is 0.41× at 125 °C and 2.4× at −40 °C. At zero bias, typical 10 µm square',
        '  diodes have about 7% higher capacitance at 125 °C and 4% lower at −40 °C than the matched TT BSIM4 drain junction.',
        '  Typical 1 µm square diodes at 27 °C match the small-signal capacitance of the matched TT BSIM4 source junction',
        '  at ≤ 0 V and are 12% higher at +0.5 V. Release 6.0 plans to align the laws. The models omit contact series resistance.',
        '- **Passive layouts and varactor.** Before 6.0, `res_poly` and `res_poly_hr` use one 65 × 65 nm corner contact, giving 2.45× and 2.07× the',
        '  spreading resistance at `W = 5 µm`. The single midpoint capacitor omits differential capacitance of `C/12`. The typical two-finger M4–M5',
        '  `cap_mom_v40` at `L = 280 nm` gives 24.93 aF differential, 33.0% below the 37.19 aF direct-gap lower bound, and 30.06 aF single-ended',
        '  with the other terminal and substrate grounded. On M5 the 128-finger extrapolation drops common-mode capacitance by 0.16 fF. Equal',
        '  sharing gives 5.83 Ω common-mode series resistance versus 8.26 Ω with per-finger loss. Release 6.0 plans passive updates. The intrinsic',
        '  varactor omits poly-bridge RC (46.4% discrepancy at 1 MHz with `NF = 64` and 20 µm width), deferred to 7.0.',
        '- **Macro and utility-cell abstracts.** Before 6.0, SRAM and IO LEFs omit core `ANTENNA*` properties and `IO_VDD` wide-metal spacing',
        '  (`METAL1.9`). Euler v2 leaves `FA_X1`, `SDFFR_X1` and `CLKBUF_X4` out of `FINAL_CELLS`. Its `lef_text` omits utility cells and',
        '  `SITE mirrored_70nm`, and `rcx/geometry.py` checks only `metal1` pins. `ICG_X2` is 41,040 dbu wide against the 40,000 dbu `tapcell.tcl`',
        '  limit. `ICG_X*` internal metal3 overlaps `pdn.tcl` stripes without LEF abstracts. Release 6.0 plans platform updates. The `v40` Liberty',
        '  omits Euler cells’ internal wire capacitance (+2.87 ps on `AND2_X1` output `Z` when included), with new characterization planned for 7.0.',
        '- **Co-simulation latch delay and rail charge.** Before 6.0, `zpdk45_cosim` uses fixed latch delays with `xspice`. The `bsource_ks1`',
        '  backend calibrates `zco_delay` over 0.70–1.00 V, clamps it above 1.0 V and holds near-aperture intermediate outputs (0.425 V) with the',
        '  gate closed, without regeneration. The reduced Stage 0 `bsource_latch` draws 0 fC from the rail versus 813–1,010 fC in flat simulation.',
        '  The reported charge residual covers only aggressor event packets.',
        '- **DRC, LVS and F0 benchmark.** Before 6.0, `METALn.5–.9` Euclidean width and run checks miss narrow junctions and 2.5 nm jogs.',
        '  `PRJ.WELL.TAP.1` counts uncontacted tap diffusion, and odd-dbu GDS `PATH` widths round outward before DRC (129 dbu, or 64.5 nm, becomes',
        '  65 nm). Legacy LVS treats `res_poly_hr` as two-terminal `res_poly`, with three-terminal recognition deferred to 7.0. Before 6.0, the F0',
        '  counterfactual shares one eight-way CDAC (15.5 mV), drives the package far plate with the positive droop magnitude `+Z*I`, labels a',
        '  6-to-12 Ω increase in `Rreturn` `kelvin_return_shorted` and bypasses `Vdig` for SRAM bitlines. It samples 6-bit MSB attribution at 91.888',
        '  ns while transparent (closure at 91.904 ns). At 8 and 16 banks, `|V_GS|` reaches 1.106 and 1.179 V, above 1.1 V. Banks 1–15 and SRAM',
        '  slices lack direct drive to `asub` in `zpdk45_f0_die.py`. From 1 to 16 banks, `|S|` rises only 6.8% with isolation (TT, seed 1). The',
        '  static `LEDGER` is unaudited, and `sample_ac_f` has no absolute magnitude bound.',
        '- **Wire extraction.** Before 6.0, the `width > run` end-face cutoff underestimates near-square pad steps by 18% and gives zero',
        '  facing-plate capacitance. A 2.5 nm M2/M3 shift cuts mutual capacitance by 45.4%. `SquareCounting` shorts transverse ports of square pads',
        '  (0 Ω). The default `present` model underestimates dense M3 comb capacitance by 23.9% and drops differential capacitance from 0.6365 to',
        '  0.6071 fF with an intervening floating M1 wire. Use `wire_model="complete"` for this case. `field_rc.compute()` lumps net capacitance at',
        '  one node, giving 0.22×–2.0× the Elmore delay. The banked `IO_DOWN` resistance-only 200 µm `res_poly` omits about 14 fF of body',
        '  capacitance, deferred to 7.0.',
        '- **Standard-cell Liberty timing and power.** Before 6.0, the tables omit `min_pulse_width` and characterize `DFFR` clear only with `CLK`',
        '  high. `DFFR_X1` `RN` fall capacitance is 0.437 fF at `D=0` and `Q=0`, 26% below 0.590 fF for a falling `Q`. `DLH_X1` slow-corner setup',
        '  uses 4 fF (at 8 fF it loses data at 50 ps). `SDFF_X1` select setup uses ideal static drivers (`BUF_X1` fails at 56 ps). `DFF_X1` setup',
        '  and hold uses 512 ps edge separation (joint 22/3 ps fails), and 10 flip-flops on a shared data net cause kickback with `BUF_X1`. Release',
        '  6.0 plans guards for these cases and the `v40` power entries for returning data on `DFF_X1`, DC-start `NOR4_X2` (36× repeated-transition',
        '  power), and `DFFR_X1` clear at `D=0` only (+18.5%). At the fast corner, the `DFFR_X1` state `!D & CLK & !RN` gives 3.720 nW in the 5–6 ns',
        '  window, 54% above settled DC leakage of 2.422 nW. Release 7.0 plans new characterization.',
        '- **Release 5.0 scan-input capacitance.** In `liberty/v50/`, the `SDFFR_X1` pin `SI` capacitance is about',
        '  0.22 fF at all three corners with scan deselected (`SE=0`). With scan selected (`SE=1`), the load is about',
        '  2.27 fF at the typical corner (`tt`). Release 7.0 plans new Liberty characterization.',
        '- **Release 5.0 internal power.** The `liberty/v50/` `internal_power` tables for `CLKBUF_X4`, `FA_X1` and `SDFFR_X1`',
        '  contain scattered negative entries, mainly at 2–20 ps input slews. The minima are -23.2 fJ (`tt`), -14.3 fJ (`ss`)',
        '  and -49.6 fJ (`ff`). At `ff`, `CLKBUF_X4` `fall_power` differs by up to 10.5 fJ from `BUF_X4`, which uses the',
        '  same netlist. The delay and transition tables match ngspice. Release 7.0 plans new Liberty characterization.',
        '- **Release 4.5 filler abutment.** In the 53-cell library, 47 logic cells end their p-wells at 485 nm. The',
        '  p-wells in `FILL_X1`, `FILL_X2`, `FILL_X4`, `TAPCELL_X1`, `INV_X1` and `NAND2_X1` extend to 520 nm.',
        '  Placing one-site `FILL_X1` (190 nm wide) between two of the 47 logic cells leaves a 190 × 35 nm p-well tab',
        '  below `WELL.4` (200 nm) for 2,209 of 2,809 ordered neighbour pairs. Use `FILL_X2` or `FILL_X4`, place',
        '  `FILL_X1` next to `TAPCELL_X1`, `INV_X1`, `NAND2_X1` or another filler, or select the 56-cell library',
        '  in release 5.0 or later, where all 56 cells have a 520 nm p-well top.',
        '- **SAR CDAC extraction fixture.** The `sar_cdac` coupon in releases 5.0 and 5.5',
        '  (`generators/mixed/mom_cdac_array.py`) is an extraction fixture that fails DRC under `tools/zpdk45_drc.py`.',
        '  `VIA1.1` flags 128 merged cuts on `cap_mom` terminals. `METAL4.2` flags 18 riser gaps of 132.5 nm against',
        '  a 140 nm minimum. `METAL5.6` reports 36 markers across 18 rail pairs spaced 200 nm apart against a 270 nm',
        '  wide-metal spacing minimum.',
        '  A DRC-clean re-layout and re-measurement of the fixture are scheduled for release 6.0.',
        '- **SRAM timing, reduced paths and terminal voltages.** The shipped 4×2 Liberty assumes symmetric clock slews, 50% duty and separate setup',
        '  and hold edges. Its early `cell_leakage_power` is 42% above the settled value at 55.75 ns. Release 6.0 plans a convergence check and 7.0',
        '  plans new characterization. Before 6.0, `reduce_path` defaults to `extra=()`, dropping unselected active-row columns on 8×4. For column',
        '  0, `pair_probe` omits columns 2–3 on `adj` and `far` and checks one `DOUT` bit. A constant-supply fast-corner read reaches pull-down and',
        '  access `|V_GS|` peaks of 1.123, 1.108 and 1.126 V, above 1.1 V. Release 6.0 plans peak reporting.',
        '- **Optional models and example operating limits.** The `v40` model discrepancies include a +14.88% deviation for `pfet_hvt` at 1 µm,',
        '  `Css = −1.07 fF` for `nfet_hvt`, and `nfet_core` on-current rising 1.9–2.1% from 100 to 125 °C (refit planned for 7.0). Before 6.0, the',
        '  `SAR10B` fast corner reaches `|V_GD| = 1.178 V` and the nominal input range from 0.52 to 0.96 times `VDD` covers codes 0–1022. The 0.75 V',
        '  `single_die` comparator misses `VIN = 0.72 V`. `pnp_bandgap` startup requires a ramp of at most 1.3 ms. Adding asymmetric emitter M2/VIA1',
        '  resistance omitted by the schematic corner shifts the error from 0.455% to 0.581%. The mirrored-row IR/EM probe taps `INV_X1` at x = 380',
        '  nm. At the 310 nm stem, current density rises from 0.9988 to 1.0049 mA/µm. The mixed-converter `supply_budget` hashes omit',
        '  `BENCH_SAMPLING["bias_a"]` and the models. Before 6.0, `TANK.gds` connects `cap_mom` through 175 nm `metal1` and 1×1 via stacks, adding',
        '  98.51 Ω to the capacitor branch and overdamping it (Q falls from 1.80 to 0.32).',
        '- **Optional v40 model cards and corners.** Before 6.0, `v40_m1_physics_closure.declare()` writes `igcmod=0` and `igbmod=0`',
        '  to the optional `zpdk45_v40*.lib` cards, leaving fitted `aigc`, `bigc` and `cigc` unused. `v40_pipeline.Card` rejects these',
        '  cards with `igbmod must be 1`, blocking `gm_id_lut.generate_lut()`. The cards omit `nfet_core_x`, `pfet_core_x`,',
        '  `nfet_hvt_x` and `pfet_hvt_x`. Direct `M` cards omit `dmcg` and `dmci`. For `nfet_core` at `W = 1 µm` and `L = 50 nm`,',
        '  zero-bias `Cdd` drops from 620.09 aF to 403.87 aF (-34.9%). `m2_liberty_reseal.py` applies ±0.030 V to `vth0` in',
        '  `zpdk45_v40_corner.lib` without poly-depletion calibration. Shifts are +33.68/-33.88 mV for `pfet_core` (up to +12.9% in',
        '  magnitude) and +32.56/-32.66 mV for `nfet_core`. Thick-oxide shifts of ±32 mV diverge from the published limits.',
        '  Release 6.0 plans pipeline and corner generator fixes. Release 7.0 plans the library refit and reseal. [Thick-oxide limits](#thick-oxide-transistors)',
        '- **Power-grid and circuit benches.** Before 6.0, `mirrored_flow_ir_em.py` leaves metal2 strap current density ungated (`m2_gated=False`).',
        '  With `cuts=1`, the check passes 2.55–3.12 mA/µm, or 2.36×–2.90× the thickness-consistent 1.0769 mA/µm. `noise_transient_ir.py`',
        '  uses a fixed 80 Ω loop feed with 0 nH, 267× the nominal [package loop resistance](../tech/package.json), masking a 6× increase in',
        '  on-die mesh resistance. `Vin{i}` uses global ground `0` and gives 76.45 mV of droop versus 79.72 mV with local `{vss}`.',
        '  `v45_sram_kib.py` hashes bundled `.dat` traces in `verify()` without replaying ngspice. `simulate` skips the generated',
        '  `sram_bank` and `sram_<size>` subcircuits. In `array.spice`, `Brow` subtraction leaves 0.3 V at the selected row inverter input with',
        '  `VDD = 1.1 V` and `EN = 0.8 V`. At `VDD = 0.45 V`, the fixed 0.5 V `bank_mux` threshold keeps both switches off, leaving bitlines floating.',
        '  `v45_dnwell_sub.py` ties the guard ring directly to victim `body_g` after `Rspread` (`kelvin_return_shorted` gives 163.96 mV versus',
        '  117.40 mV for bare `psub`). `Vdigital` uses global ground `0` even when `ref` shifts with `psub_v`. Release 6.0 plans fixes for all four benches.', '',
        'The kit uses two-part `X.Y` release numbers. `X` advances for changes requiring re-signoff and `Y` for compatible changes.',
        '[Release numbering policy](decisions.md#release-numbering)', '']


def v60_lines(root):
    """Describe the release 6.0 scope without adding a capability anchor."""
    return [
        '---', '', '**Release 6.0 scope**', '', *compact_cell_limits.V60_TIMING_LINES,
        'With the 6.0 controller, the 480 × 300 µm die has 24 top-level instances, including 14 pads.',
        'Whole-die DRC found zero violations and 433 density warnings. Both LVS comparisons matched 730 MOSFETs and 24 clamp diodes.',
        'VIN and VRAMP wire estimates are 2.563 and 2.640 fF. These are 1.453 and 1.376 fF below the',
        '4.016 fF lower bound for each simulated pair of clamp junctions.',
        'The [6.0 current record](../examples/mixed/converter/currents-v60.toml) uses the routed converter',
        'with eight parallel cuts at each VDD via level and includes the output wire loads.', '',
        '**High-threshold standard-cell placement.** The `*_HVT` cells use the 4.5 v1 layout with 140 nm power rails',
        'and `metal1` signal pins. Direct abutment in 5.0 or 5.5 Euler v2 rows with mirrored 70 nm rails (`mirrored_70nm`)',
        'and `metal2` signal pins triggers `METAL1.2` spacing violations. Use separate rows.',
        'Euler v2 HVT layouts are deferred to a separate architecture update for release 6.0 or later.', '',
        '**Wide-metal DRC.** Release 6.0 rules `METALn.5-.9` can miss short consecutive jogs that narrow below the',
        'wide-metal width threshold and notches in the same polygon, both tracked for Release 7.0.', '',
        '**Z-Probe commands.** The kit installs six commands in `bin/zprobe` — `match-audit`, `sta-audit`, `lut-size`,',
        '`ms-check`, `view-audit` and `pex-audit`. All six run without importing `checks.*`, including',
        '`checks.evidence_schema`. Stage 1 tests exercise all six probes on synthetic inputs for a foreign PDK',
        'dialect. The `view-audit` fixtures use the supply names `VPWR`, `VGND`, `VPB` and `VNB`.',
        'The `ota` and `sar` replays refuse unsupported foreign models. Porting to a real third-party PDK',
        'remains unverified.', '',
        '**Complete parasitic extraction.** Stage 2 qualification passed with zero stage failures across 707 corpus',
        'layouts, 5,527 complete sections, 20,879 groupings and 12,202 preservation checks. The dense layout used',
        'fallback extraction.', '',
        '**3D parasitic extraction audit.** Native SPEF remains the canonical input for digital timing.',
        'OpenRCX runs only as a comparison. The legacy 2D section-slicer in `tools/field_rc.py` and `generators/pex/` is frozen.',
        'The `pex-audit` Python checks detect loss of mutual capacitance, a shift in coupling location at constant `C_total`,',
        'and incorrect floating-shield reduction. They also check OpenRCX for `C_c == 0` at orthogonal crossings and',
        'excess capacitance with `DIAGMODEL ON`. Rotated coupons check 90°-rotation anisotropy and collapse of distributed',
        'capacitance onto a single node. The kit ships no 3D field-solver baseline. A 3D field solver and both extractors',
        'have yet to run on the coupons. `PASS` requires a baseline from a 3D field solver. A clean synthetic run returns',
        '`UNSUPPORTED`. A detected native fault or failed control returns `FAIL`. Synthetic tests show that the scorer',
        'detects injected faults. Extractor accuracy on the coupons remains unverified.', '',
        '**DC filament inductance.** `filament_inductance_h()` in `generators/inductor/filaments.py`',
        'is an internal DC numerical kernel for estimating inductance. Callers must supply validated',
        'Manhattan (axis-aligned) segments with positive length, width, and thickness. The `Segment`',
        'class in `generators/inductor/geometry.py` enforces these requirements.', '',
        '**Fixed-load OTA repair and thermal noise.** `generators/analog/ota5t_postpex.py` tests closed-loop repair of the',
        'five-transistor OTA with fixed lumped RC parasitics and Pelgrom mismatch. The same supplied parasitics are used',
        'through the repair loop. A GDS re-extraction loop is planned for release 7.0. A separate noise check measures',
        'standard-threshold (SVT) white thermal noise at operating bias. It doubles `ntnoi` as a causal control and checks',
        'that the thermal noise power spectral density doubles.', '',
        '**Hierarchical physical SRAM.** The `64×32` macro holds 2,048 bits (256 B) and uses a `2 × 4` arrangement of',
        'physical `32×8` tiles. The layout is placement only, with no top-level bank-select logic, output multiplexer,',
        'or signal and supply wiring. The read and write checks simulate the netlist. Layout-versus-schematic is pending.',
        'Keep this macro out of place-and-route and tape-out flows. The `256×32` macro is planned for release 8.0.',
        'The single-bank `v45_sram_kib` runs provide RC-sensitivity baseline data only.', '',
        '**Predictive timing variation and SAR write.** High-threshold (HVT) Liberty Variation Format (LVF) tables are absent',
        'from the shipped libraries. The checks cover only arc 0 of `BUF_X8_HVT` and `INV_X1_HVT` at three slew/load points.',
        'They apply only at the typical (TT) corner at 1.00 V and 27 °C. Eligible rows use one HVT-native formula verified',
        'by the B1–B3 checks for provenance, device variation and timing readback. Other corners remain quarantined.',
        '`generators/mixed/sar_write_closed_loop.py` enforces a machine-checked list of ideal and behavioral elements.',
        'The `ideal_element_count` tracks progress toward zero in release 8.0.', '',
        '**Thick-oxide layouts saved as OASIS.** The release 6.0 DRC deck also accepts OASIS, including gzip files with several members.',
        'It checks only the drawing forms that survive conversion, such as magnified placements. It cannot see GDS-only flags such',
        'as absolute scale or angle. Save as GDS when you need that check. A truncated or damaged archive is an unverifiable stream.', '',
        '`sar_cdac` and all five layout fault variants pass `tools/zpdk45_drc.py` with zero violations.', '']


def render(root=ROOT, *, sram_timing=None):
    from generators.klayout.lvs import ROUTED_IO_SETUP
    from generators.klayout.release import device_contracts
    root=Path(root)
    selection = Projection(root/'tech')
    release_14 = selection.version >= (1, 4)
    capacitance, leakage = grid_lines(root)
    expected=json.loads((root/'checks/models/tt_targets.expected.json').read_text())
    measurements={r['id']:r for r in expected['rows']}
    targets={r['id']:r for p in (root/'models/targets').glob('*.json') for r in json.loads(p.read_text())}
    from models.fit.scoring import interval
    values={k:r['value'] for k,r in measurements.items()}
    lines=['<!--',
           # REUSE-IgnoreStart
           'SPDX-FileCopyrightText: 2026 The ZPDK45 contributors', 'SPDX-License-Identifier: Apache-2.0',
           # REUSE-IgnoreEnd
           '-->', '', '# Model limits','', 'The shipped tt transistor models meet 52 of 56 target rows. The four',
           'misses below are predictive model limits at 27 °C, with W=1 µm and', 'long-channel L=1 µm. Every target in this table is a project value.',
           'The achieved values are recorded project measurements; this table alone', 'does not indicate a new simulation run.','',
           '| Row | Quantity | Project target and acceptance | Achieved | Meaning for a designer |',
           '| --- | --- | --- | --- | --- |']
    for identifier in sorted(IMPLICATIONS):
        row=targets[identifier];lo,hi=interval(row,values)
        if identifier=='P-L-02':
            target=f'At least linear threshold magnitude minus 0.015 V (≥ {lo:.9g} V)'
            quantity='pMOS saturated threshold magnitude'
        elif identifier=='P-L-06':
            target=f"{row['value']['centre']} {row['unit']}; accepted {lo:g}–{hi:g} {row['unit']}"
            quantity='pMOS subthreshold slope'
        else:
            target=f'≤ {hi:g} {row["unit"]}'
            quantity=('nMOS' if identifier.startswith('N') else 'pMOS')+' drain-induced barrier lowering'
        lines.append(f'| {identifier} | {quantity} | {target} | {measurements[identifier]["value"]:.12g} {row["unit"]} | {IMPLICATIONS[identifier]} |')
    lines+=['','The pMOS threshold and drain-induced barrier-lowering misses describe related',
            'drain-bias behaviour. The subthreshold target also gives a descriptive range;',
            'its acceptance band is the centre plus or minus the target’s stated tolerance.', 'The comparison does not widen that tolerance.','',
            'These models have no silicon validation or manufacturing or sign-off use.',
            'Global corners describe threshold shifts, not measured process spread.',
            'Local mismatch interpolation and passive approximations need separate',
            'validation for a particular design.','', '## High-threshold transistors','',
            'The high-threshold nMOS and pMOS are qualified at the typical corner,', '27 °C and 1.0 V. The project threshold magnitude targets shift by',
            '95 mV at 50 nm and 1 µm drawn length for each polarity. Temperature,', 'process corners, mismatch, noise and peak transition frequency are',
            'outside this qualification. The optimizer used a 5% inward margin',
            'in the fit loss only. The shipped checks use the original acceptance bands.', '', '### Transconductance at zero drain bias','',
            'At Vds = 0 there is no channel current. The source current comes from',
            'gate leakage, so the gm/Is check measures the gate-current response.', 'The shipped standard-threshold nMOS and pMOS models both fail this',
            'check at zero drain bias. High-threshold model acceptance excludes',
            'only this drain-bias line from the gm/Is check.','', '## Simulator multipliers','',
            'In ngspice 44.2, using `M` on any instance of a subcircuit causes', 'element-line multipliers inside that subcircuit to be dropped for',
            'all its instances. For example, `C1 a b 1p m=3` gives 3 pF alone,', 'but 1 pF when the deck also instantiates that subcircuit with `M=1`.',
            'This is simulator behaviour, not a kit parameter or model rule.', 'Use separate devices or an explicit value expression for an internal',
            'element multiplier when also using a subcircuit instance multiplier.','']
    if selection.oxide:
        devices = device_contracts(root)
        layout = selected_thkox_layout(selection)
        loaded = selected_loaded_range(selection, devices)
        ac = selected_loaded_ac_range(selection, loaded, layout)
        dc_scope = ['The DC fit uses project targets for absolute threshold voltage and drive current.',
            'Core corners and Monte Carlo sections give no thick-oxide variation.',
            'The guarded models check geometry. Check electrical bias and temperature in the circuit.',
        ] if ac is not None else [
            'The models are predictions fitted at 27 °C.', 'The project chose the absolute threshold voltages and drive currents.',
            'There are no measurements of this pair at 1.8 V. Core corner and', 'Monte Carlo runs leave both devices on their 27 °C nominal models.',
            'Small-signal (AC) behavior, capacitances, noise, mismatch, process corners',
            'and temperatures other than 27 °C are unverified for this pair, and',
            'the model wrappers reject only invalid geometry, so simulations outside',
            'the verified electrical scope run without a message from the wrappers.']
        lines += ['## Thick-oxide transistors', '',
            'The kit provides guarded nMOS and pMOS models and their Xschem symbols',
            'for unloaded, settled 1.8 V DC at 27 °C. KLayout checks the design rules', 'for the thick-oxide marker around IO transistors.',
            *thkox_layout_scope(layout), '', *dc_scope, '',
            'For the unloaded slices, tie source and body to ground for nMOS and to',
            'the 1.8 V supply for pMOS. The unloaded slices exclude external drive.',
            'The nominal checks verify the supply, temperature, body connection and', 'voltages at all four terminals.', '',
            'In voltage magnitudes relative to source, sweep gate from 0 to 1.8 V',
            'with drain at 0.10 V, or sweep drain from 0 to 1.8 V with gate at 1.8 V.', 'Two further points use 1.8 V drain with gate at 0 or 1.0 V.',
            'The pMOS gate and drain voltages are negative relative to its source.', '',
            'Curve shapes are compared with measurements in a different process.', 'For nMOS the output comparison uses fractions of each supply voltage.',
            'The published curves lack the gate labels needed to match absolute',
            'gate overdrive. The checks give no switching or reliability rating.', '']
        if loaded is not None:
            lines += ['### Loaded DC and reverse body bias', '',
                *loaded_dc_conditions(loaded, devices[next(iter(loaded['devices']))]['bench']),
                'Tie the body to ground for nMOS and to the 1.8 V supply for pMOS.', 'The intervals are inclusive. `V_SB`, `V_GB` and `V_DB` are the',
                'source, gate and drain voltages measured from the body.', '',
                '| Device | Source to body | Gate to body | Drain to body |', '| --- | --- | --- | --- |',
                *(f"| {devices[name]['polarity'][0]}MOS | " + ' | '.join(loaded_bias_ranges(bounds)) + ' |'
                  for name, bounds in loaded['devices'].items()), '',
                'Preserve the source and drain orientation and the sign of `V_DS`.', 'With the gate on the body rail, `V_GS` can reach `−V_SB`. The other',
                '`V_GS`, `V_GD` and `V_DS` limits follow the unloaded ranges.', 'Forward body junctions, floating wells, independent well drive',
                'and transients are outside these checks.', '',
                *loaded_range_scope(selection.body_modes, ac_selected=ac is not None,
                                    fitted_body_note=selection.version >= (5, 5)), '']
        if ac is not None:
            grid = next(rule for rule in selection.data['rules.json']['rules'] if rule['id'] == 'GRID.1')
            lines.extend(loaded_ac_lines(root, ac, grid['value']/1000,
                                         include_banked_io_note=selection.version >= (1, 6)))
    lines += ['## Checked transistor instances', '',
            'Use `nfet_core_x` and `pfet_core_x` for checks against the declared', 'ranges, the geometry grid and whole finger and multiplier counts.',
            'The typical section is `tt` in `zpdk45_mc.lib`; the four shifted', 'corners are in `zpdk45_corner.lib`, and the five Monte Carlo sections',
            'are in `zpdk45_mc.lib`. Each embeds its own private transistor model.', 'A stale `zpdk45.lib` beside a circuit cannot replace that model.','',
            'Direct transistor instances in `zpdk45.lib` do not enforce the geometry', 'grid, whole finger or multiplier counts, or their maximum counts.',
            'A width or length up to about 1 nm below the declared minimum or above',
            'the maximum can be accepted. Use the subcircuits for the checked form.',
            'Their dimension range comparisons allow a relative numerical difference',
            'of 1e-12 (a project value) so equivalent `u`, `n` and exponent spellings',
            'are accepted at the limits. The declared ranges remain unchanged.','',
            'Finger and multiplier counts within a relative 1e-9 of the nearest whole',
            'number are accepted and use that whole number in every expression. This',
            'is a project numerical allowance; for example `nf={1.17u/90n}` uses 13.', 'Values farther from a whole number are refused.','',
            'A range or whole-count refusal prints `could not find a valid modelname`.',
            'The line above names `zpdk45_refuse_<reason>` for the guard that refused',
            'the value. In a `.control` sweep using `alterparam` and `reset`, a refused',
            'value prints the error while ngspice keeps the previous circuit and exits', '0. Every later point repeats the last good result because later',
            '`alterparam` commands are ignored. Source the netlist again to continue.', 'Inspect the messages as well as the exit status.','',
            'The transistor cards were fitted to current targets. Their gate', 'capacitance in depletion and accumulation is not a checked quantity.',
            'It has been compared with a solution that follows the doping and oxide',
            'values only for the pMOS card: the', '[varactor comparison table](#comparison-with-pmos-gate-capacitance)',
            'records differences of well over 100 % at the worst points, most of it',
            'a flat-band offset. Use the MOS varactor when you need a capacitor.','',
            *capacitance,
            '## Library section selection', '',
            *([
                'When you use passives, select one passive section per run. If you use', 'transistor subcircuits, select one transistor section per run.',
                'The base `zpdk45.lib` may also supply direct', 'instances alongside global-corner or typical subcircuits. Those direct',
                'instances always simulate the typical corner.', '', 'When two transistor sections define the same subcircuit, the pinned',
                'ngspice exits with status zero and retains the first definition. Look for',
                '`Warning: redefinition of .subckt …, ignored` in its output. The libraries', 'cannot reliably reject this combination.', '',
                'With `zpdk45_mc.lib` or `zpdk45_corner.lib` loaded, combining passive', 'sections can make pinned ngspice 44.2 print',
                "`Warning: redefinition of .subckt res_poly, ignored`, keep the first section's",
                'definition and exit with status 0. Combining passive sections in a standalone',
                'passive run can give a parameter error. Check the log for redefinition warnings', 'even if ngspice exits successfully.',
            ] if selection.version >= (5, 5) else [
                'Select one transistor subcircuit section and one passive section per run',
                'when both are needed. The base `zpdk45.lib` may also supply direct',
                'instances alongside global-corner or typical subcircuits. Those direct', 'instances always simulate the typical corner.', '',
                'When two transistor sections define the same subcircuit, the pinned',
                'ngspice exits with status zero and retains the first definition. Look for',
                '`Warning: redefinition of .subckt …, ignored` in its output. The libraries',
                'cannot reliably reject this combination. Combining passive sections',
                'currently causes a parameter error. A zero exit status does not prove', 'that the intended corner was selected.',
            ]), '',
            'Loading the base library beside a global-corner section produces no', 'warning about mixing corners: direct instances stay at the typical',
            'corner while subcircuits take the selected corner. A netlist mixing',
            'direct instances, such as digital cells, and subcircuits therefore leaves',
            'those digital cells at typical conditions during a corner run.','', 'Typical, global-corner and mismatch subcircuits can run beside the base',
            'library and user `.model` statements before or after the instance.',
            'MOS, diode, switch and resistor models are covered. Models beside their',
            'devices inside instantiated user subcircuits and passive devices work.',
            "A user's nested MOS subcircuit whose model is defined only in an enclosing",
            'subcircuit fails with `could not find a valid modelname` when a mismatch',
            'section is loaded. The base library or any top-level model already causes',
            'the same error. Keep that model beside its MOS device.','', '## Large circuits','',
            'Each transistor subcircuit instance carries its own model copy. Loading',
            'many instances grows roughly with the square of their count. With pinned',
            'ngspice 44.2, one project measurement of the `tt` section, nMOS W=1 µm,',
            'L=200 nm and NF=M=1, took 2.167 s, 44.601 s and 210.216 s to source 1500, 6000 and 12000',
            'instances respectively, without an operating-point analysis. These are', 'elapsed load times on one machine, not performance guarantees.','',
            'For the same geometry and pinned tool, sourcing 200 instances in', '`tt_mc` took 3.973 s, compared with 0.124 s in `tt` (the median of',
            'three typical loads). These serial measurements exclude operating-point',
            'analysis. A mismatch sample re-reads the circuit, so this load cost recurs',
            'for every sample. Timings depend on the machine and circuit.', '', '## Layout versus schematic (LVS)', '',
            'With `--reference` (JSON) or `--netlist` (SPICE), KLayout compares', 'connectivity and drawn device parameters. The comparison excludes',
            'transistor diffusion areas and perimeters and uses no model values.', '',
            'With `--mixed-netlist` (CDL), label each port and wire of the top in',
            'the layout top. Internal block nets are matched by connectivity. Device',
            'connections and drawn parameters must agree under one net mapping.', 'Moves within a net, consistent whole-net renames, and exchanges of',
            'equivalent terminals or identical unlabeled branches are invisible.', '', 'Top labels must match the CDL spelling, including case. Mixed LVS',
            'ignores other top labels, child labels, `--netgen` and `--netgen-setup`.',
            'A missing or misplaced required top label gives exit 1. The net names', 'appear only in the report file.', '',
            'Mixed LVS counts identical transistors in parallel on the same four',
            'nets across the whole top. More than 100 in the CDL gives', '`OUT_OF_RANGE: M` (exit 2).', '',
            'With two jobs and the pinned tools, DRC and LVS each took about four', 'seconds on the inverter. Use `--timeout SECONDS` with either',
            'command to limit each tool invocation. A KLayout timeout gives', '`KLayout application could not run` (exit 2).', '',
            'All LVS modes treat separately drawn p-wells in two ground domains', 'as separate nets unless a conductor joins them. The p-substrate',
            'provides no electrical connection in LVS.', '', '## Routed LVS', '', 'With `--routed-netlist` (CDL), netgen compares MOS connectivity',
            'and the drawn W, L and NF exactly. It groups parallel devices and', 'excludes diffusion areas and perimeters from the comparison.', '',
            *([
                'In kit 1.4, routed LVS also checks isolated, on-grid thick-oxide nMOS and',
                'pMOS units with tied or separate bodies. Use metal1, metal2 and via1.',
                'The saved masks must provide a contacted metal1 body landing on the',
                'source side. The ordered comparison checks class, drawn W and L, D/G/S/B', 'connections and the number of units, each with NF = M = 1.',
                'Thin MOS can share the layout and keeps its usual terminal and parallel',
                'device rules. [Thick-oxide placement and LVS]'
                '(guide/thick-oxide.md#routed-lvs-and-parasitic-extraction)', '',
            ] if release_14 and selection.includes(ROUTED_IO_SETUP) else []),
            'The published fractional-N layout matched its CDL with 17,846 grouped',
            'MOS devices per side, or 20,132 transistors counting parallel copies.',
            'In the v0.5 preview, the controller matched at 18,058 grouped devices',
            'per side, or 19,982 transistors counting parallel copies. With two separate',
            'copies of that preview layout (5,870 synthesized cells), LVS matched', '36,116 grouped devices per side.', 'With two jobs, this larger LVS run used up to 1.112 GB of resident memory',
            'per process. These v0.5 preview measurements apply to the', 'checked layouts with axis-parallel shapes and the pinned tools.','',
            'One slanted shape on a tested layer, such as a well, implant, marker, poly,',
            'contact or capacitor metal layer, makes each device that uses it test the',
            'whole drawn layer. On an earlier v0.5 preview route of the fractional-N',
            'controller using area-only wire capacitance, adding a single 45° triangle',
            'on the n-well layer made the run slow enough that it was stopped while',
            'KLayout was still working. The largest process used 0.590 GB of resident', 'memory with two jobs.','',
            '## Passive and multiplier checks', '']
    if selection.version >= (5, 5):
        lines += ['The shipped `res_poly` model uses the generic `poly` sheet resistance of 7.8 ohm/sq from',
            '`tech/stack.json` as a placeholder pending a dedicated silicide-blocked sheet resistance in v7.0.',
            'All three sections follow the library formula within 0.1 % at -40, 27 and 125 °C.',
            'Temperature coefficients and section multipliers are project values.', '']
    else:
        lines += ['The poly resistor loads in all three sections. Its resistance follows',
            'the formula and project temperature coefficients in the passive library',
            'header, checked within 0.1 % at -40, 27 and 125 °C. The low, typical',
            'and high multipliers are project values, not measured process spread.', '']
    if selection.includes('devices/ind_spiral.json'):
        lines += ['The square spiral is a nominal series R–L model for DC and low frequency.',
            'The `typ`, `high` and `low` sections of `zpdk45_inductor.lib`', 'use the same nominal resistance and inductance. The spiral has no',
            'characterized process corners. The passive library `zpdk45_passive.lib`', 'does not define `ind_spiral`.',
            'Resistance includes both metals from pin centre to pin centre and the',
            'nominal via9 cut resistance. The addition of 0.386 squares per metal10',
            "elbow is a project value chosen to match the kit's layout resistance extraction.",
            "The extractor's formula for a right-angle metal10 bend adds", '2·ln(2) − 1 = 0.38629 squares. The extractor gave 0.38629 squares on the',
            '1.2 µm bend coupon. The correction comes from that formula and has no', 'physical measurement basis.',
            'A field solution for a uniform-sheet right-angle bend gives about −0.44',
            'squares relative to the same centreline count. The elbow term accounts',
            "for up to about 6% of the model's DC resistance. Using the field correction",
            'would lower the modeled DC resistance by up to about 13% of the model',
            'value, as for a two-turn coil with 120 µm span, 23 µm width and 1.5 µm', 'spacing.', '',
            'The rectangular-bar sum gives the partial inductance of the open path',
            'from A to B. It omits winding and substrate capacitance, bend and via',
            'fields, external leads and the return path, and skin and proximity effects.',
            'There is no RF quality factor, self-resonance or silicon validation.', '',
            'In the [LC tank](guide/spiral-inductor.md), the circuit model of a 1.402 pF',
            'MOM capacitor across a grounded four-turn coil gives a 2.88 GHz impedance',
            'peak near 79.7 Ω and a 355 ps ring-down period with a 195 ps amplitude decay',
            'time at 27 °C (numerical band 1%). This frequency is far above the DC and',
            'low-frequency range of the coil model and the winding capacitance has no',
            'established upper bound, so the resonance is a circuit-model demonstration only.', '']
        if release_14 and selection.includes('libs.tech/pex/spiral-rc.lib'):
            lines += [
                'The opt-in `spiral-rc.lib` uses the selected wire corner at 27 °C.', 'The sheet factor multiplies both metal paths, including the signed',
                'metal10 elbow term. The via factor applies to the resistance per', 'cut divided by the number of parallel cuts. The partial inductance',
                'uses the same rectangular bars in every section.', 'The checks compare simulated DC resistance within 1e-10 relative',
                'and partial inductance within 2e-5 relative against the saved masks.', 'The layout comparison reports raw native resistance and applies',
                'the difference between +0.386 and 2·ln(2) − 1 squares once per metal10',
                'winding elbow at the selected sheet resistance. The sampled coils', 'must agree within 1%, and the one-bend measurement must transfer to',
                'the seven-bend coupon within 0.0000005 Ω.', '']
    lines += [
            'Monte Carlo multipliers instantiate independent random copies. Their',
            'individual currents need not be identical. The library check measures', 'exact current scaling with instance mismatch offsets neutralized at',
            'run time, and separately checks finite operating points with the shipped',
            'random expressions active. Paired seeded currents and nominal currents',
            'must equal the previous library exactly, at small, large and multi-finger', 'geometries as well as the nominal geometry. This',
            'comparison does not validate the physical mismatch statistics.','']
    from generators.digital.liberty.config import ALL_NAMES as SHIPPED_CELLS
    release = root/'liberty/record.json'
    published = json.loads(release.read_text()) if release.is_file() else {}
    names = tuple(published['cell_set']['cells']) if published.get('schema') == 4 else SHIPPED_CELLS
    from generators.digital.stdcells.architecture import load as cell_architecture
    from generators.digital.stdcells.install import LIBRARY, VERILOG_VIEW
    from generators.digital.stdcells.rail import rail_width
    from generators.pcells.tapvia import Inputs
    architecture = cell_architecture(root)
    inputs = Inputs(root)
    tap_distance_um = inputs.rule('PRJ.WELL.TAP.1')*inputs.dbu_nm/1000
    lines += ['## Standard cells and technology LEF', '']
    if selection.version >= (5, 0):
        lines += ['This section describes the 4.5 standard-cell library. See the',
                  '[5.0 compact standard cells](#release-50-compact-standard-cells) for the current kit.', '']
    lines += [f'The predictive `zpdk45_std` library contains {len(names)} cells:', '',
              ', '.join('`'+name+'`' for name in names)+'.', '',
              f"Rows are {architecture['row_height_nm']/1000:g} µm high, with "
              f'{float(rail_width(root=root)*Inputs(root).dbu_nm):g} nm supply rails.',
              'These dimensions are derived from the technology and project architecture.',
              'Logic cells have no body contacts; place tap cells so every source/drain',
              f'region is within {float(tap_distance_um):g} µm of a tap of its well type', 'under PRJ.WELL.TAP.1 (a project value).',
              'Native DRC and LVS cover default cell geometry beside a tap; DRC also',
              'covers all cells abutted in normal and mirrored rows. Pure Python spacing',
              'and enclosure checks cover every cell and both rows at default geometry;',
              'full tests sweep each cell over both width axes, corners and seeded joint',
              'points in the declared template envelope. Density warnings count clean fixtures.',
              'LVS matches of cells with devices and rail-only matches of fillers and the',
              'tap are counted separately; rail-only matches establish supply nets only.', '',
              'Sequential cell logic is checked at switch level. The Verilog check',
              'takes expected combinational outputs from the same truth table used to',
              'generate the Verilog. It simulates the sequential models and compares',
              'their outputs with the expected sequence. The cells\' transistor netlists',
              'are outside this logic simulation. LVS establishes connectivity and',
              'device parameters. It does not check timing, races, setup or hold times.',
              'The [platform](#openroad-platform) and [routed flow](#rtl-to-routed-layout)', 'sections describe the checks that use complete designs.', '',
              f'`libs.ref/{LIBRARY}/{VERILOG_VIEW}` contains functional Verilog', 'models without delays, timing checks or power-aware behavior. The',
              '`USE_POWER_PINS` macro adds `VDD` and `VSS` ports for connectivity.', 'Combinational outputs are unknown if the known inputs do not',
              'determine the output. Taps and fillers have no modeled function.', 'Storage starts unknown. Flip-flops capture the data value on a',
              'rising edge, and the latch passes data while its gate is high.',
              'The scan flip-flop `SDFF_X1` captures `SI` instead of `D` when `SE` is high.',
              'Use it by explicit instance. Automatic synthesis mapping excludes it.',
              'The libraries have no `test_cell` group, so tool-driven scan insertion is unsupported.',
              'An unknown data value is passed or captured like any other value.', 'Under Verilog event rules, transitions involving unknowns can count',
              'as edges. Reset clears only when low, and an unknown latch gate', 'holds the previous value. When reset goes from high to unknown without',
              'a clock edge, event-driven simulators load the resettable flip-flop\'s', 'data value, while the pinned Yosys keeps the state.', '',
              'Cell CDL uses direct transistor lines; the generator checks their', 'geometry against device contracts. These lines do not provide the',
              'checked analog subcircuit interface described above.', '', 'Technology LEF gives a separate antenna ratio limit for each metal',
              'layer. Connected n-diffusion exempts the net at that layer.', 'Technology LEF has no cut or cumulative antenna limits, capacitance',
              'tables, end-of-line rules or area rules.', 'Routing directions are project conventions. Exact parse-back and',
              'KLayout reading are checked. The digital smoke check reads technology and cell',
              'LEF in OpenROAD and compares layer, via, library-cell and instance counts.',
              'It checks no routing or rules in OpenROAD.', '']
    lines += [*sram_timing_lines(root, sram_timing), *platform_lines(), *flow_lines()]
    lines += [*liberty_lines(root, release_15=selection.version >= (1, 5), release_50=selection.version >= (5, 0)),
              *leakage, *analog_lines(root)]
    if release_14 and selection.includes('docs/guide/ldo.md'): lines += ldo_lines(root)
    lines += converter_lines(root, release_50=selection.version >= (5, 0))
    if selection.version >= (1, 7) and (root/'examples/mixed/converter/dual_domain_compact_die.py').is_file():
        lines += dual_domain_converter_lines()
    lines += pex_lines(root, orientation=selection.version >= (6, 0))
    if release_14 and selection.includes('generators/pex/layout_rc.py'): lines += layout_rc_lines()
    if release_14 and selection.includes('generators/pex/thkox.py'): lines += thkox_rc_lines()
    lines += fill_lines()
    lines += ['## Mixed-signal top assembly', '',
              'The [top assembler](../generators/top/README.md) places blocks in an IO ring',
              'and draws straight metal segments and vias from explicit waypoints.', 'The whole top has DRC and LVS checks. LVS against the generated CDL',
              'checks the wiring in the description. Analog, logic and core supply pads',
              'carry explicit port names on their plates. LVS against a separately written',
              'CDL shows which circuit each named port connects to. With `--reference`, the',
              'assembler compares placed supply pad counts with the counts in the CDL hierarchy.',
              'It counts each ring supply pad type separately and counts each core supply', 'pad type separately on each plate net.',
              'Each port\'s slot comes from the description alone. Compare the pad list in',
              '`placement.json` with the bonding plan. The assembler refuses a signal net', 'on two plates, such as separate force and sense pads.',
              'DRC counts the density warnings that remain on the example die.', '',
              'Core supply pads use separate metal nets at the same nominal 1.0 V and ground',
              'as the ring. Pads of the same core supply type may share one port when the',
              'top wires join all their contacts. Core supply pads have no protection device.',
              'The analog and logic pad diodes clamp to the ring rails. The core supplies',
              'have no clamps to those rails. LVS reports separately routed core and ring',
              'grounds as distinct nets. It omits the p-type substrate that joins them.',
              'The routed OTA example with core supply pads passes whole-die DRC and', 'matches a separately written CDL with four distinct supply nets.',
              'Its core supply wires use minimum width and single-cut vias. The example', 'shows connectivity and gives no current rating.', '',
              'The fill command accepts only flat layouts within its size limit.',
              'There is no routing search, timing across blocks, power analysis or', 'electromigration check.', '']
    if selection.version >= (2, 0): lines += single_die_supply_lines()
    from generators.io.frame import Frame
    from generators.digital.stdcells.junction import decimal
    from generators.io.resistance import CORE_MAX_TILE_NM, MAX_TILE_NM
    frame = Frame(root)
    opening, enclosure, spacing = (decimal(v * frame.inputs.dbu_nm / 1000) for v in (frame.opening, frame.enclosure, frame.opening_space))
    lines += ['## Pad openings', '',
              'The supply pads, analog pad, corner and fillers are for a 1.0 V core.',
              f'The {opening} µm pad opening, {enclosure} µm metal10 enclosure and {spacing} µm minimum',
              'opening spacing are placeholder project values. The analog pad uses', 'predictive clamp diode models. The voltage drop depends on current.',
              'The library has no Liberty timing view. It carries no qualification',
              'for bonding, probing or bumps, electrostatic discharge, or latch-up.', '']
    lines += ['## Supply pad resistance', '',
              'All four supply pads feed a metal1 core contact through wide metal and via arrays.',
              'In `IO_VDD` and `IO_VSS` the plate also feeds the matching metal3 ring rail.',
              'In `IO_CVDD` and `IO_CVSS` both ring rails are isolated from the plate.',
              'Feed the ring with `IO_VDD` and `IO_VSS` even when the core has its own pads.', 'The resistance estimates use the drawn metal',
              'and cuts, the nominal stack values and ideal contacts.',
              f'Tiles measure at most {MAX_TILE_NM / 1000:g} µm on each side, or '
              f'{CORE_MAX_TILE_NM / 1000:g} µm on metal1.',
              'Halving both sizes changes each estimate by less than 0.01 Ω.', 'The rail estimate ends at the rail inside the pad. The pads have no',
              'current rating or electromigration qualification.',
              ('See the [supply pad resistance table](../generators/io/README.md#supply-path-resistance).'
               if selection.includes('devices/ind_spiral.json') else
               'See “Supply path resistance” in the installed IO notes at `libs.ref/zpdk45_io/README.md`.'), '']
    io_logic = (root/'generators/io/README.logic.md').read_text()
    _, heading, body = io_logic.partition('# IO signal pads\n')
    if not heading:
        raise ValueError('Missing IO signal-pad documentation')
    lines += ['## IO signal pads', '', *body.strip().replace('\n## ', '\n### ').splitlines(), '']
    from models.passive.varactor_limits import lines as varactor_lines
    lines += varactor_lines(root)
    if selection.oxide:
        oxide_rules = selection.data['thkox.json']['rules']
        forms = next(rule['drawing_forms'] for rule in oxide_rules if rule['kind'] == 'supported_drawing')
        dbu_nm = selection.data['layers.json']['database_unit_nm']['value']
        lines += ['## Thick-oxide layout', '', forms['user_text'].format(database_unit_nm=dbu_nm), '']
    omitted_technologies = [group for group in selection.omitted if 'technology' in group]
    if omitted_technologies:
        if not selection.oxide:
            lines.append('<a name="thick-oxide-transistors"></a>')
        items = ' and '.join(f"the {group['label']} (release {group['release'].removeprefix('v')})" for group in omitted_technologies)
        selected = '.'.join(map(str, selection.version))
        lines += [f'The source tree includes {items}, which release {selected} omits and which cannot be used with it.', '']
    if selection.version >= (2, 1) and (root / 'models/fit/v21_temp/publication-receipt.json').is_file():
        lines += v21_temp_lines(root)
    if selection.version >= (2, 2):
        lines += ['## Version 2.2 standalone OpenRCX rules limits', '',
            'The [standalone rules generator](../tools/openrcx_rules.py) emits',
            '`DIAGMODEL OFF`. Its OpenRCX 2.0 qualification covers isolated minimum-width',
            'wires and 1×/1× minimum-width via routes with arms 128 wire widths long.', '',
            '- For minimum-width wires above or below minimum-pitch parallel wires, total',
            '  capacitance reads up to 56% low on adjacent layers and 14% to 31% low two',
            '  layers apart against native extraction. On the responsive diagonal test pairs',
            '  at the typical corner, it reads 8.5% to 44% low against the field-solver calculation.',
            '- On other via routes, capacitance depends on which end drives the net and',
            '  reads up to 22.5% low. Wider wires use the minimum-width resistance table.', '',
            'Use native extraction for cross-layer nets, wider wires and', 'via routes outside the qualified geometry. The separate',
            '[`DIAGMODEL ON` investigation](../tools/openrcx_diagmodel.py) failed',
            'qualification because OpenRCX added mutual capacitance to the unchanged ground',
            'capacitance. On the aligned coupon with a wider upper wire, `DIAGMODEL ON`',
            'reads mutual capacitance 12.96% low against the field-solver calculation.', '']
    if selection.version >= (4, 0):
        fit_record = Path('models/lib/v40/m1_reseal_handoff.json')
        scores = json.loads((root/fit_record).read_text(encoding='utf-8'))['winners']
        lines += ['## Release 4.0 transistor library fit', '',
            'The 52 of 56 target rows at the top of this page describe only the base',
            'transistor libraries in `libs.tech/ngspice/`. The additional BSIM4.8 libraries',
            'in `models/lib/v40/` were used to build the 4.0 Liberty files. The table shows', 'the measured fit for the nominal 4.0 models.', '',
            '| Transistor family | Fit target rows passed | Largest relative error |', '| --- | ---: | ---: |']
        for family in ('nfet_core', 'pfet_core', 'nfet_hvt', 'pfet_hvt', 'nfet_thkox', 'pfet_thkox'):
            score = scores[family]
            lines.append(f'| `{family}` | {score["target_passed"]} of {score["target_total"]} '
                         f'| {round(score["max_rel_err"], 2)} |')
        lines += ['', 'For each core family, six unmeasured mismatch rows count as misses.',
            'Short-channel saturation currents agree closely with the base library at the',
            'compared points. Leakage and thick-oxide rows that test several quantities', 'account for most misses. The',
            f'[fit record](../{fit_record}) includes the SHA-256 hash of the nominal library.', '', '## Release 4.0 routed timing', '',
            'The three Liberty files under `liberty/v40/` each hold the same 53 `euler_v2`',
            'cells, one file per corner (159 cell entries in all). The 47 cells with timing',
            'arcs have measured seven-by-seven tables in every corner. The three fillers,',
            'the tap cell and the two tie cells have none. The receipts in',
            '`liberty/v40/spef_sta_3x3_summary.json` record 54 routed OpenSTA cases:',
            '`sram_ctrl`, `ramp_ctrl` and `fracn`, each with three wire corners, three',
            'process, voltage and temperature corners and two sequential pad-site',
            'settings. All 54 cases have 0 router violations, no double counting and',
            'positive setup slack. None passes the full gate: 0 of 54 pass and 54 fail.',
            'The gate requires accepted extraction and four limits: extraction truncation',
            'of at most 10%, hold slack of at least 0 ps, a transition of at most 120 ps',
            'and a load of at most 128 fF. These limits are unchanged. Extraction is',
            'accepted only if truncation stays within 10% and every per-net capacitance',
            'estimate stays within its computed bounds; it was rejected in all 54 cases.',
            'Each row covers 9 cases, and the ranges and maxima run over those cases.', '',
            '| Design | Nets | Pad sites | Truncation | Setup slack (ps) | Hold slack (ps) '
            '| Largest transition (ps) | Largest load (fF) |',
            '| --- | ---: | ---: | ---: | --- | --- | ---: | ---: |',
            '| `sram_ctrl` | 43 | 0 | 38.039% | +1785.1 to +1902.9 | -50.3 to -24.4 | 101.0 | 7.3 |',
            '| `sram_ctrl` | 43 | 4 | 25.805% | +1790.1 to +1905.5 | -45.4 to -22.5 | 99.8 | 6.8 |',
            '| `ramp_ctrl` | 80 | 0 | 8.070% | +1503.1 to +1776.6 | +15.7 to +29.7 | 180.2 | 11.1 |',
            '| `ramp_ctrl` | 80 | 4 | 14.830% | +1567.5 to +1804.8 | +21.5 to +40.8 | 160.4 | 9.9 |',
            '| `fracn` | 2,966 | 0 | 32.662% | +159.9 to +2313.6 | +24.6 to +48.3 | 2098.9 | 135.7 |',
            '| `fracn` | 2,966 | 4 | 40.419% | +345.9 to +2395.6 | +25.1 to +50.6 | 1998.9 | 129.5 |', '',
            '- `sram_ctrl` fails the truncation and hold limits in all 18 cases and',
            '  meets the transition and load limits.',
            '- `ramp_ctrl` with 0 pad sites meets the truncation, hold and load limits in',
            '  all 9 cases, yet extraction was rejected in all 9. Five of the 9 exceed the',
            '  transition limit; the other four meet all four numeric limits and fail only',
            '  because extraction was rejected. With 4 pad sites all 9 cases exceed the',
            '  truncation limit and 3 also exceed the transition limit.',
            '- `fracn` exceeds the truncation and transition limits in all 18 cases and the',
            '  load limit in 6 of them. Its total negative slack is 0 ps in every case,',
            '  and its smallest setup slack is +159.9 ps.', '']
    if selection.version >= (4, 5): lines += v45_lines(root)
    if selection.version >= (5, 0): lines += [*compact_cell_limits.V50_CELL_LINES, *v50_lines(root)]
    if selection.version >= (5, 5): lines += v55_lines(root, development=selection.version == (5, 5))
    if selection.version >= (6, 0): lines += v60_lines(root)
    return '\n'.join(lines)

if __name__=='__main__':
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--reviewed-sram-timing', type=Path, help='complete checked SRAM collection accepted for release')
    args = parser.parse_args()
    collection = json.loads(args.reviewed_sram_timing.read_text()) if args.reviewed_sram_timing else None
    (ROOT/'docs/limits.md').write_text(render(sram_timing=collection))
