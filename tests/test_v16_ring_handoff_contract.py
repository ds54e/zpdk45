# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Positive and isolated negative controls for the ring evidence boundary."""

from collections import defaultdict
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import sys
from time import perf_counter
import unittest

# Isolated discovery without an explicit top-level directory only adds tests/.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from checks.top.v16_ring_handoff_contract import HandoffVerdict, verify


def digest(value):
    # Compute receipts independently of the verifier.
    return sha256(json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode()).hexdigest()


def reseal_receipt(report):
    report.pop('sha256', None)
    report['sha256'] = digest(report)


def seal(bundle, *, pin_expected=True):
    kit, plan, die, cdl = (bundle[key] for key in ('kit', 'plan', 'die', 'cdl'))
    common = dict(manifest=kit['manifest_sha256'], kit=digest(kit), tool_lock=kit['tool_lock'],
                  plan=digest(plan), bond_map=digest(plan['bonds']))
    physical = common | dict(die=digest(die), gds=die['gds_sha256'], cdl=digest(cdl), cdl_source=cdl['source_sha256'])
    for key in ('routed_rc', 'pad_rc', 'drc', 'lvs'):
        bundle[key]['inputs'] = dict(common if key == 'routed_rc' else physical)
        reseal_receipt(bundle[key])
    electrical = physical | dict(
        routed_rc=bundle['routed_rc']['sha256'], pad_rc=bundle['pad_rc']['sha256'],
        spef=bundle['routed_rc']['data']['export_sha256'], pad_export=bundle['pad_rc']['data']['export_sha256'],
        liberty=digest({name: row['views']['liberty'] for name, row in kit['masters'].items()}),
        models=digest(kit['models']),
    )
    for key in ('sta', 'bench'):
        bundle[key]['inputs'] = dict(electrical)
        reseal_receipt(bundle[key])
    if pin_expected:
        bundle['expected'] = {k: physical[k] for k in ('manifest', 'kit', 'tool_lock', 'plan', 'cdl')}
        bundle['expected'].update({key: bundle[key]['sha256'] for key in ('routed_rc', 'pad_rc', 'lvs')})
    bundle['handoff']['bindings'] = electrical | {key: bundle[key]['sha256'] for key in ('drc', 'lvs', 'sta', 'bench')}


def segment(a, b):
    return {'layer': 'metal1', 'from': list(a), 'to': list(b), 'width_dbu': 3}


def route(a, b, *, longer=False):
    x, y = a
    u, v = b
    if longer:
        points = [a, [x, max(y, v) + 4], [u, max(y, v) + 4], b]
    else:
        points = [a, [u, y], b]
    return [segment(start, end) for start, end in zip(points, points[1:]) if start != end]


