# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Read back the body-tied, zero-drain-bias point from the installed library."""
from decimal import Decimal
import math
import re
import subprocess

from checks.common import single_thread_env
from checks.models.grid.readers import convergence
from checks.models.thkox import bench
from generators.pcells.tapvia import Inputs
from generators.pex.thkox import LIBRARY, TERMINALS, io_contracts


SUPPLY = 1.8
TEMPERATURE = 27
GEOMETRY_BAND = 1e-12


def geometry_from_masks(path, kit, schematic):
    """Measure the rectangular junctions of the two saved DC units."""
    from klayout import db

    inputs = Inputs(kit)
    layout = db.Layout()
    layout.read(str(path))
    top, = layout.top_cells()
    assert top.name == schematic.reference['circuit']
    assert layout.dbu * 1000 == float(inputs.dbu_nm)

    def region(name):
        layer = inputs.layers[name]
        index = layout.find_layer(layer['gds_layer'], layer['purposes']['drawing'])
        return db.Region(top.begin_shapes_rec(index)).merged()

    active, poly = region('active'), region('poly')
    scale = float(inputs.dbu_nm) * 1e-9
    contracts = io_contracts(kit)
    expected = {}
    for device in schematic.reference['devices']:
        name, kind = device['name'], device['device']
        well = region(contracts[kind]['layout']['well'])
        gate = (active & poly & well).merged()
        transistor = active.overlapping(gate)
        tap = (active & well) - transistor
        assert gate.count() == transistor.count() == tap.count() == 1
        source, drain = sorted((transistor - poly).merged().each(), key=lambda p: p.bbox().left)
        assert tap.bbox().right < source.bbox().left < gate.bbox().left < drain.bbox().left
        expected[name] = dict(w=gate.bbox().height() * scale, l=gate.bbox().width() * scale,
                              nf=gate.count(), m=transistor.count(),
                              as_=source.area() * scale**2, ad=drain.area() * scale**2,
                              ps=source.perimeter() * scale, pd=drain.perimeter() * scale)
        expected[name]['as'] = expected[name].pop('as_')
    return expected


def dc_deck(deck, schematic, kit):
    contracts = io_contracts(kit)
    cell = schematic.reference['circuit']
    voltages = {}
    local_vectors, geometry_vectors, expected = {}, {}, {}
    for device in schematic.reference['devices']:
        name, kind = device['name'], device['device']
        terms = device['terminals']
        contract = contracts[kind]
        if terms['S'] != terms['B'] or len(set(terms.values())) != 3:
            raise ValueError('IO_PEX_DC: expected a body-tied device with independently driven D and G')
        rail = 0 if contract['polarity'] == 'nmos' else SUPPLY
        expected[name] = [rail, SUPPLY - rail, rail, rail]
        for term, value in zip(TERMINALS, expected[name], strict=True):
            net = terms[term]
            if voltages.setdefault(net, value) != value:
                raise ValueError('IO_PEX_DC: conflicting driven pin voltages')
        local_vectors[name] = [f'v({node.lower()})' if node in schematic.pins
                               else f'v(xcoupon.{node.lower()})' for node in deck.terminals[name]]
        geometry_vectors[name] = ['@' + f'm.xcoupon.{name.lower()}.m1[{key}]' for key in bench.GEOMETRY]
    if voltages.keys() != set(schematic.pins):
        raise ValueError('IO_PEX_DC: every external pin requires a defined drive')
    signals = ['v(bench_supply)', 'v(bench_temperature)']
    for name in expected:
        signals.extend(local_vectors[name])
        signals.extend(geometry_vectors[name])
    lines = ['Thick-oxide IO extracted operating point', f'.lib "{kit/LIBRARY}" tt',
             f'.temp {TEMPERATURE}', '.options reltol=1e-7 abstol=1e-18 vntol=1e-9',
             deck.text.rstrip(), f'Vrail bench_supply 0 {SUPPLY}',
             'Btemp bench_temperature 0 v=temper']
    lines += [f'Vpin{index} {pin} 0 {voltages[pin]}' for index, pin in enumerate(schematic.pins)]
    lines += ['Xcoupon ' + ' '.join((*schematic.pins, cell)),
              '.control', 'set wr_vecnames', 'set wr_singlescale', 'set numdgt=17',
              'op', 'wrdata op.dat ' + ' '.join(signals), 'quit', '.endc', '.end', '']
    return '\n'.join(lines), signals, expected


def verify_point(values, expected, expected_geometry):
    if len(values) != 2 + len(expected) * (4 + len(bench.GEOMETRY)) or not all(map(math.isfinite, values)):
        raise ValueError('IO_PEX_DC: incomplete or nonfinite operating point')
    rounded = [Decimal(str(round(value, 12))) for value in values]
    if rounded[:2] != [Decimal(str(SUPPLY)), Decimal(TEMPERATURE)]:
        raise ValueError('IO_PEX_DC: wrong supply or temperature')
    observations = {}
    offset = 2
    for name, biases in expected.items():
        local = rounded[offset:offset + 4]
        if local != [Decimal(str(value)) for value in biases]:
            raise ValueError(f'IO_PEX_DC: {name} local D/G/S/B voltage is outside the measured point')
        offset += 4
        measured = dict(zip(bench.GEOMETRY, values[offset:offset + len(bench.GEOMETRY)], strict=True))
        for field, target in expected_geometry[name].items():
            if not math.isclose(measured[field], target, rel_tol=GEOMETRY_BAND, abs_tol=0):
                raise ValueError(f'IO_PEX_DC_GEOMETRY: {name}.{field}={measured[field]:.17g}, expected {target:.17g}')
        observations[name] = dict(terminal_V=dict(zip(TERMINALS, map(float, local), strict=True)),
                                  geometry=measured)
        offset += len(bench.GEOMETRY)
    return dict(model_corner='tt', supply_V=SUPPLY, temperature_C=TEMPERATURE,
                geometry_units=dict(w='m', l='m', nf='count', m='count',
                                    ad='m^2', pd='m', ps='m', **{'as': 'm^2'}),
                units=observations)


def run(binary, work, gds, deck, schematic, kit):
    text, signals, bias = dc_deck(deck, schematic, kit)
    (work/'bench.cir').write_text(text)
    proc = subprocess.run([binary, '-n', '-Dno_spinit', '-b', 'bench.cir'],
                          cwd=work, capture_output=True, text=True, env=single_thread_env())
    log_path = work/'ngspice.log'
    log_path.write_text(proc.stdout + proc.stderr)
    log = log_path.read_text()
    present = ['op'] if (work/'op.dat').is_file() else []
    scored = convergence(proc.returncode, log, present, required=['op'])
    if scored['verdict'] != 'PASS' or re.findall(r'(?m)^No\. of Data Rows\s*:\s*(\d+)\s*$', log) != ['1']:
        raise ValueError('IO_PEX_DC: ngspice did not complete one clean operating point')
    values, = bench.data(work, 'op', signals, 1)
    geometry = geometry_from_masks(gds, kit, schematic)
    return verify_point(values, bias, geometry), values, bias, geometry
