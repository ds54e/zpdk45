# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exercise the die handoff with synthetic layout and extraction observations."""
from collections import Counter, defaultdict
from dataclasses import replace
from hashlib import sha256
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from checks.mixed import v20_die_assembly as die
from checks.top import v20_preflight as planning
from generators.io.cells import SPECS
from generators.top.description import ROTATIONS, SIDES, ring
from tools.zpdk45_lvs import mixed_reference


def leaf(instance, cell, ports, body=''):
    cards = f'{body}\n' if body else ''
    text = f'.subckt {cell} {" ".join(ports)}\n{cards}.ends {cell}\n'
    return planning.BlockCDL(instance, cell, text, ports, 'synthetic assembly fixture')


def leaf_evidence(blocks):
    leaves, approved = {}, {}
    for block in blocks:
        layout = f'Synthetic layout for {block.cell}\n'.encode()
        cdl = block.text.encode()
        inputs = dict(cell=block.cell, layout_sha256=sha256(layout).hexdigest(), status=0)
        drc = json.dumps(dict(inputs, kind='drc')).encode()
        lvs = json.dumps(dict(inputs, kind='lvs', cdl_sha256=sha256(cdl).hexdigest())).encode()
        leaves[block.cell] = die.LeafEvidence(layout, cdl, drc, lvs)
        approved[block.cell] = dict(drc=sha256(drc).hexdigest(), lvs=sha256(lvs).hexdigest())
    return leaves, approved


