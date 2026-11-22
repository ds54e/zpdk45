# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Measure the blocks and IO supplies with the routed controller and output wire loads."""
import argparse
from decimal import Decimal
import json
from pathlib import Path
import re
import tempfile

from env.python_requirement import require_python
require_python()

from checks.common import ROOT
from checks.digital.paths.spice import Simulator
from checks.mixed import converter
from checks.mixed.check import ngspice_version, simulate
from checks.mixed.pad_resistance import pad_resistances
from checks.mixed.wire_loads import driven_nets, wire_paths
from examples.mixed.converter.supply_budget import (
    RAILS, current_bounds, measurement_hashes, measurement_netlists, record_digest,
)
from generators.io.frame import Frame
from generators.klayout.netlist_ref import subcircuits


def current_deck(order, models, vin, output_wires):
    design = converter.connections()
    assert output_wires.keys() == set(driven_nets(design).values()), 'Missing output wire loads in deck'
    probes = {}
    for block, spec in design['blocks'].items():
        for rail in RAILS:
            node = f'{block}_{rail.lower()}'
            source = 'Vprobe_' + node
            probes[block+'.'+rail] = (source, spec['nets'][rail], node)
            spec['nets'][rail] = node
    for rail in RAILS:
        plate = rail.lower()
        pad = design['pins'][plate]
        node = f'io_{plate}'
        probes['io.'+rail] = ('Vprobe_'+node, pad['nets'][rail], node)
        # Keep the supply plate at the common rail for the external stimulus.
        for name, other in design['pins'].items():
            if name != plate:
                other['nets'][rail] = node
    circuit, _, model = converter.compose(design, order, models, vin)
    for node, wire in output_wires.items():
        circuit.cap(node, wire['wire_ff'])
    return circuit, model, probes


def sweep(netlists, models, work, output_wires):
    ngspice = ngspice_version(work)
    cdl = '\n'.join(p.read_text() for p in netlists.values())
    definitions, _ = subcircuits(cdl)
    order = {name: ports for name, ports, _ in definitions.values()}
    rows = []
    for vin in converter.INPUTS_V:
        circuit, model, probes = current_deck(order, models, vin, output_wires)
        measures = []
        for source, supply, node in probes.values():
            circuit.lines += [f'{source} {supply} {node} 0', f'.save i({source})']
            for statistic in ('avg', 'min', 'max'):
                measures.append(f'.meas tran {source}_{statistic} {statistic} i({source})')
        # Require a sample at the requested end, including on a partial transient.
        measures += ['.save v(vdd)', f'.meas tran complete find v(vdd) at={converter.END_PS}p']
        sim = Simulator(work/f'vin-{vin:g}', model, cdl, simulate, corner=converter.CORNER)
        log = sim.run('currents', circuit, measures, converter.STEP_PS, converter.END_PS)
        values = {key: Decimal(value) for key, value in re.findall(
            r'^(\w+)\s*=\s+([-+.\deE]+)', log, re.M)}
        assert values['complete'] == converter.SUPPLY_V, 'Incomplete current measurement'
        currents = {}
        for pin, (source, _, _) in probes.items():
            avg, low, high = (float(values[source.lower()+'_'+k] * 10**6)
                              for k in ('avg', 'min', 'max'))
            currents[pin] = dict(average_ua=abs(avg), peak_ua=max(abs(low), abs(high)))
        rows.append(dict(input_v=vin, currents=currents))
    return {'ngspice': ngspice,
            'corner': converter.CORNER, 'temperature_c': converter.TEMPERATURE_C,
            'duration_ps': converter.END_PS, 'step_ps': converter.STEP_PS,
            'runs': rows}


def record_text(result):
    """Keep one measured pin per TOML row, including each path's metal lengths."""
    def value(item):
        if isinstance(item, dict):
            return '{ ' + ', '.join(f'{json.dumps(k)} = {value(v)}' for k, v in item.items()) + ' }'
        return json.dumps(item, allow_nan=False)

    lines = Path(__file__).read_text().splitlines()[:2] + ['']
    for key in ('ngspice', 'corner', 'temperature_c', 'duration_ps', 'step_ps', 'values_sha256'):
        lines.append(f'{key} = {value(result[key])}')
    for run in result['runs']:
        lines.extend(['', '[[runs]]', f"input_v = {run['input_v']}", '[runs.currents]'])
        lines.extend(f'{json.dumps(pin)} = {value(row)}' for pin, row in run['currents'].items())
    for section in ('input_hashes', 'top_paths', 'pad_paths', 'output_wires'):
        lines.extend(['', f'[{section}]'])
        lines.extend(f'{json.dumps(pin)} = {value(row)}' for pin, row in result[section].items())
    return '\n'.join([*lines, ''])


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mixed_run', type=Path, help='converter run containing flow/ and die/')
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args()
    pdk = ROOT/'build/pdk'
    spec = json.loads((args.mixed_run/'die.json').read_text())
    placement = json.loads((args.mixed_run/'die/placement.json').read_text())
    inputs = Frame().inputs
    rc = (pdk/'libs.tech/openroad/rc.tcl').read_text()
    paths, _, outputs = wire_paths(spec, placement, inputs, rc, converter.connections())
    pads = pad_resistances(spec, placement, inputs)
    netlists = measurement_netlists(args.mixed_run, pdk)
    hashes = measurement_hashes(netlists)
    work = Path(tempfile.mkdtemp(prefix='currents-', dir=ROOT/'build'))
    result = sweep(netlists, pdk/'libs.tech/ngspice', work, outputs)
    current_bounds(result)
    result.update(input_hashes=hashes, top_paths=paths, pad_paths=pads, output_wires=outputs)
    result['values_sha256'] = record_digest(result)
    args.out.write_text(record_text(result))
