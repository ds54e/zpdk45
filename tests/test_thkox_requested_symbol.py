# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Keep guarded IO symbol placements bound to their requested devices."""
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from generators.klayout.release import ROOT, kit_version


@unittest.skipUnless(kit_version() >= (1, 2), 'thick-oxide symbols require kit 1.2')
class ThickOxideRequestedSymbolTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from generators.symbols import generate as symbols, schematic

        cls.schematic = schematic
        build = ROOT / 'build'
        build.mkdir(exist_ok=True)
        cls.output = Path(cls.enterClassContext(TemporaryDirectory(dir=build)))
        cls.symbol_dir = symbols.generate(cls.output)
        io_case = next(case for case in schematic.cases() if case['library'] == 'zpdk45_thkox.lib')
        cls.records = [record for record in io_case['instances']
                       if record['values'] == dict(W=1000, L=180, NF=1, M=1)]
        cls.case = dict(io_case, instances=cls.records)

    def exchanged_case(self, index):
        records = self.records.copy()
        records[index] = dict(records[index], symbol=records[1 - index]['symbol'])
        return dict(self.case, instances=records)

    def assert_placements(self, text):
        placements = re.findall(r'^C \{(\w+\.sym)\} .* \{name=(X\w+) ', text, re.MULTILINE)
        self.assertEqual(placements, [(record['contract'] + '.sym', record['name'])
                                      for record in self.records])
        labels = re.findall(r'^C \{net_label\.sym\} .* \{name=(\w+) lab=(\w+)\}$', text, re.MULTILINE)
        self.assertCountEqual(labels, [(f"l_{record['name']}_{index}", net)
                                       for record in self.records
                                       for index, net in enumerate(record['nets'].values())])

    def assert_exchange_diagnostic(self, error, record):
        self.assertEqual(str(error), f"{record['name']}: requested {record['contract']}, "
                                     f"conflicting symbol {record['symbol']}")

    def test_renderer_refuses_both_exchanges(self):
        self.assertEqual([record['contract'] for record in self.records], ['nfet_thkox', 'pfet_thkox'])
        self.assertEqual(len({record['name'] for record in self.records}), 2)
        self.assertEqual(len({net for record in self.records for net in record['nets'].values()}), 8)
        self.assert_placements(self.schematic.schematic(self.case, self.symbol_dir))
        for index, record in enumerate(self.records):
            with self.subTest(device=record['contract']):
                case = self.exchanged_case(index)
                with self.assertRaises(ValueError) as refused:
                    self.schematic.schematic(case, self.symbol_dir)
                self.assert_exchange_diagnostic(refused.exception, case['instances'][index])
        self.assert_placements(self.schematic.schematic(self.case, self.symbol_dir))

    def test_generator_refuses_exchanges_before_writing_schematics(self):
        for index, record in enumerate(self.records):
            with self.subTest(device=record['contract']):
                case = self.exchanged_case(index)
                out = self.output / ('exchanged-' + record['name'])
                with patch.object(self.schematic, 'cases', return_value=[case]):
                    with self.assertRaises(ValueError) as refused:
                        self.schematic.generate(out)
                self.assert_exchange_diagnostic(refused.exception, case['instances'][index])
                self.assertEqual(list(out.rglob('*.sch')), [])
                self.assertEqual(list(out.rglob('manifest.json')), [])

        out = self.output / 'restored'
        with patch.object(self.schematic, 'cases', return_value=[self.case]):
            self.schematic.generate(out)
        self.assert_placements((out / self.case['file']).read_text())
        manifest, = json.loads((out / 'manifest.json').read_text())
        self.assertEqual([(record['name'], record['contract'], record['symbol'])
                          for record in manifest['instances']],
                         [(record['name'], record['contract'], record['contract'] + '.sym')
                          for record in self.records])
