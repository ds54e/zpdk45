#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Extract the routed SRAM and exercise its public synchronous port."""
from collections import Counter, defaultdict
from copy import copy
from fractions import Fraction
from functools import partial
from hashlib import sha256
from pathlib import Path
import json
import re
import sys
from threading import Lock
import time

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from env.python_requirement import require_python
require_python()

from checks.cells.junction_geometry import written_totals
from checks.common import CheckFailure, ROOT, main, write_json
from checks.mixed.execution import timed_command, timed_run
from checks.pex.netlist_oracle import shorted
from checks.sram.abstract.check import _check_cdl
from checks.sram.core import bench
from generators.digital.stdcells.junction import decimal
from generators.klayout.generate import load_tech
from generators.klayout.manifest import executable
from generators.sram.core import loads
from generators.sram.core.layout import Core, OUTLINE_LAYER
from generators.sram.core.schematic import render
from generators.sram.lef import read_layout, _accesses
from tools import zpdk45_drc as drc, zpdk45_lvs as lvs

REFERENCE = Path(__file__).with_name('reference.cdl')
TWO_PORT_TOLERANCE = .01  # project value: allow the finite grid-square ports of the multiport solver.
MOMENT_TOLERANCE = .05  # project value: bound the effect of the nominal capacitance partition.
STRIP_CAP_TOLERANCE = .15  # project value: use the existing PEX band for total wire capacitance.
# Nominal extraction took 3.426 s under concurrent load.
EXTRACTION_HANG_GUARD_S = 60
VERSION_HANG_GUARD_S = 60
JUNCTION_AREA_STEP_M2 = Fraction(1, 10**18)  # project value: perturb AS by one square nanometre.


def physical(core, work, reference=REFERENCE, *, faults_from_disk=False):
    import klayout.db as db

    app = executable('klayout')
    gds, cdl = work/'core.gds', work/'core.cdl'
    core.write_gds(gds)
    cdl.write_text(render(core.contract))
    for path in (cdl, reference):
        _check_cdl(path, core.contract)
    shape = read_layout(gds, outline_layer=OUTLINE_LAYER, contract=core.contract, inputs=core.tech)
    pins = _accesses(shape, core.contract)
    assert set(pins) == set(core.contract.terminals), 'External access differs from contract'
    report = work/'core.lyrdb'
    code = drc.run(gds, report, app)
    counts, warnings = drc.report_counts(report, load_tech())
    assert code == 0, f'Core DRC violations: {dict(counts)}'
    density = {n:v for n,v in counts.items() if n in warnings}
    master = core.contract.data['master']
    nominal = None
    controls = {}
    for fault in (None, 'crossed_wordline', 'removed_via'):
        name = fault or 'core'
        layout = work/(name+'.gds')
        if fault:
            if faults_from_disk:
                copy = db.Layout()
                copy.read(str(gds))
                core.apply_fault(copy, fault)
                copy.write(str(layout))
            else:
                core.write_gds(layout, fault)
        report = work/(name+'.lvsdb')
        verdict = lvs.run_mixed(layout, reference, report, app, master)
        database = db.LayoutVsSchematic()
        database.read(str(report))
        circuit = database.netlist().top_circuit()
        if fault is None:
            assert verdict == 0, 'Routed core differs from independent transistor intent'
            nominal = database
            continue
        assert verdict == 1, f'{fault}: expected LVS mismatch'
        if fault == 'crossed_wordline':
            assert any(set(n.name.split(',')) == {'WL0','WL1'} for n in circuit.each_net()), (
                'Missing WL0/WL1 bridge in extracted layout')
        else:
            _, layer, xy = core.contacts['Xsample_CS','D']
            landing = database.probe_net(database.layer_by_name(layer), db.Point(*xy))
            cs = circuit.net_by_name('CS')
            assert landing and cs and landing.cluster_id != cs.cluster_id, 'Missing open on CS'
        controls[fault] = 'LVS'
    return nominal, density, controls