def fixture(pass_devices=64):
    # Use the independent SRAM CDL already in the tree. The provisional
    # reference_plan CDL would regenerate SRAM capacitances with SciPy.
    sram_cdl = Path(planning.ROOT, 'checks/sram/core/reference.cdl').read_text(encoding='utf-8')
    macro = planning.BlockCDL('sram', 'ZPDK45_SRAM_4X2', sram_cdl,
                              {'CLK': 'sram_clk', 'CS': 'mem_cs', 'WE': 'mem_we',
                               'A[1]': 'addr_1', 'A[0]': 'addr_0', 'DIN[1]': 'write_1', 'DIN[0]': 'write_0',
                               'DOUT[1]': 'read_1', 'DOUT[0]': 'read_0', 'VDD': 'VREG1', 'VSS': 'VSS_CORE'},
                              'independent fixed SRAM reference CDL')
    with patch.object(planning, 'reference_cdl', return_value=(macro,)):
        base = planning.reference_plan()
    floor = planning.floorplan(base)
    slots = {row['name']: row['slot'] for rows in floor['slots'].values()
             for row in rows if 'name' in row}
    pads = tuple(replace(pad, slot=slots[pad.name],
                         cell={'core_return_a': 'IO_CVSS', 'core_return_b': 'IO_CVSS',
                               'io10_feed_a': 'IO_CVDD', 'io10_feed_b': 'IO_CVDD'}.get(pad.name, pad.cell))
                 for pad in base.pads)
    footprints = tuple(replace(block, name={'sram_controller': 'controller', 'sram_macro': 'sram'}
                               .get(block.name, block.name)) for block in base.blocks)

    # Build the independently intended leaf port maps, including both ends of
    # the SRAM bus. The extracted observations below have their own names.
    ldo = leaf('ldo', 'LDO', dict(VIN='VDD_LDO_IN', VOUT='VREG1', VSS='VSS_CORE', ENABLE='ldo_enable'),
               'Xleft VOUT ENABLE VIN LDO_PASS_LEFT\nXright VOUT ENABLE VIN LDO_PASS_RIGHT')
    stages = {}
    for cell, count in (('LDO_PASS_LEFT', pass_devices // 2),
                        ('LDO_PASS_RIGHT', pass_devices - pass_devices // 2)):
        stages[cell] = (f'.subckt {cell} OUT CTRL IN\n'
                        f'Mpass OUT CTRL IN IN pfet_core W=2u L=50n M={count}\n.ends {cell}\n')
    ldo = replace(ldo, text=ldo.text + ''.join(stages.values()))
    core = (
        ldo,
        leaf('controller', 'SRAM_CONTROLLER', {
            'VDD': 'VREG1', 'VSS': 'VSS_CORE', 'CLK': 'controller_clk', 'RESET': 'controller_reset',
            'READBACK[0]': 'controller_readback_0', 'READBACK[1]': 'controller_readback_1',
            **{f'MEM_{pin}': net for pin, net in macro.ports.items() if pin not in ('VDD', 'VSS')},
        }, 'Mdrive MEM_CLK CLK VSS VSS nfet_core W=200n L=50n M=8'),
        macro,
        leaf('converter', 'CONVERTER', dict(
            VDD='VREG1', VSS='VSS_CORE', VIN='converter_vin', VRAMP='converter_vramp', IBIAS='converter_ibias',
            CLK='converter_clk', RST_N='converter_rst_n', START='converter_start', RAMP_EN='converter_ramp_en',
            DONE='converter_done', DATA0='converter_data0', DATA1='converter_data1',
            DATA2='converter_data2', DATA3='converter_data3',
        ), 'Mcompare VIN VRAMP VSS VSS nfet_core W=200n L=50n'),
    )
    placements = [dict(instance=pad.name, side=pad.side, slot=pad.slot, cell=pad.cell or 'IO_ANA')
                  for pad in pads]
    pad_by_name = {pad.name: pad for pad in pads}
    masters, sites = [], []
    connections = defaultdict(set)
    pitch = base.pitch_dbu
    side_by_rotation = dict(zip(ROTATIONS, SIDES, strict=True))
    for place in ring(floor['die_dbu'], placements, pitch):
        pad = pad_by_name.get(place.instance)
        span = SPECS[place.cell][0]
        x, y = place.origin
        length = span * pitch
        rotation = ROTATIONS.index(place.orientation)
        bounds = ((x, y, x + length, y + pitch), (x - pitch, y, x, y + length),
                  (x - length, y - pitch, x, y), (x, y - length, x + pitch, y))
        side = side_by_rotation[place.orientation]
        cell, plate, ports = place.cell, None, {}
        slot = None
        if pad is not None:
            slot = pad.slot
            if pad.cell is None:
                cell = {'ldo': 'LDO_FEED', 'io18': f'IO18_{pad.direction.upper()}'}[pad.domain]
            terminal = SPECS.get(cell, (1, None, 'PAD'))[2]
            a, b = base.plate_center_dbu
            dx, dy = ((a, b), (-b, a), (-a, -b), (b, -a))[rotation]
            plate = die.Plate(pad.name, pad.net, pad.net, (x + dx, y + dy))
            ports[terminal] = pad.net
            connections[pad.net].add(pad.name)
            if pad.kind == 'signal':
                power = ('VDD_IO18', 'VSS_IO18') if pad.domain == 'io18' else ('VDD_IO10', 'VSS_CORE')
                for pin, net in zip(('CLAMP_VDD', 'CLAMP_VSS'), power, strict=True):
                    ports[pin] = net
                    connections[net].add(f'{pad.name}.{pin}')
        else:
            if place.instance.startswith('fill_'):
                slot = int(place.instance.rsplit('_', 1)[1])
            ports.update(VDD='VDD_IO10', VSS='VSS_CORE')
            for port, net in ports.items():
                connections[net].add(f'{place.instance}.{port}')
        masters.append(leaf(place.instance, cell, ports))
        sites.append(die.RingSite(place.instance, side, slot, cell, place.orientation,
                                  bounds[rotation], span, plate))

    cdl = (*core, *masters)
    plan = replace(base, die_dbu=floor['die_dbu'], pads=pads, blocks=footprints, cdl=cdl)
    for block in core:
        for port, net in block.ports.items():
            connections[net].add(f'{block.instance}.{port}')
    for segment in base.segments:
        connections[segment.rail].update((segment.start, segment.end))
    # The segment paths and physical readback use one spelling per terminal.
    components = tuple(tuple(sorted({node.casefold() for node in nodes})) for nodes in connections.values())
    # Walk the perimeter east from the northwest corner, then south, west and north.
    perimeter = [site.instance for side in ('north', 'east', 'south', 'west')
                 for site in sorted((site for site in sites if site.side == side),
                                    key=lambda site: -1 if site.slot is None else site.slot)]
    seams = tuple(zip(perimeter, perimeter[1:] + perimeter[:1], strict=True))
    core_cells = {definition.instance: definition.cell for definition in core}
    blocks = tuple(die.PlacedBlock(block.name, core_cells[block.name], block.orientation, block.origin,
                                   planning.transformed(replace(block, clearance=0)))
                   for block in footprints)
    leaves, approved = leaf_evidence(cdl)
    devices = Counter()
    # The LDO calls each stage once. Read those separately so the inventory
    # can represent the deliberate over-limit case before parallel devices merge.
    reference_cdls = {block.cell: block.text for block in core if block != ldo} | stages
    for cell, text in reference_cdls.items():
        reference, _, _ = mixed_reference(text, cell)
        for device in reference['devices']:
            devices[device['device']] += int(device['parameters'].get('M', 1))
    devices = dict(devices)
    observed = die.Assembly(plan.die_dbu, pitch, blocks, tuple(sites), seams, base.segments, leaves,
                            die.DRC(True, {'PRJ.DENSITY.1': 3}),
                            die.LVS(True, True, devices, dict(devices), components))
    return plan, observed, approved


class DieAssemblyContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.plan, cls.observed, cls.approved = fixture()

    def verify(self, observed):
        return die.verify_assembly(self.plan, observed, self.approved)

    def reject(self, observed, status, code, detail):
        result = self.verify(observed)
        self.assertEqual((result['status'], result.get('code')), (status, code), result)
        self.assertIn(detail, result['detail'])
        return result

    def replace_site(self, name, **changes):
        return replace(self.observed, ring=tuple(replace(site, **changes) if site.instance == name else site
                                                 for site in self.observed.ring))

    def with_components(self, groups, *, independent_match=False):
        return replace(self.observed,
                       lvs=replace(self.observed.lvs, components=tuple(tuple(group) for group in groups),
                                   reference_match=independent_match))

    def with_approved_receipt(self, master, kind, receipt):
        leaf = replace(self.observed.leaves[master], **{kind: receipt})
        observed = replace(self.observed, leaves=self.observed.leaves | {master: leaf})
        approved = self.approved | {master: self.approved[master] | {kind: sha256(receipt).hexdigest()}}
        return observed, approved

    def with_reference_card(self, master, card):
        cdl = tuple(replace(block, text=block.text.replace(f'.ends {master}', f'{card}\n.ends {master}'))
                    if block.cell == master else block for block in self.plan.cdl)
        leaves, approved = leaf_evidence(cdl)
        return replace(self.plan, cdl=cdl), replace(self.observed, leaves=leaves), approved

    def check_outcome(self, plan, observed, approved, status, code):
        result = die.verify_assembly(plan, observed, approved)
        self.assertEqual((result['status'], result.get('code')), (status, code), result)
        return result

    def test_clean_four_subsystem_assembly(self):
        result = self.verify(self.observed)
        self.assertEqual(result['status'], 0, result)
        self.assertEqual(result['floorplan']['die_dbu'], (1_200_000, 1_080_000))
        self.assertEqual(result['floorplan']['capacity'], dict(north=8, west=7, south=8, east=7))
        self.assertEqual(result['density_warnings'], {'PRJ.DENSITY.1': 3})
        self.assertEqual(result['violations_by_rule'], {})
        self.assertEqual(result['lvs']['max_group'], 64)
        self.assertEqual(result['lvs']['parallel_limit'], 100)
        self.assertAlmostEqual(result['supply']['regulator']['output_peak_a'], 0.0045)
        self.assertEqual(set(result['supply']['rails']['VDD_IO10']['terminals']), {'io10_feed_a', 'io10_feed_b'})
        self.assertEqual(result['supply']['loads']['sram_macro']['return_rail'], 'VSS_CORE')
        self.assertEqual(result['supply']['loads']['io18_inputs']['return_rail'], 'VSS_IO18')

    def test_boundary_spacing_violation_and_restore(self):
        observed = replace(self.observed, drc=die.DRC(True, {'METAL1.2': 1, 'PRJ.DENSITY.1': 3}))
        result = self.reject(observed, 1, 'DRC', 'METAL1.2')
        self.assertEqual(result['violations_by_rule'], {'METAL1.2': 1})
        self.assertEqual(result['density_warnings'], {'PRJ.DENSITY.1': 3})
        self.assertEqual(self.verify(replace(observed, drc=self.observed.drc))['status'], 0)

    def test_cut_supply_via_opens_feed(self):
        groups = [tuple(node for node in group if node != 'sram.vdd') for group in self.observed.lvs.components]
        # Lose the last via into the SRAM pin. Its terminal remains visible
        # on a separate island. Device counts and placement are unchanged.
        observed = self.with_components([*groups, ('sram.vdd',)])
        self.reject(observed, 1, 'LVS_OPEN', 'vreg1')
        self.assertEqual(self.verify(replace(observed, lvs=self.observed.lvs))['status'], 0)

    def test_exchanged_converter_routes_at_fixed_slots_even_with_self_lvs_match(self):
        exchanged = {'converter.vin': 'converter.vramp', 'converter.vramp': 'converter.vin'}
        groups = [tuple(exchanged.get(node, node) for node in group) for group in self.observed.lvs.components]
        observed = self.with_components(groups)
        self.assertTrue(observed.lvs.generated_match)
        self.assertEqual(observed.ring, self.observed.ring)
        self.reject(observed, 1, 'PIN_ROUTE', 'converter_vin on converter_vin must connect to converter.VIN')
        self.reject(replace(observed, lvs=replace(observed.lvs, reference_match=True)),
                    1, 'PIN_ROUTE', 'converter.VIN')
        self.assertEqual(self.verify(replace(observed, lvs=self.observed.lvs))['status'], 0)

    def test_replaced_supply_pad_even_with_equal_lvs_device_counts(self):
        ground = next(site.plate for site in self.observed.ring if site.instance == 'core_return_a')
        for changes in (dict(cell='IO_CVDD'), dict(plate=replace(ground, net='VDD_IO10', label='VDD_IO10')),
                        dict(cell='IO_CVDD', plate=replace(ground, net='VDD_IO10', label='VDD_IO10'))):
            with self.subTest(changes=changes):
                observed = self.replace_site('core_return_a', **changes)
                self.assertTrue(observed.lvs.generated_match)
                self.assertEqual(observed.lvs.layout_devices, observed.lvs.reference_devices)
                self.reject(observed, 1, 'SUPPLY_PAD', 'VSS_CORE')
        self.assertEqual(self.verify(self.observed)['status'], 0)

    def test_replaced_supply_pads_when_type_and_net_inventory_is_unchanged(self):
        a, b = (next(site for site in self.observed.ring if site.instance == name)
                for name in ('core_return_a', 'io10_feed_a'))
        changed = {
            a.instance: replace(a, cell=b.cell, plate=replace(a.plate, net=b.plate.net)),
            b.instance: replace(b, cell=a.cell, plate=replace(b.plate, net=a.plate.net)),
        }
        observed = replace(self.observed, ring=tuple(changed.get(site.instance, site) for site in self.observed.ring))
        self.reject(observed, 1, 'SUPPLY_PAD', 'at the frozen slot')

    def test_external_pad_back_drives_the_ldo_output(self):
        pad = next(site.plate for site in self.observed.ring if site.instance == 'io10_feed_b')
        observed = self.replace_site(pad.name, plate=replace(pad, net='VREG1', label='VREG1'))
        self.reject(observed, 1, 'LDO_BACKDRIVE', 'io10_feed_b')
        groups = [tuple(node for node in group if node != pad.name)
                  + ((pad.name,) if 'ldo.vout' in group else ()) for group in self.observed.lvs.components]
        observed = self.with_components(groups)
        self.assertEqual(observed.ring, self.observed.ring)
        self.reject(observed, 1, 'LDO_BACKDRIVE', 'VREG1')
        self.assertEqual(self.verify(self.observed)['status'], 0)

    def test_distinct_power_rails_and_returns_cannot_merge(self):
        for pins in (('ldo.vin', 'io18_feed'), ('core_return_b', 'io18_return_a')):
            with self.subTest(pins=pins):
                merged, kept = [], []
                for group in self.observed.lvs.components:
                    if any(pin in group for pin in pins):
                        merged.extend(group)
                    else:
                        kept.append(group)
                self.reject(self.with_components([*kept, merged]), 1, 'LVS_SHORT', 'distinct nets')

    def test_missing_and_stale_drc_and_lvs_digests(self):
        master = 'LDO'
        for kind in ('drc', 'lvs'):
            missing = dict(self.approved, **{master: {key: value for key, value in self.approved[master].items()
                                                      if key != kind}})
            with self.subTest(kind=kind, fault='missing digest'):
                result = die.verify_assembly(self.plan, self.observed, missing)
                self.assertEqual((result['status'], result['code']), (2, 'LEAF_EVIDENCE'))
                self.assertIn(master, result['detail'])
            with self.subTest(kind=kind, fault='stale digest'):
                changed = replace(self.observed.leaves[master], **{kind: b'{}'})
                self.reject(replace(self.observed, leaves=dict(self.observed.leaves, **{master: changed})),
                            2, 'LEAF_EVIDENCE', f'stale {kind.upper()} report digest')
        self.assertEqual(self.verify(self.observed)['status'], 0)

    def test_leaf_receipts_bind_current_layout_and_lvs_cdl(self):
        master = 'ZPDK45_SRAM_4X2'
        original = self.observed.leaves[master]
        changed = replace(original, layout=original.layout + b'different geometry')
        self.reject(replace(self.observed, leaves=dict(self.observed.leaves, **{master: changed})),
                    2, 'LEAF_EVIDENCE', 'stale or invalid DRC inputs')
        receipt = json.loads(original.lvs)
        receipt['cdl_sha256'] = '0' * 64
        lvs = json.dumps(receipt).encode()
        leaves = dict(self.observed.leaves, **{master: replace(original, lvs=lvs)})
        approved = dict(self.approved, **{master: dict(self.approved[master], lvs=sha256(lvs).hexdigest())})
        result = die.verify_assembly(self.plan, replace(self.observed, leaves=leaves), approved)
        self.assertEqual((result['status'], result['code']), (2, 'LEAF_EVIDENCE'))
        self.assertIn('stale or invalid LVS inputs', result['detail'])

    def test_approved_leaf_evidence_must_match_frozen_cdl_and_have_valid_status(self):
        ldo = next(block for block in self.plan.cdl if block.instance == 'ldo')
        changed_ldo = replace(ldo, text=ldo.text.replace('M=32', 'M=31', 1))
        self.assertNotEqual(changed_ldo.text, ldo.text)
        leaves, hashes = leaf_evidence((changed_ldo,))
        stale = replace(self.observed, leaves=self.observed.leaves | leaves)

        drc = json.loads(self.observed.leaves['LDO'].drc)
        invalid, approved = self.with_approved_receipt('LDO', 'drc', json.dumps(drc | {'status': 2}).encode())
        for changed, approval, detail in (
                (stale, self.approved | hashes, 'stale CDL'),
                (invalid, approved, 'invalid DRC status')):
            with self.subTest(detail=detail):
                result = self.check_outcome(self.plan, changed, approval, 2, 'LEAF_EVIDENCE')
                self.assertIn(detail, result['detail'])

    def test_parallel_device_limit_includes_exact_boundary(self):
        passing = die.verify_assembly(*fixture(100))
        self.assertEqual(passing['status'], 0, passing)
        self.assertEqual(passing['lvs']['max_group'], 100)
        result = die.verify_assembly(*fixture(101))
        self.assertEqual((result['status'], result['code']), (1, 'LVS_MULTIPLICITY'), result)
        group, = result['lvs']['over_limit']
        self.assertEqual((group['count'], group['limit'], group['partition_minimum']), (101, 100, 2))
        self.assertEqual(sorted(row['count'] for row in group['contributors']), [50, 51])
        self.assertEqual(self.verify(self.observed)['status'], 0)

    def test_ring_pitch_corners_fillers_closure_and_plate_center(self):
        cases = (
            (replace(self.observed, pitch_dbu=self.observed.pitch_dbu + 1), 'RING_PITCH', 'pitch'),
            (self.replace_site('corner_north', orientation=ROTATIONS[1]), 'RING_PLACEMENT', 'corner_north'),
            (self.replace_site('fill_south_4', span=2), 'RING_PLACEMENT', 'fill_south_4'),
            (self.replace_site('converter_vin', slot=1), 'RING_PLACEMENT', 'slot 0'),
        )
        for observed, code, detail in cases:
            with self.subTest(code=code, detail=detail):
                self.reject(observed, 1, code, detail)
        plate = next(site.plate for site in self.observed.ring if site.instance == 'converter_vin')
        for changes in (dict(label='converter_vramp'), dict(center_dbu=(0, 0))):
            self.reject(self.replace_site(plate.name, plate=replace(plate, **changes)),
                        1, 'PIN_PLAN', 'converter_vin')

    def test_ring_closes_only_on_physical_edges(self):
        seams = self.observed.seams
        self.assertEqual(len(seams), 34)
        self.assertEqual(Counter(node for pair in seams for node in pair),
                         {site.instance: 2 for site in self.observed.ring})
        shuffled = replace(self.observed, ring=self.observed.ring[::-1], seams=seams[::-1])
        self.assertEqual(self.verify(shuffled)['status'], 0)
        corner = ('corner_north', 'converter_vin')
        self.assertIn(corner, seams)
        missing = tuple(pair for pair in seams if pair != corner)
        self.reject(replace(self.observed, seams=missing), 1, 'RING_CLOSURE', 'corner_north')
        substituted = (*missing, ('corner_north', 'corner_south'))
        self.assertEqual(len(substituted), len(seams))
        self.reject(replace(self.observed, seams=substituted), 1, 'RING_CLOSURE', 'corner_south')

    def test_moved_block_and_excessive_as_routed_drop(self):
        first, *other = self.observed.blocks
        self.reject(replace(self.observed, blocks=(replace(first, origin_dbu=(0, 0)), *other)),
                    1, 'BLOCK_PLACEMENT', first.instance)
        segments = tuple(replace(segment, resistance_ohm=1000) if segment.end == 'sram.VDD' else segment
                         for segment in self.observed.segments)
        self.reject(replace(self.observed, segments=segments), 1, 'SUPPLY_ENVELOPE', 'sram_macro')

    def test_invalid_plan_and_malformed_observations(self):
        unfrozen = replace(self.plan, die_dbu=None)
        result = die.verify_assembly(unfrozen, self.observed, self.approved)
        self.assertEqual((result['status'], result['code']), (2, 'PIN_PLAN'))
        self.reject(replace(self.observed, pitch_dbu=True), 2, 'SCHEMA', 'pitch')
        self.reject(replace(self.observed, drc=die.DRC(False, {})), 2, 'DRC_EVIDENCE', 'incomplete')
        self.reject(replace(self.observed, drc=die.DRC(True, {'PRJ.DENSITY.1': -1})),
                    2, 'DRC_EVIDENCE', 'Invalid')
        duplicated = (*self.observed.lvs.components, self.observed.lvs.components[0])
        self.reject(self.with_components(duplicated), 2, 'LVS_EVIDENCE', 'repeated extracted terminal')

    def test_top_lvs_device_mismatch_is_rejected(self):
        lvs = replace(self.observed.lvs, reference_match=False)
        self.reject(replace(self.observed, lvs=lvs), 1, 'LVS', 'comparison')
        lvs = replace(self.observed.lvs, layout_devices={'nfet_core': 1})
        self.reject(replace(self.observed, lvs=lvs), 1, 'LVS', 'device counts')
        self.assertGreaterEqual(self.observed.lvs.reference_devices['pfet_core'], 64)
        for devices in ({'nfet_core': 1},
                        {name: count for name, count in self.observed.lvs.reference_devices.items()
                         if name != 'pfet_core'}):
            with self.subTest(devices=devices):
                lvs = replace(self.observed.lvs, layout_devices=devices, reference_devices=dict(devices))
                self.reject(replace(self.observed, lvs=lvs), 2, 'LVS_EVIDENCE', 'frozen CDL')

    def test_reference_passive_dimensions_are_validated_before_drc_mismatch(self):
        for width, markers, status, code in (
                (100, {}, 0, None),
                (-1, {}, 2, 'LVS_CDL'),
                (-1, {'METAL1.2': 1}, 2, 'LVS_CDL')):
            with self.subTest(width=width, markers=markers):
                plan, observed, approved = self.with_reference_card(
                    'CONVERTER', f'Xres VIN VSS res_poly W={width} L=500')
                devices = observed.lvs.reference_devices | {'res_poly': 1}
                observed = replace(observed, drc=die.DRC(True, markers),
                                   lvs=replace(observed.lvs, reference_devices=devices, layout_devices=devices))
                result = self.check_outcome(plan, observed, approved, status, code)
                if code is not None:
                    self.assertIn('OFF_GRID: W', result['detail'])

    def test_reference_inventory_multiplies_repeated_leaf_master_devices(self):
        master = 'IO_CVDD'
        self.assertEqual(sum(block.cell == master for block in self.plan.cdl), 2)
        for device, card in (
                ('nfet_core', 'Mclamp CVDD return return return nfet_core W=200n L=50n'),
                ('res_poly', 'Xres CVDD return res_poly W=100 L=500')):
            plan, observed, approved = self.with_reference_card(master, card)
            base = observed.lvs.reference_devices
            for copies, status, code in ((2, 0, None), (1, 2, 'LVS_EVIDENCE')):
                with self.subTest(device=device, copies=copies):
                    devices = base | {device: base.get(device, 0) + copies}
                    changed = replace(observed, lvs=replace(observed.lvs, reference_devices=devices,
                                                            layout_devices=devices))
                    result = self.check_outcome(plan, changed, approved, status, code)
                    if code is not None:
                        self.assertIn('Reference device counts differ from the frozen CDL', result['detail'])

    def test_core_load_endpoints_must_resolve_to_leaf_ports(self):
        def renamed(pin):
            return pin.replace('sram.VDD', 'srma.VDD')

        loads = tuple(replace(load, feed_pin=renamed(load.feed_pin)) for load in self.plan.loads)
        segments = tuple(replace(segment, start=renamed(segment.start), end=renamed(segment.end))
                         for segment in self.plan.segments)
        groups = [tuple(node.replace('sram.vdd', 'srma.vdd') for node in group)
                  for group in self.observed.lvs.components]
        observed = replace(self.with_components([*groups, ('sram.vdd',)], independent_match=True),
                           segments=segments)
        plan = replace(self.plan, loads=loads, segments=segments)
        result = self.check_outcome(plan, observed, self.approved, 2, 'PIN_PLAN')
        self.assertIn('srma.VDD', result['detail'])

        bank_load = next(load for load in self.plan.loads if load.name == 'io18_inputs')
        for field, old in (('feed_pin', bank_load.feed_pin), ('return_pin', bank_load.return_pin)):
            with self.subTest(field=field):
                new = old.replace('io18.', 'io81.')
                loads = tuple(replace(load, **{field: new}) if load == bank_load else load
                              for load in self.plan.loads)
                segments = tuple(replace(segment, start=segment.start.replace(old, new),
                                         end=segment.end.replace(old, new)) for segment in self.plan.segments)
                plan = replace(self.plan, loads=loads, segments=segments)
                result = self.check_outcome(plan, self.observed, self.approved, 2, 'PIN_PLAN')
                self.assertIn(new, result['detail'])

    def test_core_load_feed_and_return_formals_cannot_be_reversed(self):
        swapped = {'sram.VDD': 'sram.VSS', 'sram.VSS': 'sram.VDD'}
        route_nodes = swapped | {pin + '_via': other + '_via' for pin, other in swapped.items()}
        extracted = {pin.casefold(): other.casefold() for pin, other in route_nodes.items()}
        cdl = tuple(replace(block, ports=block.ports | {'VSS': 'VREG1', 'VDD': 'VSS_CORE'})
                    if block.instance == 'sram' else block for block in self.plan.cdl)
        loads = tuple(replace(load, feed_pin=load.return_pin, return_pin=load.feed_pin)
                      if load.name == 'sram_macro' else load for load in self.plan.loads)
        segments = tuple(replace(segment, start=route_nodes.get(segment.start, segment.start),
                                 end=route_nodes.get(segment.end, segment.end)) for segment in self.plan.segments)
        groups = [tuple(extracted.get(node, node) for node in group) for group in self.observed.lvs.components]
        observed = replace(self.with_components(groups, independent_match=True), segments=segments)
        plan = replace(self.plan, cdl=cdl, loads=loads, segments=segments)
        result = self.check_outcome(plan, observed, self.approved, 2, 'PIN_PLAN')
        self.assertIn('sram.vdd', result['detail'])
        self.assertIn('sram.vss', result['detail'])

    def test_every_core_supply_port_needs_a_load(self):
        macro = next(load for load in self.plan.loads if load.name == 'sram_macro')
        endpoints = {node for pin in (macro.feed_pin, macro.return_pin) for node in (pin, pin + '_via')}
        segments = tuple(segment for segment in self.plan.segments if segment.end not in endpoints)
        loads = tuple(load for load in self.plan.loads if load != macro)
        removed = {pin.casefold() for pin in endpoints}
        groups = [tuple(node for node in group if node not in removed)
                  for group in self.observed.lvs.components]
        observed = replace(self.with_components([*groups, ('sram.vdd',), ('sram.vss',)], independent_match=True),
                           segments=segments)
        plan = replace(self.plan, loads=loads, segments=segments)
        rebound_cdl = tuple(replace(block, ports=block.ports | {'VDD': 'sram_local_vdd', 'VSS': 'sram_local_vss'})
                            if block.instance == 'sram' else block for block in plan.cdl)
        for rebound, changed in ((False, plan), (True, replace(plan, cdl=rebound_cdl))):
            with self.subTest(rebound=rebound):
                result = self.check_outcome(changed, observed, self.approved, 2, 'PIN_PLAN')
                self.assertIn('sram.vdd', result['detail'])
                self.assertIn('sram.vss', result['detail'])

    def test_plate_and_leaf_terminal_cannot_share_an_extraction_key(self):
        old, new = 'converter_vin', 'converter.VIN'

        def renamed(name):
            return new + name[len(old):] if name == old or name.startswith(old + '.') else name

        plan = replace(self.plan,
                       pads=tuple(replace(pad, name=new) if pad.name == old else pad for pad in self.plan.pads),
                       signals=tuple(replace(signal, plate=new) if signal.plate == old else signal
                                     for signal in self.plan.signals),
                       cdl=tuple(replace(block, instance=new) if block.instance == old else block
                                 for block in self.plan.cdl))
        plate = next(site.plate for site in self.observed.ring if site.instance == old)
        ring = self.replace_site(old, instance=new, plate=replace(plate, name=new)).ring
        seams = tuple((renamed(a), renamed(b)) for a, b in self.observed.seams)
        # The plate and leaf pin have the same top net and would collapse into one extraction key.
        groups = [tuple(dict.fromkeys(renamed(node).casefold() for node in group))
                  for group in self.observed.lvs.components]
        observed = replace(self.with_components(groups, independent_match=True), ring=ring, seams=seams)
        result = self.check_outcome(plan, observed, self.approved, 2, 'PIN_PLAN')
        self.assertIn('converter.vin: plate and leaf terminal share an extraction key', result['detail'])

    def test_signal_endpoint_cannot_be_its_own_plate(self):
        signals = tuple(replace(signal, pin=signal.plate) if signal.plate == 'converter_vin' else signal
                        for signal in self.plan.signals)
        groups = [tuple(node for node in group if node != 'converter.vin') for group in self.observed.lvs.components]
        observed = self.with_components([*groups, ('converter.vin',)], independent_match=True)
        result = self.check_outcome(replace(self.plan, signals=signals), observed, self.approved, 2, 'PIN_PLAN')
        self.assertIn('converter_vin', result['detail'])

    def test_declared_reset_inverter_needs_physical_evidence(self):
        with patch.object(planning, 'reference_cdl', return_value=self.plan.cdl):
            plan = planning.shared_reset(planning.reference_plan(), bridge=True)
        result = self.check_outcome(plan, self.observed, self.approved, 2, 'PIN_PLAN')
        self.assertIn('Declared inverters', result['detail'])

    def test_cdl_master_namespace_is_case_insensitive(self):
        for instance, cell, text in (
                ('ldo_feed', 'io_cvdd', 'declare the available master'),
                ('converter', 'sram_controller', 'conflicting leaf CDL')):
            with self.subTest(instance=instance):
                cdl = tuple(replace(block, cell=cell, text=block.text.replace(block.cell, cell))
                            if block.instance == instance else block for block in self.plan.cdl)
                plan = replace(self.plan, cdl=cdl)
                result = self.check_outcome(plan, self.observed, self.approved, 2, 'PIN_PLAN')
                self.assertIn(text, result['detail'])

        cdl = tuple(replace(block, text=block.text + '.subckt ldo_pass_left OUT CTRL IN\n.ends ldo_pass_left\n')
                    if block.instance == 'controller' else block for block in self.plan.cdl)
        leaves, approved = leaf_evidence(cdl)
        result = self.check_outcome(replace(self.plan, cdl=cdl), replace(self.observed, leaves=leaves),
                                    approved, 2, 'PIN_PLAN')
        self.assertIn('ldo_pass_left: conflicting CDL subcircuit definitions', result['detail'])

    def test_invalid_inputs_take_precedence_over_physical_mismatches(self):
        observed = replace(self.observed, drc=die.DRC(True, {'METAL1.2': 1}))
        for field in ('blocks', 'ring', 'segments', 'seams'):
            for invalid in ('', list(getattr(observed, field))):
                with self.subTest(field=field, invalid=type(invalid).__name__):
                    self.reject(replace(observed, **{field: invalid}), 2, 'SCHEMA', field)

        site = next(site for site in observed.ring if site.plate)
        segment = observed.segments[0]
        cases = (
            (dict(ring=(replace(site, instance=' '),)), 'SCHEMA', 'ring instance'),
            (dict(ring=(replace(site, plate=replace(site.plate, name=None)),)), 'SCHEMA', 'plate'),
            (dict(ring=(site, replace(site, instance='duplicate', plate=replace(site.plate,
                                                                               name=site.plate.name.upper())))),
             'SCHEMA', 'plate'),
            (dict(seams=((site.instance, ' '),)), 'SCHEMA', 'seam'),
            (dict(segments=(object(),)), 'SCHEMA', 'segment'),
            (dict(segments=(replace(segment, rail=None),)), 'SCHEMA', 'segment'),
            (dict(segments=(replace(segment, start=1),)), 'SCHEMA', 'segment'),
            (dict(segments=(replace(segment, end='two nodes'),)), 'SCHEMA', 'segment'),
            (dict(segments=(replace(segment, kind='metal'),)), 'SCHEMA', 'segment'),
            (dict(segments=(replace(segment, resistance_ohm='1'),)), 'SUPPLY_BUDGET', 'numeric'),
            (dict(leaves=observed.leaves | {1: None}), 'LEAF_EVIDENCE', 'master name'),
            (dict(leaves={}), 'LEAF_EVIDENCE', 'missing'),
            (dict(leaves=observed.leaves | {'LDO': replace(observed.leaves['LDO'], lvs=b'{}')}),
             'LEAF_EVIDENCE', 'digest'),
        )
        for changes, code, detail in cases:
            with self.subTest(changes=tuple(changes), detail=detail):
                self.reject(replace(observed, **changes), 2, code, detail)

        bad_receipt, approved = self.with_approved_receipt('LDO', 'lvs', self.failed_leaf_receipt('LDO', 'lvs'))
        bad_receipt = replace(bad_receipt, leaves=bad_receipt.leaves | {
            'ZPDK45_SRAM_4X2': replace(bad_receipt.leaves['ZPDK45_SRAM_4X2'], lvs=b'{}')})
        self.check_outcome(self.plan, bad_receipt, approved, 2, 'LEAF_EVIDENCE')

        cdl = tuple(replace(block, text='unreadable CDL') if block.instance == 'ldo' else block
                    for block in self.plan.cdl)
        leaves, approved = leaf_evidence(cdl)
        self.check_outcome(replace(self.plan, cdl=cdl), replace(observed, leaves=leaves),
                           approved, 2, 'LVS_CDL')
        with patch.object(die.netlist_ref, 'flatten', side_effect=OSError('cannot read CDL')):
            self.reject(observed, 2, 'LVS_CDL', 'cannot read CDL')

        plan, too_many, approved = fixture(101)
        lvs = replace(too_many.lvs, reference_devices={'nfet_core': 1})
        self.check_outcome(plan, replace(too_many, lvs=lvs), approved, 2, 'LVS_EVIDENCE')

    def test_nested_receipt_takes_precedence_over_physical_mismatches(self):
        depth = 10_000
        observed, approved = self.with_approved_receipt('LDO', 'drc', b'[' * depth + b'0' + b']' * depth)
        observed = replace(observed, pitch_dbu=observed.pitch_dbu + 1)
        result = self.check_outcome(self.plan, observed, approved, 2, 'LEAF_EVIDENCE')
        self.assertIn('invalid DRC receipt', result['detail'])

    def test_well_formed_missing_observations_are_physical_mismatches(self):
        for field, code, detail in (('ring', 'RING_PLACEMENT', 'corner_north'),
                                    ('segments', 'SUPPLY_PATH', 'inventory'),
                                    ('seams', 'RING_CLOSURE', 'Missing')):
            with self.subTest(field=field):
                self.reject(replace(self.observed, **{field: getattr(self.observed, field)[1:]}), 1, code, detail)

    def failed_leaf_receipt(self, master, kind):
        report = json.loads(getattr(self.observed.leaves[master], kind))
        report['status'] = 1
        return json.dumps(report).encode()

    def test_observation_mutation_controls(self):
        observed = self.observed
        lvs = observed.lvs
        leaf = observed.leaves['LDO']
        failed, failed_approval = self.with_approved_receipt('LDO', 'drc', self.failed_leaf_receipt('LDO', 'drc'))
        duplicate = leaf.drc[:-1] + b', "status": 0}'
        duplicated, duplicate_approval = self.with_approved_receipt('LDO', 'drc', duplicate)
        extra_site = replace(observed.ring[0], instance='extra_ring_site')
        supply_site = next(site for site in observed.ring if site.instance == 'io10_feed_a')
        extra_supply = replace(supply_site, instance='extra_supply',
                               plate=replace(supply_site.plate, name='extra_supply'))
        backdrive = tuple((*group, extra_supply.instance) if 'ldo.vout' in group else group
                          for group in lvs.components)
        wire = next(segment for segment in observed.segments if segment.kind == 'wire')
        segments = tuple(replace(segment, kind='via') if segment == wire else segment
                         for segment in observed.segments)
        first_seam = observed.seams[0]
        cases = (
            ('failing approved receipt', failed, failed_approval, 1, 'LEAF_DRC'),
            ('stale leaf CDL', replace(observed, leaves=observed.leaves | {'LDO': replace(leaf, cdl=b'stale')}),
             self.approved, 2, 'LEAF_EVIDENCE'),
            ('duplicate receipt field', duplicated, duplicate_approval, 2, 'LEAF_EVIDENCE'),
            ('generated LVS mismatch', replace(observed, lvs=replace(lvs, generated_match=False)),
             self.approved, 1, 'LVS'),
            ('wrong die size', replace(observed, die_dbu=(observed.die_dbu[0] + 1, observed.die_dbu[1])),
             self.approved, 1, 'RING_PITCH'),
            ('wire reported as via', replace(observed, segments=segments), self.approved, 1, 'SUPPLY_PATH'),
            ('extra seam', replace(observed, seams=(*observed.seams, ('corner_north', 'corner_south'))),
             self.approved, 1, 'RING_CLOSURE'),
            ('repeated seam', replace(observed, seams=(*observed.seams, tuple(n.upper() for n in first_seam[::-1]))),
             self.approved, 2, 'SCHEMA'),
            ('extra ring instance', replace(observed, ring=(*observed.ring, extra_site)),
             self.approved, 1, 'RING_PLACEMENT'),
            ('unexpected terminal', replace(observed, lvs=replace(lvs, components=(*lvs.components, ('stray',)))),
             self.approved, 1, 'LVS_TERMINAL'),
            ('unknown zero-count DRC rule', replace(observed, drc=die.DRC(True, {'UNKNOWN': 0})),
             self.approved, 2, 'DRC_EVIDENCE'),
            ('empty reference devices', replace(observed, lvs=replace(lvs, reference_devices={})),
             self.approved, 2, 'LVS_EVIDENCE'),
            ('unplanned supply pad backdrive',
             replace(observed, ring=(*observed.ring, extra_supply), lvs=replace(lvs, components=backdrive)),
             self.approved, 1, 'LDO_BACKDRIVE'),
        )
        for name, changed, approved, status, code in cases:
            with self.subTest(name=name):
                self.check_outcome(self.plan, changed, approved, status, code)

    def test_frozen_plan_mutation_controls(self):
        plan = self.plan
        rail = plan.rails[plan.regulator.output_rail]
        ground = next(block for block in plan.cdl if block.instance == 'core_return_a')
        cases = (
            ('missing io18 domain', replace(plan, pads=tuple(replace(pad, domain='io10')
                                                            if pad.domain == 'io18' else pad for pad in plan.pads)),
             'both IO voltage domains'),
            ('unfrozen slot', replace(plan, pads=(replace(plan.pads[0], slot=None), *plan.pads[1:])),
             'Freeze die dimensions'),
            ('unplaced CDL', replace(plan, cdl=(*plan.cdl, replace(plan.cdl[0], instance='unplaced'))),
             'exactly one leaf CDL'),
            ('missing core footprint', replace(plan, blocks=plan.blocks[1:]), 'converter footprints'),
            ('missing ring CDL', replace(plan, cdl=tuple(b for b in plan.cdl if b.instance != 'core_return_a')),
             'core_return_a: missing leaf CDL'),
            ('ring master differs', replace(plan, cdl=tuple(replace(b, cell='IO_CVDD') if b == ground else b
                                                            for b in plan.cdl)),
             'core_return_a: expected master'),
            ('missing plate port', replace(plan, cdl=tuple(replace(b, ports={}) if b == ground else b
                                                           for b in plan.cdl)),
             'missing cvss plate port'),
            ('conflicting plate top net', replace(plan, cdl=tuple(
                replace(b, ports=dict.fromkeys(b.ports, 'VDD_IO10')) if b == ground else b for b in plan.cdl)),
             'core_return_a: conflicting top net VDD_IO10'),
            ('unbound output driver', replace(plan, rails=plan.rails | {
                plan.regulator.output_rail: replace(rail, drivers=(replace(rail.drivers[0], terminals=('ldo.GONE',)),))},
                segments=tuple(replace(s, start='ldo.GONE') if s.start == 'ldo.VOUT' else s for s in plan.segments)),
             'does not bind source rail'),
        )
        for name, changed, detail in cases:
            with self.subTest(name=name):
                result = self.check_outcome(changed, self.observed, self.approved, 2, 'PIN_PLAN')
                self.assertIn(detail, result['detail'])
