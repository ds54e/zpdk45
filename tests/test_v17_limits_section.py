# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check when the dual-domain converter limits appear and what they disclose."""

import json
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import unittest

from models.fit import limits
from tests.test_user_guide import public_vocabulary


HEADING = '## Dual-domain converter limits in release 1.7'


class DualDomainLimitsTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        shutil.copytree(limits.ROOT/'tech', self.root/'tech')
        for name in ('checks', 'devices', 'docs', 'env', 'examples', 'generators',
                     'liberty', 'models', 'NOTICE', 'sources', 'sram'):
            (self.root/name).symlink_to(limits.ROOT/name)
        self.marker = self.root/'tech/kit.json'
        self.config = json.loads(self.marker.read_text(encoding='utf-8'))
        self.assertTrue((self.root/'examples/mixed/converter/dual_domain_compact_die.py').is_file())

    def render(self, selected, selectable):
        config = dict(self.config, version=selected, selectable_versions=list(selectable))
        self.marker.write_text(json.dumps(config), encoding='utf-8')
        return limits.render(self.root)

    def test_earlier_selections_omit_the_section_even_when_17_is_selectable(self):
        for version in ('1.2', '1.3', '1.4', '1.5', '1.6'):
            with self.subTest(version=version):
                page = self.render(version, (version, '1.7'))
                self.assertNotIn(HEADING, page)
                self.assertNotIn('v17_converter_closure.py', page)
                self.assertNotIn('26,062.67 ps', page)
                self.assertNotIn('--vin-slice 0/1 --pex-corners typ', page)

    def test_17_discloses_the_checked_scope_and_physical_limits(self):
        page = self.render('1.7', ('1.6', '1.7'))
        self.assertEqual(page.count(HEADING), 1)
        section = page.split(HEADING, 1)[1].split('\n## ', 1)[0]
        self.assertEqual(public_vocabulary(section), [])
        prose = ' '.join(section.split())
        for disclosure in (
            'was simulated at all ten bench inputs',
            'typical transistor (`tt`) and wire RC (`typ`) corners at 25 °C',
            '1.0 V on `VDDC` and 1.8 V on `VDDIO`',
            'ramp uses a behavioral source',
            'Only 0.550 V and 0.625 V passed, returning codes 7 and 9, respectively',
            'pre-layout single-supply converter simulations, both slow and fast corners returned '
            'codes 3 and 5 at the same inputs',
            'passing slice used `--vin-slice 0/5 --pex-corners typ`',
            'other eight inputs failed in the full sweep (`--vin-slice 0/1 --pex-corners typ`), '
            'which exited with status 1',
            'At 0.70 V and 0.775 V the core reached codes 11 and 14, respectively, '
            'but `pad_done` had an unsettled logic level at 65.5 ns',
            'At 0.93 V and 0.95 V the core reached code 15 and `pad_done` failed the same '
            'logic-level check at 65.5 ns',
            'ramp enable reached 0.9 V at the pad 26,062.67 ps into the run',
            '10.6 ns (four clocks) after the start edge',
            'delay put ramp equality after the last '
            'countable clock edge at 0.85, 0.8577, 0.875 and 0.91 V',
            'simulation timed out at code 15 at all four inputs, failing the timeout criterion '
            'for inputs below 0.92 V',
            'output pad series resistor was lengthened from 40 µm to 46 µm to move the comparator '
            'transition off the sampling edge at 0.550 V',
            '24 ns rise and 19 ns fall times into 2 pF',
            '1.98 mA from `VDDIO` at idle',
            'grounds differed by 0.21–0.28 V DC with both ground pads held at 0 V',
            'Local `VDDIO` was 1.67–1.70 V and the `IO_UP` output-low level was 0.24–0.31 V',
            '42.3 mm of poly across 1,734 resistor bodies',
            'omits capacitance to the substrate from all 1,737 poly resistor bodies (42.9 mm of poly)',
            'a conductive substrate path between the ground domains',
            'full-die core clock peaked at 0.86–0.96 V and had 20–80% rise times of 654–884 ps',
            'Static timing analysis assumed an 80 ps rise time at the core clock input and an 8 fF load',
            'wire capacitance touching each controller output is 32–41 fF, including mutual capacitance',
            'earlier comparator layout placed its transistors in a single row',
            'rising-trip offset of 43.530–46.529 mV',
            'met the 25 mV rising-trip limit at all 27 checked points',
            '`tt` at 27 °C, `ss` at 125 °C, `ff` at −40 °C',
            'inputs of 0.55, 0.75 and 0.95 V and low, typical and high wire RC',
            'all at a 1.0 V supply and 10 µA bias',
            'maximum rising-trip offset magnitude was 21.794 mV',
            'falling-trip offset magnitude reached 25.703 mV',
            'Both peaks occurred at `ss`, 125 °C, 0.55 V input and high wire RC',
        ):
            with self.subTest(disclosure=disclosure):
                self.assertIn(disclosure, prose)