def passing_bundle():
    files, masters = [], {}

    def installed(path):
        row = dict(path=path, sha256=digest(path + ' artifact'))
        files.append(row)
        return dict(row)

    def master(name, kind, pins, arcs=None, clamps=None):
        views = {v: installed(f'libs.ref/{v}/{name}.{v}') for v in ('gds', 'lef', 'cdl', 'liberty', 'xschem')}
        ports = [dict(name=p, bank=b, role=r, cap_ff=3 if r in ('input', 'enable') else 0) for p, b, r in pins]
        masters[name] = dict(kind=kind, views=views, arcs=arcs or {}, clamps=clamps or {}, pins=ports)

    def rails(bank):
        return [('P', bank, 'power'), ('G', bank, 'ground')]

    def arc(from_pin, to_pin, when='always'):
        return {'from': from_pin, 'to': to_pin, 'when': when}

    master('BUF', 'logic', [('A', 'core', 'input'), ('Y', 'core', 'output'), *rails('core')],
           {'buffer': arc('A', 'Y')})
    master('UP', 'up', [('A', 'core', 'input'), ('Y', 'io', 'output'), *rails('core'),
                        ('PI', 'io', 'power'), ('GI', 'io', 'ground')], {'translate': arc('A', 'Y')})
    master('DOWN', 'down', [('A', 'io', 'input'), ('Y', 'core', 'output'), *rails('core'),
                            ('PI', 'io', 'power'), ('GI', 'io', 'ground')], {'translate': arc('A', 'Y')})
    master('HIGHPAD', 'pad', [('A', 'io', 'input'), ('OE', 'io', 'enable'), ('Y', 'io', 'output'),
                             ('PAD', 'io', 'plate'), *rails('io')],
           {'drive': arc('A', 'PAD', 'OE'), 'enable': arc('OE', 'PAD'), 'receive': arc('PAD', 'Y')},
           {'PAD': ['P', 'G']})
    master('LOWPAD', 'pad', [('A', 'core', 'input'), ('PAD', 'core', 'plate'), *rails('core')],
           {'drive': arc('A', 'PAD')}, {'PAD': ['P', 'G']})
    master('BREAK', 'breaker', [*rails('core'), ('PI', 'io', 'power'), ('GI', 'io', 'ground')])
    for bank, suffix in (('core', 'C'), ('io', 'I')):
        for pin, domain, role in rails(bank):
            master(f'FEED_{suffix}_{pin}', 'feed', [(pin, domain, role)])
        master(f'FILL_{suffix}', 'filler', rails(bank))
        master(f'CORNER_{suffix}', 'corner', rails(bank))
    kit = dict(release='1.6', manifest_sha256=digest('installed manifest'), tool_lock=digest('pinned tools'),
               files=files, masters=masters, models={'tt': installed('models/tt.lib')},
               liberty_corner='tt', corner_map={'typ': ['tt']})

    ring = [
        ('corner_n', 'CORNER_C', 'N', 0, 280, [0]), ('core_p', 'FEED_C_P', 'N', 60, 280, [1]),
        ('low_pad', 'LOWPAD', 'N', 120, 280, [2]), ('core_g', 'FEED_C_G', 'N', 240, 280, [3]),
        ('corner_w', 'CORNER_C', 'W', 280, 280, [4]), ('fill_c', 'FILL_C', 'W', 280, 210, [5, 6]),
        ('break_a', 'BREAK', 'W', 280, 160, [7]), ('io_p', 'FEED_I_P', 'W', 280, 100, [8]),
        ('corner_s', 'CORNER_I', 'S', 280, 0, [9]), ('high_pad', 'HIGHPAD', 'S', 180, 0, [10]),
        ('io_g', 'FEED_I_G', 'S', 100, 0, [11]), ('corner_e', 'CORNER_I', 'E', 0, 0, [12]),
        ('fill_i', 'FILL_I', 'E', 0, 80, [13]), ('break_b', 'BREAK', 'E', 0, 180, [14]),
    ]
    core_cells = [
        ('driver', 'BUF', 'N', 80, 180, []), ('enable', 'BUF', 'N', 125, 180, []),
        ('load', 'BUF', 'N', 220, 140, []), ('up', 'UP', 'N', 90, 80, []),
        ('down', 'DOWN', 'N', 220, 80, []), ('up_oe', 'UP', 'N', 140, 85, []),
        ('low_driver', 'BUF', 'N', 70, 220, []),
    ]
    placements = {name: dict(master=cell, rotation=rotation, box=[x, y, x + 20, y + 20], slots=slots)
                  for name, cell, rotation, x, y, slots in ring + core_cells}
    banks = {
        'core': dict(power='VDD', ground='VSSC', voltage=1.0, reference_v=0,
                     power_feed='core_p.P', ground_feed='core_g.G'),
        'io': dict(power='VDDIO', ground='VSSIO', voltage=1.8, reference_v=0,
                   power_feed='io_p.P', ground_feed='io_g.G'),
    }
    bonds = dict(VDD='core_p.P', VSSC='core_g.G', VDDIO='io_p.P', VSSIO='io_g.G',
                 SIGNAL_IO='high_pad.PAD', SIGNAL_CORE='low_pad.PAD')
    paths = {
        'up': dict(pins=['driver.Y', 'up.A', 'up.Y', 'high_pad.A'], arc='translate'),
        'oe': dict(pins=['enable.Y', 'up_oe.A', 'up_oe.Y', 'high_pad.OE'], arc='translate'),
        'down': dict(pins=['high_pad.Y', 'down.A', 'down.Y', 'load.A'], arc='translate'),
        'low': dict(pins=['low_driver.Y', 'low_pad.A']),
    }
    cases = {edge: dict(rc_corner='typ', cell_corner='tt', temperature_c=27, slew_ps=30, load_ff=5, edge=edge)
             for edge in ('rise', 'fall')}
    nets, access, clamps = {}, {}, {}
    for instance, row in placements.items():
        spec = masters[row['master']]
        x, y = row['box'][:2]
        for i, pin in enumerate(spec['pins'], 1):
            endpoint = f"{instance}.{pin['name']}"
            role = pin['role']
            nets[endpoint] = banks[pin['bank']][role] if role in ('power', 'ground') else f"{instance}_{pin['name']}"
            access[endpoint] = dict(at=[x + i, y + i], layer='metal1')
        for plate, ends in spec['clamps'].items():
            clamps[f'{instance}.{plate}'] = [nets[f'{instance}.{pin}'] for pin in ends]
    nets.update({pin: port for port, pin in bonds.items()})
    core_nets = {'up_core', 'oe_core', 'down_core'}
    wire_names = {
        'up': ('up_core', 'up_pad'), 'oe': ('oe_core', 'oe_pad'),
        'down': ('down_pad', 'down_core'), 'low': ('ordinary',),
    }
    wires, wire_layers = {}, {}
    for name, row in paths.items():
        for net, a, b in zip(wire_names[name], row['pins'][::2], row['pins'][1::2], strict=True):
            nets[a] = nets[b] = net
            wire_layers[net] = 'core-wire' if net in core_nets else 'pad-wire'
            increment = len(wires) / 8
            wires[net] = dict(pins=[a, b], segments=route(access[a]['at'], access[b]['at']),
                              resistors=[[a, 'n1', 7 + increment], ['n1', b, 4]],
                              caps_ff={a: 1, 'n1': 2 + increment, b: 1})

    slots = ['core'] * 7 + ['breaker'] + ['io'] * 6 + ['breaker']
    plan = dict(top='Ring', size_dbu=[300, 300], banks=banks, slots=slots,
                placements=placements, bonds=bonds, nets=nets, wire_layers=wire_layers, paths=paths, cases=cases)
    components = defaultdict(list)
    for pin, net in nets.items():
        components[net].append(pin)
    gds, cdl_source = digest('native GDS of ring'), digest('independent CDL of ring')
    die = dict(top='Ring', gds_sha256=gds, placements=deepcopy(placements), access=access,
               labels={pin: dict(anchor, net=nets[pin]) for pin, anchor in deepcopy(access).items()},
               ports=dict(bonds), components=list(components.values()), clamps=clamps)
    cdl = dict(top='Ring', source_sha256=cdl_source, ports=list(bonds), instances={
        inst: dict(master=row['master'],
                   nodes=[nets[f"{inst}.{pin['name']}"] for pin in masters[row['master']]['pins']])
        for inst, row in placements.items()
    })

    def extraction(method, selected, netlist, layout, export):
        return dict(method=method, corner='typ', units=dict(capacitance='fF', resistance='ohm', distance='dbu'),
                    pin_capacitance='excluded', netlist_sha256=netlist, layout_sha256=layout,
                    export_sha256=digest(export),
                    wires={net: wires[net] for net in sorted(selected)})

    routed = extraction('routed-extraction', core_nets, digest('routed CDL'), digest('routed core GDS'), 'routed SPEF')
    routed.update(release='1.5', netlist_nets={net: list(wires[net]['pins']) for net in sorted(core_nets)})
    pad = extraction('pad-extraction', wire_layers.keys() - core_nets, cdl_source, gds, 'pad-side native RC export')
    sta = dict(units=dict(delay='ps', load='fF'), paths={})
    bench = dict(units=dict(delay='ps', level='V'), paths={}, rails_v=dict(VDD=1, VSSC=0, VDDIO=1.8, VSSIO=0))
    for name in ('up', 'oe', 'down'):
        path = paths[name]
        loads = [dict(wire=net, ff=sum(wires[net]['caps_ff'].values())) for net in wire_names[name]]
        sta['paths'][name], bench['paths'][name] = {}, {}
        for edge, case in cases.items():
            sta['paths'][name][edge] = dict(
                conditions=dict(case), pins=list(path['pins']), arc='translate', when='always',
                wire_loads=deepcopy(loads), load_ff=11 + sum(row['ff'] for row in loads), delay_ps=60,
                logic='high' if edge == 'rise' else 'low',
            )
            bench['paths'][name][edge] = dict(
                conditions=dict(case), pins=list(path['pins']), delay_ps=62,
                level_v=(1.0 if name == 'down' else 1.8) if edge == 'rise' else 0,
            )
    variant = deepcopy(wires['up_core'])
    a, b = variant['pins']
    variant.update(segments=route(access[a]['at'], access[b]['at'], longer=True),
                   caps_ff={a: 1, 'n1': 3, b: 1}, resistors=[[a, 'n1', 9], ['n1', b, 5]])
    modified = dict(path='up', case='rise', wire='up_core', conditions=dict(cases['rise']),
                    layout_sha256=digest('lengthened routed GDS'), export_sha256=digest('lengthened SPEF'))
    sta['sensitivity'] = dict(deepcopy(modified), delay_ps=65)
    bench['sensitivity'] = dict(deepcopy(modified), variant=variant, delay_ps=67)
    ownership = [dict(owner=layer, id=net) for net, layer in wire_layers.items()]
    ownership.extend(dict(owner='cell-liberty', id=name) for name, spec in masters.items() if spec['arcs'])
    handoff = dict(scope='small-ring', ownership=ownership, legacy_preserved=True,
                   unresolved_limits=['Nominal small-ring operation only.'],
                   rebuild=['python3.12', '-m', 'ring_fixture', '--out', 'build/ring'],
                   checks=['drc', 'lvs', 'routed-rc', 'sta', 'extracted-bench', 'legacy-assembler'])
    bundle = dict(schema_version=1, plan=plan, kit=kit, die=die, cdl=cdl, handoff=handoff)
    for key, tool, data in (
        ('routed_rc', 'zpdk45-routed-rc', routed), ('pad_rc', 'zpdk45-pex', pad),
        ('drc', 'klayout-drc', {'passed': True}), ('lvs', 'klayout-lvs', {'passed': True}),
        ('sta', 'opensta', sta), ('bench', 'ngspice', bench),
    ):
        bundle[key] = dict(tool=tool, exit_code=0, data=data, log=f'{tool} fixture report\n')
    seal(bundle)
    return bundle


