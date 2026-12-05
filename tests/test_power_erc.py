# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""CLI and connectivity tests for the standalone multi-domain power ERC."""
from contextlib import redirect_stderr
from copy import deepcopy
from io import StringIO
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from checks.lvs import power_erc
from generators.digital.stdcells.generate import ALL_NAMES, build, cdl


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / 'checks/lvs/power_erc.py'
CORE = {'power': 'VDD', 'ground': 'VSS', 'nominal_v': 1.0, 'max_v': 1.1}
IO = {'power': 'VDDIO', 'ground': 'VSSIO', 'nominal_v': 1.8, 'max_v': 1.80}
ANALOG = {'power': 'VDDA', 'ground': 'VSSA', 'nominal_v': 1.2, 'max_v': 1.32}
DOMAINS = {
    'domains': {'core': CORE, 'io': IO},
    'boundary_cells': {'LEVEL_SHIFTER': {
        'A': 'core', 'AB': 'core', 'Y': 'io', 'VDD': 'core', 'VSS': 'core', 'VDDIO': 'io', 'VSSIO': 'io',
    }},
}
VOLTAGE = 'ERC_THIN_OXIDE_OVERVOLTAGE'
BULK = 'ERC_BULK_WELL_BIAS'
CROSSING = 'ERC_UNSHIFTED_CROSSING'
SHORT = 'ERC_RAIL_SHORT'
UNKNOWN = 'ERC_UNKNOWN_DEVICE'

DUAL = """* Core complementary drivers and a cross-coupled IO level shifter
.SUBCKT xtop IN OUT VDD VSS VDDIO VSSIO
Xcore IN MID VDD VSS core_inv
Xcomplement MID MIDB VDD VSS core_inv
Xshift MID MIDB SHIFTED VDD VSS
+ VDDIO VSSIO / LEVEL_SHIFTER
xdriver SHIFTED OUT VDDIO VSSIO io_inv
.ENDS xtop
.subckt core_inv A Y P N
Mpu Y A P P pfet_core W=180n L=50n NF=1 M=1
Mpd Y A N N nfet_core W=90n L=50n NF=1 M=1
.ends
.subckt LEVEL_SHIFTER A AB Y VDD VSS VDDIO VSSIO
Mcorep CORE_SENSE A VDD VDD pfet_core
Mcoren CORE_SENSE A VSS VSS nfet_core
MupY Y YB VDDIO VDDIO pfet_thkox
MupYb YB Y VDDIO VDDIO pfet_thkox
MdownY Y AB VSSIO VSSIO nfet_thkox
MdownYb YB A VSSIO VSSIO nfet_thkox
.ends
.subckt io_inv A Y P N
Mpu Y A P P pfet_thkox W=1u L=180n
mPd Y a N N nfet_thkox W = 1u
+ L=180n nf=1 M=1
.ends io_inv
.end
"""

LS_DOWN = """.subckt LS_DOWN IN_IO OUT_1V0 VDD VSS
Mpullup OUT_1V0 VDD VDD VDD pfet_core
Minput OUT_1V0 IN_IO VSS VSS nfet_thkox
.ends
"""
DOWN_DOMAINS = {'domains': {'core': CORE, 'io': IO},
                'boundary_cells': {'LS_DOWN': {'IN_IO': 'io', 'OUT_1V0': 'core'}}}


def inject(line):
    return DUAL.replace('.ENDS xtop', line + '\n.ENDS xtop', 1)


def audit(netlist, manifest=DOMAINS, top='xtop'):
    return power_erc.audit(netlist, top, json.dumps(manifest))


def cli_args(netlist, domains, out, top):
    return ['--netlist', str(netlist), '--top', top, '--domains', str(domains), '--out', str(out)]


