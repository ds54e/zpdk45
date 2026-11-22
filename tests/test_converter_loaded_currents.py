# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check output loads, current record validation and published die evidence."""
from copy import deepcopy
from hashlib import sha256
import math
from pathlib import Path
import tempfile
from unittest import TestCase
from unittest.mock import patch

from checks.common import ROOT
from checks.mixed import converter
from checks.mixed.layout_report import require_published_layout
from examples.mixed.converter.measure_currents import current_deck
from examples.mixed.converter.supply_budget import (
    current_bounds, io_pad_drops, io_pad_lines, measurement_hashes, output_wire_lines,
    read_record, record_digest, supply_drops, verify_current_record,
)
from generators.io import resistance


class ConverterLoadedCurrents(TestCase):
    def test_decks_load_every_output_before_the_pad_buffer(self):
        record = read_record()
        design = converter.connections()
        order = {entry['cell']: list(entry['nets'])
                 for entry in (*design['pins'].values(), *design['blocks'].values())}
        wire_caps = {node: wire['wire_ff'] for node, wire in record['output_wires'].items()}
        cmp = design['blocks']['comparator']['nets']['CMP']
        pads = {design['pins'][pin]['nets']['A']: design['pins'][pin]['nets']['PAD']
                for pin in converter.OUTPUTS}
        self.assertEqual(wire_caps.keys(), {cmp, *pads})
        self.assertTrue(all(ff > 0 for ff in wire_caps.values()))
        external = {pad: converter.PAD_LOAD_PF * 1000 for pad in pads.values()}
        for vin in converter.INPUTS_V:
            circuit, _, probes = current_deck(order, Path('models'), vin, record['output_wires'])
            caps = {}
            for line in circuit.lines:
                if line.startswith('C') and line.endswith('f'):
                    _, node, ground, cap = line.split()
                    self.assertEqual(ground, '0')
                    self.assertNotIn(node, caps)
                    caps[node] = float(cap[:-1])
            self.assertEqual(caps.keys(), wire_caps.keys() | external.keys())
            for node, expected in (wire_caps | external).items():
                self.assertAlmostEqual(caps[node], expected)
            self.assertEqual(len(probes), 6)
        missing = dict(record['output_wires'])
        del missing[cmp]
        with self.assertRaisesRegex(AssertionError, 'Missing output wire loads'):
            current_deck(order, Path('models'), converter.LO, missing)
        self.assertIn('\n'.join(output_wire_lines(record)), (ROOT/'docs/limits.md').read_text())

    def test_io_probes_feed_the_pad_cells_apart_from_the_blocks(self):
        design = converter.connections()
        order = {entry['cell']: list(entry['nets'])
                 for entry in (*design['pins'].values(), *design['blocks'].values())}
        circuit, _, probes = current_deck(order, Path('models'), converter.LO, read_record()['output_wires'])
        instances = {}
        for line in circuit.lines:
            if line.startswith('X'):
                name, *nets, cell = line.split()
                instances[name[1:]] = dict(zip(order[cell], nets, strict=True))
        for rail in ('VDD', 'VSS'):
            supply, ring = rail.lower(), f'io_{rail.lower()}'
            self.assertEqual(probes['io.'+rail], ('Vprobe_'+ring, supply, ring))
            for name, pad in design['pins'].items():
                self.assertEqual(instances[pad['instance']][rail], supply if name == supply else ring)
            for block in design['blocks']:
                probe = f'{block}_{supply}'
                self.assertEqual(probes[block+'.'+rail], ('Vprobe_'+probe, supply, probe))
                self.assertEqual(instances[block][rail], probe)
        self.assertTrue(any(line.startswith('Ibias vdd bias ') for line in circuit.lines))

    def test_io_pad_drop_uses_both_blocks_and_preserves_the_block_budget(self):
        record = read_record()
        bounds = current_bounds(record)
        pads, paths = record['pad_paths'], record['top_paths']
        blocks = converter.connections()['blocks']
        rows = io_pad_drops(bounds, pads)
        for rail, row in rows.items():
            for stat in ('average', 'peak'):
                key = stat+'_ua'
                maxima = {part: math.ceil(max(run['currents'][part+'.'+rail][key]
                                             for run in record['runs']))
                          for part in ('io', *blocks)}
                io_drop = maxima['io'] * pads[rail]['core_ohm'] / 1000
                block_current = sum(maxima[block] for block in blocks)
                block_drop = block_current * max(pads[rail]['landing_ohm'].values()) / 1000
                self.assertEqual(row[key], maxima['io'])
                self.assertAlmostEqual(row[f'added_{stat}_mv'], io_drop)
                self.assertAlmostEqual(row[f'total_{stat}_mv'], io_drop + block_drop)
        generated = '\n'.join(io_pad_lines(rows))
        self.assertIn(generated, converter.CONNECTIONS.with_name('README.md').read_text())
        self.assertIn(generated, (ROOT/'docs/limits.md').read_text())
        changed = bounds | {'io.VDD': (100_000, 200_000)}
        self.assertGreater(io_pad_drops(changed, pads)['VDD']['total_peak_mv'], rows['VDD']['total_peak_mv'])
        self.assertEqual(supply_drops(changed, paths, pads), supply_drops(bounds, paths, pads))

    def test_current_record_requires_io_readings(self):
        record = read_record()
        del record['runs'][0]['currents']['io.VSS']
        with self.assertRaisesRegex(AssertionError, 'Missing supply probe'):
            current_bounds(record)

    def test_current_record_rejects_stale_inputs_and_edited_readings(self):
        published = read_record()
        with tempfile.TemporaryDirectory() as scratch:
            netlists = {name: Path(scratch)/name for name in ('routed_cdl', 'comparator_cdl', 'io_cdl')}
            for name, path in netlists.items():
                path.write_text(name)
            hashes = measurement_hashes(netlists)
            for source in ('converter_deck', 'connections', 'measurement_code', 'io_resistance'):
                self.assertEqual(published['input_hashes'][source], hashes[source])
            resistance_path = ROOT/'generators/io/resistance.py'
            self.assertEqual(hashes['io_resistance'], sha256(resistance_path.read_bytes()).hexdigest())
            record = deepcopy(published)
            record['input_hashes'] = hashes
            record['values_sha256'] = record_digest(record)
            verify_current_record(record, hashes, record['ngspice'])
            for source in hashes:
                with self.subTest(source=source), self.assertRaisesRegex(AssertionError, 'Stale current record for '+source):
                    verify_current_record(record, hashes | {source: 'bad hash'}, record['ngspice'])
            for name in ('routed_cdl', 'comparator_cdl'):
                path = netlists[name]
                path.write_text('different netlist')
                with self.subTest(netlist=name), self.assertRaisesRegex(AssertionError, 'Stale current record for '+name):
                    verify_current_record(record, measurement_hashes(netlists), record['ngspice'])
                path.write_text(name)
            changed_resistance = Path(scratch)/'resistance.py'
            changed_resistance.write_bytes(resistance_path.read_bytes()+b'\n')
            with patch.object(resistance, '__file__', str(changed_resistance)):
                with self.assertRaisesRegex(AssertionError, 'Stale current record for io_resistance'):
                    verify_current_record(record, measurement_hashes(netlists), record['ngspice'])
            record['runs'][0]['currents']['comparator.VDD']['peak_ua'] += 1
            with self.assertRaisesRegex(AssertionError, 'Current record values were edited'):
                verify_current_record(record, hashes, record['ngspice'])

    def test_published_figures_follow_the_layout_result(self):
        analog = {
            'vin': dict(length_um=dict(metal1=1., metal5=2.), wire_ff=.3, margin_ff=3.716),
            'vramp': dict(length_um=dict(metal1=2., metal6=3.), wire_ff=.4, margin_ff=3.616),
        }
        result = dict(die_width_um=240, die_height_um=180, die_instances=12, pad_slots=4,
                      drc_violations=0, density_warnings=26,
                      devices=dict(nfet_core=20, pfet_core=22, dio_np=1, dio_pn=2),
                      layout_devices=45, analog=analog)
        shared = ('The 240 × 180 µm die has 12 top-level instances, including 4 pads.\n'
                  'Whole-die DRC found zero violations and 26 density warnings.\n'
                  'Both LVS comparisons matched 42 MOSFETs and 3 clamp diodes.\n')
        readme = shared + ('| Wire | M1 length (µm) | Other metal and length (µm) | Estimated wire load (fF) |'
                           ' Margin below pad load (fF) |\n'
                           '| --- | ---: | --- | ---: | ---: |\n'
                           '| VIN | 1.0000 | M5, 2.000 | 0.300 | 3.716 |\n'
                           '| VRAMP | 2.0000 | M6, 3.000 | 0.400 | 3.616 |\n')
        limits = shared + ('VIN and VRAMP wire estimates are 0.300 and 0.400 fF. These are 3.716 and 3.616 fF '
                           'below the 4.016 fF lower bound for each simulated pair of clamp junctions.')
        require_published_layout(result, readme, limits)
        for old, new in (('12 top-level', '13 top-level'), ('26 density', '25 density'),
                         ('42 MOSFETs', '41 MOSFETs'), ('0.400', '1.400')):
            with self.subTest(figures=old), self.assertRaisesRegex(AssertionError, 'Stale converter die figures in README'):
                require_published_layout(result, readme.replace(old, new), limits)
            with self.subTest(figures=old), self.assertRaisesRegex(AssertionError, 'Stale converter die figures in limits'):
                require_published_layout(result, readme, limits.replace(old, new))