def loaded_devices(text, circuit):
    """Short the written wire resistors and recover the guarded MOS cards."""
    bare = shorted(text, circuit.points)
    cards = []
    for line in bare.splitlines():
        words = line.split()
        if not words or not words[0].startswith('X'):
            continue
        assert words[5] in ('nfet_core_x', 'pfet_core_x'), 'Unguarded MOS in loaded netlist'
        words[0] = 'M'+words[0][1:]
        words[5] = words[5][:-2]
        cards.append(' '.join(words))
    cdl = '\n'.join(cards)
    assert cdl == circuit.junction_cdl(), 'Loaded MOS topology, body or parameters differ'
    return cdl


def check_junctions(database, circuit, device_cdl):
    """Compare loaded-device AD/AS/PD/PS to merged, tap-free native diffusion."""
    import klayout.db as db

    top = database.netlist().top_circuit()
    material = database.layer_by_name('sd_active')
    taps = database.layer_by_name('ptap') | database.layer_by_name('ntap')
    wells = {kind:database.layer_by_name(well) for kind, well in [('n','pwell'),('p','nwell')]}
    expected = written_totals(device_cdl)
    measured = {}
    seen = set()
    for net, points in circuit.points.items():
        layer, x, y = points[net]
        native = database.probe_net(database.layer_by_name(layer), db.Point(x,y))
        assert native and native.cluster_id not in seen, f'{net}: missing or aliased layout net'
        seen.add(native.cluster_id)
        diff = database.shapes_of_net(native, material) - taps
        row = {}
        for kind, well in wells.items():
            region = (diff & well).merged()
            area, perimeter = region.area(), region.perimeter()
            drawn = expected.pop((net, kind), dict(area=0, isolation=0, gate=0))
            assert (area, perimeter) == (drawn['area'], drawn['isolation']+drawn['gate']), (
                f'{net} {kind}: extracted junction area/perimeter {area}/{perimeter} vs written '
                f'{drawn["area"]}/{drawn["isolation"]+drawn["gate"]} in DBU²/DBU')
            row[kind] = [area, perimeter]
        measured[net] = row
    assert not expected, f'Missing junction nets: {list(expected)}'
    assert seen == {n.cluster_id for n in top.each_net()}, 'Unassigned extracted net'
    # The native report records parallel devices together with their multiplicity.
    assert sum(device.parameter('M') for device in top.each_device()) == len(circuit.cards), (
        'Extracted MOS count including parallel devices')
    return measured


def junction_controls(database, circuit, device_cdl):
    """Verify that the per-net geometry comparison refuses both written faults."""
    lines = device_cdl.splitlines()
    index, = (i for i, line in enumerate(lines) if line.split()[0] == 'MXsite00_Mqaccess')
    card = lines[index].split()
    assert card[1] == 'Q00' and card[3] == 'BL0', 'Unexpected access device for junction controls'
    source_area = card.copy()
    as_index, = (i for i, word in enumerate(card) if word.startswith('AS='))
    source_area[as_index] = 'AS='+decimal(Fraction(card[as_index][3:])+JUNCTION_AREA_STEP_M2)
    drain_net = card.copy()
    drain_net[1] = 'Q01'

    detected = {}
    for fault, changed, nets in [('junction_source_area', source_area, ('BL0',)),
                                 ('junction_access_drain', drain_net, ('Q00', 'Q01'))]:
        lines[index] = ' '.join(changed)
        try:
            check_junctions(database, circuit, '\n'.join(lines))
        except AssertionError as exc:
            prefixes = tuple(f'{net} n: extracted junction area/perimeter' for net in nets)
            assert str(exc).startswith(prefixes), (
                f'{fault}: unexpected junction refusal: {exc}')
            detected[fault] = str(exc)
        else:
            raise AssertionError(f'{fault}: expected a junction mismatch')
    return detected


