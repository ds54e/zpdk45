#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Extract the routed SRAM and exercise its public synchronous port."""
from fractions import Fraction
from hashlib import sha256
from pathlib import Path
import json
import re
import sys
from threading import Lock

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


def physical(core, work):
    import klayout.db as db

    app = executable('klayout')
    gds, cdl = work/'core.gds', work/'core.cdl'
    core.write_gds(gds)
    cdl.write_text(render())
    for path in (cdl, REFERENCE):
        _check_cdl(path, core.contract)
    shape = read_layout(gds, outline_layer=OUTLINE_LAYER, contract=core.contract, inputs=core.tech)
    pins = _accesses(shape, core.contract)
    assert set(pins) == set(core.contract.terminals), 'External access differs from contract'
    report = work/'core.lyrdb'
    code = drc.run(gds, report, app)
    counts, warnings = drc.report_counts(report, load_tech())
    assert code == 0, f'Core DRC violations: {dict(counts)}'
    density = {n:v for n,v in counts.items() if n in warnings}
    reference = core.contract.data['master']
    nominal = None
    controls = {}
    for fault in (None, 'crossed_wordline', 'removed_via'):
        name = fault or 'core'
        layout = work/(name+'.gds')
        if fault:
            core.write_gds(layout, fault)
        report = work/(name+'.lvsdb')
        verdict = lvs.run_mixed(layout, REFERENCE, report, app, reference)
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
    assert len(list(top.each_device())) == len(circuit.cards), 'Extracted MOS count'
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


def reference_paths():
    paths = {}
    for row in (0, 3):
        for col in (0, 1):
            for line, device in [('BL', 'Mqaccess'), ('BLB', 'Mqbaccess')]:
                net = line+str(col)
                path = f'{net}_row{row}'
                start = f'Xcolumn{col}_Minput_{line.lower()}_G'
                paths.setdefault(net, []).append([path, start, f'Xsite{row}{col}_{device}_S'])
            net = 'WL'+str(row)
            paths.setdefault(net, []).append([f'{net}_col{col}', f'Xdecode{row}_Y',
                                              f'Xsite{row}{col}_Mqaccess_G'])
    for phase in (1, 9):
        net = f'CK{phase}'
        paths[net] = [[net, f'Xphase{phase}_Y', f'Xphase{phase+1}_A']]
    paths['SENSE'] = [
        ['sense_tail0', 'Xevaluate_Y', 'Xcolumn0_Mtail_G'],
        ['sense_reset1', 'Xevaluate_Y', 'Xcolumn1_Mreset_out_G'],
    ]
    for bit in (0, 1):
        net = 'SO'+str(bit)
        paths[net] = [[net+'_latch', f'Xcolumn{bit}_Mlatch_blb_D', f'Xreset{bit}_A']]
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

    # Cell input pins on the clock chain, private standard-cell nets and
    # opposite storage sites cover the three kinds of collapsed access.
    samples = [('CK1', 'Xphase2_A', 'Xphase2'), ('CK9', 'Xphase10_A', 'Xphase10')]
    for net in ('Xphase1_AB', 'Xphase10_AB', 'Xsample_CS_M', 'Q00', 'QB31'):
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


def control_errors(controls):
    if set(controls) != {'crossed_wordline', 'removed_via', 'junction_source_area',
                        'junction_access_drain', 'ignored_cs'}:
        return ['Incomplete deliberate fault coverage']
    return []


def traces_with_digests(work, contract, aliases):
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
        corners, controls, errors = bench.traces(work, contract, aliases)
    finally:
        bench.write_json = writer
    return corners, controls, errors, {name: digests[name] for name in names if name in digests}


def run(work):
    import klayout.db as db

    version = timed_run([executable('ngspice'), '--version'], work/'ngspice-version.log', mode='version',
                        capture_output=True, text=True, check=True, timeout=VERSION_HANG_GUARD_S).stdout
    core = Core()
    circuit = loads.Circuit(core)
    database, density, controls = physical(core, work)
    paths = reference_paths()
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
    write_json(work/'qualification.json', qualification)
    loaded, aliases = circuit.loaded(networks)
    (work/'loaded.spice').write_text(loaded)
    device_cdl = loaded_devices((work/'loaded.spice').read_text(), circuit)
    junctions = check_junctions(database, circuit, device_cdl)
    controls.update(junction_controls(database, circuit, device_cdl))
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
    corners, trace_controls, errors, digests = traces_with_digests(work, core.contract, aliases)
    controls.update(trace_controls)
    errors.extend(control_errors(controls))
    counts = dict(mos=len(circuit.cards), junction_nets=len(junctions), drc_violations=0,
                  density_warnings=sum(density.values()), negative_controls=len(controls),
                  corner_traces=len(corners))
    measurements = dict(contract_sha256=core.contract.sha256, density=density, controls=controls,
                        route_comparison=qualification, lumped_wire_checks=local, corner_traces=corners)
    versions = dict(klayout=db.__version__, ngspice=re.search(r'ngspice-([\d.]+)', version)[1])
    if errors:
        raise CheckFailure(errors, counts, versions, measurements=measurements)
    measurements['export_sha256'] = digests
    return dict(counts=counts, measurements=measurements, tool_versions=versions)


if __name__ == '__main__':
    sys.exit(main('sram/core', run))
