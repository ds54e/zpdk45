# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Plan tests and native fault injections for the banked single-die example."""

from collections import Counter
from copy import deepcopy
from pathlib import Path
from tempfile import mkdtemp
import unittest

from examples.mixed.single_die.assemble import (
    PDK, SUPPLIES, TOP, assemble, cdl, read_definitions, read_plan, sha, stage_views, validate_plan, write_gds,
)
from generators.io.frame import PAD_METAL, RAIL_METAL, Frame
from generators.klayout.netlist_ref import subcircuits


def read_mask(path):
    import klayout.db as db

    layout = db.Layout()
    layout.read(str(path))
    return db, layout, layout.top_cell()


def layer_index(layout, frame, name, purpose='drawing'):
    layer = frame.inputs.layers[name]
    return layout.layer(layer['gds_layer'], layer['purposes'][purpose])


def boundary_spacing_fault(source, target, record):
    db, layout, top = read_mask(source)
    frame = Frame()
    # Place a legal-width fragment just inside the north VDDC band at
    # the seam shared by the first two feed cells.
    grid = int(frame.inputs.grid)
    gap = int(frame.inputs.value('space', RAIL_METAL))//(2*grid)*grid
    width = int(frame.inputs.value('width', RAIL_METAL))
    edge = record['die_dbu'][1] - frame.rail_width - gap
    seam = 2*frame.pitch
    reach = frame.dbu(1000)
    box = db.Box(seam-reach, edge-width, seam+reach, edge)
    top.shapes(layer_index(layout, frame, RAIL_METAL)).insert(box)
    write_gds(layout, target)
    return gap


def supply_cut_fault(source, target, record):
    db, layout, top = read_mask(source)
    frame = Frame()
    low, x, y = record['route_ends']['ldo.VIN']
    assert low == 'metal2'
    cut_layer = 'via2'
    pins = db.Point(x, y)
    box, = (db.Box(*box) for kind, box in record['routes']['VDDC']
            if kind == cut_layer and db.Box(*box).contains(pins))
    shape, = (shape for shape in top.shapes(layer_index(layout, frame, cut_layer)).each()
              if shape.is_box() and shape.box == box)
    shape.delete()
    write_gds(layout, target)
    return dict(pin='ldo.VIN', layer=cut_layer, cut_dbu=[box.left, box.bottom, box.right, box.top])


def swap_converter_inputs(plan):
    changed = deepcopy(plan)
    pads = {pad['name']: pad for pad in changed['ring']['south']}
    vin, vramp = pads['conv_vin'], pads['conv_vramp']
    vin['target'], vramp['target'] = vramp['target'], vin['target']
    return changed


def replace_feed(source, target, record):
    db, layout, top = read_mask(source)
    frame = Frame()
    feed = record['instances']['core_power_spare']
    origin = db.Point(*feed['origin'])
    supply, = (i for i in top.each_inst()
               if i.cell.name == 'IO_VDDC' and (i.trans.disp.x, i.trans.disp.y) == (origin.x, origin.y))
    supply.cell_index = layout.cell('IO_VSSC').cell_index()
    left, bottom, right, upper = frame.plate_box
    center = origin.x + (left+right)//2, origin.y + (bottom+upper)//2
    plate, = (s for s in top.shapes(layer_index(layout, frame, PAD_METAL, 'label')).each()
              if s.is_text() and s.text.string == 'VDDC' and (s.text.x, s.text.y) == center)
    plate.text = db.Text('VSSC', *center)
    write_gds(layout, target)