def device_binding_controls(database, circuit):
    """Require native topology to reject a gate or body on the wrong net."""
    index, = (i for i, card in enumerate(circuit.cards) if card[0] == 'Xsite00_Mqaccess')
    name, nets, ports, model, params = circuit.cards[index]
    changed = copy(circuit)
    changed.cards = circuit.cards.copy()
    detected = {}
    for fault, terminal, original, wrong in (
            ('swapped_gate', 1, 'WL0', 'WL1'), ('swapped_body', 3, 'VSS', 'VDD')):
        assert nets[terminal] == original, f'{name}: expected {original} for {fault}'
        bound = nets.copy()
        bound[terminal] = wrong
        changed.cards[index] = (name, bound, ports, model, params)
        try:
            check_device_bindings(database, changed)
        except AssertionError as exc:
            assert str(exc).startswith('MOS terminal bindings differ:'), (
                f'{fault}: unexpected terminal refusal: {exc}')
            detected[fault] = str(exc)
        else:
            raise AssertionError(f'{fault}: expected a MOS terminal mismatch')
    return detected


def reference_paths(words=4, bits=2):
    paths = {}
    for row in (0, words-1):
        for col in range(bits):
            for line, device in [('BL', 'Mqaccess'), ('BLB', 'Mqbaccess')]:
                net = line+str(col)
                path = f'{net}_row{row}'
                start = f'Xcolumn{col}_Minput_{line.lower()}_G'
                paths.setdefault(net, []).append([path, start, f'Xsite{row}{col}_{device}_S'])
            net = 'WL'+str(row)
            paths.setdefault(net, []).append([f'{net}_col{col}', f'Xdecode{row}_Y',
                                              f'Xsite{row}{col}_Mqaccess_G'])
    paths['CK1'] = [['CK1', 'Xphase1_Y', 'Xphase2_A']]
    if words == 8:
        paths['READ_DELAY1'] = [['READ_DELAY1', 'Xsense_delay1_Y', 'Xsense_delay2_A']]
    else:
        paths['CK9'] = [['CK9', 'Xphase9_Y', 'Xphase10_A']]
    paths['SENSE'] = [
        ['sense_tail0', 'Xevaluate_Y', 'Xcolumn0_Mtail_G'],
        ['sense_reset1', 'Xevaluate_Y', 'Xcolumn1_Mreset_out_G'],
    ]
    for bit in range(bits):
        net = 'SO'+str(bit)
        paths[net] = [[net+'_latch', f'Xcolumn{bit}_Mlatch_blb_D', f'Xreset{bit}_A']]
    if words == 8:
        paths.update({
            'A2_Q': [['upper_address', 'Xsample_A2_Q', 'Xqualify_ACCESS_HI_B']],
            'ACCESS_HI': [['far_decode', 'Xbank_ACCESS_HI_Y', 'Xdecode7_A']],
            'CLK': [['clock_to_last_data_sampler', 'CLK', f'Xsample_D{bits-1}_CLK']],
            f'D{bits-1}_Q': [['write_data', f'Xsample_D{bits-1}_Q', f'Xwrite_one{bits-1}_B']],
            f'DOUT[{bits-1}]': [['read_data', f'Xoutput{bits-1}_Y', f'DOUT[{bits-1}]']],
        })
    return paths


def extract_loads(work, name, request):
    script = work/'extract.py'
    script.write_text("""import json
from pathlib import Path
import sys
sys.dont_write_bytecode = True
sys.path.insert(0, project_root)
from generators.sram.core.loads import native_loads
job = json.loads(Path(request_path).read_text())
Path(output_path).write_text(json.dumps(native_loads(job, lvs_path)))
""")
    job = work/(name+'-request.json')
    output = work/(name+'-rc.json')
    write_json(job, request)
    output.unlink(missing_ok=True)
    timed_command([executable('klayout'), '-b', '-r', script, '-rd', f'project_root={ROOT}',
                   '-rd', f'request_path={job}', '-rd', f'lvs_path={work/"core.lvsdb"}',
                   '-rd', f'output_path={output}'],
                  work/(name+'-extract.log'), mode='rc-extraction', cwd=work, timeout=EXTRACTION_HANG_GUARD_S)
    return json.loads(output.read_text())


