# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check thick-oxide operating points and a routed IO pad with both diode polarities."""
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
# Project floor for the fully driven body-tied IO coupons at half-supply Vds.
MIN_CONDUCTING_CURRENT_A = 1e-6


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


def dc_deck(deck, schematic, kit, *, conducting=False):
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
        drain = SUPPLY / 2 if conducting else rail
        expected[name] = [drain, SUPPLY - rail, rail, rail]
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
    if conducting:
        signals.extend('@' + f'm.xcoupon.{name.lower()}.m1[id]' for name in expected)
    lines = ['Thick-oxide IO extracted operating point', f'.lib "{kit/LIBRARY}" tt',
             f'.temp {TEMPERATURE}', '.options reltol=1e-7 abstol=1e-18 vntol=1e-9',
             deck.text.rstrip(), f'Vrail bench_supply 0 {SUPPLY}',
             'Btemp bench_temperature 0 v=temper']
    lines += [f'Vpin{index} {pin} 0 {voltages[pin]}' for index, pin in enumerate(schematic.pins)]
    lines += ['Xcoupon ' + ' '.join((*schematic.pins, cell)),
              '.control', 'set wr_vecnames', 'set wr_singlescale', 'set numdgt=17',
              'op', 'wrdata op.dat ' + ' '.join(signals), 'quit', '.endc', '.end', '']
    return '\n'.join(lines), signals, expected


def verify_point(values, expected, expected_geometry, *, conducting=False):
    if len(values) != 2 + len(expected) * (4 + len(bench.GEOMETRY)) or not all(map(math.isfinite, values)):
        raise ValueError('IO_PEX_DC: incomplete or nonfinite operating point')
    rounded = [Decimal(str(round(value, 12))) for value in values]
    if rounded[:2] != [Decimal(str(SUPPLY)), Decimal(TEMPERATURE)]:
        raise ValueError('IO_PEX_DC: wrong supply or temperature')
    observations = {}
    # Allow access drops of at most 5% of the applied half-supply drain bias
    # (project value). The gate draws negligible DC current.
    access_drop = Decimal(str(SUPPLY)) / 40 if conducting else 0
    offset = 2
    for name, biases in expected.items():
        local = rounded[offset:offset + 4]
        targets = [Decimal(str(value)) for value in biases]
        if any(abs(volts - target) > drop for volts, target, drop in
               zip(local, targets, (access_drop, 0, access_drop, access_drop), strict=True)):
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


def verify_conducting_point(values, expected, geometry):
    currents = values[-len(expected):]
    point = values[:-len(expected)]
    score = verify_point(point, expected, geometry, conducting=True)
    for (name, biases), current in zip(expected.items(), currents, strict=True):
        direction = 1 if biases[0] > biases[2] else -1 if biases[0] < biases[2] else 0
        if (direction == 0 or isinstance(current, bool) or not isinstance(current, (int, float))
                or not math.isfinite(current) or direction * current < MIN_CONDUCTING_CURRENT_A):
            raise ValueError(f'IO_PEX_DC: {name} conducting current violates the signed minimum for the applied bias')
        score['units'][name]['drain_current_A'] = current
    return score


def read_point(binary, work, text, signals):
    (work/'op.dat').unlink(missing_ok=True)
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
    return values


def conducting_point(binary, work, deck, schematic, kit, geometry):
    text, signals, bias = dc_deck(deck, schematic, kit, conducting=True)
    drain_pins = [schematic.pins.index(device['terminals']['D']) for device in schematic.reference['devices']]
    if len(set(drain_pins)) != len(drain_pins):
        raise ValueError('IO_PEX_DC: shared drain pin prevents individual current readback')
    # BSIM4 id uses model polarity. Current entering each drain is opposite to its drive current.
    output = 'wrdata op.dat ' + ' '.join(signals)
    signals[-len(bias):] = [f'i(vpin{pin})' for pin in drain_pins]
    values = read_point(binary, work, text.replace(output, 'wrdata op.dat ' + ' '.join(signals)), signals)
    values[-len(bias):] = [-current for current in values[-len(bias):]]
    return verify_conducting_point(values, bias, geometry)


def routed_pad(work, kit, store):
    """Extract one pad through the routed IO command and audit every device landing."""
    import json
    import os
    import sys

    from checks.common import ROOT
    from checks.io.active import reference_cards
    from checks.io.routed_prototype import audit_deck
    from checks.pex import netlist_oracle
    from generators.io import active
    from generators.klayout import routed_io

    name = 'IO_IN_IO'
    layout, source, output = (work/f'{name}{ext}' for ext in ('.gds', '.cdl', '.spice'))
    active.write_gds(active.master(name, root=kit), layout, root=kit, library=active.LIBRARY)
    source.write_text(reference_cards()[name])
    reference = routed_io.read_reference(source.read_text(), name, kit)
    command = [sys.executable, str(ROOT/'tools/zpdk45_pex.py'), '--routed-io-prototype',
               '--layout', str(layout), '--cell', name, '--netlist', str(source),
               '--output', str(output), '--section-store', str(store)]
    env = dict(os.environ, PDK_ROOT=str(kit.parent), PDK=kit.name, QT_QPA_PLATFORM='offscreen')
    result = subprocess.run(command, capture_output=True, text=True, env=env)
    log = work/'routed-pex.log'
    log.write_text(result.stdout + result.stderr)
    if result.returncode or not output.is_file():
        raise ValueError(f'IO_PEX_ROUTED: extraction failed, see {log.name}: {result.stderr.strip()}')
    deck = audit_deck(output.read_text(), name, reference.specification)
    report = json.loads(result.stderr)
    if (report['pins'] != list(reference.pins) or report['rc_corner'] != 'typ'
            or report['resistor_count'] != len(deck.resistance)
            or report['capacitor_count'] != len(deck.capacitance)
            or report['junction_capacitor_count'] != 0):
        raise ValueError('IO_PEX_ROUTED: report differs from the verified pad deck')
    devices = reference.specification['devices']
    if {d['device'] for d in devices if d['device'].startswith('dio_')} != {'dio_np', 'dio_pn'}:
        raise ValueError('IO_PEX_ROUTED: fixture needs both diode polarities')
    terminals = {d['name']: {term: netlist_oracle.resistance(deck.text, net, deck.terminals[d['name']][term])
                             for term, net in d['terminals'].items()} for d in devices}
    return dict(cell=name, devices={d['name']: d['device'] for d in devices},
                terminal_resistance_ohm=terminals, resistors=len(deck.resistance), capacitors=len(deck.capacitance))


def run(binary, work, gds, deck, schematic, kit):
    text, signals, bias = dc_deck(deck, schematic, kit)
    values = read_point(binary, work, text, signals)
    geometry = geometry_from_masks(gds, kit, schematic)
    score = verify_point(values, bias, geometry)
    conducting = work/'conducting'
    conducting.mkdir(exist_ok=True)
    score['conducting'] = conducting_point(binary, conducting, deck, schematic, kit, geometry)
    folder = work/'routed'
    folder.mkdir(exist_ok=True)
    score['routed_pad'] = routed_pad(folder, kit, work.parent/'sections')
    return score, values, bias, geometry
