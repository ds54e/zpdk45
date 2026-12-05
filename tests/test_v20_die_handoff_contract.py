# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Miniature handoffs exercise each contract without opening an EDA tool."""
from contextlib import redirect_stderr
from copy import deepcopy
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from checks.top import v20_die_handoff_contract as contract
from generators.top.description import ROTATIONS, SIDES


def write_json(path, data):
    path.write_text(json.dumps(data), encoding='utf-8')


def identity(path, root):
    return dict(path=path.relative_to(root).as_posix(), sha256=sha256(path.read_bytes()).hexdigest())


def record_digest(record):
    return sha256(json.dumps(record, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def fixture_geometry():
    return dict(units='dbu', dbu_nm='0.5', grid=2, die=[240, 200],
                pitch=20, clearance=4, plate_center=[10, 10], metals=['metal1', 'metal2'])


def fixture_instances(geometry):
    master_rows = (
        ('Regulator', 'ldo', ['VIN', 'VOUT', 'VSS', 'EN']),
        ('Memory', 'sram', ['VDD', 'VSS', 'D[1]', 'D[0]', 'CLK', 'SPARE']),
        ('Converter', 'converter', ['VDD', 'VSS', 'Q[1]', 'Q[0]', 'WELL']),
        ('PowerPad', 'pad_ring', ['PLATE']),
        ('DataPad', 'pad_ring', ['PLATE', 'CLAMP']),
        ('DownShift', 'pad_ring', ['A', 'Y', 'VDDIO', 'VDDC', 'VSSIO', 'VSSC']),
    )
    masters = {name: dict(component=component, bounds=[0, 0, 20, 20], pins=pins)
               for name, component, pins in master_rows}
    for name in ('PowerPad', 'DataPad'):
        masters[name]['plate_pin'] = 'PLATE'

    plan, placed = {}, {}
    for instance, name, origin in (
        ('ldo', 'Regulator', [44, 40]), ('sram', 'Memory', [84, 80]),
        ('conv', 'Converter', [124, 100]), ('shift', 'DownShift', [164, 120]),
    ):
        x, y = origin
        plan[instance] = dict(master=name)
        placed[instance] = dict(master=name, origin=origin, orientation=ROTATIONS[0],
                                bounds=[x, y, x + 20, y + 20],
                                pins=[dict(name=pin, at=[x + 2 * i, y + 2])
                                      for i, pin in enumerate(masters[name]['pins'], 1)])

    width, height = geometry['die']
    pitch = geometry['pitch']
    for instance, name, label, side, slot in (
        ('hv_first', 'PowerPad', 'VIO', 'north', 0),
        ('hv_second', 'PowerPad', 'VIO', 'north', 1),
        ('io_gnd', 'PowerPad', 'VSSIO', 'west', 0),
        ('core_gnd', 'PowerPad', 'VSSC', 'south', 0),
        ('gpio', 'DataPad', 'CLK_IN', 'east', 0),
    ):
        offset = (slot + 1) * pitch
        origin, center, lower = {
            'north': ([offset, height - pitch], [offset + 10, height - 10], [offset, height - pitch]),
            'west': ([pitch, offset], [10, offset + 10], [0, offset]),
            'south': ([width - offset, pitch], [width - offset - 10, 10], [width - offset - pitch, 0]),
            'east': ([width - pitch, height - offset], [width - 10, height - offset - 10],
                     [width - pitch, height - offset - pitch]),
        }[side]
        pad = dict(side=side, slot=slot, label=label)
        plan[instance] = dict(master=name, pad=pad)
        x, y = lower
        pins = [dict(name='PLATE', at=center)]
        if name == 'DataPad':
            pins.append(dict(name='CLAMP', at=[x + 2, y + 4]))
        placed[instance] = dict(master=name, origin=origin, orientation=ROTATIONS[SIDES.index(side)],
                                bounds=[x, y, x + 20, y + 20], pins=pins, pad=pad | dict(center=center))
    return masters, plan, placed


def rail(*, regulated=False, **pins):
    roles = ('producers', 'consumers', 'returns', 'wells', 'clamps', 'pads')
    return dict(regulated=regulated, **{key: list(pins.get(key, ())) for key in roles})


def fixture_electrical():
    return dict(
        domains=dict(io=dict(supply='VIO', **{'return': 'VSSIO'}),
                     core=dict(supply='VCORE', **{'return': 'VSSC'})),
        rails=dict(
            VIO=rail(producers=['hv_first.PLATE'], pads=['hv_first.PLATE', 'hv_second.PLATE'],
                     consumers=['ldo.VIN', 'shift.VDDIO'], clamps=['gpio.CLAMP']),
            VCORE=rail(regulated=True, producers=['ldo.VOUT'], consumers=['sram.VDD', 'conv.VDD', 'shift.VDDC'],
                       wells=['conv.WELL']),
            VSSIO=rail(returns=['io_gnd.PLATE', 'ldo.VSS', 'shift.VSSIO'], pads=['io_gnd.PLATE']),
            VSSC=rail(returns=['core_gnd.PLATE', 'sram.VSS', 'conv.VSS', 'shift.VSSC'], pads=['core_gnd.PLATE']),
        ),
        signals={
            'CLK_IN': dict(domain='io', source='gpio.PLATE', sinks=['shift.A']),
            'CLK_CORE': dict(domain='core', source='shift.Y', sinks=['sram.CLK']),
            'DATA[1]': dict(domain='core', source='conv.Q[1]', sinks=['sram.D[1]']),
            'DATA[0]': dict(domain='core', source='conv.Q[0]', sinks=['sram.D[0]']),
        },
        shifters=dict(shift=dict(input='shift.A', output='shift.Y', from_domain='io', to_domain='core')),
    )


def fixture_connections(electrical, instances):
    locations = {f'{name}.{pin["name"]}': pin['at']
                 for name, record in instances.items() for pin in record['pins']}
    nets, loads, routes = {}, {}, {}
    pin_groups = {
        name: sorted({pin for role, pins in record.items() if role != 'regulated' for pin in pins})
        for name, record in electrical['rails'].items()
    }
    for name, record in electrical['signals'].items():
        pin_groups[name] = [record['source'], *record['sinks']]
    for pin in [pin for record in electrical['signals'].values() for pin in record['sinks']] + [
            pin for record in electrical['rails'].values() for pin in record['consumers']]:
        loads[pin] = pin.split('.')[0]

    for number, (name, pins) in enumerate(pin_groups.items()):
        paths = {}
        for branch, pin in enumerate(pins[1:]):
            start = locations[pins[0]]
            end = locations[pin]
            # Give the converter's neighboring ports separate horizontal tracks.
            track = {'VCORE': 108, 'VSSC': 112, 'DATA[1]': 104, 'DATA[0]': 106}.get(name, start[1])
            waypoints = [start, [start[0], track], [end[0], track], end]
            points = [waypoints[0], *(b for a, b in zip(waypoints, waypoints[1:]) if a != b)]
            route = f'wire_{number}_{branch}'
            paths[route] = {'from': pins[0], 'to': pin, 'points': points}
            routes[route] = 'top'
        nets[name] = dict(pins=pins, layers=['metal1', 'metal2'], paths=paths)
    return nets, loads, routes


class Fixture:
    def __init__(self, root):
        self.root = root
        self.bundle = root/'bundle'
        self.selected = root/'selected'
        self.bundle.mkdir()
        self.selected.mkdir()

        geometry = fixture_geometry()
        masters, plan, instances = fixture_instances(geometry)
        electrical = fixture_electrical()
        nets, loads, routes = fixture_connections(electrical, instances)
        top_ports = ['VIO', 'VSSIO', 'VSSC', 'CLK_IN']
        opens = {'ldo.EN': 'The miniature regulator is always enabled.',
                 'sram.SPARE': 'The miniature die has no spare input.'}
        self.intent = dict(geometry=geometry, masters=masters, instances=plan,
                           top_ports=top_ports, opens=opens, electrical=electrical,
                           rc=dict(loads=loads, routes=routes, result_view='top_rc'))
        pin_nets = {pin: net for net, entry in nets.items() for pin in entry['pins']}

        selection = dict(schema=1, components={}, views={})
        for key, data in (
            ('kit', dict(version='2.0')), ('tools', dict(layout='pinned layout recipe')),
            ('intent', self.intent),
            ('bounds', dict(case='nominal', quantity='delay', unit='ns', endpoint='sram.CLK',
                            minimum='0', maximum='1')),
        ):
            path = self.selected/f'{key}.json'
            write_json(path, data)
            selection[key] = identity(path, self.selected)
        selection['kit']['release'] = '2.0'
        self.selection = selection

        for component, master in (
            ('top', 'Die'), ('ldo', 'Regulator'), ('sram', 'Memory'),
            ('converter', 'Converter'), ('pad_ring', 'PowerPad'),
        ):
            source = self.selected/f'{component}.input'
            source.write_text(f'{component} input revision 1\n', encoding='utf-8')
            selection['components'][component] = dict(master=master, source=identity(source, self.selected))
            ports = {name: record['pins'] for name, record in masters.items() if record['component'] == component}
            if component == 'top':
                rows = [f'.subckt {master} {" ".join(top_ports)}']
                for instance, record in plan.items():
                    cell = record['master']
                    nodes = [pin_nets.get(f'{instance}.{pin}', f'{instance}_{pin}') for pin in masters[cell]['pins']]
                    rows.append(' '.join([f'X{instance}', *nodes, cell]))
                cdl = '\n'.join([*rows, f'.ends {master}', ''])
            else:
                cdl = ''.join(f'.subckt {name} {" ".join(pins)}\n.ends {name}\n' for name, pins in ports.items())
            self.add_view(component, 'cdl', 'cdl', cdl.encode())
            self.add_view(component, 'gds', 'gds', f'miniature {component} layout\n'.encode())
        self.add_view('sram', 'timing', 'lib', b'miniature timing view\n')
        self.add_view('sram', 'rc', 'spef', b'miniature SRAM RC\n')
        self.add_view('top', 'rc', 'spef', b'miniature die RC\n')

        rc_ports = dict(pin_nets)
        rc_ports.update({f'top.{port}': port for port in top_ports})
        extraction = selection['views']['top_rc']
        result = dict(case='nominal', quantity='delay', unit='ns', endpoint='sram.CLK', value='0.25',
                      bound_source=selection['bounds']['sha256'], rc_sha256=extraction['sha256'],
                      layout_sha256=extraction['layout_sha256'],
                      rc_selection_sha256=record_digest({'top_rc': extraction}))
        self.handoff = deepcopy(dict(
            schema=1, release='2.0', projection=dict(release='2.0', status='unavailable'),
            kit_sha256=selection['kit']['sha256'], tools_sha256=selection['tools']['sha256'],
            top='Die', views=selection['views'], geometry={k: geometry[k] for k in ('units', 'dbu_nm', 'grid', 'die')},
            instances=instances, top_ports=top_ports, nets=nets, opens=opens, electrical=electrical,
            rc=dict(ports=rc_ports, loads={k: [v] for k, v in loads.items()},
                    routes={k: [v] for k, v in routes.items()}, result=result),
        ))
        self.write()

    def add_view(self, component, kind, suffix, contents):
        path = Path('views')/f'{component}.{suffix}'
        for root in (self.bundle, self.selected):
            (root/path).parent.mkdir(exist_ok=True)
            (root/path).write_bytes(contents)
        entry = dict(component=component, kind=kind, **identity(self.selected/path, self.selected))
        if kind == 'rc':
            entry['layout_sha256'] = self.selection['views'][f'{component}_gds']['sha256']
        self.selection['views'][f'{component}_{kind}'] = entry
        self.repin_generation(entry)

    def repin_generation(self, entry):
        component = entry['component']
        inputs = dict(release='2.0', kit=self.selection['kit']['sha256'], tools=self.selection['tools']['sha256'],
                      source=self.selection['components'][component]['source']['sha256'],
                      component=component, kind=entry['kind'])
        if 'layout_sha256' in entry:
            inputs['layout'] = entry['layout_sha256']
        entry['generated_from'] = record_digest(inputs)

    def write(self):
        write_json(self.bundle/'handoff.json', self.handoff)
        write_json(self.selected/'selection.json', self.selection)

    def replace_view(self, key, contents):
        entry = self.handoff['views'][key]
        path = self.bundle/entry['path']
        path.write_bytes(contents)
        entry.update(identity(path, self.bundle))
        self.repin_generation(entry)

    def replace_selected_cdl(self, component, contents):
        key = f'{component}_cdl'
        entry = self.selection['views'][key]
        path = self.selected/entry['path']
        path.write_bytes(contents)
        entry.update(identity(path, self.selected))
        source = self.selection['components'][component]['source']
        source_path = self.selected/source['path']
        source_path.write_bytes(b'miniature CDL source\n' + contents)
        source.update(identity(source_path, self.selected))
        self.replace_view(key, contents)
        for record in (self.selection, self.handoff):
            for view in record['views'].values():
                if view['component'] == component:
                    self.repin_generation(view)
        if component == 'top':
            self.select_current_result()

    def select_current_result(self):
        key = self.intent['rc']['result_view']
        self.handoff['rc']['result']['rc_selection_sha256'] = record_digest({key: self.selection['views'][key]})

    def change_selection(self, key, data):
        receipt = self.selection[key]
        path = self.selected/receipt['path']
        write_json(path, data)
        receipt.update(identity(path, self.selected))

    def duplicate_slot(self):
        self.handoff['instances']['hv_second']['pad']['slot'] = 0

    def verify(self):
        return contract.verify(self.bundle, selection_dir=self.selected)


class DieHandoffTests(unittest.TestCase):
    def setUp(self):
        (ROOT/'build').mkdir(exist_ok=True)
        temporary = self.enterContext(TemporaryDirectory(dir=ROOT/'build'))
        self.root = Path(temporary)
        self.fixture = Fixture(self.root)
        self.handoff = self.fixture.handoff

    def expect(self, status, *messages, write=True):
        if write:
            self.fixture.write()
        actual, diagnostics = self.fixture.verify()
        self.assertEqual(status, actual, diagnostics)
        self.assertEqual(bool(status), bool(diagnostics))
        joined = '\n'.join(diagnostics)
        for message in messages:
            self.assertIn(message, joined)
        if status == 2:
            self.assertNotIn('duplicate occupancy', joined)
        return joined

    def test_conforming_bundle_and_repeated_supply_pads(self):
        self.assertTrue({'hv_first.PLATE', 'hv_second.PLATE'} <= set(self.handoff['nets']['VIO']['pins']))
        self.expect(0)

    def test_main_with_local_selection(self):
        self.fixture.selected.rename(self.fixture.bundle/'selected')
        argv = [str(self.fixture.bundle)]
        diagnostics = StringIO()
        with redirect_stderr(diagnostics):
            self.assertEqual(contract.main(argv), 0, diagnostics.getvalue())
        self.assertEqual(diagnostics.getvalue(), '')
        self.fixture.duplicate_slot()
        write_json(self.fixture.bundle/'handoff.json', self.handoff)
        with redirect_stderr(diagnostics):
            self.assertEqual(contract.main(argv), 1, diagnostics.getvalue())
        self.assertIn('north slot 0', diagnostics.getvalue())

    def test_duplicate_slot(self):
        self.fixture.duplicate_slot()
        self.expect(1, 'north slot 0: duplicate occupancy by hv_first and hv_second')

    def test_side_capacity_plate_and_block_clearance(self):
        self.handoff['instances']['gpio']['pad'].update(slot=9, label='WRONG')
        self.handoff['instances']['sram']['bounds'][0] = 21
        self.expect(1, 'gpio: east slot 9 outside capacity', 'gpio: plate label expected CLK_IN',
                    'sram: origin or bounds off grid', 'Block sram overlaps or lies outside the ring')

    def test_swapped_equal_width_bus_bits(self):
        for bit in (0, 1):
            name = f'DATA[{bit}]'
            net = self.handoff['nets'][name]
            pin_name = f'D[{1-bit}]'
            endpoint = f'sram.{pin_name}'
            net['pins'][1] = endpoint
            path, = net['paths'].values()
            target = next(pin['at'] for pin in self.handoff['instances']['sram']['pins'] if pin['name'] == pin_name)
            start = path['points'][0]
            path.update(to=endpoint, points=[start, [target[0], start[1]], target])
            self.handoff['electrical']['signals'][name]['sinks'] = [endpoint]
            self.handoff['rc']['ports'][endpoint] = name
        self.expect(1, 'DATA[0]: unexpected connection to sram.D[1] (expected on DATA[1])',
                    'DATA[1]: unexpected connection to sram.D[0] (expected on DATA[0])')

    def test_pinned_cdl_swapped_bus_bits(self):
        entry = self.fixture.selection['views']['top_cdl']
        path = self.fixture.selected/entry['path']
        changed = path.read_bytes().replace(b'Xsram VCORE VSSC DATA[1] DATA[0]', b'Xsram VCORE VSSC DATA[0] DATA[1]')
        self.fixture.replace_selected_cdl('top', changed)
        self.expect(1, 'top CDL sram.D[0]: expected DATA[0], found DATA[1]',
                    'top CDL sram.D[1]: expected DATA[1], found DATA[0]')

    def test_conflicting_cdl_master_preempts_placement(self):
        entry = self.fixture.selection['views']['top_cdl']
        original = (self.fixture.selected/entry['path']).read_bytes()
        master = b'.subckt DownShift A Y VDDIO VDDC VSSIO VSSC\n.ends DownShift\n'
        self.fixture.replace_selected_cdl('top', original + master)
        self.expect(0)
        self.fixture.replace_selected_cdl('top', original + master.replace(b'A Y', b'Y A'))
        self.fixture.duplicate_slot()
        self.expect(2, 'conflicting CDL interface for DownShift', 'top and pad_ring')

    def test_ordered_master_pins(self):
        pins = self.handoff['instances']['sram']['pins']
        pins[2], pins[3] = pins[3], pins[2]
        self.expect(1, 'sram.D[1]: pin order at position 3, found sram.D[0]',
                    'sram.D[0]: pin order at position 4, found sram.D[1]')

    def test_rail_bridge(self):
        self.handoff['nets']['VIO']['pins'].append('sram.VDD')
        self.expect(1, 'VIO: bridged rails VCORE, VIO', 'sram.VDD')

    def test_regulated_rail_second_source(self):
        self.handoff['electrical']['rails']['VCORE']['producers'].append('hv_second.PLATE')
        self.expect(1, 'VCORE: regulated rail requires one producer', 'hv_second.PLATE')

    def test_rail_missing_return_and_ties(self):
        self.handoff['electrical']['rails']['VSSC']['returns'].remove('sram.VSS')
        self.handoff['electrical']['rails']['VCORE']['wells'].clear()
        self.handoff['electrical']['rails']['VIO']['clamps'].clear()
        self.expect(1, 'rails.VSSC: missing returns pin sram.VSS', 'rails.VCORE: missing wells pin conv.WELL',
                    'rails.VIO: missing clamps pin gpio.CLAMP')

    def test_direct_io_signal_to_core(self):
        self.handoff['nets']['CLK_IN']['pins'][1] = 'sram.CLK'
        self.expect(1, 'CLK_IN: direct io to core crossing at sram.CLK; shifter required')

    def test_routed_shifter_bypass(self):
        self.handoff['nets']['CLK_IN']['paths']['wire_4_0']['points'] = [
            [230, 170], [230, 82], [94, 82], [94, 122], [166, 122],
        ]
        self.expect(1, 'CLK_CORE.wire_5_0 and CLK_IN.wire_4_0', 'electrical contact on metal2',
                    'route contact between CLK_CORE and CLK_IN: direct io to core crossing at sram.CLK',
                    'connected to gpio.PLATE')

    def test_route_crossing_on_different_layers_and_via_landing(self):
        self.fixture.intent['geometry']['metals'].append('metal3')
        self.fixture.change_selection('intent', self.fixture.intent)
        net = self.handoff['nets']['CLK_IN']
        path = net['paths']['wire_4_0']
        net['layers'] = ['metal1', 'metal3']
        path['points'] = [[230, 170], [230, 90], [82, 90], [82, 116], [166, 116], [166, 122]]
        self.expect(0)
        path['points'][2:4] = [[94, 90], [94, 116]]
        self.expect(1, 'electrical contact on metal2', 'route contact between CLK_CORE and CLK_IN',
                    'crossing at sram.CLK')

    def test_bypass_net_in_handoff(self):
        nets = self.handoff['nets']
        signals = self.handoff['electrical']['signals']
        for name in ('Bypass', '0'):
            with self.subTest(name=name):
                nets[name] = dict(pins=['gpio.PLATE', 'sram.CLK'], layers=['metal1', 'metal2'], paths={})
                signals[name] = dict(domain='io', source='gpio.PLATE', sinks=['sram.CLK'])
                self.expect(1, f'{name}: direct io to core crossing at sram.CLK', 'connected to gpio.PLATE')
                del nets[name]
                del signals[name]

    def test_bypass_net_in_pinned_top_cdl(self):
        entry = self.fixture.selection['views']['top_cdl']
        original = (self.fixture.selected/entry['path']).read_bytes()
        for name in ('Bypass', '0'):
            with self.subTest(name=name):
                node = name.encode()
                cdl = original.replace(b'CLK_CORE sram_SPARE Memory', node + b' sram_SPARE Memory')
                cdl = cdl.replace(b'Xgpio CLK_IN ', b'Xgpio ' + node + b' ')
                self.fixture.replace_selected_cdl('top', cdl)
                self.expect(1, f'top CDL {name}: direct io to core crossing at sram.CLK', 'connected to gpio.PLATE')

    def test_global_ground_conductive_bypass_in_selected_blocks(self):
        pad = self.fixture.selection['views']['pad_ring_cdl']
        path = self.fixture.selected/pad['path']
        cdl = path.read_bytes().replace(b'.ends DataPad', b'Rplate PLATE 0 0.001\n.ends DataPad')
        self.fixture.replace_selected_cdl('pad_ring', cdl)
        self.expect(0)

        memory = b'.subckt Memory VDD VSS D[1] D[0] CLK SPARE\n%s\n.ends Memory\n'
        self.fixture.replace_selected_cdl('sram', memory % b'Rclk local CLK 0.001\nCground local 0 1p')
        self.expect(0)
        for element in (
            b'Rclk 0 CLK 0.001',
            b'Xclk CLK 0 res_poly W=0.1 L=0.5',
            b'Xclk CLK 0 IND_SPIRAL params: DOUT=20 W=1 S=1 N=2',
            b'Lclk CLK 0 1n',
            b'Vclk CLK 0 DC 0',
        ):
            with self.subTest(element=element):
                self.fixture.replace_selected_cdl('sram', memory % element)
                self.expect(1, 'top CDL 0 and CLK_CORE and CLK_IN: shorted intended nets',
                            'direct io to core crossing at sram.CLK', 'connected to gpio.PLATE')
        contact = b'.subckt ClockContact CLK\nRclk 0 CLK 0.001\n.ends ClockContact\n'
        self.fixture.replace_selected_cdl('sram', contact + memory % b'Xfeed CLK ClockContact')
        self.expect(1, 'top CDL 0 and CLK_CORE and CLK_IN: direct io to core crossing at sram.CLK',
                    'connected to gpio.PLATE')

    def test_nonconductive_cdl_primitives(self):
        self.fixture.replace_selected_cdl('pad_ring', (
            b'.subckt PowerPad PLATE\n.ends PowerPad\n'
            b'.subckt DataPad PLATE CLAMP\nRplate PLATE 0 0.001\n.ends DataPad\n'
            b'.subckt DownShift A Y VDDIO VDDC VSSIO VSSC\n.ends DownShift\n'
        ))
        self.fixture.replace_selected_cdl('sram', (
            b'.subckt Memory VDD VSS D[1] D[0] CLK SPARE\n'
            b'Cclk CLK 0 1p\nDclk CLK 0 model\nMclk CLK CLK 0 0 nfet_core\n'
            b'Xdiode CLK 0 dio_np\nXdiode2 0 CLK dio_pn\nXvar CLK 0 var_nmos\n'
            b'Xmom CLK 0 cap_mom\nXmos CLK CLK 0 0 nfet_core_x\n.ends Memory\n'
        ))
        self.expect(0)

    def test_cdl_bridged_supply_rails(self):
        self.fixture.replace_selected_cdl('ldo', (
            b'.subckt Regulator VIN VOUT VSS EN\nRbridge VIN VOUT 0.001\n.ends Regulator\n'
        ))
        self.expect(1, 'top CDL VCORE and VIO: shorted intended nets', 'ldo.VIN', 'ldo.VOUT')

    def test_cdl_bridged_returns_and_rail_to_signal_short(self):
        entry = self.fixture.selection['views']['pad_ring_cdl']
        original = (self.fixture.selected/entry['path']).read_bytes()
        for element, nets, pins in (
            (b'Rio VSSIO 0 0.001\nRcore 0 VSSC 0.001', '0 and VSSC and VSSIO', ('shift.VSSIO', 'shift.VSSC')),
            (b'Rbridge VDDIO Y 0.001', 'CLK_CORE and VIO', ('shift.VDDIO', 'shift.Y')),
        ):
            with self.subTest(element=element):
                cdl = original.replace(b'.ends DownShift', element + b'\n.ends DownShift')
                self.fixture.replace_selected_cdl('pad_ring', cdl)
                self.expect(1, f'top CDL {nets}: shorted intended nets', *pins)

    def test_cdl_shorted_bus_bits(self):
        entry = self.fixture.selection['views']['top_cdl']
        original = (self.fixture.selected/entry['path']).read_bytes()
        cdl = original.replace(b'.ends Die', b'Rbits DATA[0] DATA[1] 0.001\n.ends Die')
        self.fixture.replace_selected_cdl('top', cdl)
        self.expect(1, 'top CDL DATA[0] and DATA[1]: shorted intended nets', 'sram.D[0]', 'sram.D[1]')

    def test_cdl_conductive_ties_to_intended_open(self):
        entry = self.fixture.selection['views']['top_cdl']
        original = (self.fixture.selected/entry['path']).read_bytes()
        local = b'Rstub sram_SPARE local 0.001\nCgap local VCORE 1p\n'
        self.fixture.replace_selected_cdl('top', original.replace(b'.ends Die', local + b'.ends Die'))
        self.expect(0)

        for target in ('VCORE', 'ldo_EN', '0'):
            with self.subTest(target=target):
                tie = f'Rtie sram_SPARE {target} 0.001\n'.encode()
                self.fixture.replace_selected_cdl('top', original.replace(b'.ends Die', tie + b'.ends Die'))
                diagnostics = self.expect(1, f'top CDL sram.SPARE: intended open is connected to {target}')
                if target == 'ldo_EN':
                    self.assertIn('top CDL ldo.EN: intended open is connected to sram_SPARE', diagnostics)

    def test_nested_cdl_case_collisions_preempt_placement(self):
        stub = b'.subckt Stub CLK\nRtap CLK local 1\n.ends Stub\n'
        memory = b'.subckt Memory VDD VSS D[1] D[0] CLK SPARE\n%s\n.ends Memory\n'
        self.fixture.replace_selected_cdl('sram', stub + memory % b'Xtap CLK Stub\nRtap CLK LOCAL 1')
        self.expect(0)
        for body, message in (
            (b'Xtap CLK Stub\nXTAP CLK Stub', 'Memory.XTAP: case collision between Xtap and XTAP'),
            (b'Ra CLK Local 1\nRb LOCAL CLK 1', 'Memory.Rb: case collision between Local and LOCAL'),
            (b'Rc clk 0 1', 'Memory.Rc: case collision between CLK and clk'),
        ):
            with self.subTest(body=body):
                self.fixture.replace_selected_cdl('sram', stub + memory % body)
                self.expect(2, message)
                self.fixture.duplicate_slot()
                self.expect(2, message)
                self.handoff['instances']['hv_second']['pad']['slot'] = 1

    def test_nested_cdl_formal_port_case_collision_preempts_placement(self):
        entry = self.fixture.selection['views']['sram_cdl']
        original = (self.fixture.selected/entry['path']).read_bytes()
        self.fixture.replace_selected_cdl('sram', original + b'.subckt Stub Local\n+ LOCAL\n.ends Stub\n')
        self.expect(2, 'Stub: case collision between Local and LOCAL')
        self.fixture.duplicate_slot()
        self.expect(2, 'Stub: case collision between Local and LOCAL')

    def test_nested_cdl_unresolved_call_preempts_placement(self):
        cdl = (b'.subckt Stub CLK\n.ends Stub\n'
               b'.subckt Memory VDD VSS D[1] D[0] CLK SPARE\nXtap CLK Stub\n.ends Memory\n')
        self.fixture.replace_selected_cdl('sram', cdl)
        self.expect(0)
        self.fixture.replace_selected_cdl('sram', cdl.replace(b'Xtap CLK Stub', b'Xtap CLK MissingStub'))
        self.expect(2, 'Memory.Xtap: unresolved subcircuit target MissingStub')
        self.fixture.duplicate_slot()
        self.expect(2, 'Memory.Xtap: unresolved subcircuit target MissingStub')

    def test_unsupported_cdl_element_preempts_placement(self):
        self.fixture.replace_selected_cdl('sram', (
            b'.subckt Memory VDD VSS D[1] D[0] CLK SPARE\nBunknown CLK 0 V=0\n.ends Memory\n'
        ))
        self.expect(2, 'Memory.Bunknown: unsupported CDL element')
        self.fixture.duplicate_slot()
        self.expect(2, 'Memory.Bunknown: unsupported CDL element')

    def test_reversed_shifter(self):
        change = self.handoff['electrical']['shifters']['shift']
        change.update(input='shift.Y', output='shift.A', from_domain='core', to_domain='io')
        self.expect(1, 'shifters.shift.input: expected shift.A, found shift.Y',
                    'shifters.shift.from_domain: expected io, found core')

    def test_dropped_pin_and_moved_waypoint(self):
        pins = self.handoff['instances']['sram']['pins']
        pins[:] = [pin for pin in pins if pin['name'] != 'SPARE']
        path = next(iter(self.handoff['nets']['DATA[0]']['paths'].values()))
        path['points'][-1] = [10, 10]
        self.expect(1, 'sram.SPARE: missing required pin', 'DATA[0]: segment does not reach sram.D[0]')

    def test_stale_extraction_after_repinning_layout(self):
        self.fixture.replace_view('sram_gds', b'new SRAM placement and geometry')
        self.fixture.duplicate_slot()
        self.expect(2, 'handoff.views.sram_rc: stale RC layout digest')

    def test_rc_double_and_missing_ownership_and_port(self):
        rc = self.handoff['rc']
        rc['loads']['sram.CLK'].append('top')
        rc['routes'].pop('wire_0_0')
        rc['ports'].pop('top.VIO')
        self.expect(1, 'RC loads.sram.CLK: expected one owner', 'RC routes.wire_0_0: expected one owner',
                    'RC port top.VIO: expected net VIO')

    def test_missing_result(self):
        self.handoff['rc'].pop('result')
        self.expect(1, 'electrical result nominal at sram.CLK: unavailable (missing result)')

    def test_result_without_extraction_selection(self):
        self.handoff['rc']['result'].pop('rc_selection_sha256')
        self.expect(1, 'electrical result nominal at sram.CLK: unavailable (different rc_selection_sha256)')

    def test_result_from_different_tool_selection(self):
        self.fixture.change_selection('tools', dict(layout='another pinned layout recipe'))
        self.handoff['tools_sha256'] = self.fixture.selection['tools']['sha256']
        for record in (self.fixture.selection, self.handoff):
            for view in record['views'].values():
                self.fixture.repin_generation(view)
        self.expect(1, 'electrical result nominal at sram.CLK: unavailable (different rc_selection_sha256)')
        self.fixture.select_current_result()
        self.expect(0)

    def test_result_from_different_extraction_view_with_identical_bytes(self):
        entry = self.fixture.selection['views']['top_rc']
        alternate = 'top_rc_repeat'
        path = 'views/top-repeated.spef'
        for root, record in ((self.fixture.selected, self.fixture.selection), (self.fixture.bundle, self.handoff)):
            (root/path).write_bytes((root/entry['path']).read_bytes())
            record['views'][alternate] = entry | identity(root/path, root)
        self.fixture.intent['rc']['result_view'] = alternate
        self.fixture.change_selection('intent', self.fixture.intent)
        self.expect(1, 'electrical result nominal at sram.CLK: unavailable (different rc_selection_sha256)')
        self.fixture.select_current_result()
        self.expect(0)

    def test_differently_selected_result(self):
        result = self.handoff['rc']['result']
        result.update(case='slow', unit='ps', endpoint='conv.Q[0]', bound_source='0'*64,
                      rc_sha256=self.handoff['views']['sram_rc']['sha256'], layout_sha256='1'*64)
        self.expect(1, 'unavailable (different case, unit, endpoint, bound_source, rc_sha256, layout_sha256)')

    def test_result_outside_pinned_bound(self):
        self.handoff['rc']['result']['value'] = '1.1'
        self.expect(1, 'sram.CLK: 1.1 ns outside [0, 1]')

    def test_donor_swap_with_rewritten_handoff_digest(self):
        self.fixture.duplicate_slot()
        donor = self.fixture.selected/self.fixture.selection['views']['converter_gds']['path']
        self.fixture.replace_view('ldo_gds', donor.read_bytes())
        self.expect(2, 'handoff.views.ldo_gds: view differs from installed role or identity')

    def test_installed_digest_and_generating_input_mismatch(self):
        self.fixture.duplicate_slot()
        entry = self.fixture.selection['views']['sram_timing']
        path = self.fixture.selected/entry['path']
        original = path.read_bytes()
        path.write_bytes(original + b'changed')
        self.expect(2, 'selection.views.sram_timing:', 'digest mismatch')
        path.write_bytes(original)
        self.handoff['views']['sram_timing']['generated_from'] = 'a'*64
        self.expect(2, 'handoff.views.sram_timing: generating-input digest mismatch')

    def test_source_input_bytes_changed(self):
        self.fixture.duplicate_slot()
        entry = self.fixture.selection['components']['ldo']['source']
        (self.fixture.selected/entry['path']).write_text('different generating input', encoding='utf-8')
        self.expect(2, 'selection.components.ldo.source:', 'digest mismatch')

    def test_bad_json_preempts_placement(self):
        self.fixture.duplicate_slot()
        self.fixture.write()
        path = self.fixture.bundle/'handoff.json'
        original = path.read_bytes()
        for label, modified in (
            ('JSON exceeds 1 MiB', original + b' ' * contract.MAX_JSON),
            ('JSON nesting exceeds 24', original[:-1] + b', "deep":' + b'['*25 + b'0' + b']'*25 + b'}'),
            ('duplicate JSON key', original[:-1] + b', "schema": 1}'),
            ('non-finite number', original.replace(b'"0.25"', b'NaN')),
            ('decimal is non-finite or out of range', original.replace(b'"0.25"', b'1e101')),
        ):
            with self.subTest(label=label):
                path.write_bytes(modified)
                self.expect(2, label, write=False)

    def test_name_collisions_preempt_placement(self):
        self.fixture.duplicate_slot()
        original = deepcopy(self.handoff)
        for category in ('pin', 'net', 'instance'):
            with self.subTest(category=category):
                self.handoff.clear()
                self.handoff.update(deepcopy(original))
                if category == 'pin':
                    self.handoff['instances']['sram']['pins'].append(dict(name='clk', at=[86, 82]))
                elif category == 'net':
                    self.handoff['nets']['vio'] = self.handoff['nets']['VIO']
                else:
                    self.handoff['instances']['SRAM'] = self.handoff['instances']['sram']
                self.expect(2, 'case collision')

    def test_malformed_coordinates_units_and_required_metadata_preempt_placement(self):
        self.fixture.duplicate_slot()
        original = deepcopy(self.handoff)
        for key, replacement, diagnostic in (
            ('die', [True, 200], 'handoff.geometry.die[0]'),
            ('grid', 0, 'handoff.geometry.grid'),
            ('units', 'um', 'handoff.geometry.units'),
            ('dbu_nm', '1e999999999999999999999', 'handoff.geometry.dbu_nm'),
        ):
            with self.subTest(key=key):
                self.handoff['geometry'] = original['geometry'] | {key: replacement}
                self.expect(2, diagnostic)
        self.handoff['geometry'] = original['geometry']
        self.handoff['instances']['gpio']['pad'].pop('center')
        self.expect(2, 'handoff.instances.gpio.pad: missing fields center')

    def test_wrong_release_projection_preempts_placement(self):
        self.fixture.duplicate_slot()
        self.handoff['projection'] = dict(release='1.3', status='pass')
        self.expect(2, 'release projection mismatch')
        self.handoff['projection']['release'] = '2.0'
        self.expect(2, 'fixture cannot publish a status row')
        self.handoff['projection']['status'] = 'unavailable'
        self.handoff['release'] = '1.3'
        self.expect(2, 'handoff.release: expected release 2.0')

    def test_earlier_installed_kit_with_rewritten_digest_preempts_placement(self):
        self.fixture.duplicate_slot()
        kit = self.fixture.selected/'kit.json'
        write_json(kit, dict(version='1.3'))
        self.fixture.selection['kit'].update(identity(kit, self.fixture.selected))
        self.handoff['kit_sha256'] = self.fixture.selection['kit']['sha256']
        self.expect(2, 'selection.kit: installed release mismatch')

    def test_traversal_and_symlink_escape_preempt_placement(self):
        self.fixture.duplicate_slot()
        entry = self.handoff['views']['top_gds']
        name = entry['path']
        entry['path'] = '../selected/' + name
        self.expect(2, 'handoff.views.top_gds: unsafe relative path')
        entry['path'] = name
        path = self.fixture.bundle/name
        path.unlink()
        path.symlink_to(self.fixture.selected/name)
        self.expect(2, 'handoff.views.top_gds: cannot open')
        path.unlink()
        view_dir = path.parent
        view_dir.rename(self.fixture.bundle/'moved-views')
        view_dir.symlink_to(self.fixture.selected/'views', target_is_directory=True)
        self.expect(2, 'cannot open views/')