def moments(network, start, end):
    """Solve Gv=i. Reciprocity gives the grounded-source first moment R*c."""
    import numpy as np
    from scipy.sparse import coo_matrix
    from scipy.sparse.linalg import spsolve

    source, target = (network['ports'][k] for k in (start,end))
    nodes = sorted({v for a,b,_ in network['edges'] for v in (a,b)} - {source})
    idx = {v:i for i,v in enumerate(nodes)}
    rows, cols, values = [], [], []
    for a,b,r in network['edges']:
        for i,j in ((a,b),(b,a)):
            if i != source:
                rows.append(idx[i])
                cols.append(idx[i])
                values.append(1/r)
                if j != source:
                    rows.append(idx[i])
                    cols.append(idx[j])
                    values.append(-1/r)
    matrix = coo_matrix((values, (rows, cols)), shape=(len(idx),len(idx))).tocsc()
    current = np.zeros(len(idx))
    current[idx[target]] = 1
    voltage = spsolve(matrix, current)
    moment_ps = sum(voltage[idx[k]]*ff*.001 for k,ff in network['caps_ff'] if k != source)
    return float(voltage[idx[target]]), float(moment_ps)


def drawn_active(work, core):
    import klayout.db as db

    layout = db.Layout()
    layout.read(str(work/'core.gds'))
    return db.Region(layout.top_cell().begin_shapes_rec(
        layout.layer(core.tech.layers['active']['gds_layer'], 0))).merged()


def lumped_reference(database, core, circuit, active):
    """Find actual channel probes beyond the M1 access point used by the model."""
    import klayout.db as db

    # Delay-chain input pins, private standard-cell nets and opposite
    # storage sites cover the three kinds of collapsed access.
    delay_net, delay_cell, private_net = 'CK9', 'Xphase10', 'Xphase10_AB'
    if core.contract.data['words'] == 8:
        delay_net, delay_cell, private_net = 'CK7', 'Xphase8', 'Xsense_delay2_AB'
    samples = [('CK1', 'Xphase2_A', 'Xphase2'), (delay_net, delay_cell+'_A', delay_cell)]
    far = f'QB{core.contract.data["words"]-1}{core.contract.data["bits_per_word"]-1}'
    for net in ('Xphase1_AB', private_net, 'Xsample_CS_M', 'Q00', far):
        samples.append((net, net, None))
    probes, paths = {}, {}
    for net, start, receiver in samples:
        probes[net] = dict(circuit.points[net])
        layer, x, y = probes[net][start]
        physical = database.probe_net(database.layer_by_name(layer), db.Point(x,y))
        channels = database.shapes_of_net(physical, database.layer_by_name('conducting_poly')) & active
        if receiver:
            cell, left, bottom, _ = core.logic[receiver]
            channels &= db.Region(db.Box(left, bottom, left+cell.width, bottom+cell.height))
        centres = sorted((poly.bbox().center() for poly in channels.each()),
                         key=lambda pt: (abs(pt.x-x)+abs(pt.y-y), pt.x, pt.y))
        assert len(centres) >= 2, 'Missing near or far MOS channel on '+net
        paths[net] = []
        for end, pt in [('near_gate', centres[0]), ('far_gate', centres[-1])]:
            probes[net][end] = ('poly', pt.x, pt.y)
            paths[net].append((net+'_'+end, start, end))
    return probes, paths


def qualify_lumped(networks, paths):
    results = {}
    for net, cases in paths.items():
        for path, start, end in cases:
            ohms, delay = moments(networks[net], start, end)
            native = networks[net]['two_port'][path]
            assert native > 0 and abs(ohms-native) <= TWO_PORT_TOLERANCE*native, path+' local resistance'
            assert 0 < delay < bench.TRANSIENT_STEP_PS, f'{path}: omitted wire delay {delay:.4g} ps'
            results[path] = dict(ohm=ohms, two_port_ohm=native, wire_moment_ps=delay)
    return results