_REMOVE = object()


def edit(path, value):
    def change(bundle):
        path_parts = path.split('/')
        parent = bundle
        for field in path_parts[:-1]:
            parent = parent[int(field) if isinstance(parent, list) else field]
        key = int(path_parts[-1]) if isinstance(parent, list) else path_parts[-1]
        if value is _REMOVE:
            del parent[key]
        else:
            parent[key] = deepcopy(value)
    return change


def breaker_bridge(bundle):
    bundle['die']['placements']['break_a']['master'] = 'FILL_C'


def wrong_oe(bundle):
    bundle['die']['labels']['high_pad.OE']['net'] = 'oe_core'


def switched_rc(bundle):
    wires = bundle['pad_rc']['data']['wires']
    wires['up_pad'], wires['oe_pad'] = wires['oe_pad'], wires['up_pad']


def double_interface(bundle):
    bundle['pad_rc']['data']['wires']['up_core'] = deepcopy(bundle['routed_rc']['data']['wires']['up_core'])


def repeated_ownership(bundle):
    ownership = bundle['handoff']['ownership']
    ownership.append(dict(ownership[0]))


def duplicate_annotation(bundle):
    loads = bundle['sta']['data']['paths']['up']['rise']['wire_loads']
    loads.append(dict(loads[0]))


def rail_short(bundle):
    components = bundle['die']['components']
    core = next(row for row in components if 'core_p.P' in row)
    io = next(row for row in components if 'io_p.P' in row)
    core.extend(io)
    components.remove(io)


def conflicting_path(bundle):
    path = bundle['kit']['files'][0]['path']
    bundle['kit']['files'].append(dict(path=path, sha256=digest('conflicting bytes')))


def stale(port, key):
    def change(bundle):
        bundle[port]['inputs'][key] = digest('different input with the same name')
        reseal_receipt(bundle[port])
    return change


