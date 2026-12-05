# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exercise the IO Liberty contract with synthetic extracted-table fixtures."""

from dataclasses import replace
from decimal import localcontext
import re
import unittest

from generators.io import active
from generators.io.liberty_contract import (
    Arc, ContractError, ExtractedTiming, MeasuredGrid, TimingQuery,
    emit_io_liberty, verify_io_liberty_contract,
)
from generators.symbols import generate, io as io_symbols


UP = Arc('IO_UP', 'A', 'Y')
DOWN = Arc('IO_DOWN', 'A', 'Y')
ARCS = {UP: None, DOWN: None}
for bank in ('C', 'IO'):
    bidir = f'IO_BIDIR_{bank}'
    ARCS.update({
        Arc(f'IO_IN_{bank}', 'PAD', 'Y'): None,
        Arc(f'IO_OUT_{bank}', 'A', 'PAD'): None,
        Arc(bidir, 'PAD', 'Y'): None,
        Arc(bidir, 'A', 'PAD'): 'OE',
        Arc(bidir, 'OE', 'PAD', 'three_state_enable'): 'OE',
        Arc(bidir, 'OE', 'PAD', 'three_state_disable'): '!OE',
    })


def measurements():
    grids = {}
    for index, arc in enumerate(ARCS):
        slews = (0.05, 0.15)
        loads = (0.01, 0.03, 0.09) if arc.target == 'Y' else (0.2, 0.5, 1.0)
        points = {}
        for row, slew in enumerate(slews):
            for column, load in enumerate(loads):
                base = 100 * (index + 1) + 20 * row + 4 * column
                points[slew, load] = tuple((base + i) / 1000 for i in range(4))
        grids[arc] = MeasuredGrid(slews, loads, points)
    return ExtractedTiming(
        {'VDDC': 1.01, 'VSSC': 0.01, 'VDDIO': 1.8, 'VSSIO': 0.02},
        37.5, 'tt_fixture', ('ns', 'pF'), grids,
    )


def group(text, name, argument, indent):
    start = ' ' * indent
    return re.search(rf'^{start}{name} \({argument}\) {{\n.*?^{start}}}', text, re.M | re.S)[0]


class IoLibertyContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        contracts = generate.all_contracts()
        cls.symbols = {}
        netlists = []
        for name in active.SPECS:
            netlists.append(active.circuit_cdl(active.master(name), contracts))
            if active.SPECS[name].kind not in active.PHYSICAL:
                symbol = io_symbols.shifter if name in active.CIRCUITS else io_symbols.pad
                cls.symbols[name] = symbol(name)
        cls.cdl = ''.join(netlists)
        cls.data = measurements()
        cls.liberty = emit_io_liberty(cls.data)

    def verify(self, liberty=None, data=None, **kwargs):
        return verify_io_liberty_contract(
            self.liberty if liberty is None else liberty,
            self.data if data is None else data,
            **({'symbols': self.symbols, 'cdl': self.cdl} | kwargs),
        )

    def rejects(self, code, detail, **kwargs):
        with self.assertRaises(ContractError) as exc:
            self.verify(**kwargs)
        self.assertEqual(exc.exception.code, code)
        self.assertIn(detail, str(exc.exception))
        self.assertEqual(self.verify(), 84)

    def test_deterministic_round_trip(self):
        grids = {arc: replace(grid, points=dict(reversed(tuple(grid.points.items()))))
                 for arc, grid in reversed(tuple(self.data.grids.items()))}
        rails = dict(reversed(tuple(self.data.rail_voltages_v.items())))
        reordered = replace(self.data, grids=grids, rail_voltages_v=rails)
        with localcontext(prec=2):
            self.assertEqual(emit_io_liberty(reordered), self.liberty)
        formatted = '/* IO bench */\n' + self.liberty.replace('0.1, 0.104, 0.108', '0.100, 0.1040, 0.108')
        self.assertEqual(self.verify(liberty=formatted), 84)
        self.assertIn('operating_conditions (tt_fixture)', self.liberty)
        self.assertIn('temperature : 37.5;', self.liberty)
        self.assertIn('voltage : 1.00;', self.liberty)
        for rail, voltage in rails.items():
            self.assertIn(f'voltage_map ({rail}, {voltage});', self.liberty)

    def test_small_voltage_swing_is_independent_of_decimal_capitals(self):
        rails = self.data.rail_voltages_v | {'VDDC': 1.0000001, 'VSSC': 1.0}
        data = replace(self.data, rail_voltages_v=rails)
        with localcontext(capitals=0):
            lowercase = emit_io_liberty(data).encode('utf-8')
        with localcontext(capitals=1):
            uppercase = emit_io_liberty(data).encode('utf-8')
        self.assertEqual(lowercase, uppercase)
        self.assertIn(b'  nom_voltage : 0.0000001;', lowercase)
        self.assertIn(b'    voltage : 0.0000001;', lowercase)
        self.assertEqual(self.verify(liberty=lowercase.decode('utf-8'), data=data), 84)

    def test_emits_exact_domains_pin_order_and_arc_topology(self):
        self.assertEqual(set(re.findall(r'^  cell \((\w+)\)', self.liberty, re.M)),
                         set(active.SPECS))
        for name, spec in active.SPECS.items():
            with self.subTest(cell=name):
                cell = group(self.liberty, 'cell', name, 2)
                self.assertEqual(tuple(re.findall(r'^    (?:pg_pin|pin) \((\w+)\)', cell, re.M)),
                                 spec.pin_order)
                for terminal in spec.terminals:
                    if terminal.use != 'SIGNAL':
                        pg_pin = group(cell, 'pg_pin', terminal.name, 4)
                        self.assertIn(f'pg_type : primary_{terminal.use.lower()};', pg_pin)
                        self.assertIn(f'voltage_name : "{terminal.rail}";', pg_pin)
                if name in ('IO_UP', 'IO_DOWN'):
                    rails = {'A': 'C', 'Y': 'IO'} if name == 'IO_UP' else {'A': 'IO', 'Y': 'C'}
                else:
                    domain = 'C' if name.endswith('_C') else 'IO'
                    rails = {pin.name: domain for pin in spec.terminals if pin.use == 'SIGNAL'}
                actual = {}
                for pin, bank in rails.items():
                    signal = group(cell, 'pin', pin, 4)
                    self.assertIn(f'related_power_pin : "VDD{bank}";', signal)
                    self.assertIn(f'related_ground_pin : "VSS{bank}";', signal)
                    arcs = re.findall(r'^      timing \(\) {\n(.*?)^      }', signal, re.M | re.S)
                    for arc in arcs:
                        source = re.search(r'related_pin : "(\w+)";', arc)[1]
                        timing = re.search(r'timing_type : (\w+);', arc)[1]
                        condition = re.search(r'when : "([^"]+)";', arc)
                        key = Arc(name, source, pin, timing)
                        self.assertNotIn(key, actual)
                        actual[key] = condition[1] if condition else None
                        self.assertEqual(set(re.findall(r'^        (\w+) \(delay_\d+\)', arc, re.M)),
                                         {'cell_rise', 'cell_fall', 'rise_transition', 'fall_transition'})
                expected = {arc: condition for arc, condition in ARCS.items() if arc.cell == name}
                self.assertEqual(actual, expected)
                self.assertEqual(cell.count('timing ()'), len(expected))
                if name.startswith('IO_BIDIR_'):
                    self.assertIn('three_state : "!OE";', group(cell, 'pin', 'PAD', 4))
        breaker = group(self.liberty, 'cell', 'IO_BREAK_C_IO', 2)
        self.assertIn('voltage_name : "VDDC";', group(breaker, 'pg_pin', 'VDDC_L', 4))
        self.assertIn('voltage_name : "VSSIO";', group(breaker, 'pg_pin', 'VSSIO_R', 4))

    def test_table_values_and_axes_convert_together(self):
        cell = group(self.liberty, 'cell', 'IO_UP', 2)
        self.assertIn('values ("0.1, 0.104, 0.108", "0.12, 0.124, 0.128");', cell)
        self.assertIn('values ("0.102, 0.106, 0.11", "0.122, 0.126, 0.13");', cell)
        ps = emit_io_liberty(self.data, units=('ps', 'fF'))
        self.assertIn('time_unit : "1ps";', ps)
        self.assertIn('capacitive_load_unit (1, ff);', ps)
        self.assertIn('index_1 ("50, 150");', ps)
        self.assertIn('index_2 ("10, 30, 90");', ps)
        self.assertIn('values ("100, 104, 108", "120, 124, 128");',
                      group(ps, 'cell', 'IO_UP', 2))
        self.assertEqual(self.verify(liberty=ps, units=('ps', 'fF'),
                                     queries=[TimingQuery(UP, 150, 90)]), 84)
        grids = {
            arc: MeasuredGrid(
                tuple(round(value * 1000) for value in grid.slews),
                tuple(round(value * 1000) for value in grid.loads),
                {(round(slew * 1000), round(load * 1000)): tuple(round(value * 1000) for value in times)
                 for (slew, load), times in grid.points.items()},
            )
            for arc, grid in self.data.grids.items()
        }
        ps_data = replace(self.data, units=('ps', 'fF'), grids=grids)
        self.assertEqual(emit_io_liberty(ps_data), ps)
        self.assertEqual(self.verify(data=ps_data, units=('ns', 'pF')), 84)

    def test_swapped_shifter_output_rails(self):
        cases = (('IO_UP', 'power', 'VDDIO', 'VDDC'), ('IO_DOWN', 'ground', 'VSSC', 'VSSIO'))
        for name, attribute, correct, wrong in cases:
            with self.subTest(shifter=name, rail=attribute):
                cell = group(self.liberty, 'cell', name, 2)
                output = group(cell, 'pin', 'Y', 4)
                damaged = output.replace(f'related_{attribute}_pin : "{correct}"',
                                         f'related_{attribute}_pin : "{wrong}"')
                self.rejects('PIN_DOMAIN', f'cell({name})/pin(Y)',
                             liberty=self.liberty.replace(cell, cell.replace(output, damaged)))

    def test_exchanged_enable_disable_conditions(self):
        cell = group(self.liberty, 'cell', 'IO_BIDIR_IO', 2)
        altered, count = re.subn(r'(timing_type : three_state_(?:enable|disable);\n'
                                 r'        timing_sense : non_unate;\n        when : ")!?OE(")',
                                 lambda m: m[1] + ('!OE' if 'enable' in m[1] else 'OE') + m[2], cell)
        self.assertEqual(count, 2)
        self.rejects('ARC_CONDITION', 'three_state_enable',
                     liberty=self.liberty.replace(cell, altered))

    def test_bidirectional_readback_is_required_at_both_oe_levels(self):
        marker = '        related_pin : "PAD";\n'
        for name in ('IO_BIDIR_C', 'IO_BIDIR_IO'):
            cell = group(self.liberty, 'cell', name, 2)
            output = group(cell, 'pin', 'Y', 4)
            readback = group(output, 'timing', '', 6)
            self.assertIn(marker, readback)
            self.assertNotIn('when :', readback)
            for oe, disabling_guard in ((0, 'OE'), (1, '!OE')):
                with self.subTest(cell=name, oe=oe):
                    guarded = readback.replace(marker, marker + f'        when : "{disabling_guard}";\n')
                    self.rejects('ARC_CONDITION', f'cell({name})/pin(Y)',
                                 liberty=self.liberty.replace(cell, cell.replace(readback, guarded)))

    def test_removed_measured_load_point(self):
        grid = self.data.grids[UP]
        points = {key: row for key, row in grid.points.items() if key[1] != 0.03}
        fault = replace(self.data, grids=self.data.grids | {UP: replace(grid, points=points)})
        self.rejects('GRID_COVERAGE', '(0.05, 0.03)', data=fault)
        with self.assertRaisesRegex(ContractError, 'GRID_COVERAGE'):
            emit_io_liberty(fault)

    def test_incomplete_liberty_table_and_changed_value(self):
        line = 'values ("0.1, 0.104, 0.108", "0.12, 0.124, 0.128");'
        self.assertIn(line, self.liberty)
        self.rejects('GRID_COVERAGE', 'cell_rise',
                     liberty=self.liberty.replace(line, line.replace(', 0.104', '')))
        self.rejects('TABLE_VALUES', 'cell_rise',
                     liberty=self.liberty.replace(line, line.replace('0.104', '0.105')))

    def test_time_unit_header_changed_without_rescaling(self):
        fault = self.liberty.replace('"1ns"', '"1ps"')
        self.rejects('UNITS', 'time_unit', liberty=fault)
        # Even an otherwise valid unit pair still requires rescaled tables and axes.
        fault = fault.replace('(1, pf);', '(1, ff);')
        self.rejects('GRID_COVERAGE', 'index_1', liberty=fault, units=('ps', 'fF'))

    def test_reversed_symbol_pins(self):
        name = 'IO_IN_IO'
        lines = self.symbols[name].splitlines()
        indices = [i for i, line in enumerate(lines) if line.startswith('B 5 ')]
        reversed_pins = [lines[index] for index in reversed(indices)]
        for index, pin in zip(indices, reversed_pins, strict=True):
            lines[index] = pin
        self.rejects('SYMBOL_PIN_ORDER', name, symbols=self.symbols | {name: '\n'.join(lines)})

    def test_symbol_format_must_come_from_k_header(self):
        name = 'IO_IN_IO'
        symbol = self.symbols[name]
        correct = f'format="@name @pinlist {name}"'
        opening = f'K {{type=primitive\n{correct}'
        self.assertIn(opening, symbol)
        inline = symbol.replace(opening, f'K {{type=primitive {correct}')
        self.assertEqual(self.verify(symbols=self.symbols | {name: inline}), 84)

        broken = inline.replace(correct, f'format="@name {name}"')
        label = f'T {{pinlist example\n{correct}\n}} 0 0 0 0 0.2 0.2 {{}}\n'
        self.rejects('SYMBOL_PIN_ORDER', f'{name} K header',
                     symbols=self.symbols | {name: broken + label})

    def test_reversed_cdl_pins(self):
        old = '.subckt IO_OUT_C VSSC VDDC PAD A'
        self.assertIn(old, self.cdl)
        self.rejects('CDL_PIN_ORDER', 'IO_OUT_C',
                     cdl=self.cdl.replace(old, '.subckt IO_OUT_C A PAD VDDC VSSC'))

    def test_consumer_range_uses_the_requested_arcs_grid(self):
        accepted = [TimingQuery(UP, 0.05, 0.01), TimingQuery(UP, 0.15, 0.09),
                    TimingQuery(UP, 0.1, 0.02), TimingQuery(Arc('IO_OUT_IO', 'A', 'PAD'), 0.1, 0.9)]
        self.assertEqual(self.verify(queries=accepted), 84)
        controls = [('SLEW', 0.049, 0.01), ('SLEW', 0.151, 0.01),
                    ('LOAD', 0.05, 0.009), ('LOAD', 0.05, 0.9),
                    ('SLEW', float('nan'), 0.01), ('LOAD', 0.05, float('inf'))]
        for axis, slew, load in controls:
            with self.subTest(axis=axis, slew=slew, load=load):
                self.rejects(f'QUERY_{axis}', 'outside', queries=[TimingQuery(UP, slew, load)])

    def test_spurious_timing_on_untimed_cells(self):
        for name in ('IO_ANA_IO', 'IO_VDDIO', 'IO_CORNER_IO'):
            with self.subTest(cell=name):
                cell = group(self.liberty, 'cell', name, 2)
                damaged = cell[:-3] + '    timing () { related_pin : "VDDIO"; }\n  }'
                self.rejects('PASSIVE_TIMING', name, liberty=self.liberty.replace(cell, damaged))

    def test_rail_declaration_and_supply_map_mutations(self):
        self.rejects('PG_PIN', 'pg_type',
                     liberty=self.liberty.replace('primary_ground', 'primary_power', 1))
        self.rejects('VOLTAGE_MAP', 'VDDIO',
                     liberty=self.liberty.replace('voltage_map (VDDIO, 1.8)', 'voltage_map (VDDIO, 1.7)'))

    def test_operating_point_mismatch(self):
        self.rejects('OPERATING_POINT', 'temperature',
                     liberty=self.liberty.replace('temperature : 37.5;', 'temperature : 39;', 1))
        self.rejects('OPERATING_POINT', 'default_operating_conditions',
                     liberty=self.liberty.replace('default_operating_conditions : tt_fixture;',
                                                  'default_operating_conditions : ss_fixture;'))

    def test_invalid_measured_transition_and_malformed_syntax(self):
        grid = self.data.grids[DOWN]
        point = next(iter(grid.points))
        times = (*grid.points[point][:3], 0)
        bad = replace(grid, points=grid.points | {point: times})
        self.rejects('TABLE_VALUES', 'IO_DOWN',
                     data=replace(self.data, grids=self.data.grids | {DOWN: bad}))
        self.rejects('LIBERTY_SYNTAX', "'put'",
                     liberty=self.liberty.replace('direction : input;', 'direction : in put;', 1))
