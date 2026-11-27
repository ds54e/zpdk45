# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Reference-side controls for hand-drawn four-terminal IO units."""
from decimal import Decimal
import json
from pathlib import Path
import re
from subprocess import CompletedProcess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from checks.lvs.thkox_body import BANK, CDL, check_public_refusal
from checks.lvs.devices.hvt import HAND_CDL
from generators.klayout import lvs, netlist_ref, release
from tools.zpdk45_lvs import mixed_reference


class PublicMaskRefusal(unittest.TestCase):
    def test_exit_stderr_and_absent_report(self):
        clean = CompletedProcess([], 2, '', 'Error: KLayout application failed\n')
        with TemporaryDirectory() as tmp:
            report = Path(tmp)/'mask.lvsdb'
            check_public_refusal(clean, report)

            with patch.object(clean, 'returncode', 1):
                with self.assertRaisesRegex(AssertionError, 'expected exit 2, got 1'):
                    check_public_refusal(clean, report)
            check_public_refusal(clean, report)

            with patch.object(clean, 'stderr', 'Error: Mixed layout or netlist is missing\n'):
                with self.assertRaisesRegex(AssertionError, "expected 'Error: KLayout application failed' on stderr"):
                    check_public_refusal(clean, report)
            check_public_refusal(clean, report)

            report.touch()
            with self.assertRaisesRegex(AssertionError, 'unexpected report on refusal'):
                check_public_refusal(clean, report)
            report.unlink()
            check_public_refusal(clean, report)


