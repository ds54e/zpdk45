# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Verify the high-threshold views from a relocated make pdk installation."""
from pathlib import Path
import re
import shutil
import sys
import tempfile
import unittest

from tests.hvt_fit_fixture import guarded_run

from checks.pex import complete_record, qualification
from generators.klayout import pdk

# The selector subprocess took 0.852 s under load. Allow about three times that.
SELECTOR_SECONDS = 2.6

EXAMPLE = Path('examples/analog/hvt_inverter')


def selector_inventory(netlist, source):
    script = ('import sys; from generators.klayout.netlist_ref import load_hierarchical; '
              '_, ignored = load_hierarchical(sys.argv[1], "INV_HVT"); print(*ignored)')
    return guarded_run([sys.executable, '-B', '-c', script, netlist], cwd=source,
                       capture_output=True, text=True, timeout=SELECTOR_SECONDS,
                       operation='HVT selector inventory')


class HVTInstallTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.work = Path(cls.enterClassContext(tempfile.TemporaryDirectory()))
        cls.kit = pdk.build(cls.work/'pdk').rename(cls.work/'relocated')

    def test_selector_inventory_in_place_without_patch(self):
        # Import from a disposable checkout so build/pdk is the reader's
        # own unpatched path, even when the test runner has no installed kit.
        source = self.work/'source'
        shutil.copytree(pdk.ROOT, source, ignore=shutil.ignore_patterns(
            '.*', 'build', 'logs', 'reviews', '__pycache__', '*.pyc'))
        kit = source/'build/pdk'
        shutil.copytree(self.kit, kit)
        netlist = kit/EXAMPLE/'netlist/inv_hvt.cdl'
        cdl = netlist.read_text().replace(
            '.SUBCKT INV_HVT VDD VSS IN OUT\n', '.SUBCKT INV_HVT VDD VSS IN OUT\n'
            '.lib build/pdk/libs.tech/ngspice/zpdk45_hvt_x.lib tt\n')
        netlist.write_text(cdl)
        result = selector_inventory(netlist, source)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, '.lib build/pdk/libs.tech/ngspice/zpdk45_hvt_x.lib tt\n')

    def test_lef_module_resolves_standard_cells_in_the_relocated_kit(self):
        script = ("from generators.digital.stdcells.lef import generate\n"
                  "from generators.digital.stdcells.generate import build\n"
                  "assert 'MACRO INV_X1\\n' in generate((build('INV_X1'),))\n")
        result = guarded_run([sys.executable, '-B', '-c', script], cwd=self.kit,
                             capture_output=True, text=True, timeout=SELECTOR_SECONDS,
                             operation='Relocated standard-cell LEF')
        self.assertEqual(result.returncode, 0, result.stderr)


class PreservedQualificationTests(unittest.TestCase):
    def test_wire_records_refuse_a_changed_rule_input(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for path in ('checks', 'generators'):
            (root/path).symlink_to(pdk.ROOT/path, target_is_directory=True)
        shutil.copytree(pdk.ROOT/'tech', root/'tech')
        for reader in (qualification, complete_record):
            reader.load_record(root=root)
        rules = root/'tech/rules.json'
        rules.write_bytes(re.sub(rb'("id": "GRID\.1",.*?"value": )2500,', rb'\g<1>3500,',
                                 rules.read_bytes(), count=1, flags=re.S))
        with self.assertRaisesRegex(ValueError, 'Wire qualification record unavailable or stale') as refused:
            qualification.load_record(root=root)
        self.assertEqual(str(refused.exception.__cause__), 'input identity is stale')
        with self.assertRaisesRegex(ValueError, r'changed inputs: tech/rules\.json'):
            complete_record.load_record(root=root)


class HVTStdcellViewTests(unittest.TestCase):
    def test_hvt_views_keep_the_base_ports_and_logic(self):
        from generators.digital.stdcells import hvt_library as hvt, lef, verilog
        from generators.digital.stdcells.generate import build

        self.assertEqual(len(hvt.NAMES), 12)
        for name in hvt.NAMES:
            with self.subTest(cell=name):
                base = hvt.base_name(name)
                expected_lef = lef.generate((build(base),)).replace(f'MACRO {base}\n', f'MACRO {name}\n')
                self.assertEqual(lef.generate((hvt.build_hvt(name),)),
                                 expected_lef.replace(f'END {base}\n', f'END {name}\n'))
                self.assertEqual(verilog.render((name,)),
                                 verilog.render((base,)).replace(f'module {base}(', f'module {name}('))

    def test_unknown_cells_are_rejected(self):
        from dataclasses import replace
        from generators.digital.stdcells import lef, verilog
        from generators.digital.stdcells.generate import build

        for name in ('UNKNOWN_X1', 'NOR4_X1_HVT'):
            with self.subTest(cell=name):
                with self.assertRaisesRegex(ValueError, 'Unknown standard cell'):
                    lef.generate((replace(build('INV_X1'), name=name),))
                with self.assertRaisesRegex(ValueError, 'Unknown standard cell'):
                    verilog.render((name,))

    def test_simulation_deck_quotes_include_paths_with_spaces(self):
        from checks.digital import hvt_stdcell_card as card

        work = Path('work with spaces')
        name = 'INV_X1'
        spec = card.contracts((name,))[name]
        for vt, netlist in (('svt', 'INV_X1.cdl'), ('hvt', 'INV_X1_HVT.tt.sim.cdl')):
            with self.subTest(vt=vt):
                text = card.deck(name, spec, 'delay', vt, 'tt', work)
                self.assertEqual(text.splitlines()[1], f'.include "{(work/netlist).as_posix()}"')