class PowerErcTests(unittest.TestCase):
    def assert_clean(self, code, result, devices=None):
        self.assertEqual(code, 0, result)
        self.assertEqual(result['status'], 'pass')
        self.assertEqual(result['violations'], [])
        if devices is not None:
            self.assertEqual(result['devices_checked'], devices)

    def cli(self, netlist, manifest=DOMAINS, *, top='xtop', seed='1'):
        build_dir = ROOT / 'build'
        build_dir.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(prefix='power-erc-', dir=build_dir) as directory:
            inputs = Path(directory)
            netlist_path = netlist
            if isinstance(netlist, str):
                netlist_path = inputs / 'input.cdl'
                netlist_path.write_text(netlist, encoding='utf-8')
            (inputs / 'domains.json').write_text(json.dumps(manifest), encoding='utf-8')
            out = inputs / 'report.json'
            proc = subprocess.run(
                [sys.executable, '-B', str(SCRIPT), *cli_args(netlist_path, inputs / 'domains.json', out, top)],
                env={**os.environ, 'PYTHONHASHSEED': seed}, capture_output=True, text=True, timeout=15, check=False,
            )
            self.assertTrue(out.is_file(), proc.stderr)
            contents = out.read_bytes()
        return proc.returncode, json.loads(contents), contents

    def rule(self, code, result, rule):
        self.assertEqual(code, 1, result)
        self.assertEqual(result['status'], 'fail')
        rows = [row for row in result['violations'] if row['rule'] == rule]
        self.assertTrue(rows, result)
        self.assertEqual(set(rows[0]), {'rule', 'instance', 'model', 'terminal', 'net', 'domain', 'detail'})
        return rows

    def test_real_generated_standard_cell_cdl(self):
        self.assertEqual(len(set(ALL_NAMES)), 53)
        cells = [build(name) for name in ALL_NAMES]
        source = ''.join(cdl(cell) for cell in cells)
        for cell in cells:
            with self.subTest(cell=cell.name):
                code, result, _ = self.cli(source, {'domains': {'core': CORE}}, top=cell.name)
                self.assert_clean(code, result, len(cell.devices))
                if cell.devices:
                    self.assertGreaterEqual(result['nets_checked'], 4)
                else:
                    self.assertEqual(result['nets_checked'], 2)

    def test_shipped_thick_oxide_cdl_with_default_ratings(self):
        source = ROOT / 'checks/drc/thkox_body.cdl'
        manifest = {'domains': {'io': {**IO, 'ground': 'VSS'}}}
        for top in ('body_n_tied', 'body_p_tied'):
            with self.subTest(top=top):
                code, result, _ = self.cli(source, manifest, top=top)
                self.assert_clean(code, result, devices=1)

    def test_clean_dual_domain(self):
        code, result, _ = self.cli(DUAL, top='XTOP')
        self.assert_clean(code, result, 12)
        self.assertEqual(result['top'], 'xtop')
        self.assertEqual(result['nets_checked'], 11)

    def test_primary_boundary_input_seeds_thin_oxide_gate_voltage(self):
        source = """.subckt TOP IN_1V8 OUT_1V0 VDD VSS
Mn OUT_1V0 IN_1V8 VSS VSS nfet_core
Mp OUT_1V0 IN_1V8 VDD VDD pfet_core
.ends
"""
        for maximum in (1.80, 1.98):
            with self.subTest(maximum=maximum):
                manifest = {'domains': {'core': CORE, 'io': {**IO, 'max_v': maximum}},
                            'boundary_cells': {'TOP': {'IN_1V8': 'io', 'OUT_1V0': 'core'}}}
                code, result, _ = self.cli(source, manifest, top='TOP')
                rows = self.rule(code, result, VOLTAGE)
                self.assertEqual({(row['model'], row['terminal'], row['net'], row['domain']) for row in rows},
                                 {('nfet_core', 'G', 'IN_1V8', 'io'), ('pfet_core', 'G', 'IN_1V8', 'io')})
                self.assertEqual(result['violations'], rows)

    def test_standalone_down_shifter_uses_the_declared_input_limit(self):
        good_code, good_result, _ = self.cli(LS_DOWN, DOWN_DOMAINS, top='LS_DOWN')
        self.assert_clean(good_code, good_result, devices=2)
        source = LS_DOWN.replace('nfet_thkox', 'nfet_core')
        code, result, _ = self.cli(source, DOWN_DOMAINS, top='LS_DOWN')
        row, = self.rule(code, result, VOLTAGE)
        self.assertEqual((row['instance'], row['terminal'], row['net']), ('LS_DOWN/Minput', 'G', 'IN_IO'))
        self.assertEqual(result['violations'], [row])

    def test_boundary_input_seeds_the_net_for_an_external_gate_branch(self):
        source = """.subckt TOP PAD_1V8 OUT_1V0 VDD VSS
Xls PAD_1V8 OUT_1V0 VDD VSS LS_DOWN
Mbypass VSS PAD_1V8 VSS VSS nfet_core
.ends
""" + LS_DOWN
        code, result, _ = self.cli(source, DOWN_DOMAINS, top='TOP')
        voltage, = self.rule(code, result, VOLTAGE)
        crossing, = self.rule(code, result, CROSSING)
        self.assertEqual((voltage['instance'], voltage['net'], voltage['domain']), ('TOP/Mbypass', 'PAD_1V8', 'io'))
        self.assertEqual((crossing['instance'], crossing['domain']), ('TOP/Mbypass', 'io->core'))

    def test_boundary_input_still_checks_the_external_driver(self):
        source = """.subckt TOP OUT_1V0 VDD VSS
Mdriver PAD_1V8 VDD VDD VDD pfet_core
Xls PAD_1V8 OUT_1V0 VDD VSS LS_DOWN
.ends
""" + LS_DOWN
        code, result, _ = self.cli(source, DOWN_DOMAINS, top='TOP')
        row, = self.rule(code, result, CROSSING)
        self.assertEqual((row['instance'], row['terminal'], row['domain']), ('TOP/Xls', 'IN_IO', 'core->io'))

    def test_boundary_inputs_conflict_on_the_same_region(self):
        source = """.subckt TOP PAD_1V8 OUT_1V0 VDD VSS
Xls PAD_1V8 OUT_1V0 VDD VSS LS_DOWN
.ends
""" + LS_DOWN
        manifest = deepcopy(DOWN_DOMAINS)
        manifest['boundary_cells']['TOP'] = {'PAD_1V8': 'core', 'OUT_1V0': 'core'}
        code, result, _ = self.cli(source, manifest, top='TOP')
        rows = self.rule(code, result, CROSSING)
        pin_rows = {(row['instance'], row['terminal'], row['domain']) for row in rows if row['net'] == 'PAD_1V8'}
        self.assertEqual(pin_rows, {('TOP', 'PAD_1V8', 'io->core'), ('TOP/Xls', 'IN_IO', 'core->io')})

    def test_declared_boundary_input_tied_to_its_power_rail(self):
        direct = DUAL.replace('Xshift MID MIDB', 'Xshift VDD MIDB')
        external = inject('Rpull VDD TIED 1k').replace('Xshift MID MIDB', 'Xshift TIED MIDB')
        internal = direct.replace('MdownYb YB A ', 'Rinput A TIED 1k\nMdownYb YB TIED ')
        for connection, source in (('direct', direct), ('external resistor', external),
                                   ('internal resistor', internal)):
            with self.subTest(connection=connection):
                code, result, _ = self.cli(source)
                self.assert_clean(code, result, devices=12)

        bypass = direct.replace('MdownYb YB A ', 'MdownYb YB VDD ')
        row, = self.rule(*audit(bypass), CROSSING)
        self.assertEqual((row['instance'], row['net'], row['domain']), ('xtop/Xshift/MdownYb', 'VDD', 'core->io'))

    def test_default_thick_oxide_limit_is_1_80_v(self):
        manifest = deepcopy(DOMAINS)
        manifest['domains']['io']['max_v'] = 1.80001
        rows = self.rule(*audit(DUAL, manifest), VOLTAGE)
        self.assertEqual({row['model'] for row in rows}, {'nfet_thkox', 'pfet_thkox'})
        self.assertTrue(all('1.8 V device limit' in row['detail'] for row in rows))

    def test_fault_io_thin_oxide(self):
        code, result, _ = self.cli(DUAL.replace('mPd Y a N N nfet_thkox', 'mPd Y a N N nfet_core'))
        rows = self.rule(code, result, VOLTAGE)
        self.assertEqual({(row['instance'], row['terminal'], row['net'], row['domain']) for row in rows},
                         {('xtop/xdriver/mPd', 'D', 'OUT', 'io'), ('xtop/xdriver/mPd', 'G', 'SHIFTED', 'io')})

    def test_fault_io_bulk_tied_to_core_or_ground(self):
        for bulk in ('VDD', 'VSS', 'FLOATING'):
            with self.subTest(bulk=bulk):
                cdl_text = DUAL.replace('MupY Y YB VDDIO VDDIO', f'MupY Y YB VDDIO {bulk}')
                code, result, _ = self.cli(cdl_text)
                rows = self.rule(code, result, BULK)
                self.assertEqual([(row['instance'], row['terminal'], row['domain']) for row in rows],
                                 [('xtop/Xshift/MupY', 'B', 'io')])
                self.assertEqual(rows[0]['net'], f'xtop/Xshift/{bulk}' if bulk == 'FLOATING' else bulk)

    def test_fault_bypass_boundary_in_both_directions(self):
        source = DUAL.replace('xdriver SHIFTED OUT', 'xdriver MID OUT').replace('Xcore IN MID', 'Xcore OUT MID')
        code, result, _ = self.cli(source)
        rows = self.rule(code, result, CROSSING)
        self.assertEqual({(row['instance'], row['net'], row['domain']) for row in rows},
                         {('xtop/Xcore/Mpd', 'OUT', 'io->core'), ('xtop/Xcore/Mpu', 'OUT', 'io->core'),
                          ('xtop/xdriver/mPd', 'MID', 'core->io'), ('xtop/xdriver/Mpu', 'MID', 'core->io')})

    def test_fault_gate_tied_to_lower_power_rail(self):
        for gate, feed in (('VDD', ''), ('GATE', 'Rpull VDD GATE 1k')):
            with self.subTest(gate=gate):
                source = inject(feed).replace('xdriver SHIFTED OUT', f'xdriver {gate} OUT')
                code, result, _ = self.cli(source)
                rows = self.rule(code, result, CROSSING)
                self.assertEqual({(row['instance'], row['terminal'], row['net'], row['domain']) for row in rows},
                                 {('xtop/xdriver/Mpu', 'G', gate, 'core->io'),
                                  ('xtop/xdriver/mPd', 'G', gate, 'core->io')})

    def test_fault_rail_bridge(self):
        for bridge, location in (('rBridge VDD VDDIO 0.1', 'xtop/rBridge'),
                                 ('.CONNECT VDD VDDIO', 'xtop/line 8'),
                                 ('Xshort VDD VDDIO tied', 'xtop/Xshort/P')):
            with self.subTest(bridge=bridge):
                source = inject(bridge).replace('.end\n', '.subckt tied P P\n.ends\n.end\n')
                code, result, _ = self.cli(source)
                rows = self.rule(code, result, SHORT)
                self.assertEqual([(r['instance'], r['net'], r['domain']) for r in rows],
                                 [(location, 'VDD', 'core,io')])
                self.assertIn('VDDIO', rows[0]['detail'])

    def test_fault_rail_bridge_with_resistor_multiplier(self):
        for bridge in ('Rb VDD VDDIO 2 m=4', 'Rb VDD VDDIO R=2 M = 4'):
            with self.subTest(bridge=bridge):
                code, result, _ = self.cli(inject(bridge))
                row, = self.rule(code, result, SHORT)
                self.assertEqual(row['instance'], 'xtop/Rb')
                self.assertIn('0.5 ohm', row['detail'])
        self.assert_clean(*audit(inject('Rb VDD VDDIO 2 m=2')))

    def test_bad_resistor_multiplier(self):
        for multiplier in ('m=0', 'm=-4', 'm=invalid', 'm=NaN', 'm=Inf', 'm=', 'm=2 M=4'):
            with self.subTest(multiplier=multiplier):
                code, result, _ = self.cli(inject(f'Rb VDD VDDIO 2 {multiplier}'))
                self.assertEqual(code, 2)
                self.assertEqual(result['status'], 'fail')
                self.assertIn('resistor multiplier', result['error'])

    def test_unsupported_resistor_parameters_fail_closed(self):
        for parameter in ('scale=0.25', 'mult=3', 'm=1 SCALE=0.25'):
            with self.subTest(parameter=parameter):
                source = inject(f'Rb VDD VDDIO 2 {parameter}')
                with self.assertRaisesRegex(power_erc.InputError, 'unsupported resistor parameter'):
                    audit(source)
                code, result, _ = self.cli(source)
                self.assertEqual(code, 2)
                self.assertIn('unsupported resistor parameter', result['error'])

    def test_subcircuit_instance_rejects_unsupported_scaling(self):
        deck = '.subckt rc P N\nRpath P N 2\n.ends\n.end\n'
        cases = (
            ('m=4', 'unit multiplier'),
            ('m=1.0000000000000000000000000001', 'unit multiplier'),
            ('scale=0.25', 'unsupported subcircuit instance parameter'),
            ('m=1 m=4', 'unsupported subcircuit instance parameter'),
        )
        for parameter, error in cases:
            with self.subTest(parameter=parameter):
                source = inject(f'Xb VDD VDDIO rc {parameter}').replace('.end\n', deck)
                with self.assertRaisesRegex(power_erc.InputError, error):
                    audit(source)
                code, result, _ = self.cli(source)
                self.assertEqual(code, 2)
                self.assertIn(error, result['error'])
        source = inject('Xb VDD VDDIO rc PARAMS: M = 1.0').replace('.end\n', deck)
        self.assert_clean(*audit(source))

    def test_distinct_rail_formals_tied_to_one_actual(self):
        rows = self.rule(*audit(DUAL.replace('+ VDDIO VSSIO /', '+ VDD VSSIO /')), SHORT)
        self.assertEqual([(r['instance'], r['net'], r['domain']) for r in rows], [('xtop/Xshift', 'VDD', 'core,io')])

    def test_rail_path_threshold_and_nonconducting_passives(self):
        manifest = deepcopy(DOMAINS)
        manifest['domains']['analog'] = ANALOG
        eligible = 'Rfirst VSS link 250m\nRsecond link VSSA R = .5ohm\nRshunt VDD VSS 100m'
        rows = self.rule(*audit(inject(eligible), manifest), SHORT)
        self.assertEqual({(r['net'], r['detail'].split(' are joined')[0]) for r in rows},
                         {('VDD', 'VDD and VSS'), ('VDD', 'VDD and VSSA'), ('VSS', 'VSS and VSSA')})
        self.assertIn('0.75 ohm', next(row['detail'] for row in rows if row['net'] == 'VSS'))
        blocked = 'Rfirst VDD N 300m\nRsecond N VDDIO 700m\nC1 VDD VDDIO 1p\nD1 VSS VSSIO diode'
        self.assert_clean(*audit(inject(blocked)))

    def test_parallel_and_series_parallel_rail_shorts(self):
        cases = (
            ('Rb VDD VDDIO 1.2\nRa VDDIO VDD 1.2', '0.6', ('Ra', 'Rb')),
            ('Ra VDD VDDIO 2.4\nRb VDD VDDIO 2.4\nRc VDDIO VDD 2.4', '0.8', ('Ra', 'Rb', 'Rc')),
            ('Rlead VDD N 0.4\nRb N VDDIO 1.0\nRa VDDIO N 1.0', '0.9', ('Rlead', 'Ra', 'Rb')),
            ('Rb VDD VDDIO 100\nRa VDDIO VDD 0', '0', ('Ra', 'Rb')),
        )
        for bridge, ohms, instances in cases:
            with self.subTest(ohms=ohms):
                code, result, _ = self.cli(inject(bridge))
                row, = self.rule(code, result, SHORT)
                route = ', '.join(f'xtop/{instance}' for instance in instances)
                self.assertEqual(row['instance'], f'xtop/{instances[0]}')
                self.assertEqual(row['detail'], f'VDD and VDDIO are joined by {ohms} ohm via {route}')

    def test_parallel_rail_shorts_across_zero_ohm_aliases(self):
        for alias in ('Rz VDD a 0', '.connect VDD a'):
            with self.subTest(alias=alias):
                code, result, _ = self.cli(inject(f'{alias}\nRa a VDDIO 1.2\nRb VDD VDDIO 1.2'))
                row, = self.rule(code, result, SHORT)
                self.assertEqual(row['detail'], 'VDD and VDDIO are joined by 0.6 ohm via xtop/Ra, xtop/Rb')

    def test_huge_parallel_resistor_does_not_mask_rail_short(self):
        code, result, _ = self.cli(inject('Ra VDD VSS 0.5\nRb VDD VSS 1e5000'))
        self.rule(code, result, SHORT)

    def test_parallel_resistors_at_or_above_threshold_are_clean(self):
        cases = ('Ra VDD VDDIO 2.2\nRb VDDIO VDD 2.2',
                 'Ra VDD VDDIO 1.5\nRb VDDIO VDD 3',
                 'Rlead VDD N 0.4\nRa N VDDIO 1.2\nRb N VDDIO 1.2',
                 '.connect VDD a\nRz VDDIO b 0\nRa a b 1.5\nRb VDD VDDIO 3')
        for bridge in cases:
            with self.subTest(bridge=bridge):
                code, result, _ = self.cli(inject(bridge))
                self.assert_clean(code, result, devices=12)

    def test_forward_diodes_propagate_overvoltage_and_crossings(self):
        conduits = (
            'D_FWD VDDIO gate_n d_esd',
            'D2 n1 gate_n d_esd\nD1 VDDIO n1 d_esd',
            'Rfeed n1 gate_n 1k\nD_FWD SHIFTED n1 d_esd',
        )
        for conduit in conduits:
            with self.subTest(conduit=conduit):
                source = inject(conduit + '\nMprobe VSS gate_n VSS VSS nfet_core')
                code, result, _ = self.cli(source)
                voltage, = self.rule(code, result, VOLTAGE)
                crossing, = self.rule(code, result, CROSSING)
                self.assertEqual((voltage['instance'], voltage['terminal'], voltage['domain']),
                                 ('xtop/Mprobe', 'G', 'io'))
                self.assertEqual((crossing['instance'], crossing['domain']), ('xtop/Mprobe', 'io->core'))

    def test_forward_diode_propagates_declared_input_voltage(self):
        source = """.subckt TOP IN_1V8 OUT_1V0 VDD VSS
D_FWD IN_1V8 gate_n d_esd
Mn OUT_1V0 gate_n VSS VSS nfet_core
Mp OUT_1V0 gate_n VDD VDD pfet_core
.ends
"""
        manifest = {'domains': {'core': CORE, 'io': IO},
                    'boundary_cells': {'TOP': {'IN_1V8': 'io', 'OUT_1V0': 'core'}}}
        code, result, _ = self.cli(source, manifest, top='TOP')
        rows = self.rule(code, result, VOLTAGE)
        self.assertEqual({(row['terminal'], row['net'], row['domain']) for row in rows}, {('G', 'gate_n', 'io')})
        self.assertEqual(len(rows), 2)

    def test_reverse_esd_clamps_do_not_drive_a_core_gate(self):
        source = inject('D_UP MID VDDIO d_esd\nD_DN VSS MID d_esd')
        code, result, _ = self.cli(source)
        self.assert_clean(code, result, devices=12)

    def test_passive_ground_on_a_diode_fed_input_is_not_an_external_driver(self):
        source = """.subckt TOP A B VSS
D_FWD A B d_esd
Rpull B VSS 1k
.ends
"""
        manifest = {'domains': {'core': CORE, 'io': IO}, 'boundary_cells': {'TOP': {'A': 'io', 'B': 'io'}}}
        code, result, _ = self.cli(source, manifest, top='TOP')
        self.assert_clean(code, result, devices=0)

    def test_shared_ground_must_be_explicit_and_does_not_spread_voltage(self):
        manifest = deepcopy(DOMAINS)
        manifest['domains']['io']['ground'] = 'vss'
        source = DUAL.replace('VSSIO', 'VSS')
        source = source.replace('.subckt LEVEL_SHIFTER A AB Y VDD VSS VDDIO VSS',
                                '.subckt LEVEL_SHIFTER A AB Y VDD VSS VDDIO VSSIO')
        code, result, _ = self.cli(source, manifest)
        self.assertEqual(code, 2)
        self.assertIn('duplicate rail', result['error'])
        manifest['domains']['io']['shared_ground'] = True
        self.assert_clean(*audit(source, manifest))

    def test_nmos_decaps_on_shared_ground(self):
        manifest = {'domains': {'core': CORE, 'io': {**IO, 'ground': 'VSS', 'shared_ground': True}}}
        source = """.subckt xtop VDD VDDIO VSS
Mcore VSS VDD VSS VSS nfet_core
Mio VSS VDDIO VSS VSS nfet_thkox
.ends
"""
        code, result, _ = self.cli(source, manifest)
        self.assert_clean(code, result, devices=2)

    def test_generated_tie_cells_on_shared_ground(self):
        manifest = {'domains': {'core': CORE, 'io': {**IO, 'ground': 'VSS', 'shared_ground': True}}}
        source = """.subckt xtop LO HI VDD VDDIO VSS
Xhigh HI VDD VSS TIEHI
Xlow LO VDD VSS TIELO
.ends
""" + cdl(build('TIEHI')) + cdl(build('TIELO'))
        code, result, _ = self.cli(source, manifest)
        self.assert_clean(code, result, devices=4)

    def test_resistor_and_stack_propagate_to_gate_and_bulk(self):
        source = """.subckt xtop VDD VSS VDDIO VSSIO
Rfeed VDDIO feed 5kohms
Mstack feed VSSIO bus VSSIO nfet_thkox
Mprobe VSS bus VSS VDDIO nfet_hvt
.ends
"""
        code, result = audit(source)
        rows = self.rule(code, result, VOLTAGE)
        self.assertEqual({(r['terminal'], r['net'], r['domain']) for r in rows},
                         {('G', 'bus', 'io'), ('B', 'VDDIO', 'io')})
        self.assertEqual(self.rule(code, result, BULK)[0]['instance'], 'xtop/Mprobe')
        self.assertEqual(self.rule(code, result, CROSSING)[0]['domain'], 'io->core')

    def test_voltage_limit_includes_equality_and_all_terminals(self):
        source = '.subckt xtop VDD VSS\nM1 VDD VDD VDD VDD pfet_hvt\n.ends\n'
        manifest = {'domains': {'core': deepcopy(CORE)}}
        self.assert_clean(*audit(source, manifest))
        manifest['domains']['core']['max_v'] = 1.10001
        rows = self.rule(*audit(source, manifest), VOLTAGE)
        self.assertEqual({r['terminal'] for r in rows}, set('DGSB'))

    def test_only_declared_formal_pin_exempts_gate(self):
        source = DUAL.replace('Xshift MID MIDB SHIFTED', 'Xshift MID MIDB MID SHIFTED')
        source = source.replace('LEVEL_SHIFTER A AB Y', 'LEVEL_SHIFTER A AB BYPASS Y')
        source = source.replace('MdownYb YB A ', 'MdownYb YB BYPASS ')
        rows = self.rule(*audit(source), CROSSING)
        self.assertEqual([(row['instance'], row['net']) for row in rows], [('xtop/Xshift/MdownYb', 'MID')])

    def test_boundary_does_not_exempt_other_cells_or_unbound_signals(self):
        source = DUAL.replace('MdownYb YB A VSSIO VSSIO nfet_thkox',
                              'Xbranch YB A VSSIO subdrive')
        source = source.replace('.end\n', '.subckt subdrive D G N\nm1 D G N N nfet_thkox\n.ends\n.end\n')
        self.assert_clean(*audit(source))
        manifest = deepcopy(DOMAINS)
        manifest['boundary_cells']['LEVEL_SHIFTER'].pop('A')
        rows = self.rule(*audit(source, manifest), CROSSING)
        self.assertEqual([(row['instance'], row['net']) for row in rows], [('xtop/Xshift/Xbranch/m1', 'MID')])

    def test_internal_crossing_must_reach_a_declared_output(self):
        source = DUAL.replace('MdownYb YB A ', 'MdownYb YB CORE_SENSE ')
        self.assert_clean(*audit(source))
        manifest = deepcopy(DOMAINS)
        manifest['boundary_cells']['LEVEL_SHIFTER'].pop('Y')
        rows = self.rule(*audit(source, manifest), CROSSING)
        self.assertIn(('xtop/Xshift/MdownYb', 'xtop/Xshift/CORE_SENSE'),
                      {(row['instance'], row['net']) for row in rows})

    def test_output_binding_seeds_voltage_without_power_connected_channel(self):
        source = DUAL.replace('MupY Y YB VDDIO VDDIO pfet_thkox\n', '')
        source = source.replace('MdownY Y AB', 'Ry Y SWITCH 2k\nMdownY SWITCH AB')
        source = source.replace('Xcore IN MID', 'Xcore SHIFTED MID').replace('xdriver SHIFTED OUT', 'xdriver IN OUT')
        code, result = audit(source)
        rows = self.rule(code, result, VOLTAGE)
        self.assertEqual({(r['instance'], r['terminal'], r['net']) for r in rows},
                         {('xtop/Xcore/Mpu', 'G', 'SHIFTED'), ('xtop/Xcore/Mpd', 'G', 'SHIFTED')})

    def test_boundary_signal_with_wrong_domain_is_reported(self):
        source = DUAL.replace('Xshift MID MIDB', 'Xshift OUT MIDB')
        rows = self.rule(*audit(source), CROSSING)
        self.assertEqual([(r['instance'], r['terminal'], r['domain']) for r in rows],
                         [('xtop/Xshift', 'A', 'io->core'), ('xtop/Xshift/Mcoren', 'G', 'io->core'),
                          ('xtop/Xshift/Mcorep', 'G', 'io->core')])

    def test_wrong_and_isolated_nmos_ground(self):
        source = DUAL.replace('mPd Y a N N nfet_thkox', 'mPd Y a N P nfet_thkox')
        rows = self.rule(*audit(source), BULK)
        self.assertEqual((rows[0]['instance'], rows[0]['net']), ('xtop/xdriver/mPd', 'VDDIO'))
        wrong_ground = DUAL.replace('MdownY Y AB VSSIO VSSIO', 'MdownY Y AB VSSIO VSS')
        row, = self.rule(*audit(wrong_ground), BULK)
        self.assertEqual((row['instance'], row['net'], row['domain']), ('xtop/Xshift/MdownY', 'VSS', 'io'))
        isolated = inject('.GLOBAL well').replace('mPd Y a N N nfet_thkox', 'mPd Y a N well nfet_thkox')
        manifest = deepcopy(DOMAINS)
        manifest['domains']['io']['isolated_grounds'] = ['WELL']
        self.assert_clean(*audit(isolated, manifest))
        self.assertEqual(self.rule(*audit(isolated), BULK)[0]['net'], 'well')

    def test_local_nets_and_global_ground(self):
        source = """ .global VSS
.subckt xtop VDD VSS
Xa gate1 Y1 VDD leaf
Xb gate2 Y2 VDD leaf
.ends
.subckt leaf A Y P
Mp NODE A P P pfet_core
Mn Y A NODE VSS nfet_core
.ends
"""
        self.assert_clean(*audit(source, {'domains': {'core': CORE}}), devices=4)
        _, result = audit(source, {'domains': {'core': CORE}})
        self.assertEqual(result['nets_checked'], 8)

    def test_flat_deck(self):
        source = '.title flat inverter\nm1 Y A 0 0 nfet_core\nM2 Y A VDD VDD pfet_core\n.end\n'
        manifest = {'domains': {'core': {**CORE, 'ground': '0'}}}
        self.assert_clean(*audit(source, manifest), devices=2)

    def test_unknown_model_can_only_be_used_with_explicit_rating(self):
        source = DUAL.replace('mPd Y a N N nfet_thkox', 'mPd Y a N N custom')
        code, result, _ = self.cli(source)
        self.assertEqual(code, 2)
        self.assertEqual(result['status'], 'fail')
        self.assertEqual([(row['rule'], row['instance'], row['model']) for row in result['violations']],
                         [(UNKNOWN, 'xtop/xdriver/mPd', 'custom')])
        manifest = {**DOMAINS, 'device_limits': {'CUSTOM': {'polarity': 'nmos', 'max_v': 1.98}}}
        self.assert_clean(*audit(source, manifest))
        row, = self.rule(*audit(source.replace('mPd Y a N N', 'mPd Y a N P'), manifest), BULK)
        self.assertEqual((row['instance'], row['net']), ('xtop/xdriver/mPd', 'VDDIO'))
        inferred = source.replace('mPd Y a N N custom', 'mPd Y a N N nfet_custom')
        self.assert_clean(*audit(inferred, {**DOMAINS, 'device_limits': {'nfet_custom': 1.80}}))
        self.rule(*audit(inferred, {**DOMAINS, 'device_limits': {'nfet_custom': 1.79}}), VOLTAGE)

    def test_custom_model_without_polarity_fails_closed(self):
        source = DUAL.replace('mPd Y a N N nfet_thkox', 'mPd Y a N P mystery')
        for entry in (1.98, {'max_v': 1.98}):
            with self.subTest(entry=entry):
                manifest = {**DOMAINS, 'device_limits': {'mystery': entry}}
                with self.assertRaisesRegex(power_erc.InputError, 'mystery.*polarity'):
                    audit(source, manifest)
                code, result, _ = self.cli(source, manifest)
                self.assertEqual(code, 2)
                self.assertEqual(result['status'], 'fail')
                self.assertIn('mystery requires an explicit MOS polarity', result['error'])

    def test_bad_hierarchy_and_parse_errors(self):
        for source, expected in (
            (inject('Xcycle IN OUT VDD VSS VDDIO VSSIO xtop'), 'recursive'),
            (inject('Xmissing IN OUT NO_SUCH_CELL'), 'undefined subcircuit'),
            (inject('Xbad IN core_inv'), 'expected 4 pins'),
            (inject('Mbad IN OUT VDD nfet_core'), 'invalid or unsupported element'),
            (inject('Rbad VDD VDDIO {RVAL}'), 'literal resistor value'),
            ('+ stray\n' + DUAL, 'orphan continuation'),
            (DUAL.replace('.SUBCKT xtop', '.SUBCKT OTHER').replace('.ENDS xtop', '.ENDS OTHER'), 'missing top'),
        ):
            with self.subTest(expected=expected):
                code, result, _ = self.cli(source)
                self.assertEqual(code, 2)
                self.assertEqual(result['status'], 'fail')
                self.assertIn(expected, result['error'])

    def test_bad_voltages(self):
        for key, value in (('nominal_v', -1), ('nominal_v', float('nan')), ('nominal_v', True),
                           ('nominal_v', '1.0'), ('max_v', float('inf')), ('max_v', 0.99), ('max_v', 0)):
            with self.subTest(key=key, value=value):
                manifest = deepcopy(DOMAINS)
                manifest['domains']['core'][key] = value
                code, result, _ = self.cli(DUAL, manifest)
                self.assertEqual(code, 2)
                self.assertEqual(result['status'], 'fail')
                self.assertIn(key, result['error'])

    def test_bad_domain_and_boundary_names(self):
        for mutate, error in (
            (lambda m: m['domains'].update(CORE=CORE), 'duplicate name'),
            (lambda m: m['domains']['io'].update(power='vDd', shared_ground=True), 'duplicate rail'),
            (lambda m: m['boundary_cells']['LEVEL_SHIFTER'].update(A='other'), 'unknown domain'),
            (lambda m: m['boundary_cells']['LEVEL_SHIFTER'].update(NO_PIN='io'), 'no declared boundary pin'),
        ):
            with self.subTest(error=error):
                manifest = deepcopy(DOMAINS)
                mutate(manifest)
                code, result, _ = self.cli(DUAL, manifest)
                self.assertEqual(code, 2)
                self.assertIn(error, result['error'])

    def test_equal_nominal_crossing_between_separate_grounds(self):
        source = """.subckt TOP IN OUT VDD_AON VSS_AON VDD_GATED VSS_GATED
Mdriver SIGNAL IN VSS_AON VSS_AON nfet_core
Mreceiver OUT SIGNAL VSS_GATED VSS_GATED nfet_core
.ends
"""
        manifest = {'domains': {
            'aon': {**CORE, 'power': 'VDD_AON', 'ground': 'VSS_AON'},
            'gated': {**CORE, 'power': 'VDD_GATED', 'ground': 'VSS_GATED'},
        }}
        code, result, _ = self.cli(source, manifest, top='TOP')
        row, = self.rule(code, result, CROSSING)
        self.assertEqual((row['instance'], row['terminal'], row['domain']), ('TOP/Mreceiver', 'G', 'aon->gated'))

    def test_equal_nominal_crossing_with_different_maximum_voltages(self):
        source = """.subckt TOP IN OUT VDD_WIDE VSS_WIDE VDD VSS
Mdriver SIGNAL IN VDD_WIDE VDD_WIDE pfet_thkox
Mreceiver OUT SIGNAL VSS VSS nfet_core
.ends
"""
        manifest = {'domains': {'wide': {**IO, 'power': 'VDD_WIDE', 'ground': 'VSS_WIDE', 'nominal_v': 1.0},
                                'core': CORE}}
        code, result, _ = self.cli(source, manifest, top='TOP')
        row, = self.rule(code, result, CROSSING)
        self.assertEqual((row['instance'], row['terminal'], row['domain']), ('TOP/Mreceiver', 'G', 'wide->core'))
        self.rule(code, result, VOLTAGE)

        manifest['boundary_cells'] = {'TOP': {'OUT': 'core'}}
        source = source.replace('Mdriver SIGNAL ', 'Mdriver OUT ').replace('Mreceiver OUT SIGNAL ', 'Mreceiver N IN ')
        code, result, _ = self.cli(source, manifest, top='TOP')
        row, = self.rule(code, result, CROSSING)
        self.assertEqual((row['instance'], row['terminal'], row['domain']), ('TOP', 'OUT', 'wide->core'))

    def test_cli_rejects_output_aliases_before_reading_inputs(self):
        build_dir = ROOT / 'build'
        build_dir.mkdir(exist_ok=True)
        cases = (('netlist', False), ('domains', False), ('symlink', False), ('hardlink', False), ('netlist', True))
        for alias, broken in cases:
            with self.subTest(alias=alias, broken=broken), tempfile.TemporaryDirectory(dir=build_dir) as directory:
                root = Path(directory)
                netlist, domains = root / 'input.cdl', root / 'domains.json'
                netlist_bytes = (('+ orphan\n' if broken else '') + DUAL).encode()
                domain_bytes = json.dumps(DOMAINS).encode()
                netlist.write_bytes(netlist_bytes)
                domains.write_bytes(domain_bytes)
                out = root / 'report.json'
                if alias == 'netlist':
                    out = netlist
                elif alias == 'domains':
                    out = domains
                elif alias == 'symlink':
                    out.symlink_to(netlist.name)
                elif alias == 'hardlink':
                    out.hardlink_to(domains)

                args = cli_args(netlist, domains, out, 'xtop')
                proc = subprocess.run([sys.executable, '-B', str(SCRIPT), *args],
                                      capture_output=True, text=True, timeout=15, check=False)
                self.assertEqual(proc.returncode, 2, proc.stderr)
                self.assertIn('--out aliases input file', proc.stderr)
                self.assertEqual(netlist.read_bytes(), netlist_bytes)
                self.assertEqual(domains.read_bytes(), domain_bytes)
                with patch.object(Path, 'read_text', side_effect=AssertionError('opened an aliased input')):
                    with redirect_stderr(StringIO()):
                        self.assertEqual(power_erc.main(args), 2)

    def test_cli_creates_report_with_umask(self):
        build_dir = ROOT / 'build'
        build_dir.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=build_dir) as directory:
            root = Path(directory)
            netlist, domains, out = root / 'input.cdl', root / 'domains.json', root / 'report.json'
            netlist.write_text(DUAL, encoding='utf-8')
            domains.write_text(json.dumps(DOMAINS), encoding='utf-8')
            args = cli_args(netlist, domains, out, 'xtop')
            proc = subprocess.run([sys.executable, '-B', str(SCRIPT), *args], umask=0o027,
                                  capture_output=True, text=True, timeout=15, check=False)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(stat.S_IMODE(out.stat().st_mode), 0o640)

    def test_cli_writes_to_special_outputs(self):
        build_dir = ROOT / 'build'
        build_dir.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=build_dir) as directory:
            root = Path(directory)
            netlist, domains = root / 'input.cdl', root / 'domains.json'
            netlist.write_text(DUAL, encoding='utf-8')
            domains.write_text(json.dumps(DOMAINS), encoding='utf-8')
            for out in ('/dev/null', '/dev/stdout'):
                with self.subTest(out=out):
                    args = cli_args(netlist, domains, out, 'xtop')
                    proc = subprocess.run([sys.executable, '-B', str(SCRIPT), *args],
                                          capture_output=True, text=True, timeout=15, check=False)
                    self.assertEqual(proc.returncode, 0, proc.stderr)
                    if out == '/dev/stdout':
                        self.assert_clean(0, json.loads(proc.stdout), devices=12)
                    else:
                        self.assertEqual(proc.stdout, '')
            with (root / 'stdout.json').open('w+', encoding='utf-8') as stream:
                stream.write('previous output\n')
                stream.flush()
                args = cli_args(netlist, domains, '/dev/stdout', 'xtop')
                proc = subprocess.run([sys.executable, '-B', str(SCRIPT), *args], stdout=stream,
                                      stderr=subprocess.PIPE, text=True, timeout=15, check=False)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                stream.seek(0)
                self.assertEqual(stream.readline(), 'previous output\n')
                self.assert_clean(0, json.load(stream), devices=12)

    def test_cli_atomically_updates_the_target_of_an_output_symlink(self):
        build_dir = ROOT / 'build'
        build_dir.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=build_dir) as directory:
            root = Path(directory)
            netlist, domains, out = root / 'input.cdl', root / 'domains.json', root / 'latest.json'
            netlist.write_text(DUAL, encoding='utf-8')
            domains.write_text(json.dumps(DOMAINS), encoding='utf-8')
            target = root / 'reports' / 'r1.json'
            target.parent.mkdir()
            target.write_bytes(b'previous report\n')
            out.symlink_to(target.relative_to(root))

            with patch.object(os, 'replace', wraps=os.replace) as replace:
                self.assertEqual(power_erc.main(cli_args(netlist, domains, out, 'xtop')), 0)
            temporary, destination = replace.call_args.args
            self.assertEqual(temporary.parent, target.parent)
            self.assertEqual(destination, target)
            self.assertEqual(out.readlink(), target.relative_to(root))
            self.assert_clean(0, json.loads(target.read_bytes()), devices=12)

    def test_cli_atomically_replaces_an_existing_report(self):
        build_dir = ROOT / 'build'
        build_dir.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=build_dir) as directory:
            root = Path(directory)
            netlist, domains, out = root / 'input.cdl', root / 'domains.json', root / 'report.json'
            netlist.write_text(DUAL, encoding='utf-8')
            domains.write_text(json.dumps(DOMAINS), encoding='utf-8')
            before = b'previous report\n'
            out.write_bytes(before)
            out.chmod(0o664)
            args = cli_args(netlist, domains, out, 'xtop')
            replace = os.replace

            def replace_report(temporary, destination):
                sync.assert_called_once()
                self.assertEqual(Path(temporary).parent, out.parent)
                self.assertEqual(destination, out)
                self.assertEqual(out.read_bytes(), before)
                self.assert_clean(0, json.loads(Path(temporary).read_bytes()), devices=12)
                self.assertEqual(stat.S_IMODE(Path(temporary).stat().st_mode), 0o664)
                replace(temporary, destination)

            for operation in ('fsync', 'replace'):
                with self.subTest(operation=operation):
                    with patch.object(os, operation, side_effect=OSError('injected write failure')):
                        with redirect_stderr(StringIO()) as stderr:
                            self.assertEqual(power_erc.main(args), 2)
                    self.assertIn('injected write failure', stderr.getvalue())
                    self.assertEqual(out.read_bytes(), before)
                    self.assertEqual(list(root.glob('.power_erc.*.tmp')), [])

            with patch.object(os, 'fsync', wraps=os.fsync) as sync:
                with patch.object(os, 'replace', side_effect=replace_report) as atomic_replace:
                    self.assertEqual(power_erc.main(args), 0)
                    atomic_replace.assert_called_once()
            self.assert_clean(0, json.loads(out.read_bytes()), devices=12)
            self.assertEqual(stat.S_IMODE(out.stat().st_mode), 0o664)
            self.assertEqual(list(root.glob('.power_erc.*.tmp')), [])

    def test_deterministic_json_with_multiple_violations(self):
        source = inject('Rbridge VDD VDDIO 0.1').replace('xdriver SHIFTED OUT', 'xdriver MID OUT')
        source = source.replace('mPd Y a N N nfet_thkox', 'mPd Y a N N nfet_core')
        first, second = [self.cli(source, seed=seed) for seed in ('1', '42')]
        self.assertEqual(first[0], 1)
        self.assertEqual(first, second)
        self.assertGreater(len(first[1]['violations']), 1)