@unittest.skipUnless(release.includes('devices/thkox'), 'IO devices require their base technology')
class BodyReference(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.netlist = CDL.read_text()
        cls.helper = netlist_ref.namespace()

    def mixed_bank(self):
        return mixed_reference(self.netlist + HAND_CDL + BANK, 'MIXED')

    def test_ordered_units_and_thin_equivalence(self):
        spec, public, ignored = self.mixed_bank()
        self.assertEqual(ignored, [])
        self.assertEqual(set(public), set('DN GN DP GP LO_MIRROR_IN HI_MIRROR_OUT VSS VDDIO VCORE'.split()))
        combined = self.helper['combined_reference_devices'](spec)
        self.assertEqual(len(combined), 10)
        classes = self.helper['MOS_SPEC']['devices']
        for p, source, rail in [('n', 'LO_MIRROR_IN', 'VSS'), ('p', 'HI_MIRROR_OUT', 'VDDIO')]:
            kind = p+'fet_thkox'
            self.assertEqual(classes[kind]['terminal_equivalence'], [])
            for suffix in ('core', 'hvt'):
                self.assertEqual(classes[p+'fet_'+suffix]['terminal_equivalence'], [['S', 'D']])
            units = [i for i, v in combined if i['device'] == kind]
            terminals = dict(D='D'+p.upper(), G='G'+p.upper(), S=source, B=rail)
            self.assertCountEqual([i['terminals'] for i in units], [terminals, terminals, dict(terminals, S=rail)])
            self.assertTrue(all(i['parameters'] == dict(W=1000, L=180, NF=1, M=1) for i in units))

    def loaded_wiring_table(self, page):
        sections = list(re.finditer(r'^## Wire the loaded pair[ \t]*\n.*?(?=^#{1,2}[ \t]|\Z)',
                                    page, re.M | re.S))
        self.assertEqual(len(sections), 1, 'Expected one “Wire the loaded pair” section')
        section, = sections
        pipe_line = r'^[^\n]*\|[^\n]*'
        separator_cell = r'[ \t]*:?-+:?[ \t]*'
        table_pattern = re.compile(rf'{pipe_line}\n[ \t]*\|?{separator_cell}'
                                   rf'(?:\|{separator_cell})+\|?[ \t]*(?:\n|$)'
                                   rf'(?:{pipe_line}(?:\n|$))*', re.M)
        tables = list(table_pattern.finditer(page, section.start(), section.end()))
        self.assertEqual(len(tables), 1, 'Expected one loaded IO wiring table')
        table, = tables
        header, separator, *data = [line.strip().removeprefix('|').removesuffix('|').split('|')
                                    for line in table[0].splitlines()]
        headings = [cell.strip() for cell in header]
        labels = {'device': 'Device', 'B': 'B connects to', 'S': 'S connects to'}
        self.assertCountEqual(headings, labels.values())
        columns = {key: headings.index(label) for key, label in labels.items()}
        for cells in (separator, *data):
            self.assertEqual(len(cells), len(header), 'Unexpected loaded IO wiring row width')
        rows = {}
        for index, cells in enumerate(data, start=2):
            device = cells[columns['device']].strip()
            self.assertNotIn(device, rows, f'Duplicate {device} row in loaded IO wiring table')
            rows[device] = (index, cells)
        self.assertCountEqual(rows, ['nMOS', 'pMOS'])
        return table, columns, rows

    def guide_wiring_mismatches(self, page, expected):
        _, columns, rows = self.loaded_wiring_table(page)
        mismatches = []
        for device, wiring in expected.items():
            _, cells = rows[device]
            for terminal, expected_net in wiring.items():
                nets = re.findall(r'`([^`]+)`', cells[columns[terminal]])
                self.assertEqual(len(nets), 1, f'{device} {terminal} must state one net name')
                printed_net, = nets
                if printed_net != expected_net:
                    mismatches.append(f'{device} {terminal} expected {expected_net}, printed {printed_net}')
        return mismatches

    def test_loaded_guide_wiring_matches_mixed_bank(self):
        spec, _, _ = self.mixed_bank()
        expected = {}
        for polarity in 'np':
            device = polarity+'MOS'
            terminals = [unit['terminals'] for unit in spec['devices']
                         if unit['device'] == polarity+'fet_thkox']
            wiring = {(pins['B'], pins['S']) for pins in terminals if pins['B'] != pins['S']}
            self.assertEqual(len(wiring), 1, f'{device} must have agreeing separate-body units in MIXED')
            body, source = wiring.pop()
            expected[device] = {'B': body, 'S': source}

        page = (lvs.ROOT/'docs/guide/thick-oxide.md').read_text(encoding='utf-8')
        self.assertEqual(self.guide_wiring_mismatches(page, expected), [])
        table, columns, rows = self.loaded_wiring_table(page)

        def edit_cells(device, **edits):
            index, _ = rows[device]
            lines = table[0].splitlines(keepends=True)
            row, newline, _ = lines[index].partition('\n')
            cells = row.split('|')
            offset = int(row.lstrip().startswith('|'))
            for terminal, cell in edits.items():
                cells[columns[terminal] + offset] = cell
            lines[index] = '|'.join(cells) + newline
            return page[:table.start()] + ''.join(lines) + page[table.end():]

        with self.subTest(control='pMOS body on VCORE'):
            pm_body = rows['pMOS'][1][columns['B']]
            wrong_body = edit_cells('pMOS', B=pm_body.replace('`VDDIO`', '`VCORE`', 1))
            self.assertEqual(self.guide_wiring_mismatches(wrong_body, expected),
                             ['pMOS B expected VDDIO, printed VCORE'])
        with self.subTest(control='nMOS body and source exchanged'):
            _, cells = rows['nMOS']
            swapped = edit_cells('nMOS', B=cells[columns['S']], S=cells[columns['B']])
            self.assertEqual(self.guide_wiring_mismatches(swapped, expected),
                             ['nMOS B expected VSS, printed LO_MIRROR_IN',
                              'nMOS S expected LO_MIRROR_IN, printed VSS'])
        duplicate = '|'.join(rows['pMOS'][1]).replace('`VDDIO`', '`VCORE`', 1)
        for leading in ('', '|'):
            for trailing in ('', '|'):
                with self.subTest(control='duplicate pMOS row', leading=leading, trailing=trailing):
                    row = f'{leading}{duplicate}{trailing}\n'
                    extended = page[:table.end()] + row + page[table.end():]
                    with self.assertRaisesRegex(AssertionError, 'Duplicate pMOS row'):
                        self.guide_wiring_mismatches(extended, expected)
        self.assertEqual(self.guide_wiring_mismatches(page, expected), [])

    def test_unused_port_survives_hierarchy_and_partition(self):
        for seam in ('open', 'short'):
            spec, public, _ = mixed_reference(self.netlist, 'body_p_seam_'+seam)
            self.assertEqual(public['VCORE'], 'VCORE')
            self.assertIn(['VCORE'], spec['expected_nets'])
            unit, = spec['devices']
            self.assertEqual(unit['terminals']['B'], 'VDDIO')
            self.assertNotIn('VCORE', unit['terminals'].values())

    def test_direct_and_guarded_parameter_domain(self):
        for p in 'np':
            for element, suffix in [('M1', ''), ('X1', '_x')]:
                text = (f'.subckt TOP D G S B\n{element} D G S B {p}fet_thkox{suffix} '
                        'W=1000n L=180n NF=1 M=1\n.ends\n')
                for w in ('1000', '1122.5', '1250'):
                    for length in ('180', '1800'):
                        spec, _ = netlist_ref.parse(text.replace('1000n', w+'n').replace('180n', length+'n'), 'TOP')
                        self.assertEqual(spec['devices'][0]['parameters'],
                                         dict(W=Decimal(w), L=Decimal(length), NF=1, M=1))
                for old, new, cause in [('1000n', '997.5n', 'OUT_OF_RANGE: W'),
                                        ('1000n', '1252.5n', 'OUT_OF_RANGE: W'),
                                        ('1000n', '1001n', 'OFF_GRID: W'),
                                        ('180n', '182.5n', 'OUT_OF_RANGE: L'),
                                        ('180n', '177.5n', 'OUT_OF_RANGE: L'),
                                        ('NF=1', 'NF=2', 'OUT_OF_RANGE: NF'),
                                        ('M=1', 'M=2', 'OUT_OF_RANGE: M')]:
                    with self.subTest(p=p, element=element, new=new), self.assertRaisesRegex(ValueError, cause):
                        netlist_ref.parse(text.replace(old, new), 'TOP')

    def test_only_the_analog_device_table_has_io_units(self):
        doc = lvs.load_tech()
        for p in 'np':
            name = p+'fet_thkox'
            self.assertIn(name, lvs.device_specification(doc)['devices'])
            self.assertNotIn(name, lvs.mos_specification(doc)['devices'])

    def test_loaded_range_is_excluded_and_an_ambiguous_range_is_refused(self):
        relative = Path('devices/thkox/loaded_range.json')
        declaration = release.read(lvs.ROOT/relative)
        doc = lvs.load_tech(selected=(1, 2))
        self.assertEqual(set(doc['io_devices']), {'nfet_thkox', 'pfet_thkox'})

        with TemporaryDirectory() as tmp:
            path = Path(tmp)/relative
            path.parent.mkdir(parents=True)
            path.write_text(json.dumps(dict(declaration, name=path.stem)))
            with self.assertRaises(ValueError) as error:
                lvs.io_contracts(Path(tmp)/'devices', release.checkout_ownership(), (1, 2))
            self.assertEqual(str(error.exception),
                             f'{relative}: matches both a device and a range declaration')

    def test_projection_selects_body_runtime_and_checks_together(self):
        for selected in ((1, 1), (1, 2)):
            with self.subTest(selected=selected):
                enabled = release.includes('devices/thkox', selected)
                for path in ('checks/lvs/thkox_body.py', 'tests/test_thkox_body_lvs.py'):
                    self.assertEqual(release.includes(path, selected), enabled)
                doc = lvs.load_tech(selected=selected)
                deck = lvs.render_api(doc)
                helper = lvs.reference_helper(doc)
                for fragment in ('zpdk45_io_markers', 'zpdk45_mos_terminals', 'IO_PARTIAL_MARKER'):
                    self.assertEqual(fragment in deck, enabled, fragment)
                for fragment in ("'body_tap'", "value not in bounds['values']"):
                    self.assertEqual(fragment in helper, enabled, fragment)