def reference_capacitances(database, core, paths, active):
    """Independent strip integration of the quiet-plane wire model used by the column.

    The numerical provider solves the actual cross-section widths. Count only
    physical edges long enough to support that cross section, as in the PEX
    writer. This does not use the nominal tile capacitances or their ports.
    """
    from generators.pex.capacitance import Shape, edges, tiles, _crossings
    from generators.pex.coefficients import Coefficients

    provider = Coefficients()
    dbu = float(core.tech.dbu_nm)
    totals = {}
    for net in paths:
        physical = database.netlist().top_circuit().net_by_name(net)
        total = 0.
        for layer, below in (('poly','substrate'),('metal1','poly'),('metal2','metal1'),
                             ('metal3','metal2'),('metal4','metal3')):
            native = database.layer_by_name('conducting_poly' if layer == 'poly' else layer)
            region = database.shapes_of_net(physical, native).merged()
            if region.is_empty():
                continue
            env = provider.environment(layer, below)[2]
            field = region-active if layer == 'poly' else region
            total += field.area()*dbu**2*env.plates(1.)[0]*1e6
            pieces = []
            for polygon in region.decompose_trapezoids_to_region().each():
                b = polygon.bbox()
                pieces.append(Shape(net, layer, (b.left,b.bottom,b.right,b.top)))
            pieces = tiles(pieces)
            for edge in edges(pieces):
                axis = edge.axis
                stops = sorted({edge.low,edge.high} | {v for s in pieces
                               for v in (s.rect[axis],s.rect[axis+2]) if edge.low<v<edge.high})
                for lo,hi in zip(stops,stops[1:]):
                    cross = _crossings(pieces, axis, (lo+hi)/2)
                    a,b = next((a,b) for a,b,_ in cross
                               if (b if edge.normal>0 else a)==edge.coordinate)
                    if b-a <= edge.high-edge.low:
                        fringe = provider.isolated(layer,(b-a)*dbu,below)['edge'][0]
                        total += .5*fringe*(hi-lo)*dbu*1e6
        totals[net] = total
    return totals


def qualify(networks, refined, paths):
    results = {}
    for net, cases in paths.items():
        for path, start, end in cases:
            ohms, delay = moments(networks[net], start, end)
            native = refined[net]['two_port'][path]
            _, fine = moments(refined[net], start, end)
            assert abs(ohms-native) <= TWO_PORT_TOLERANCE*native and native > 0, (
                f'{path}: multiport {ohms:.5g} vs two-port {native:.5g} ohm')
            assert fine > 0 and abs(delay-fine) <= MOMENT_TOLERANCE*fine, (
                f'{path}: wire moment {delay:.5g} vs refined {fine:.5g} ps')
            results[path] = dict(ohm=ohms, two_port_ohm=native, moment_ps=delay, refined_ps=fine)
    return results


def qualify_capacitances(networks, reference_ff):
    results = {}
    for net, value in reference_ff.items():
        ff = sum(c for _, c in networks[net]['caps_ff'])
        assert value > 0 and abs(ff-value) <= STRIP_CAP_TOLERANCE*value, (
            f'{net}: nominal {ff:.5g} vs strip-integrated {value:.5g} fF')
        results[net] = dict(net_cap_ff=ff, strip_reference_ff=value)
    return results


def control_errors(controls, *, routed=False):
    expected = {'crossed_wordline', 'removed_via', 'junction_source_area',
                'junction_access_drain', 'ignored_cs', 'swapped_gate', 'swapped_body'}
    if routed:
        expected.update(('perturbed_bl_load', 'disconnected_wl_tap'))
    if set(controls) != expected:
        return ['Incomplete deliberate fault coverage']
    return []