def run_controls(work, nominal, plan, sources, record):
    from checks.top.v20_single_die_physical import compare, drc, pad_counts

    assertions = unittest.TestCase()
    gds, reference = nominal/'top.gds', nominal/'reference.cdl'

    spaced = work/'boundary-spacing.gds'
    gap = boundary_spacing_fault(gds, spaced, record)
    spacing = drc(spaced, work, 'boundary-spacing', mismatch=True)
    assertions.assertGreater(spacing['violations'].get('METAL3.2', 0), 0)
    spacing['planted_gap_dbu'] = gap

    opened = work/'open-supply.gds'
    cut = supply_cut_fault(gds, opened, record)
    open_result, open_metrics = compare(opened, reference, work, 'open-supply', mismatch=True)
    actual, expected = open_result.netlist().top_circuit(), open_result.reference.top_circuit()
    terminals = sorted(net.terminal_count() for net in actual.nets_by_name('VDDC'))
    original = expected.net_by_name('VDDC').terminal_count()
    assertions.assertEqual(terminals, [6, original-6])
    cut.update(open_metrics, vddc_terminal_counts=terminals, reference_vddc_terminal_count=original)

    swapped = work/'swapped'
    reference_sha = sha(reference)
    assemble(swap_converter_inputs(plan), sources, swapped)
    assertions.assertEqual(sha(reference), reference_sha)
    assertions.assertNotEqual((swapped/'top.gds').read_bytes(), gds.read_bytes())
    assertions.assertNotEqual((swapped/'top.cdl').read_bytes(), (nominal/'top.cdl').read_bytes())
    _, swap_self = compare(swapped/'top.gds', swapped/'top.cdl', work, 'swapped-self')
    swap_result, swap_ref = compare(swapped/'top.gds', reference, work, 'swapped-reference', mismatch=True)
    xref = swap_result.xref()
    circuit = swap_result.reference.top_circuit()
    crossed = {pin: xref.other_net_for(circuit.net_by_name(pin)).name for pin in ('conv_vin', 'conv_vramp')}
    assertions.assertEqual(crossed, {'conv_vin': 'conv_vramp', 'conv_vramp': 'conv_vin'})
    netgen_report = (work/'swapped-reference-netgen/native.rpt').read_text()
    for pin in crossed:
        assertions.assertIn(f'Net: {pin}', netgen_report)

    replaced = work/'replaced-feed.gds'
    replace_feed(gds, replaced, record)
    with assertions.assertRaisesRegex(ValueError, 'Banked supply pad count mismatch') as pad_error:
        pad_counts(replaced, plan)
    assertions.assertIn("'IO_VDDC': {'plan': 2, 'reference': 2, 'layout': 1}", str(pad_error.exception))
    assertions.assertIn("'IO_VSSC': {'plan': 2, 'reference': 2, 'layout': 3}", str(pad_error.exception))
    _, pad_metrics = compare(replaced, reference, work, 'replaced-feed')

    with assertions.assertRaisesRegex(ValueError, 'VDD_ANALOG is LDO-only') as tie_error:
        validate_plan(external_supply_tie(plan))
    undersized = deepcopy(plan)
    undersized['decoupling']['cout_pf'] = 50.0
    with assertions.assertRaisesRegex(ValueError, 'at least 200 pF') as cout_error:
        validate_plan(undersized)

    return dict(boundary_spacing=spacing, cut_supply_via=cut,
                exchanged_converter_routes=dict(self_lvs=swap_self, reference_lvs=swap_ref, swapped_nets=crossed),
                supply_and_ldo_guards=dict(pad_counts=str(pad_error.exception), unchanged_device_lvs=pad_metrics,
                                           external_tie=str(tie_error.exception), cout=str(cout_error.exception)))


def external_supply_tie(plan):
    changed = deepcopy(plan)
    changed['ring']['north'][0]['net'] = 'VDD_ANALOG'
    return changed


class PlanTests(unittest.TestCase):
    def test_nominal_bank_and_pad_counts(self):
        plan = read_plan()
        slots = validate_plan(plan)
        self.assertEqual(Counter(s.master for s in slots if s.master in SUPPLIES), plan['supply_pad_counts'])
        self.assertEqual(Counter(s.master for s in slots if s.master.startswith('IO_BREAK')),
                         {'IO_BREAK_CORE_IO': 1, 'IO_BREAK_IO_CORE': 1})

    def test_refuse_an_unshifted_io_signal(self):
        plan = read_plan()
        pad = next(p for p in plan['ring']['south'] if p['name'] == 'conv_clk')
        pad.pop('shifter')
        with self.assertRaisesRegex(ValueError, 'requires IO_IN_IO, IO_DOWN'):
            validate_plan(plan)

    def test_refuse_pad_names_that_collide_with_shifted_nets(self):
        for collision in ('conv_clk_core', 'CONV_CLK_IO'):
            with self.subTest(collision=collision):
                plan = read_plan()
                pad = next(p for p in plan['ring']['south'] if p['name'] == 'conv_vin')
                pad['name'] = collision
                with self.assertRaisesRegex(ValueError, f'{collision}: pad name collides'):
                    validate_plan(plan)

    def test_refuse_external_supply_tie(self):
        with self.assertRaisesRegex(ValueError, 'VDD_ANALOG is LDO-only'):
            validate_plan(external_supply_tie(read_plan()))

    def test_reference_feed_stays_on_its_bank(self):
        from checks.top.v20_single_die_physical import REFERENCE, reference_pad_counts

        schematic = REFERENCE.read_text()
        self.assertEqual(reference_pad_counts(schematic), read_plan()['supply_pad_counts'])
        changed = schematic.replace('Xcore_p0 VSSC VDDC IO_VDDC', 'Xcore_p0 VSSC VDD_ANALOG IO_VDDC', 1)
        with self.assertRaisesRegex(ValueError, 'must feed only its bank rails'):
            reference_pad_counts(changed)

    def test_external_decoupling_limits(self):
        plan = read_plan()
        cases = [(200, 0.25, True), (200, 5.0, True), (50, 1.0, False), (200, 0.249, False),
                 (200, 5.001, False), (float('nan'), 1.0, False), (float('inf'), 1.0, False)]
        for cout, esr, valid in cases:
            with self.subTest(cout=cout, esr=esr):
                plan['decoupling'].update(cout_pf=cout, esr_ohm=esr)
                if valid:
                    validate_plan(plan)
                else:
                    with self.assertRaisesRegex(ValueError, 'LDO external'):
                        validate_plan(plan)