class HandoffContractTests(unittest.TestCase):
    def assert_verdict(self, bundle, status, diagnostic):
        verdict = verify(bundle)
        self.assertIsInstance(verdict, HandoffVerdict)
        self.assertIs(type(verdict.status), int)
        self.assertEqual(verdict.status, status, verdict.diagnostic)
        self.assertIn(diagnostic, verdict.diagnostic)

    def invalid_controls(self, controls, *, refresh=None):
        for label, change, diagnostic in controls:
            for paired in (False, True):
                with self.subTest(control=label, paired=paired):
                    bundle = passing_bundle()
                    if paired:
                        bundle['lvs']['data']['passed'] = False
                        seal(bundle)
                        self.assert_verdict(bundle, 1, 'LVS failed')
                    change(bundle)
                    if refresh is not None:
                        refresh(bundle)
                    self.assert_verdict(bundle, 2, diagnostic)

    def failures(self, controls):
        for label, change, diagnostic in controls:
            with self.subTest(control=label):
                bundle = passing_bundle()
                original = deepcopy(bundle)
                change(bundle)
                seal(bundle)
                self.assert_verdict(bundle, 1, diagnostic)
                bundle.clear()
                bundle.update(original)
                self.assert_verdict(bundle, 0, 'handoff passed')

    def test_passing_mapping_and_utf8_json(self):
        bundle = passing_bundle()
        for encoded in (bundle, json.dumps(bundle), json.dumps(bundle).encode('utf-8')):
            with self.subTest(input_type=type(encoded)):
                self.assert_verdict(encoded, 0, 'handoff passed')

    def test_named_handoff_controls_and_restoration(self):
        self.failures((
            ('auto-fill bridges breaker', breaker_bridge, 'breaker slot bridged'),
            ('high aliases core positive', edit('die/labels/io_p.P/net', 'VDD'), 'rail confinement'),
            ('low OE bypasses UP', wrong_oe, 'oe: voltage-domain crossing bypass'),
            ('exchanged pad endpoint bindings', switched_rc, 'RC endpoint binding'),
            ('dropped interface extraction', edit('pad_rc/data/wires/up_pad', _REMOVE), 'RC ownership dropped'),
            ('double-counted interface extraction', double_interface, 'RC ownership dropped or double-counted'),
        ))

    def test_topology_geometry_and_clamping(self):
        def coincident_breaker_rails(bundle):
            for group in ('access', 'labels'):
                points = bundle['die'][group]
                points['break_a.PI']['at'] = list(points['break_a.P']['at'])

        self.failures((
            ('missing transition', edit('plan/slots/14', 'io'), 'two banks and two breakers'),
            ('bank interruption', edit('plan/slots/5', 'io'), 'bank discontinuity'),
            ('breaker between same banks', edit('plan/slots/8', 'core'), 'must separate different banks'),
            ('missing installed breaker', edit('die/placements/break_b', _REMOVE), 'breaker slot missing'),
            ('unfilled ordinary slot', edit('die/placements/fill_i', _REMOVE), 'ring slot coverage'),
            ('wrong orientation', edit('die/placements/low_pad/rotation', 'S'), 'placed topology or geometry'),
            ('wrong installed corner', edit('plan/placements/corner_n/rotation', 'E'), 'placed topology or geometry'),
            ('smaller die bounds', edit('plan/size_dbu/0', 290), 'placement outside die'),
            ('no power feed', edit('plan/banks/io/power_feed', 'fill_i.P'), 'io bank power rail feed'),
            ('wrong external port', edit('die/ports/SIGNAL_CORE', 'high_pad.A'), 'external ports or bond map'),
            ('missing clamp', edit('die/clamps/high_pad.PAD', _REMOVE), 'pad clamping endpoints'),
            ('clamp reversed', edit('die/clamps/high_pad.PAD', ['VSSIO', 'VDDIO']), 'pad clamping endpoints'),
            ('label moved off access', edit('die/labels/low_pad.PAD/at/0', 126), 'label misses pin access'),
            ('missing label', edit('die/labels/load.A', _REMOVE), 'placed label or pin access coverage'),
            ('unknown plan crossing pin', edit('plan/paths/up/pins/0', 'unknown.Y'), 'unknown crossing pin'),
            ('wrong shifter', edit('plan/paths/up/pins/1', 'load.Y'), 'voltage-domain shifter path'),
            ('reused data path for OE', edit('plan/paths/oe/pins/3', 'high_pad.A'), 'share a signal pin'),
            ('missing pad enable arc', edit('kit/masters/HIGHPAD/arcs/enable', _REMOVE), 'missing pad Liberty arc'),
            ('wrong planned arc', edit('plan/paths/up/arc', 'absent'), 'approved Liberty arc wiring'),
            ('wrong crossing pin role', edit('plan/paths/up/pins/3', 'high_pad.PAD'), 'voltage-domain pin roles'),
            ('missing ordinary pad signal', edit('plan/paths/low/pins/1', 'driver.A'), 'ordinary pad signal'),
            ('short positive components', rail_short, 'rail confinement or interrupted segment'),
            ('coincident breaker rails on metal1', coincident_breaker_rails, 'conflicting physical nets'),
            ('missing components', edit('die/components', []), 'rail confinement or interrupted segment'),
            ('CDL missing port', edit('cdl/ports/0', _REMOVE), 'CDL top or external ports'),
            ('CDL positional error', edit('cdl/instances/up/nodes/0', 'foreign_net'), 'CDL positional connectivity'),
            ('rail mislabeled', edit('die/labels/io_g.G/net', 'VSSC'), 'rail confinement'),
        ))

    def test_tools_annotation_electrical_and_manifest_failures(self):
        def change_sensitivity_wire(bundle):
            for report in ('sta', 'bench'):
                bundle[report]['data']['sensitivity']['wire'] = 'ordinary'

        def exchanged_wire_capacitances(bundle):
            a, b = bundle['sta']['data']['paths']['up']['rise']['wire_loads']
            a['ff'], b['ff'] = b['ff'], a['ff']

        self.failures((
            ('normal DRC failure', edit('drc/data/passed', False), 'DRC failed with a clean tool exit'),
            ('normal LVS failure', edit('lvs/data/passed', False), 'LVS failed with a clean tool exit'),
            ('wrong planned wire layer', edit('plan/wire_layers/up_core', 'pad-wire'), 'incorrect RC ownership layer'),
            ('routed geometry wrong', edit('pad_rc/data/wires/up_pad/segments/0/from/0', 94), 'geometry misses'),
            ('dropped ownership row', edit('handoff/ownership/0', _REMOVE), 'RC ownership ledger dropped'),
            ('double-counted ownership row', repeated_ownership, 'RC ownership ledger dropped or double-counted'),
            ('missing wire load', edit('sta/data/paths/up/rise/wire_loads/0', _REMOVE), 'RC annotation dropped'),
            ('double-counted wire load', duplicate_annotation, 'RC annotation dropped or double-counted'),
            ('wrong wire load', edit('sta/data/paths/oe/rise/wire_loads/0/ff', 4.5), 'wire load attribution'),
            ('exchanged wire capacitances', exchanged_wire_capacitances, 'wire load attribution'),
            ('wrong total load', edit('sta/data/paths/oe/rise/load_ff', 23), 'total annotated load'),
            ('wrong reported arc', edit('sta/data/paths/oe/rise/arc', 'foreign_arc'), 'wrong Liberty arc'),
            ('wrong arc condition', edit('sta/data/paths/up/rise/when', 'OE'), 'wrong Liberty arc'),
            ('wrong bench endpoint', edit('bench/data/paths/down/rise/pins/3', 'up.A'), 'path endpoints'),
            ('delay mismatch', edit('bench/data/paths/down/rise/delay_ps', 80), 'STA vs extracted delay'),
            ('level mismatch', edit('bench/data/paths/up/rise/level_v', 1.0), 'STA vs extracted level'),
            ('STA wrong logic', edit('sta/data/paths/up/rise/logic', 'low'), 'STA vs extracted level'),
            ('rail voltage mismatch', edit('bench/data/rails_v/VDDIO', 1), 'reference voltage'),
            ('missing measured rail', edit('bench/data/rails_v/VSSC', _REMOVE), 'reference coverage'),
            ('unequal ground references', edit('bench/data/rails_v/VSSIO', 0.01), 'equal potential'),
            ('missing sensitivity', edit('bench/data/sensitivity', _REMOVE), 'missing wire sensitivity record'),
            ('unrelated sensitivity wire', change_sensitivity_wire, 'sensitivity path binding'),
            ('unchanged sensitivity capacitance', edit('bench/data/sensitivity/variant/caps_ff/n1', 2),
             'sensitivity extracted RC change'),
            ('unchanged sensitivity delay', edit('sta/data/sensitivity/delay_ps', 60),
             'sensitivity delay change'),
            ('legacy flag missing', edit('handoff/legacy_preserved', _REMOVE), 'legacy assembler preservation'),
            ('legacy regression', edit('handoff/legacy_preserved', False), 'legacy assembler preservation'),
        ))

    def test_sensitivity_requires_added_physical_wire_length(self):
        bundle = passing_bundle()
        self.assert_verdict(bundle, 0, 'handoff passed')
        base = bundle['routed_rc']['data']['wires']['up_core']['segments']
        first = base[0]
        reverse = segment(first['to'], first['from'])
        mid = [(a + b) // 2 for a, b in zip(first['from'], first['to'], strict=True)]
        partial = [segment(first['from'], mid), segment(mid, first['from'])]
        variant = bundle['bench']['data']['sensitivity']['variant']
        for extra in ([], [first, reverse], partial):
            with self.subTest(extra_segments=extra):
                variant['segments'] = deepcopy(extra + base)
                seal(bundle)
                self.assert_verdict(bundle, 1, 'wire sensitivity physical change')

    def test_delay_and_level_tolerances(self):
        for field, value in (
            ('sta/data/paths/down/rise/delay_ps', 68.2),
            ('sta/data/paths/down/rise/delay_ps', 55.8),
            ('bench/data/paths/down/rise/level_v', 0.9001),
        ):
            with self.subTest(field=field, value=value):
                bundle = passing_bundle()
                edit(field, value)(bundle)
                seal(bundle)
                self.assert_verdict(bundle, 0, 'handoff passed')

    def test_rail_voltage_tolerance_boundaries(self):
        for rail, boundary, outside in (
            ('VDD', 0.90, 0.899), ('VDD', 1.10, 1.101), ('VDDIO', 1.70, 1.699), ('VDDIO', 1.90, 1.901),
        ):
            for voltage, status, diagnostic in (
                (boundary, 0, 'handoff passed'), (outside, 1, 'reference voltage'),
            ):
                with self.subTest(rail=rail, voltage=voltage):
                    bundle = passing_bundle()
                    bundle['bench']['data']['rails_v'][rail] = voltage
                    seal(bundle)
                    self.assert_verdict(bundle, status, diagnostic)

    def test_foreign_or_stale_provenance(self):
        def different_routed_export(bundle):
            approved = bundle['expected']['routed_rc']
            bundle['routed_rc']['data']['export_sha256'] = digest('foreign SPEF for Ring')
            seal(bundle)
            bundle['expected']['routed_rc'] = approved

        self.invalid_controls((
            ('foreign independent CDL', edit('cdl/source_sha256', digest('different CDL')), 'expected cdl digest'),
            ('foreign layout in LVS', stale('lvs', 'gds'), 'LVS: gds digest mismatch'),
            ('foreign CDL in LVS', stale('lvs', 'cdl_source'), 'LVS: cdl_source digest mismatch'),
            ('foreign layout in DRC', stale('drc', 'die'), 'DRC: die digest mismatch'),
            ('foreign layout in PEX', stale('pad_rc', 'gds'), 'pad RC: gds digest mismatch'),
            ('foreign CDL in PEX', stale('pad_rc', 'cdl_source'), 'pad RC: cdl_source digest mismatch'),
            ('foreign SPEF in STA', stale('sta', 'spef'), 'STA: spef digest mismatch'),
            ('foreign Liberty in STA', stale('sta', 'liberty'), 'STA: liberty digest mismatch'),
            ('foreign model in bench', stale('bench', 'models'), 'extracted bench: models digest mismatch'),
            ('foreign routed RC receipt', different_routed_export, 'expected routed RC'),
            ('foreign bond map', stale('lvs', 'bond_map'), 'LVS: bond_map digest mismatch'),
            ('foreign tool lock', stale('sta', 'tool_lock'), 'STA: tool_lock digest mismatch'),
            ('foreign pinned lock', edit('expected/tool_lock', digest('different lock')), 'expected tool_lock digest'),
            ('foreign installed inventory', edit('expected/kit', digest('foreign inventory')), 'expected kit digest'),
            ('foreign installed manifest', edit('expected/manifest', digest('different manifest')),
             'expected manifest'),
            ('foreign approved plan', edit('expected/plan', digest('different plan')), 'expected plan digest'),
            ('conflicting installed path', conflicting_path, 'conflicting installed-path digests'),
            ('conflicting view', edit('kit/masters/UP/views/gds/sha256', digest('foreign GDS')),
             'installed view digest'),
            ('conflicting model', edit('kit/models/tt/sha256', digest('foreign model')), 'installed model'),
            ('corrupt native report', edit('drc/log', 'substituted log'), 'DRC: report digest mismatch'),
            ('foreign handoff', edit('handoff/bindings/cdl', digest('foreign handoff CDL')), 'handoff binding digest'),
        ))

    def test_donor_observations_with_recipient_anchors(self):
        donor = passing_bundle()
        donor['die']['gds_sha256'] = digest('donor GDS of Ring')
        donor['cdl']['source_sha256'] = digest('donor CDL of Ring')
        donor['lvs']['log'] = 'LVS comparison for donor Ring\n'
        donor['pad_rc']['log'] = 'Pad extraction for donor Ring\n'
        donor_pad = donor['pad_rc']['data']
        donor_pad['layout_sha256'] = donor['die']['gds_sha256']
        donor_pad['netlist_sha256'] = donor['cdl']['source_sha256']
        donor_pad['export_sha256'] = digest('donor pad export')
        donor_pad['wires']['up_pad']['resistors'][0][2] += 1
        seal(donor)
        self.assert_verdict(donor, 0, 'handoff passed')

        for name, replace_export, label in (
            ('lvs', False, 'LVS'), ('pad_rc', False, 'pad RC'), ('pad_rc', True, 'pad RC'),
        ):
            for paired in (False, True):
                with self.subTest(report=name, replace_export=replace_export, drc_failure=paired):
                    recipient = passing_bundle()
                    if paired:
                        recipient['drc']['data']['passed'] = False
                        seal(recipient, pin_expected=False)
                        self.assert_verdict(recipient, 1, 'DRC failed with a clean tool exit')
                    recipient[name]['log'] = donor[name]['log']
                    if replace_export:
                        for key in ('export_sha256', 'wires'):
                            recipient[name]['data'][key] = deepcopy(donor_pad[key])
                    seal(recipient, pin_expected=False)
                    self.assert_verdict(recipient, 2, f'expected {label} digest mismatch')

    def test_bad_native_run_or_substituted_export(self):
        def exchanged_structural_pins(bundle):
            nets = bundle['routed_rc']['data']['netlist_nets']
            nets['up_core'], nets['oe_core'] = nets['oe_core'], nets['up_core']

        self.invalid_controls((
            ('placement estimate', edit('routed_rc/data/method', 'placement-estimate'), 'actual routed-extraction'),
            ('lumped load', edit('routed_rc/data/method', 'lumped-load'), 'actual routed-extraction'),
            ('improper pad RC source', edit('pad_rc/data/method', 'lumped-load'), 'actual pad-extraction'),
            ('bad wire units', edit('routed_rc/data/units/capacitance', 'pF'), 'RC units'),
            ('SPEF including cell pin C', edit('routed_rc/data/pin_capacitance', 'included'),
             'must exclude Liberty pin capacitance'),
            ('bad RC release', edit('routed_rc/data/release', '1.4'), 'routed RC release'),
            ('unsupported export corner', edit('pad_rc/data/corner', 'high'), 'RC export corner mismatch'),
            ('fresh but foreign pad GDS', edit('pad_rc/data/layout_sha256', digest('foreign GDS')),
             'pad RC GDS digest'),
            ('fresh but foreign pad CDL', edit('pad_rc/data/netlist_sha256', digest('foreign CDL')),
             'pad RC CDL digest'),
            ('routed endpoint mismatch', exchanged_structural_pins, 'routed export/netlist endpoint mismatch'),
            ('routed net inventory mismatch', edit('routed_rc/data/netlist_nets/up_core', _REMOVE), 'net inventory'),
            ('wrong STA tool', edit('sta/tool', 'other_sta'), 'STA: unexpected tool'),
            ('blank STA report', edit('sta/log', ' \t'), 'STA report'),
            ('nonzero native DRC', edit('drc/exit_code', 1), 'DRC: tool exit code'),
            ('nonzero native LVS', edit('lvs/exit_code', -1), 'LVS: tool exit code'),
            ('nonzero native RCA', edit('routed_rc/exit_code', 1), 'routed RC: tool exit code'),
            ('nonzero native STA', edit('sta/exit_code', 1), 'STA: tool exit code'),
            ('nonzero native bench', edit('bench/exit_code', 1), 'extracted bench: tool exit code'),
        ), refresh=seal)

    def test_malformed_plan_and_installed_views(self):
        self.invalid_controls((
            ('unsupported schema', edit('schema_version', 2), 'schema version'),
            ('boolean schema', edit('schema_version', True), 'schema version'),
            ('old kit release', edit('kit/release', '1.5'), 'kit release'),
            ('malformed installed path', edit('kit/files/0/path', '../gds'), 'relative installed path'),
            ('malformed manifest digest', edit('kit/manifest_sha256', 'broken'), 'kit manifest digest'),
            ('malformed lock digest', edit('kit/tool_lock', 'F' * 64), 'tool lock digest'),
            ('unknown master kind', edit('kit/masters/UP/kind', 'buffer'), 'installed master kind'),
            ('duplicate installed pin', edit('kit/masters/UP/pins/1/name', 'a'), 'duplicate installed pin'),
            ('wrong installed pin bank', edit('kit/masters/UP/pins/0/bank', 'other'), 'installed pin bank or role'),
            ('pin load on output', edit('kit/masters/UP/pins/1/cap_ff', 1), 'Liberty load on non-input'),
            ('wrong arc pin role', edit('kit/masters/UP/arcs/translate/from', 'Y'), 'Liberty arc pin role'),
            ('blank arc condition', edit('kit/masters/UP/arcs/translate/when', ''), 'Liberty arc condition'),
            ('missing installed clamp', edit('kit/masters/HIGHPAD/clamps/PAD', _REMOVE), 'installed clamp coverage'),
            ('wrong installed clamp rail', edit('kit/masters/HIGHPAD/clamps/PAD/0', 'A'), 'installed clamp rail'),
            ('unsupported model', edit('kit/corner_map/typ/0', 'foreign'), 'unsupported cell corner model'),
            ('wrong approved cell corner', edit('plan/cases/rise/cell_corner', 'ss'), 'unsupported RC/cell corner'),
            ('one-edge operating set', edit('plan/cases/fall', _REMOVE), 'both edges'),
            ('missing placed master', edit('die/placements/up/master', 'UNKNOWN'), 'placed die: master missing'),
            ('bad die size', edit('plan/size_dbu', [0, 300]), 'approved die size'),
            ('bad name', edit('plan/top', ' Ring'), 'approved top'),
            ('wrong voltage', edit('plan/banks/core/voltage', 1.8), 'bank voltage or ground reference'),
            ('wrong reference', edit('plan/banks/io/reference_v', 0.1), 'bank voltage or ground reference'),
            ('whitespace rail', edit('plan/banks/io/power', 'VDD '), 'approved rail names'),
            ('case-colliding rail', edit('plan/banks/io/power', 'VdD'), 'approved rail names: duplicate name'),
            ('case-colliding net', edit('plan/nets/io_p.P', 'vddio'), 'approved net or rail names: duplicate name'),
            ('wrong slot bank', edit('plan/slots/0', 'analog'), 'approved slot bank'),
            ('bad placement orientation', edit('plan/placements/up/rotation', 'NE'), 'approved placements: rotation'),
            ('bad placement box', edit('plan/placements/up/box/2', 90), 'empty placement box'),
            ('duplicate slot', edit('plan/placements/core_p/slots', [1, 1]), 'duplicate slot'),
            ('wrong bond pin', edit('plan/bonds/SIGNAL_IO', 'PAD'), 'bond pins'),
            ('wrong wire layer', edit('plan/wire_layers/up_core', 'both'), 'approved wire layer'),
        ))

    def test_required_fields(self):
        groups = (
            ('', 'schema_version expected kit plan die cdl routed_rc pad_rc drc lvs sta bench handoff', 'bundle'),
            ('expected', 'manifest kit tool_lock plan cdl routed_rc pad_rc lvs', 'expected inputs'),
            ('kit', 'release manifest_sha256 tool_lock files masters models liberty_corner corner_map', 'kit'),
            ('kit/files/0', 'path sha256', 'installed inventory row'),
            ('kit/masters/UP', 'kind pins views arcs clamps', 'installed master'),
            ('kit/masters/UP/views', 'gds lef cdl liberty xschem', 'installed views'),
            ('kit/masters/UP/views/lef', 'path sha256', 'installed view'),
            ('kit/masters/UP/pins/0', 'name bank role cap_ff', 'installed pin'),
            ('kit/masters/UP/arcs/translate', 'from to when', 'Liberty arc'),
            ('kit/models/tt', 'path sha256', 'installed model'),
            ('plan', 'top size_dbu banks slots placements bonds nets wire_layers paths cases', 'approved plan'),
            ('plan/banks', 'core io', 'approved banks'),
            ('plan/banks/io', 'power ground voltage reference_v power_feed ground_feed', 'approved bank'),
            ('plan/placements/up', 'master rotation box slots', 'approved placements'),
            ('plan/paths', 'up down oe low', 'approved paths'),
            ('plan/paths/oe', 'pins arc', 'approved path'),
            ('plan/paths/low', 'pins', 'approved path'),
            ('plan/cases/rise', 'rc_corner cell_corner temperature_c slew_ps load_ff edge', 'approved operating case'),
            ('die', 'top gds_sha256 placements access labels components ports clamps', 'placed die'),
            ('die/access/load.A', 'at layer', 'placed pin access'),
            ('die/labels/load.A', 'net at layer', 'placed label'),
            ('cdl', 'top source_sha256 ports instances', 'independent CDL'),
            ('cdl/instances/up', 'master nodes', 'CDL instance'),
            ('drc', 'tool exit_code inputs data log sha256', 'DRC'),
            ('drc/data', 'passed', 'DRC'),
            ('lvs/data', 'passed', 'LVS'),
            ('lvs/inputs', 'kit tool_lock plan bond_map die gds cdl cdl_source', 'LVS input digests'),
            ('routed_rc/data', 'method corner units pin_capacitance netlist_sha256 layout_sha256 export_sha256 wires',
             'routed RC'),
            ('routed_rc/data/wires/up_core', 'pins segments resistors caps_ff', 'routed RC'),
            ('routed_rc/data/wires/up_core/segments/0', 'layer from to width_dbu', 'routed RC physical segment'),
            ('pad_rc/data', 'method corner units pin_capacitance netlist_sha256 layout_sha256 export_sha256 wires',
             'pad RC'),
            ('sta/data', 'units paths', 'STA measurements'),
            ('sta/data/paths/oe/rise', 'conditions pins arc when wire_loads load_ff delay_ps logic', 'STA path case'),
            ('sta/data/paths/oe/rise/wire_loads/0', 'wire ff', 'STA wire load'),
            ('bench/data', 'units paths rails_v', 'extracted bench measurements'),
            ('bench/data/paths/oe/rise', 'conditions pins delay_ps level_v', 'extracted bench path case'),
            ('bench/data/sensitivity', 'path case wire conditions layout_sha256 export_sha256 variant delay_ps',
             'wire sensitivity record'),
            ('handoff', 'scope bindings ownership unresolved_limits rebuild checks', 'handoff manifest'),
            ('handoff/ownership/0', 'owner id', 'RC ownership entry'),
        )
        for path, fields, label in groups:
            for field in fields.split():
                key = f'{path}/{field}' if path else field
                with self.subTest(missing=key):
                    bundle = passing_bundle()
                    bundle['lvs']['data']['passed'] = False
                    seal(bundle)
                    edit(key, _REMOVE)(bundle)
                    if path.endswith(('/data', '/inputs')) or '/data/' in path:
                        reseal_receipt(bundle[path.split('/')[0]])
                    self.assert_verdict(bundle, 2, f'{label}: fields')

    def test_malformed_native_observations_and_handoff(self):
        self.invalid_controls((
            ('wrong DRC verdict type', edit('drc/data/passed', 0), 'DRC verdict: expected boolean'),
            ('wrong LVS verdict type', edit('lvs/data/passed', 'pass'), 'LVS verdict: expected boolean'),
            ('wrong die GDS digest', edit('die/gds_sha256', 'dummy'), 'placed GDS digest'),
            ('bad die access layer', edit('die/access/load.A/layer', 'well'), 'placed pin access'),
            ('bad die label layer', edit('die/labels/load.A/layer', 'poly'), 'placed label layer'),
            ('bad die label location', edit('die/labels/load.A/at', [1]), 'placed label location'),
            ('duplicate component pin', edit('die/components/0', ['up.A', 'UP.a']), 'duplicate name'),
            ('wrong CDL pin count', edit('cdl/instances/up/nodes/0', _REMOVE), 'CDL installed pin order or count'),
            ('case-colliding CDL rail', edit('cdl/instances/core_p/nodes/0', 'VdD'), 'CDL node spelling'),
            ('case-colliding CDL internal node', edit('cdl/instances/up/nodes/0', 'UP_core'), 'CDL node spelling'),
            ('wrong resistor shape', edit('routed_rc/data/wires/up_core/resistors/0', ['n1', 1]), 'resistor: array'),
            ('wrong resistor node', edit('routed_rc/data/wires/up_core/resistors/0/0', 'anon'), 'resistor endpoints'),
            ('negative resistance', edit('routed_rc/data/wires/up_core/resistors/0/2', -1), 'resistance'),
            ('negative capacitance', edit('routed_rc/data/wires/up_core/caps_ff/n1', -1), 'capacitance'),
            ('no RC segments', edit('routed_rc/data/wires/up_core/segments', []), 'physical segments: array'),
            ('short RC segment', edit('routed_rc/data/wires/up_core/segments/0/width_dbu', 0), 'invalid number'),
            ('diagonal segment', edit('routed_rc/data/wires/up_core/segments/0/from/1', 184), 'non-Manhattan'),
            ('orphan RC node', edit('routed_rc/data/wires/up_core/caps_ff', {'n99': 1}), 'endpoints or orphan nodes'),
            ('invalid STA unit', edit('sta/data/units/delay', 'ns'), 'STA units'),
            ('invalid bench unit', edit('bench/data/units/level', 'mV'), 'extracted bench units'),
            ('missing path', edit('sta/data/paths/up', _REMOVE), 'crossing path evidence coverage'),
            ('missing bench case', edit('bench/data/paths/up/rise', _REMOVE), 'operating case evidence coverage'),
            ('incomparable stimulus', edit('bench/data/paths/up/rise/conditions/slew_ps', 60),
             'operating conditions mismatch'),
            ('wrong condition edge', edit('sta/data/paths/up/rise/conditions/edge', 'both'), 'STA conditions: edge'),
            ('wrong STA logic token', edit('sta/data/paths/up/rise/logic', 1), 'STA final logic'),
            ('reused converter result', edit('handoff/scope', 'converter-die'), 'handoff scope'),
            ('invalid legacy flag', edit('handoff/legacy_preserved', 1), 'legacy assembler preservation'),
            ('invalid RC layer', edit('handoff/ownership/0/owner', 'lumped-load'), 'RC ownership layer'),
            ('no unresolved limits', edit('handoff/unresolved_limits', []), 'handoff unresolved_limits'),
            ('empty rebuild argument', edit('handoff/rebuild/0', '  '), 'handoff rebuild'),
            ('missing rerun check', edit('handoff/checks/0', _REMOVE), 'handoff rerun check coverage'),
        ), refresh=seal)

    def test_invalid_containers_and_numeric_values(self):
        def cycle(bundle):
            bundle['die']['placements']['up']['box'] = [bundle]

        def mutate_key(bundle):
            bundle['expected'][0] = digest('wrong key type')

        def deepen(bundle):
            deep = []
            for _ in range(12000):
                deep = [deep]
            bundle['bench']['data']['paths']['up']['rise']['delay_ps'] = deep

        def uninitialized(bundle):
            bundle['bench']['data']['paths']['up']['rise']['delay_ps'] = object.__new__(HandoffVerdict)

        self.invalid_controls((
            ('non-object plan', edit('plan', []), 'approved plan: fields'),
            ('tuple evidence', edit('plan/size_dbu', (300, 300)), 'unsupported evidence value'),
            ('unexpected plan key', edit('plan/foreign', {}), 'approved plan: fields'),
            ('unexpected bundle key', edit('foreign', {}), 'bundle: fields'),
            ('uninitialized object', uninitialized, 'unsupported evidence value'),
            ('non-string key', mutate_key, 'evidence object keys must be strings'),
            ('NaN', edit('bench/data/paths/up/rise/delay_ps', float('nan')), 'non-finite number'),
            ('infinity', edit('bench/data/paths/up/rise/delay_ps', float('inf')), 'non-finite number'),
            ('negative infinity', edit('bench/data/paths/up/rise/delay_ps', -float('inf')), 'non-finite number'),
            ('oversized integer', edit('bench/data/paths/up/rise/delay_ps', 10**4400), 'oversized integer'),
            ('deep nesting', deepen, 'deeply nested evidence'),
            ('cyclic container', cycle, 'deeply nested evidence'),
            ('oversized text', edit('bench/log', 'a' * (8 * 1024 * 1024)), 'oversized evidence'),
            ('surrogate in mapping', edit('bench/log', '\ud800'), 'non-UTF-8 evidence'),
        ))

    def test_booleans_in_numeric_fields(self):
        self.invalid_controls((
            ('exit code', edit('bench/exit_code', False), 'tool exit code'),
            ('slot', edit('plan/placements/low_pad/slots/0', True), 'approved placements: invalid number'),
            ('coordinate', edit('die/placements/low_pad/box/0', False), 'observed placements: invalid number'),
            ('voltage', edit('plan/banks/core/voltage', True), 'bank voltage: invalid number'),
            ('reference', edit('plan/banks/core/reference_v', False), 'bank reference: invalid number'),
            ('resistor', edit('pad_rc/data/wires/up_pad/resistors/0/2', True), 'resistance: invalid number'),
            ('slew', edit('sta/data/paths/up/fall/conditions/slew_ps', True), 'STA conditions: invalid number'),
            ('final level', edit('bench/data/paths/up/fall/level_v', False), 'extracted final level'),
        ), refresh=seal)

    def test_invalid_json_even_with_a_fixture_failure(self):
        for paired in (False, True):
            bundle = passing_bundle()
            if paired:
                bundle['lvs']['data']['passed'] = False
                seal(bundle)
                self.assert_verdict(bundle, 1, 'LVS failed')
            document = json.dumps(bundle)
            entries = (
                ('duplicate root key', '{"schema_version": 1,' + document[1:], 'duplicate JSON key'),
                ('duplicate nested key', document.replace('"core": {', '"core": {"power": "VDD",', 1),
                 'duplicate JSON key'),
                ('non-UTF-8 bytes', document.encode()[:-1] + b', "bad": "\xff"}', 'non-UTF-8 evidence'),
                ('UTF-16 bytes', document.encode('utf-16'), 'non-UTF-8 evidence'),
                ('malformed JSON', document[:-1], 'malformed or deeply nested JSON'),
                ('nested JSON', document.replace('"schema_version": 1', '"schema_version": ' + '[' * 12000
                                                 + '0' + ']' * 12000, 1), 'deeply nested evidence'),
                ('oversized JSON input', document + ' ' * (8 * 1024 * 1024), 'oversized JSON input'),
                ('JSON integer', document.replace('"schema_version": 1', '"schema_version": 1' + '0' * 4400, 1),
                 'oversized integer'),
                ('JSON integral range',
                 document.replace('"schema_version": 1', '"schema_version": 9007199254740992', 1),
                 'oversized integer'),
                ('JSON NaN', document.replace('"schema_version": 1', '"schema_version": NaN', 1), 'non-finite number'),
                ('JSON overflow', document.replace('"schema_version": 1', '"schema_version": 1e999', 1),
                 'non-finite number'),
            )
            for name, value, diagnostic in entries:
                with self.subTest(control=name, paired=paired):
                    self.assert_verdict(value, 2, diagnostic)

    def test_unclosed_json_string_with_escaped_quotes(self):
        for paired in (False, True):
            with self.subTest(lvs_failure=paired):
                bundle = passing_bundle()
                if paired:
                    bundle['lvs']['data']['passed'] = False
                    seal(bundle)
                    self.assert_verdict(bundle, 1, 'LVS failed')
                document = json.dumps(bundle)[:-1] + ', "bad": "' + r'\"' * (32 * 1024)
                started = perf_counter()
                self.assert_verdict(document, 2, 'malformed or deeply nested JSON')
                self.assertLess(perf_counter() - started, 1.0)

    def test_inventory_and_variant_refusals(self):
        def too_many_instances(bundle):
            plan = bundle['plan']['placements']
            plan.update({f'extra_{i}': deepcopy(plan['up']) for i in range(129)})

        def extra_pin_node(bundle):
            bundle['routed_rc']['data']['wires']['up_core']['resistors'].append(['n1', 'up_oe.A', 3])

        def isolated_branch(bundle):
            bundle['routed_rc']['data']['wires']['up_core']['resistors'].append(['n30', 'n31', 3])

        def different_corner(bundle):
            kit = bundle['kit']
            kit['models']['ss'] = dict(kit['models']['tt'])
            kit['corner_map']['typ'].append('ss')
            bundle['plan']['cases']['rise']['cell_corner'] = 'ss'

        def mismatched_variant_conditions(bundle):
            for report in ('sta', 'bench'):
                bundle[report]['data']['sensitivity']['conditions']['slew_ps'] = 50

        self.invalid_controls((
            ('invalid placement container', edit('plan/placements', []), 'approved placements: object'),
            ('case-colliding plan map key', edit('plan/bonds/signal_io', 'high_pad.A'), 'bond map: case collision'),
            ('unknown installed Liberty corner', edit('kit/liberty_corner', 'unavailable'), 'Liberty corner model'),
            ('Liberty and case corner differ', different_corner, 'cases must match the installed Liberty corner'),
            ('oversized ring inventory', too_many_instances, 'small-ring placement capacity'),
            ('extra parasitic pin', extra_pin_node, 'extra RC pin node'),
            ('disconnected parasitic branch', isolated_branch, 'disconnected RC graph'),
            ('STA variant from another layout', edit('sta/data/sensitivity/layout_sha256', digest('other layout')),
             'sensitivity evidence binding mismatch'),
            ('wire variant at different stimulus', mismatched_variant_conditions, 'sensitivity conditions mismatch'),
        ), refresh=seal)

    def test_additional_ring_and_ownership_failures(self):
        def placement_change(instance, key, value):
            def change(bundle):
                for group in ('plan', 'die'):
                    bundle[group]['placements'][instance][key] = value
            return change

        def move_slot_to_interior(bundle):
            placement_change('fill_i', 'slots', [])(bundle)
            placement_change('load', 'slots', [13])(bundle)

        def label_outside(bundle):
            for group in ('access', 'labels'):
                bundle['die'][group]['driver.A']['at'] = [1, 1]

        def remove_signal_component(bundle):
            bundle['die']['components'].remove(['driver.A'])

        def attach_extra_sink(net, existing_pin):
            def change(bundle):
                pin = 'driver.A'
                bundle['plan']['nets'][pin] = net
                bundle['die']['labels'][pin]['net'] = net
                components = bundle['die']['components']
                components.remove([pin])
                next(row for row in components if existing_pin in row).append(pin)
                bundle['cdl']['instances']['driver']['nodes'][0] = net
            return change

        def remove_pad_layer(bundle):
            core = bundle['routed_rc']['data']
            pad = bundle['pad_rc']['data']
            core['wires'].update(pad['wires'])
            core['netlist_nets'].update({net: list(row['pins']) for net, row in pad['wires'].items()})
            for net in pad['wires']:
                bundle['plan']['wire_layers'][net] = 'core-wire'
            pad['wires'].clear()

        self.failures((
            ('ring slot bound to a core block', move_slot_to_interior, 'ring slot or interior role'),
            ('bank-incompatible filler', placement_change('fill_i', 'master', 'FILL_C'), 'ring cell outside its bank'),
            ('broken breaker rail specification', edit('kit/masters/BREAK/pins/3/bank', 'core'), 'isolated rail ends'),
            ('missing ring corner orientation', placement_change('corner_n', 'rotation', 'W'), 'ring corner coverage'),
            ('overlapping boxes', placement_change('low_driver', 'box', [80, 180, 100, 200]), 'overlapping placed'),
            ('approved pin absent', edit('plan/nets/driver.A', _REMOVE), 'approved pin connectivity coverage'),
            ('pin access outside placement', label_outside, 'label outside pin geometry'),
            ('signal attached to rail', edit('plan/nets/driver.A', 'VDD'), 'signal pin on a bank rail'),
            ('cross-bank connection outside approved path', edit('plan/nets/driver.A', 'up_pad'),
             'voltage-domain confinement'),
            ('two drivers on one signal', edit('plan/nets/load.Y', 'up_core'), 'signal driver count'),
            ('signal component omitted', remove_signal_component, 'placed connected components'),
            ('signal label renamed', edit('die/labels/driver.A/net', 'other'), 'placed net labels'),
            ('core input on bonded IO plate', attach_extra_sink('SIGNAL_IO', 'high_pad.PAD'),
             'SIGNAL_IO: voltage-domain confinement'),
            ('unaccounted extra sink on interface', attach_extra_sink('up_core', 'driver.Y'),
             'interface RC needs two routed endpoints'),
            ('no separate pad RC layer', remove_pad_layer, 'RC ownership missing pad-wire'),
            ('missing STA sensitivity', edit('sta/data/sensitivity', _REMOVE), 'missing wire sensitivity record'),
        ))
