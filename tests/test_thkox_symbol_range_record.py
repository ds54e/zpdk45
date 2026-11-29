# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Read the IO inspection ranges from the generated symbol's K record."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from generators.klayout.release import kit_version


@unittest.skipUnless(kit_version() >= (1, 2), 'thick-oxide symbols require kit 1.2')
class ThickOxideSymbolRangeRecordTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from checks.schematic.oracle import check_ranges
        from generators.symbols import generate as symbols

        build = Path(__file__).resolve().parents[1] / 'build'
        build.mkdir(exist_ok=True)
        cls.symbol_dir = symbols.generate(cls.enterClassContext(TemporaryDirectory(dir=build)))
        contracts = symbols.all_contracts()
        cls.contracts = [contracts[name] for name in ('nfet_thkox', 'pfet_thkox')]
        cls.check_ranges = staticmethod(check_ranges)

    def test_length_property_displacement_and_duplication(self):
        record_start = 'K {type=primitive\n'
        for contract in self.contracts:
            name = contract['name']
            path = self.symbol_dir / (name + '.sym')
            original = path.read_text()
            lengths = list(map(str, contract['parameters']['L']['values']))
            expected_lengths = ','.join(lengths)
            line = f'zpdk45_L_values={expected_lengths}\n'
            wrong = ','.join([lengths[0], '990', *lengths[1:]])
            wrong_line = f'zpdk45_L_values={wrong}\n'
            self.assertEqual(original.count(line), 1, name)
            self.assertEqual(original.count(record_start), 1, name)
            self.assertEqual(original.count('G {}\n'), 1, name)

            displaced = original.replace(line, '', 1).replace('G {}\n', 'G {\n' + line + '}\n')
            wrong_in_k = displaced.replace(record_start, record_start + '    ' + wrong_line, 1)
            duplicate = original.replace(line, line + '\t' + line, 1)
            decoy = original.replace('G {}\n', 'G {\n' + wrong_line + '}\n')
            for label, text, diagnostic in (
                ('clean', original, None),
                ('only in G', displaced,
                 rf"missing zpdk45_L_values \(expected '{expected_lengths}'\)"),
                ('correct in G, wrong in K', wrong_in_k, rf'L_values.*{wrong}'),
                ('equal duplicate in K', duplicate, r'duplicate .*L_values'),
                ('wrong in G, correct in K', decoy, None),
                ('restored', path.read_text(), None),
            ):
                with self.subTest(symbol=name, case=label):
                    if diagnostic is None:
                        self.check_ranges(text, contract)
                    else:
                        with self.assertRaisesRegex(ValueError, diagnostic):
                            self.check_ranges(text, contract)
            self.assertEqual(path.read_text(), original)

    def test_quoted_template_and_property_whitespace(self):
        for contract in self.contracts:
            with self.subTest(symbol=contract['name']):
                original = (self.symbol_dir / (contract['name'] + '.sym')).read_text()
                lengths = ','.join(map(str, contract['parameters']['L']['values']))
                line = f'zpdk45_L_values={lengths}\n'
                quoted = original.replace(
                    'template="', 'template="note=' + r'\\\"shown\\\"' + '\n' + line, 1)
                self.assertNotEqual(quoted, original)
                self.check_ranges(quoted, contract)
                with self.assertRaisesRegex(ValueError, r'missing .*L_values'):
                    self.check_ranges(quoted.replace(line, '', 1), contract)

                spaced = original.replace(line, f'\t zpdk45_L_values \t= "{lengths}" \t\n', 1)
                spaced = spaced.replace('K {type=primitive\n', ' \tK\t{ type=primitive ', 1)
                self.assertNotEqual(spaced, original)
                self.check_ranges(spaced.replace('\n', '\r\n'), contract)

    def test_only_top_level_k_records_count(self):
        for contract in self.contracts:
            with self.subTest(symbol=contract['name']):
                original = (self.symbol_dir / (contract['name'] + '.sym')).read_text()
                nested_text = original.replace('G {}\n', 'G {K {type=primitive\\}\n}\n', 1)
                self.assertNotEqual(nested_text, original)
                self.check_ranges(nested_text, contract)
                for text, count in (
                    (nested_text.replace('K {type=primitive\n', 'V {type=primitive\n', 1), 0),
                    (original + ' \tK {type=primitive}\n', 2),
                ):
                    with self.subTest(records=count), self.assertRaisesRegex(
                            ValueError, rf'K record, found {count}'):
                        self.check_ranges(text, contract)

                lengths = ','.join(map(str, contract['parameters']['L']['values']))
                line = f'zpdk45_L_values={lengths}\n'
                delimiter = '}\nV {}\n'
                self.assertEqual(original.count(delimiter), 1)
                self.assertEqual(original.count(line), 1)
                unclosed = original.replace(delimiter, '\nV {}\n', 1)
                displaced = unclosed.replace(line, '', 1).replace('V {}\n', 'V {\n' + line + '}\n', 1)
                for label, text in (('unclosed K', unclosed), ('unclosed K, list in V', displaced)):
                    with self.subTest(case=label), self.assertRaisesRegex(
                            ValueError, r'symbol parameter range differs from contract: malformed symbol record'):
                        self.check_ranges(text, contract)