def bl_load_control(networks, reference_ff):
    network = networks['BL0']
    altered = dict(network, caps_ff=[(node, 2*ff) for node, ff in network['caps_ff']])
    try:
        qualify_capacitances({'BL0': altered}, {'BL0': reference_ff['BL0']})
    except AssertionError as exc:
        assert str(exc).startswith('BL0: nominal '), str(exc)
        return str(exc)
    raise AssertionError('Perturbed BL0 load escaped independent strip capacitance')


def check_rc_connectivity(net, points, network):
    """Require a complete connected resistor graph from the physical net's root."""
    ports = network['ports']
    assert ports.keys() == points.keys(), f'{net}: missing or extra RC port'
    links = defaultdict(list)
    for left, right, _ in network['edges']:
        links[left].append(right)
        links[right].append(left)
    pending = [ports[net]]
    reached = set(pending)
    while pending:
        for node in links.get(pending.pop(), ()):
            if node not in reached:
                reached.add(node)
                pending.append(node)
    for name, node in ports.items():
        assert node in reached, f'{net}: disconnected RC port {name}'
    assert links.keys() <= reached, f'{net}: disconnected resistors'
    assert all(node in reached for node, _ in network['caps_ff']), f'{net}: disconnected capacitance'


def wl_tap_control(points, network, row, bit):
    net = f'WL{row}'
    tap = f'Xsite{row}{bit}_Mqbaccess_G'
    ports = dict(network['ports'])
    assert tap in ports, f'{net}: missing access tap for control'
    ports[tap] = max(max(ports.values()), *(max(a, b) for a, b, _ in network['edges'])) + 1
    try:
        check_rc_connectivity(net, points, dict(network, ports=ports))
    except AssertionError as exc:
        assert str(exc) == f'{net}: disconnected RC port {tap}', str(exc)
        return str(exc)
    raise AssertionError('Disconnected WL tap escaped RC connectivity')


def check_device_bindings(database, circuit):
    """Compare the flattened guarded-device terminals to native LVS topology."""
    import klayout.db as db

    bindings = {}
    for net, points in circuit.points.items():
        layer, x, y = points[net]
        probe = database.probe_net(database.layer_by_name(layer), db.Point(x, y))
        assert probe and probe.cluster_id not in bindings, f'{net}: ambiguous physical binding'
        bindings[probe.cluster_id] = net

    def signature(model, gate, body, source, drain):
        return model, gate, body, tuple(sorted((source, drain)))

    native = Counter()
    top = database.netlist().top_circuit()
    for device in top.each_device():
        kind = device.device_class()
        terminals = {t.name: bindings[device.net_for_terminal(t.id()).cluster_id]
                     for t in kind.terminal_definitions()}
        native[signature(kind.name, *(terminals[k] for k in 'GBSD'))] += device.parameter('M')
    written = Counter(signature(model, gate, body, source, drain)
                      for _, (drain, gate, source, body), _, model, _ in circuit.cards)
    assert native == written, f'MOS terminal bindings differ: native {native-written}, written {written-native}'


def traces_with_digests(work, contract, aliases, *, extended=False):
    """Bind the passing result to the exact bytes published by the bench."""
    names = ('stimulus.json', *(f'{corner}-trace.json' for corner in bench.CORNERS_VT))
    digests = {}
    lock = Lock()

    def write_export(path, data):
        if path.name not in names:
            return write_json(path, data)
        raw = (json.dumps(data, indent=2, allow_nan=False) + '\n').encode('utf-8')
        path.write_bytes(raw)
        digest = sha256(raw).hexdigest()
        with lock:
            digests[path.name] = digest

    # Only the writer changes while the standalone core check runs its bench.
    writer = bench.write_json
    try:
        bench.write_json = write_export
        options = {'extended': True} if extended else {}
        corners, controls, errors = bench.traces(work, contract, aliases, **options)
    finally:
        bench.write_json = writer
    return corners, controls, errors, {name: digests[name] for name in names if name in digests}


def electrical_work(master, check='core'):
    return 'sram/electrical/' + master.removeprefix('ZPDK45_SRAM_').lower() + '/' + check