class NativeControls(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from checks.top.v20_single_die_physical import write_reference

        cls.plan = read_plan()
        root = PDK.parent/'v20-physical-tests'
        root.mkdir(exist_ok=True)
        cls.work = Path(mkdtemp(dir=root, prefix='run-'))
        cls.sources, _ = stage_views(cls.work, PDK)
        cls.nominal = cls.work/'die'
        cls.record = assemble(cls.plan, cls.sources, cls.nominal)
        write_reference(cls.nominal/'reference.cdl', cls.sources)

    def test_four_physical_controls(self):
        evidence = run_controls(self.work, self.nominal, self.plan, self.sources, self.record)
        self.assertEqual(set(evidence), {
            'boundary_spacing', 'cut_supply_via', 'exchanged_converter_routes', 'supply_and_ldo_guards',
        })

    def test_cdls_connect_the_same_rails_positionally(self):
        from checks.top.v20_single_die_physical import check_positional_wrapper

        generated = (self.nominal/'top.cdl').read_text()
        reference = (self.nominal/'reference.cdl').read_text()
        result = check_positional_wrapper(generated, reference)
        self.assertEqual(result['terminals'][:5], ['VDDC', 'VSSC', 'AUX', 'VDDIO', 'VSSIO'])
        self.assertEqual(result['rail_device_terminals']['AUX'], 0)
        for rail in ('VDDC', 'VSSC', 'VDDIO', 'VSSIO', 'VDD_ANALOG'):
            self.assertGreater(result['rail_device_terminals'][rail], 0)

        definitions, _ = subcircuits(generated)
        _, pins, _ = definitions[TOP.lower()]
        pins[2:5] = ['VDDIO', 'VSSIO', 'AUX']
        with self.assertRaisesRegex(ValueError, 'Positional wrapper rail connections differ'):
            check_positional_wrapper(cdl(definitions.values()), reference)

    def test_refuse_port_only_or_unclamped_active_masters(self):
        from checks.top.v20_single_die_physical import write_reference

        for master, missing in (('IO_IN_IO', None), ('ramp_ctrl', None),
                                ('IO_ANA_IO', 'dio_np'), ('IO_OUT_IO', 'dio_pn')):
            with self.subTest(master=master, missing=missing):
                gds, original = self.sources[master]
                definitions, _ = read_definitions(original, master)
                _, _, body = definitions[master.lower()]
                body[:] = [row for row in body if missing is not None and missing not in row]
                damaged = self.work/f'{master}-damaged.cdl'
                damaged.write_text(cdl(definitions.values()))
                sources = self.sources | {master: (gds, damaged)}
                error = f'{master}: missing required device classes' + (f' {missing}' if missing else '')
                out = self.work/f'{master}-damaged-die'
                reference = self.work/f'{master}-damaged-reference.cdl'
                with self.assertRaisesRegex(ValueError, error):
                    assemble(self.plan, sources, out)
                with self.assertRaisesRegex(ValueError, error):
                    write_reference(reference, sources)
                self.assertFalse(out.exists())
                self.assertFalse(reference.exists())


def load_tests(loader, tests, pattern):
    # The repository's tests/ discovery is for tool-free checks. The explicit
    # module invocation and the physical check both run the native controls.
    if pattern is not None:
        return loader.loadTestsFromTestCase(PlanTests)
    return tests