def extraction_inputs():
    from generators.pex.coefficients import identities

    files = ('tech/layers.json', 'tech/rules.json', 'tech/stack.json',
             'devices/nfet_core.json', 'devices/pfet_core.json', 'env/tools.lock.json',
             'models/lib/zpdk45_mc.lib', 'models/lib/zpdk45_corner.lib',
             'examples/sram/bit/bench.py', 'examples/sram/column/bench.py')
    return dict(files={name: sha256((ROOT/name).read_bytes()).hexdigest() for name in files},
                wire=identities(),
                tools={name: sha256(Path(executable(name)).read_bytes()).hexdigest()
                       for name in ('klayout', 'ngspice')})


def run(work, *, master=None):
    import klayout.db as db

    version = timed_run([executable('ngspice'), '--version'], work/'ngspice-version.log', mode='version',
                        capture_output=True, text=True, check=True, timeout=VERSION_HANG_GUARD_S).stdout
    if master is None:
        core = Core()
        reference = REFERENCE
        paths = reference_paths()
    else:
        from checks.sram.core.reference import reference_cdl
        from generators.sram.contract import resolve_member

        contract = resolve_member(master)
        core = Core(contract)
        reference = work/'reference.cdl'
        reference.write_text(reference_cdl(master))
        paths = reference_paths(contract.data['words'], contract.data['bits_per_word'])
    circuit = loads.Circuit(core)
    database, density, controls = physical(core, work) if master is None else physical(core, work, reference)
    request = dict(points=circuit.points, coefficients=loads.cap_coefficients(core),
                   active_layer=[core.tech.layers['active']['gds_layer'], 0],
                   gds=str(work/'core.gds'), pitch=core.array.site.height//4)
    networks = extract_loads(work, 'nominal', request)
    active = drawn_active(work, core)
    local_probes, local_paths = lumped_reference(database, core, circuit, active)
    probes = {k:circuit.points[k] for k in paths}
    probes.update(local_probes)
    comparisons = {n:paths.get(n, []) + local_paths.get(n, []) for n in probes}
    refined = extract_loads(work, 'fine', dict(request, compare=comparisons,
                            pitch=request['pitch']//4, points=probes))
    qualification = qualify(networks, refined, paths)
    local = qualify_lumped(refined, local_paths)
    reference_ff = reference_capacitances(database, core, paths, active)
    for net, capacitance in qualify_capacitances(networks, reference_ff).items():
        for path, _, _ in paths[net]:
            qualification[path].update(capacitance)
    for net, network in networks.items():
        check_rc_connectivity(net, circuit.points[net], network)
    if master is not None:
        controls['perturbed_bl_load'] = bl_load_control(networks, reference_ff)
        far, bit = core.contract.data['words']-1, core.contract.data['bits_per_word']-1
        wl = f'WL{far}'
        controls['disconnected_wl_tap'] = wl_tap_control(circuit.points[wl], networks[wl], far, bit)
    write_json(work/'qualification.json', qualification)
    loaded, aliases = circuit.loaded(networks)
    (work/'loaded.spice').write_text(loaded)
    device_cdl = loaded_devices((work/'loaded.spice').read_text(), circuit)
    junctions = check_junctions(database, circuit, device_cdl)
    check_device_bindings(database, circuit)
    controls.update(junction_controls(database, circuit, device_cdl))
    controls.update(device_binding_controls(database, circuit))
    write_json(work/'junctions.json', junctions)
    write_json(work/'port-nodes.json', aliases)
    write_json(work/'loads.json', dict(contract_sha256=core.contract.sha256,
               files={name:sha256((work/name).read_bytes()).hexdigest()
                      for name in ('core.gds','core.cdl','loaded.spice','port-nodes.json')},
               distributed=('SquareCounting poly, poly contacts, metal and via resistance; '
                            'distributed quiet-plane wire capacitance'),
               lumped=('Standard-cell MOS terminals at cell pins; internal nets and site Q/QB wire capacitance '
                       'at their logical node'),
               ideal='Supply rails and well ties; active and diffusion contact resistance omitted',
               capacitance_ff={n:sum(v for _,v in data['caps_ff']) for n,data in networks.items()},
               qualification=qualification, lumped_wire_checks=local))
    identities = None
    if master is not None:
        artifacts = ('core.gds', 'core.cdl', 'core.lvsdb', 'reference.cdl', 'loaded.spice',
                     'port-nodes.json', 'nominal-rc.json', 'fine-rc.json', 'nominal-request.json',
                     'fine-request.json', 'loads.json', 'junctions.json', 'qualification.json')
        identities = dict(contract=core.contract.sha256, master=master, inputs=extraction_inputs(),
                          artifacts={name: sha256((work/name).read_bytes()).hexdigest()
                                     for name in artifacts})
        write_json(work/'extraction.json', identities)
    corners, trace_controls, errors, digests = traces_with_digests(
        work, core.contract, aliases, extended=master is not None)
    controls.update(trace_controls)
    errors.extend(control_errors(controls, routed=master is not None))
    counts = dict(mos=len(circuit.cards), junction_nets=len(junctions), drc_violations=0,
                  density_warnings=sum(density.values()), negative_controls=len(controls),
                  corner_traces=len(corners))
    measurements = dict(contract_sha256=core.contract.sha256, density=density, controls=controls,
                        route_comparison=qualification, lumped_wire_checks=local, corner_traces=corners)
    if core.contract.data['words'] == 8:
        measurements['slow_clock_traces'] = json.loads((work/'slow-clock-summary.json').read_bytes())
    if identities is not None:
        measurements['extraction_sha256'] = sha256((work/'extraction.json').read_bytes()).hexdigest()
        measurements['transient_solver'] = 'KLU'
    if master is not None or not errors:
        measurements['export_sha256'] = digests
    simulator_failures = work/'simulator-failures.json'
    if master is not None or (simulator_failures.exists() and errors):
        failures = json.loads(simulator_failures.read_bytes())
        if master is not None or failures:
            measurements['simulator_failures'] = failures
    versions = dict(klayout=db.__version__, ngspice=re.search(r'ngspice-([\d.]+)', version)[1])
    if errors:
        raise CheckFailure(errors, counts, versions, measurements=measurements)
    return dict(counts=counts, measurements=measurements, tool_versions=versions)


def cli():
    import argparse

    from checks.sram.core.family import check_family, check_member, member_work
    from generators.sram.contract import member_names

    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument('--out', type=Path, required=True, help='Write the check result as JSON')
    stage = parser.add_mutually_exclusive_group()
    stage.add_argument('--physical-master', choices=member_names(), help='Check one routed master')
    stage.add_argument('--physical-family', action='store_true', help='Combine the checked deeper masters')
    stage.add_argument('--master', choices=member_names(), help='Qualify one loaded master and export traces')
    options = parser.parse_args()
    sys.argv[1:] = ['--out', str(options.out)]
    if options.physical_master:
        master = options.physical_master
        return main(member_work(master), partial(check_member, master=master))
    if options.physical_family:
        return main('sram/core-physical/family', check_family)
    if options.master:
        from checks.common import BUILD
        from checks.sram.functional.check import CORE_RECEIPT, record_core_export
        from generators.sram.contract import resolve_member

        name = electrical_work(options.master)
        start = time.time_ns()
        work = BUILD/name
        (work/CORE_RECEIPT).unlink(missing_ok=True)
        (work/'extraction.json').unlink(missing_ok=True)
        result = main(name, partial(run, master=options.master))
        if (work/'extraction.json').exists():
            summary = json.loads(options.out.read_bytes()).get('measurements', {})
            if summary.get('corner_traces'):
                record_core_export(work, options.out, work/CORE_RECEIPT, start,
                                   contract=resolve_member(options.master), check_name=name)
        return result
    return main('sram/core', run)


if __name__ == '__main__':
    sys.exit(cli())
