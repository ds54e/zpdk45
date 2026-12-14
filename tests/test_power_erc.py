# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""CLI and connectivity tests for the standalone multi-domain power ERC."""
from contextlib import contextmanager, redirect_stderr
from copy import deepcopy
from decimal import Decimal
from io import StringIO
import json
import os
from pathlib import Path
import re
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
DOMAINS = {'domains': {'core': CORE, 'io': IO}, 'boundary_cells': {'LEVEL_SHIFTER': {'A': 'core',
            'AB': 'core', 'Y': 'io', 'VDD': 'core', 'VSS': 'core', 'VDDIO': 'io', 'VSSIO': 'io'}}}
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
DOWN_INSTANCE = 'Xls PAD_1V8 OUT_1V0 VDD VSS LS_DOWN'

def subcircuit(header, *elements):
    return "\n".join((f".subckt {header}", *elements, ".ends", ""))

def inject(line):
    return DUAL.replace('.ENDS xtop', line + '\n.ENDS xtop', 1)

def audit(netlist, manifest=DOMAINS, top='xtop'):
    return power_erc.audit(netlist, top, json.dumps(manifest))

def cli_args(netlist, domains, out, top='xtop'):
    return ['--netlist', str(netlist), '--top', top, '--domains', str(domains), '--out', str(out)]

def scratch(**options):
    build_dir = ROOT / 'build'
    build_dir.mkdir(exist_ok=True)
    return tempfile.TemporaryDirectory(dir=build_dir, **options)

@contextmanager
def cli_inputs(out='report.json'):
    with scratch() as directory:
        root = Path(directory)
        netlist, domains = root / 'input.cdl', root / 'domains.json'
        netlist.write_text(DUAL, encoding='utf-8')
        domains.write_text(json.dumps(DOMAINS), encoding='utf-8')
        yield root, netlist, domains, root / out

def run_script(args, **options):
    options = {'capture_output': True, 'text': True, 'timeout': 15, 'check': False, **options}
    return subprocess.run([sys.executable, '-B', str(SCRIPT), *args], **options)

class PowerErcTests(unittest.TestCase):
    def assert_clean(self, code, result, devices=None):
        self.assertEqual(code, 0, result)
        self.assertEqual(result['status'], 'pass')
        self.assertEqual(result['violations'], [])
        if devices is not None:
            self.assertEqual(result['devices_checked'], devices)

    def cli(self, netlist, manifest=DOMAINS, *, top='xtop', seed='1'):
        with scratch(prefix='power-erc-') as directory:
            inputs = Path(directory)
            netlist_path = netlist
            if isinstance(netlist, str):
                netlist_path = inputs / 'input.cdl'
                netlist_path.write_text(netlist, encoding='utf-8')
            (inputs / 'domains.json').write_text(json.dumps(manifest), encoding='utf-8')
            out = inputs / 'report.json'
            proc = run_script(cli_args(netlist_path, inputs / 'domains.json', out, top),
                              env={**os.environ, 'PYTHONHASHSEED': seed})
            self.assertTrue(out.is_file(), proc.stderr)
            contents = out.read_bytes()
        return proc.returncode, json.loads(contents), contents

    def report(self, netlist, manifest=DOMAINS, **options):
        return self.cli(netlist, manifest, **options)[:2]

    def assert_error(self, error, netlist, manifest=DOMAINS):
        code, result = self.report(netlist, manifest)
        self.assertEqual(code, 2)
        self.assertEqual(result['status'], 'fail')
        self.assertIn(error, result['error'])

    def rule(self, code, result, rule):
        self.assertEqual(code, 1, result)
        self.assertEqual(result['status'], 'fail')
        rows = [row for row in result['violations'] if row['rule'] == rule]
        self.assertTrue(rows, result)
        self.assertEqual(set(rows[0]), {'rule', 'instance', 'model', 'terminal', 'net', 'domain', 'detail'})
        return rows

    def reported_violations(self, rule, source, manifest=DOMAINS, **options):
        return self.rule(*self.report(source, manifest, **options), rule)

    def assert_finding(self, result, rule, **fields):
        row, = self.rule(*result, rule)
        self.assertEqual({name: row[name] for name in fields}, fields)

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
                self.assert_clean(*self.report(source, manifest, top=top), devices=1)

    def test_clean_dual_domain(self):
        code, result, _ = self.cli(DUAL, top='XTOP')
        self.assert_clean(code, result, 12)
        self.assertEqual(result['top'], 'xtop')
        self.assertEqual(result['nets_checked'], 11)

    def test_primary_boundary_input_seeds_thin_oxide_gate_voltage(self):
        source = subcircuit('TOP IN_1V8 OUT_1V0 VDD VSS',
                            'Mn OUT_1V0 IN_1V8 VSS VSS nfet_core', 'Mp OUT_1V0 IN_1V8 VDD VDD pfet_core')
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
        self.assert_clean(*self.report(LS_DOWN, DOWN_DOMAINS, top='LS_DOWN'), devices=2)
        code, result, _ = self.cli(LS_DOWN.replace('nfet_thkox', 'nfet_core'), DOWN_DOMAINS, top='LS_DOWN')
        row, = self.rule(code, result, VOLTAGE)
        self.assertEqual((row['instance'], row['terminal'], row['net']), ('LS_DOWN/Minput', 'G', 'IN_IO'))
        self.assertEqual(result['violations'], [row])

    def test_boundary_input_seeds_the_net_for_an_external_gate_branch(self):
        source = subcircuit('TOP PAD_1V8 OUT_1V0 VDD VSS', DOWN_INSTANCE,
                            'Mbypass VSS PAD_1V8 VSS VSS nfet_core') + LS_DOWN
        code, result, _ = self.cli(source, DOWN_DOMAINS, top='TOP')
        voltage, = self.rule(code, result, VOLTAGE)
        crossing, = self.rule(code, result, CROSSING)
        self.assertEqual((voltage['instance'], voltage['net'], voltage['domain']), ('TOP/Mbypass', 'PAD_1V8', 'io'))
        self.assertEqual((crossing['instance'], crossing['domain']), ('TOP/Mbypass', 'io->core'))

    def test_boundary_input_still_checks_the_external_driver(self):
        source = subcircuit('TOP OUT_1V0 VDD VSS', 'Mdriver PAD_1V8 VDD VDD VDD pfet_core', DOWN_INSTANCE) + LS_DOWN
        row, = self.rule(*self.report(source, DOWN_DOMAINS, top='TOP'), CROSSING)
        self.assertEqual((row['instance'], row['terminal'], row['domain']), ('TOP/Xls', 'IN_IO', 'core->io'))

    def test_boundary_inputs_conflict_on_the_same_region(self):
        source = subcircuit('TOP PAD_1V8 OUT_1V0 VDD VSS', DOWN_INSTANCE) + LS_DOWN
        manifest = deepcopy(DOWN_DOMAINS)
        manifest['boundary_cells']['TOP'] = {'PAD_1V8': 'core', 'OUT_1V0': 'core'}
        rows = self.rule(*self.report(source, manifest, top='TOP'), CROSSING)
        pin_rows = {(row['instance'], row['terminal'], row['domain']) for row in rows if row['net'] == 'PAD_1V8'}
        self.assertEqual(pin_rows, {('TOP', 'PAD_1V8', 'io->core'), ('TOP/Xls', 'IN_IO', 'core->io')})

    def test_declared_boundary_input_tied_to_its_power_rail(self):
        direct = DUAL.replace('Xshift MID MIDB', 'Xshift VDD MIDB')
        external = inject('Rpull VDD TIED 1k').replace('Xshift MID MIDB', 'Xshift TIED MIDB')
        internal = direct.replace('MdownYb YB A ', 'Rinput A TIED 1k\nMdownYb YB TIED ')
        for connection, source in (('direct', direct), ('external resistor', external),
                                   ('internal resistor', internal)):
            with self.subTest(connection=connection):
                self.assert_clean(*self.report(source), devices=12)
        bypass = direct.replace('MdownYb YB A ', 'MdownYb YB VDD ')
        self.assert_finding(audit(bypass), CROSSING, instance='xtop/Xshift/MdownYb', net='VDD', domain='core->io')

    def test_declared_boundary_input_tied_to_its_ground_rail(self):
        source = inject('.GLOBAL TIED\nMhold TIED VSS VSS VSS nfet_core').replace('Xshift MID MIDB', 'Xshift VSS MIDB')
        source = source.replace('VDDIO VSSIO / LEVEL_SHIFTER', 'VDDIO VSSIO VSS / LEVEL_SHIFTER')
        source = source.replace('VDDIO VSSIO\nMcorep', 'VDDIO VSSIO VGND\nMcorep')
        for path in ('Rp {pin} TIED 1k', '.connect {pin} W\nRp W TIED 1k', 'Ralias {pin} W 0\nRp W TIED 1k'):
            deck = source.replace('MdownYb YB A ', path + '\nMdownYb YB TIED ')
            with self.subTest(path=path):
                self.assert_clean(*audit(deck.format(pin='A')), devices=13)
                for pin in ('VSS', 'VGND'):
                    self.assert_finding(audit(deck.format(pin=pin)), CROSSING,
                                        instance='xtop/Xshift/MdownYb', net='TIED', domain='core->io')

    def test_signal_on_declared_ground_formal_cannot_authorize_crossing(self):
        source = ('.subckt xtop EN IN OUT VDD VSS VSSIO\nMpd S IN VSS VSS nfet_core\n'
            'Xshift EN {actual} OUT VDD VSS VSSIO LS\n.ends\n'
            '.subckt LS A {formal} Y P N GN\n{logic}Mgate Y {gate} GN GN nfet_thkox\n' '.ends')
        nor = 'Mp1 K A P P pfet_core\nMp2 J VSS K P pfet_core\nMn1 J A N N nfet_core\nMn2 J VSS N N nfet_core\n'
        inv = 'Mip {wire} {pin} P P pfet_core\nMin {wire} {pin} N N nfet_core\n'
        for formal, actual, gate, logic, expected in (('VSS', 'S', 'VSS', '', 'S'), ('VSS', 'S', 'J', nor,
                'xtop/Xshift/J'), ('VSS', 'VSS', 'J', nor, None), ('U', 'S', 'J', inv.format(wire='VSS',
                    pin='U') + nor, 'xtop/Xshift/J'), ('U', 'S', 'VSS', inv.format(wire='VSS', pin='A'), None),
            ('U', 'S', 'VDDIO', inv.format(wire='VDDIO', pin='A'), None)):
            with self.subTest(formal=formal, actual=actual, gate=gate, expected=expected):
                pins = {'A': 'core', 'Y': 'io', **({'VSS': 'core'} if formal == 'VSS' else {})}
                result = audit(source.format(formal=formal, actual=actual, gate=gate, logic=logic),
                               {**DOMAINS, 'boundary_cells': {'LS': pins}})
                if expected is None:
                    self.assert_clean(*result)
                else:
                    self.assert_finding(result, CROSSING, instance='xtop/Xshift/Mgate', net=expected, domain='core->io')

    def test_undeclared_ground_formal_does_not_block_boundary_crossing(self):
        source = DUAL.replace('MdownYb YB A ', 'Rpd A VSS 1meg\nMdownYb YB A ')
        top, cell = source.split('.subckt LEVEL_SHIFTER', 1)
        manifest = deepcopy(DOMAINS)
        del manifest['boundary_cells']['LEVEL_SHIFTER']['VSS']
        for ground in ('VGND', 'GND', 'VNB'):
            with self.subTest(ground=ground):
                self.assert_clean(*audit(top + '.subckt LEVEL_SHIFTER' + re.sub(r'\bVSS\b', ground, cell),
                                         manifest), devices=12)

    def test_default_thick_oxide_limit_is_1_80_v(self):
        manifest = deepcopy(DOMAINS)
        manifest['domains']['io']['max_v'] = 1.80001
        rows = self.rule(*audit(DUAL, manifest), VOLTAGE)
        self.assertEqual({row['model'] for row in rows}, {'nfet_thkox', 'pfet_thkox'})
        self.assertTrue(all('1.8 V device limit' in row['detail'] for row in rows))

    def test_fault_io_thin_oxide(self):
        rows = self.rule(*self.report(DUAL.replace('mPd Y a N N nfet_thkox', 'mPd Y a N N nfet_core')), VOLTAGE)
        self.assertEqual({(row['instance'], row['terminal'], row['net'], row['domain']) for row in rows},
                         {('xtop/xdriver/mPd', 'D', 'OUT', 'io'), ('xtop/xdriver/mPd', 'G', 'SHIFTED', 'io')})

    def test_fault_io_bulk_tied_to_core_or_ground(self):
        for bulk in ('VDD', 'VSS', 'FLOATING'):
            with self.subTest(bulk=bulk):
                rows = self.reported_violations(BULK,
                    DUAL.replace('MupY Y YB VDDIO VDDIO', f'MupY Y YB VDDIO {bulk}'))
                self.assertEqual([(row['instance'], row['terminal'], row['domain']) for row in rows],
                                 [('xtop/Xshift/MupY', 'B', 'io')])
                self.assertEqual(rows[0]['net'], f'xtop/Xshift/{bulk}' if bulk == 'FLOATING' else bulk)

    def test_fault_bypass_boundary_in_both_directions(self):
        rows = self.reported_violations(CROSSING,
            DUAL.replace('xdriver SHIFTED OUT', 'xdriver MID OUT').replace('Xcore IN MID', 'Xcore OUT MID'))
        self.assertEqual({(row['instance'], row['net'], row['domain']) for row in rows},
                         {('xtop/Xcore/Mpd', 'OUT', 'io->core'), ('xtop/Xcore/Mpu', 'OUT', 'io->core'),
                          ('xtop/xdriver/mPd', 'MID', 'core->io'), ('xtop/xdriver/Mpu', 'MID', 'core->io')})

    def test_fault_gate_tied_to_lower_power_rail(self):
        for gate, feed in (('VDD', ''), ('GATE', 'Rpull VDD GATE 1k')):
            with self.subTest(gate=gate):
                rows = self.reported_violations(CROSSING,
                    inject(feed).replace('xdriver SHIFTED OUT', f'xdriver {gate} OUT'))
                self.assertEqual({(row['instance'], row['terminal'], row['net'], row['domain']) for row in rows},
                                 {(f'xtop/xdriver/{mos}', 'G', gate, 'core->io') for mos in ('Mpu', 'mPd')})

    def test_fault_rail_bridge(self):
        for bridge, location in (('rBridge VDD VDDIO 0.1', 'xtop/rBridge'),
                                 ('.CONNECT VDD VDDIO', 'xtop/line 8'), ('Xshort VDD VDDIO tied', 'xtop/Xshort/P')):
            with self.subTest(bridge=bridge):
                rows = self.reported_violations(SHORT,
                    inject(bridge).replace('.end\n', '.subckt tied P P\n.ends\n.end\n'))
                self.assertEqual([(r['instance'], r['net'], r['domain']) for r in rows], [(location, 'VDD', 'core,io')])
                self.assertIn('VDDIO', rows[0]['detail'])

    def test_fault_rail_bridge_with_resistor_multiplier(self):
        for bridge in ('Rb VDD VDDIO 2 m=4', 'Rb VDD VDDIO R=2 M = 4'):
            with self.subTest(bridge=bridge):
                row, = self.rule(*self.report(inject(bridge)), SHORT)
                self.assertEqual(row['instance'], 'xtop/Rb')
                self.assertIn('0.5 ohm', row['detail'])
        self.assert_clean(*audit(inject('Rb VDD VDDIO 2 m=2')))

    def test_bad_resistor_multiplier(self):
        for multiplier in ('m=0', 'm=-4', 'm=invalid', 'm=NaN', 'm=Inf', 'm=', 'm=2 M=4'):
            with self.subTest(multiplier=multiplier):
                self.assert_error('resistor multiplier', inject(f'Rb VDD VDDIO 2 {multiplier}'))

    def test_unsupported_resistor_parameters_fail_closed(self):
        for parameter in ('scale=0.25', 'mult=3', 'm=1 SCALE=0.25'):
            with self.subTest(parameter=parameter):
                source = inject(f'Rb VDD VDDIO 2 {parameter}')
                self.assertRaisesRegex(power_erc.InputError, 'unsupported resistor parameter', audit, source)
                self.assert_error('unsupported resistor parameter', source)

    def test_subcircuit_instance_rejects_unsupported_scaling(self):
        deck = '.subckt rc P N\nRpath P N 2\n.ends\n.end\n'
        cases = (('m=4', 'unit multiplier'), ('m=1.0000000000000000000000000001', 'unit multiplier'),
                 ('scale=0.25', 'unsupported subcircuit instance parameter'),
                 ('m=1 m=4', 'unsupported subcircuit instance parameter'))
        for parameter, error in cases:
            with self.subTest(parameter=parameter):
                source = inject(f'Xb VDD VDDIO rc {parameter}').replace('.end\n', deck)
                self.assertRaisesRegex(power_erc.InputError, error, audit, source)
                self.assert_error(error, source)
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
        cases = (('Rb VDD VDDIO 1.2\nRa VDDIO VDD 1.2', '0.6', ('Ra', 'Rb')),
                 ('Ra VDD VDDIO 2.4\nRb VDD VDDIO 2.4\nRc VDDIO VDD 2.4', '0.8', ('Ra', 'Rb', 'Rc')),
                 ('Rlead VDD N 0.4\nRb N VDDIO 1.0\nRa VDDIO N 1.0', '0.9', ('Rlead', 'Ra', 'Rb')),
                 ('Rb VDD VDDIO 100\nRa VDDIO VDD 0', '0', ('Ra', 'Rb')))
        for bridge, ohms, instances in cases:
            with self.subTest(ohms=ohms):
                row, = self.rule(*self.report(inject(bridge)), SHORT)
                route = ', '.join(f'xtop/{instance}' for instance in instances)
                self.assertEqual(row['instance'], f'xtop/{instances[0]}')
                self.assertEqual(row['detail'], f'VDD and VDDIO are joined by {ohms} ohm via {route}')

    def test_parallel_rail_shorts_across_zero_ohm_aliases(self):
        for alias in ('Rz VDD a 0', '.connect VDD a'):
            with self.subTest(alias=alias):
                row, = self.rule(*self.report(inject(f'{alias}\nRa a VDDIO 1.2\nRb VDD VDDIO 1.2')), SHORT)
                self.assertEqual(row['detail'], 'VDD and VDDIO are joined by 0.6 ohm via xtop/Ra, xtop/Rb')

    def test_effective_resistance_of_parallel_series_branches(self):
        for value in ('0.6', '2', '20'):
            with self.subTest(value=value):
                branches = '\n'.join(f'Ra{n} VDD {n} {value}\nRb{n} {n} VDDIO {value}' for n in 'abcd')
                result = audit(inject(branches))
                if value != '0.6':
                    self.assert_clean(*result)
                    continue
                row = self.effective_short(result, 0.3)
                self.assertEqual(row['detail'].split(' via ')[1].split(', '),
                                 [f'xtop/R{side}{n}' for side in 'ab' for n in 'abcd'])

    def effective_short(self, result, ohms):
        row, = self.rule(*result, SHORT)
        self.assertIn(f'effective resistance {ohms:.28g} ohm', row['detail'])
        return row

    def test_effective_resistance_of_a_bridge_mesh(self):
        bridge = ('Ra VDD A 1\nRb A VDDIO 2\nRc VDD B 2\nRd B VDDIO 1\nRe A B 1\n'
                  'Rf VDD C 1\nRg C VDDIO 1\nRAAAstub A dead 7\nRtwig dead leaf 11')
        row = self.effective_short(audit(inject(bridge)), 14 / 17)
        self.assertEqual((row['net'], row['domain']), ('VDD', 'core,io'))
        self.assertEqual(row['instance'], 'xtop/Ra')
        self.assertEqual(row['detail'].split(' via ')[1], ', '.join(f'xtop/R{name}' for name in 'abcdefg'))

    def test_exact_effective_resistance_with_multipliers(self):
        for first, second, shunt in ((2, 4, ''), (1, 5, '\nRshunt VDD VDDIO 1e30')):
            for suffix, names in ((' M=3', ('',)), ('', 'abc')):
                with self.subTest(first=first, suffix=suffix):
                    branch = '\n'.join(f'Ra{name} VDD N {first}{suffix}\nRb{name} N VDDIO {second}{suffix}'
                                       for name in names)
                    result = audit(inject(f'Rdirect VDD VDDIO 2\n{branch}{shunt}'))
                    if shunt:
                        self.rule(*result, SHORT)
                    else:
                        self.assert_clean(*result)

    def test_weak_links_and_display_rounding(self):
        self.effective_short(audit(inject('Ra VDD VDDIO 1\nRb VDD VDDIO 1e9')), 10**9 / (10**9 + 1))
        self.assert_clean(*audit(inject('Ra VDD VDDIO 1\nRb VDD N 1e999999')))
        self.assert_clean(*audit(inject('Ra VDD A 1\nRb A VDDIO 1\nRc VDD B 1\nRd B VDDIO 1\nRe A B 1e999')))
        fraction = power_erc.Fraction
        def guarded_fraction(value=0, *args):
            if isinstance(value, Decimal):
                self.assertLessEqual(abs(value.adjusted()), 40)
            return fraction(value, *args)
        with patch.object(power_erc, 'Fraction', guarded_fraction):
            midpoint = 'Ra VDD VDDIO 1\nRb VDD VDDIO 18014398509481983\nRc VDD VDDIO '
            for value in ('1e31', '1e999999'):
                self.effective_short(audit(inject(midpoint + value)), float.fromhex('0x1.fffffffffffffp-1'))
            for value in ('1e41', '1e500000', '1e999999'):
                for net, series in (('VDDIO', ''), ('N', '\nRc N VDDIO 2')):
                    with self.subTest(value=value, net=net):
                        self.effective_short(audit(inject(f'Ra VDD VDDIO 1\nRb VDD {net} {value}{series}')), 1.0)
                near = f'Ra VDD VDDIO 1.{"0" * 41}1\nRb VDD VDDIO {value}'
                if value == '1e41':
                    self.effective_short(audit(inject(near)), 1.0)
                else:
                    self.assert_clean(*audit(inject(near)))

    def test_huge_parallel_resistor_does_not_mask_rail_short(self):
        self.rule(*self.report(inject('Ra VDD VSS 0.5\nRb VDD VSS 1e5000')), SHORT)

    def test_parallel_resistors_at_or_above_threshold_are_clean(self):
        cases = ('Ra VDD VDDIO 2.2\nRb VDDIO VDD 2.2',
                 'Ra VDD VDDIO 1.5\nRb VDDIO VDD 3', 'Rlead VDD N 0.4\nRa N VDDIO 1.2\nRb N VDDIO 1.2',
                 '.connect VDD a\nRz VDDIO b 0\nRa a b 1.5\nRb VDD VDDIO 3')
        for bridge in cases:
            with self.subTest(bridge=bridge):
                self.assert_clean(*self.report(inject(bridge)), devices=12)

    def test_forward_diodes_propagate_overvoltage_and_crossings(self):
        conduits = ('D_FWD VDDIO gate_n d_esd', 'D2 n1 gate_n d_esd\nD1 VDDIO n1 d_esd',
                    'Rfeed n1 gate_n 1k\nD_FWD SHIFTED n1 d_esd')
        for conduit in conduits:
            with self.subTest(conduit=conduit):
                code, result, _ = self.cli(inject(conduit + '\nMprobe VSS gate_n VSS VSS nfet_core'))
                voltage, = self.rule(code, result, VOLTAGE)
                crossing, = self.rule(code, result, CROSSING)
                self.assertEqual((voltage['instance'], voltage['terminal'], voltage['domain']),
                                 ('xtop/Mprobe', 'G', 'io'))
                self.assertEqual((crossing['instance'], crossing['domain']), ('xtop/Mprobe', 'io->core'))

    def test_forward_diode_propagates_declared_input_voltage(self):
        source = subcircuit('TOP IN_1V8 OUT_1V0 VDD VSS', 'D_FWD IN_1V8 gate_n d_esd',
            'Mn OUT_1V0 gate_n VSS VSS nfet_core', 'Mp OUT_1V0 gate_n VDD VDD pfet_core')
        manifest = {'domains': {'core': CORE, 'io': IO},
                    'boundary_cells': {'TOP': {'IN_1V8': 'io', 'OUT_1V0': 'core'}}}
        rows = self.rule(*self.report(source, manifest, top='TOP'), VOLTAGE)
        self.assertEqual({(row['terminal'], row['net'], row['domain']) for row in rows}, {('G', 'gate_n', 'io')})
        self.assertEqual(len(rows), 2)

    def test_reverse_esd_clamps_do_not_drive_a_core_gate(self):
        source = inject('D_UP MID VDDIO d_esd\nD_DN VSS MID d_esd')
        self.assert_clean(*self.report(source), devices=12)

    def test_passive_ground_on_a_diode_fed_input_is_not_an_external_driver(self):
        source = subcircuit('TOP A B VSS', 'D_FWD A B d_esd', 'Rpull B VSS 1k')
        manifest = {'domains': {'core': CORE, 'io': IO}, 'boundary_cells': {'TOP': {'A': 'io', 'B': 'io'}}}
        self.assert_clean(*self.report(source, manifest, top='TOP'), devices=0)

    def test_shared_ground_must_be_explicit_and_does_not_spread_voltage(self):
        manifest = deepcopy(DOMAINS)
        manifest['domains']['io']['ground'] = 'vss'
        header = '.subckt LEVEL_SHIFTER A AB Y VDD VSS VDDIO '
        source = DUAL.replace('VSSIO', 'VSS').replace(header + 'VSS', header + 'VSSIO')
        self.assert_error('duplicate rail', source, manifest)
        manifest['domains']['io']['shared_ground'] = True
        self.assert_clean(*audit(source, manifest))

    def test_nmos_decaps_on_shared_ground(self):
        manifest = {'domains': {'core': CORE, 'io': {**IO, 'ground': 'VSS', 'shared_ground': True}}}
        source = subcircuit('xtop VDD VDDIO VSS',
                            'Mcore VSS VDD VSS VSS nfet_core', 'Mio VSS VDDIO VSS VSS nfet_thkox')
        self.assert_clean(*self.report(source, manifest), devices=2)

    def test_generated_tie_cells_on_shared_ground(self):
        manifest = {'domains': {'core': CORE, 'io': {**IO, 'ground': 'VSS', 'shared_ground': True}}}
        source = subcircuit('xtop LO HI VDD VDDIO VSS', 'Xhigh HI VDD VSS TIEHI', 'Xlow LO VDD VSS TIELO')
        source += ''.join(cdl(build(name)) for name in ('TIEHI', 'TIELO'))
        self.assert_clean(*self.report(source, manifest), devices=4)

    def test_resistor_and_stack_propagate_to_gate_and_bulk(self):
        source = subcircuit('xtop VDD VSS VDDIO VSSIO', 'Rfeed VDDIO feed 5kohms',
            'Mstack feed VSSIO bus VSSIO nfet_thkox', 'Mprobe VSS bus VSS VDDIO nfet_hvt')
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
        source = DUAL.replace('MdownYb YB A VSSIO VSSIO nfet_thkox', 'Xbranch YB A VSSIO subdrive')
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
        rows = self.rule(*audit(source), VOLTAGE)
        self.assertEqual({(r['instance'], r['terminal'], r['net']) for r in rows},
                         {('xtop/Xcore/Mpu', 'G', 'SHIFTED'), ('xtop/Xcore/Mpd', 'G', 'SHIFTED')})

    def test_boundary_signal_with_wrong_domain_is_reported(self):
        rows = self.rule(*audit(DUAL.replace('Xshift MID MIDB', 'Xshift OUT MIDB')), CROSSING)
        self.assertEqual([(r['instance'], r['terminal'], r['domain']) for r in rows], [('xtop/Xshift', 'A',
                    'io->core'), ('xtop/Xshift/Mcoren', 'G', 'io->core'), ('xtop/Xshift/Mcorep', 'G', 'io->core')])

    def test_wrong_and_isolated_nmos_ground(self):
        rows = self.rule(*audit(DUAL.replace('mPd Y a N N nfet_thkox', 'mPd Y a N P nfet_thkox')), BULK)
        self.assertEqual((rows[0]['instance'], rows[0]['net']), ('xtop/xdriver/mPd', 'VDDIO'))
        wrong_ground = DUAL.replace('MdownY Y AB VSSIO VSSIO', 'MdownY Y AB VSSIO VSS')
        self.assert_finding(audit(wrong_ground), BULK, instance='xtop/Xshift/MdownY', net='VSS', domain='io')
        isolated = inject('.GLOBAL well').replace('mPd Y a N N nfet_thkox', 'mPd Y a N well nfet_thkox')
        manifest = deepcopy(DOMAINS)
        manifest['domains']['io']['isolated_grounds'] = ['WELL']
        self.assert_clean(*audit(isolated, manifest))
        self.assertEqual(self.rule(*audit(isolated), BULK)[0]['net'], 'well')

    def test_cross_domain_pullup_nmos_bulk_follows_channel_ground(self):
        source = '.subckt xtop VDDC VSS VDDIO VSSIO\nMdown VDDC VSSIO VSSIO VSSIO nfet_thkox\n.ends\n'
        manifest = {'domains': {'core': {**CORE, 'power': 'VDDC'}, 'io': IO}}
        self.assert_clean(*self.report(source, manifest), devices=1)
        wrong_ground = source.replace('VSSIO nfet_thkox', 'VSS nfet_thkox')
        self.assert_finding(audit(wrong_ground, manifest), BULK, instance='xtop/Mdown', terminal='B', net='VSS', domain='io')

    def test_io_inverter_bulk_follows_fixed_source_with_drain_load(self):
        source = ('.subckt xtop IN OUT VDDIO VSSIO VDD VSS\nMpu OUT IN VDDIO VDDIO pfet_thkox\n'
            'Mdn OUT IN VSSIO VSS nfet_thkox\n')
        for load in ('Rbleed OUT VSS 100k', 'Rbleed OUT VSS 10meg', 'Mesd OUT VSS VSS VSS nfet_thkox'):
            with self.subTest(load=load):
                deck = source + load + '\n.ends\n'
                self.assert_finding(audit(deck), BULK, instance='xtop/Mdn', net='VSS', domain='io')
                self.assert_clean(*audit(deck.replace('Mdn OUT IN VSSIO VSS ', 'Mdn OUT IN VSSIO VSSIO ')))

    def test_local_nets_and_global_ground(self):
        source = (' .global VSS\n' '.subckt xtop VDD VSS\nXa gate1 Y1 VDD leaf\n' 'Xb gate2 Y2 VDD leaf\n.ends\n'
            '.subckt leaf A Y P\nMp NODE A P P pfet_core\n' 'Mn Y A NODE VSS nfet_core\n.ends\n')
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
                self.assertRaisesRegex(power_erc.InputError, 'mystery.*polarity', audit, source, manifest)
                self.assert_error('mystery requires an explicit MOS polarity', source, manifest)

    def test_bad_hierarchy_and_parse_errors(self):
        for source, expected in ((inject('Xcycle IN OUT VDD VSS VDDIO VSSIO xtop'), 'recursive'),
            (inject('Xmissing IN OUT NO_SUCH_CELL'), 'undefined subcircuit'),
            (inject('Xbad IN core_inv'), 'expected 4 pins'), (inject('Mbad IN OUT VDD nfet_core'),
                'invalid or unsupported element'), (inject('Rbad VDD VDDIO {RVAL}'), 'literal resistor value'),
            ('+ stray\n' + DUAL, 'orphan continuation'),
            (DUAL.replace('.SUBCKT xtop', '.SUBCKT OTHER').replace('.ENDS xtop', '.ENDS OTHER'), 'missing top'),):
            with self.subTest(expected=expected):
                self.assert_error(expected, source)

    def test_bad_voltages(self):
        for key, value in (('nominal_v', -1), ('nominal_v', float('nan')), ('nominal_v', True),
                           ('nominal_v', '1.0'), ('max_v', float('inf')), ('max_v', 0.99), ('max_v', 0)):
            with self.subTest(key=key, value=value):
                manifest = deepcopy(DOMAINS)
                manifest['domains']['core'][key] = value
                self.assert_error(key, DUAL, manifest)

    def test_bad_domain_and_boundary_names(self):
        for mutate, error in ((lambda m: m['domains'].update(CORE=CORE), 'duplicate name'),
            (lambda m: m['domains']['io'].update(power='vDd', shared_ground=True), 'duplicate rail'),
            (lambda m: m['boundary_cells']['LEVEL_SHIFTER'].update(A='other'), 'unknown domain'),
            (lambda m: m['boundary_cells']['LEVEL_SHIFTER'].update(NO_PIN='io'), 'no declared boundary pin'),):
            with self.subTest(error=error):
                manifest = deepcopy(DOMAINS)
                mutate(manifest)
                self.assert_error(error, DUAL, manifest)

    def test_equal_nominal_crossing_between_separate_grounds(self):
        source = subcircuit('TOP IN OUT VDD_AON VSS_AON VDD_GATED VSS_GATED',
            'Mdriver SIGNAL IN VSS_AON VSS_AON nfet_core', 'Mreceiver OUT SIGNAL VSS_GATED VSS_GATED nfet_core')
        manifest = {'domains': {'aon': {**CORE, 'power': 'VDD_AON', 'ground': 'VSS_AON'},
                                'gated': {**CORE, 'power': 'VDD_GATED', 'ground': 'VSS_GATED'}}}
        row, = self.rule(*self.report(source, manifest, top='TOP'), CROSSING)
        self.assertEqual((row['instance'], row['terminal'], row['domain']), ('TOP/Mreceiver', 'G', 'aon->gated'))

    def test_equal_nominal_crossing_with_different_maximum_voltages(self):
        source = subcircuit('TOP IN OUT VDD_WIDE VSS_WIDE VDD VSS',
            'Mdriver SIGNAL IN VDD_WIDE VDD_WIDE pfet_thkox', 'Mreceiver OUT SIGNAL VSS VSS nfet_core')
        manifest = {'domains': {'wide': {**IO, 'power': 'VDD_WIDE', 'ground': 'VSS_WIDE', 'nominal_v': 1.0},
                                'core': CORE}}
        result = self.report(source, manifest, top='TOP')
        self.assert_finding(result, CROSSING, instance='TOP/Mreceiver', terminal='G', domain='wide->core')
        self.rule(*result, VOLTAGE)
        manifest['boundary_cells'] = {'TOP': {'OUT': 'core'}}
        source = source.replace('Mdriver SIGNAL ', 'Mdriver OUT ').replace('Mreceiver OUT SIGNAL ', 'Mreceiver N IN ')
        row, = self.rule(*self.report(source, manifest, top='TOP'), CROSSING)
        self.assertEqual((row['instance'], row['terminal'], row['domain']), ('TOP', 'OUT', 'wide->core'))

    def test_cli_rejects_output_aliases_before_reading_inputs(self):
        cases = (('netlist', False), ('domains', False), ('symlink', False), ('hardlink', False), ('netlist', True))
        for alias, broken in cases:
            with self.subTest(alias=alias, broken=broken), cli_inputs() as (_, netlist, domains, out):
                netlist_bytes = (('+ orphan\n' if broken else '') + DUAL).encode()
                domain_bytes = domains.read_bytes()
                netlist.write_bytes(netlist_bytes)
                out = {'netlist': netlist, 'domains': domains}.get(alias, out)
                if alias == 'symlink':
                    out.symlink_to(netlist.name)
                elif alias == 'hardlink':
                    out.hardlink_to(domains)
                args = cli_args(netlist, domains, out)
                proc = run_script(args)
                self.assertEqual(proc.returncode, 2, proc.stderr)
                self.assertIn('--out aliases input file', proc.stderr)
                self.assertEqual(netlist.read_bytes(), netlist_bytes)
                self.assertEqual(domains.read_bytes(), domain_bytes)
                with patch.object(Path, 'read_text', side_effect=AssertionError), redirect_stderr(StringIO()):
                    self.assertEqual(power_erc.main(args), 2)

    def test_cli_creates_report_with_umask(self):
        with cli_inputs() as (_, netlist, domains, out):
            proc = run_script(cli_args(netlist, domains, out), umask=0o027)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(stat.S_IMODE(out.stat().st_mode), 0o640)

    def test_cli_writes_to_special_outputs(self):
        with cli_inputs() as (root, netlist, domains, _):
            for out in ('/dev/null', '/dev/stdout'):
                with self.subTest(out=out):
                    proc = run_script(cli_args(netlist, domains, out))
                    self.assertEqual(proc.returncode, 0, proc.stderr)
                    if out == '/dev/stdout':
                        self.assert_clean(0, json.loads(proc.stdout), devices=12)
                    else:
                        self.assertEqual(proc.stdout, '')
            args = cli_args(netlist, domains, '/dev/stdout')
            with (root / 'stdout.json').open('w+', encoding='utf-8') as stream:
                stream.write('previous output\n')
                stream.flush()
                proc = run_script(args, capture_output=False, stdout=stream, stderr=subprocess.PIPE)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                stream.seek(0)
                self.assertEqual(stream.readline(), 'previous output\n')
                self.assert_clean(0, json.load(stream), devices=12)

    def test_cli_atomically_updates_the_target_of_an_output_symlink(self):
        with cli_inputs('latest.json') as (root, netlist, domains, out):
            target = root / 'reports' / 'report-a.json'
            target.parent.mkdir()
            target.write_bytes(b'previous report\n')
            out.symlink_to(target.relative_to(root))
            with patch.object(os, 'replace', wraps=os.replace) as replace:
                self.assertEqual(power_erc.main(cli_args(netlist, domains, out)), 0)
            temporary, destination = replace.call_args.args
            self.assertEqual(temporary.parent, target.parent)
            self.assertEqual(destination, target)
            self.assertEqual(out.readlink(), target.relative_to(root))
            self.assert_clean(0, json.loads(target.read_bytes()), devices=12)

    def test_cli_atomically_replaces_an_existing_report(self):
        with cli_inputs() as (root, netlist, domains, out):
            before = b'previous report\n'
            out.write_bytes(before)
            out.chmod(0o664)
            args = cli_args(netlist, domains, out)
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
                with (self.subTest(operation=operation), patch.object(os, operation,
                        side_effect=OSError('injected write failure')), redirect_stderr(StringIO()) as stderr):
                    self.assertEqual(power_erc.main(args), 2)
                    self.assertIn('injected write failure', stderr.getvalue())
                    self.assertEqual(out.read_bytes(), before)
                    self.assertEqual(list(root.glob('.power_erc.*.tmp')), [])
            with patch.object(os, 'fsync', wraps=os.fsync) as sync, \
                    patch.object(os, 'replace', side_effect=replace_report) as atomic_replace:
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

    def test_fixed_rail_diodes(self):
        manifest = {'domains': {'core': CORE, 'io': IO}}
        for device in ('D1 VDDIO VDD dio_pn', 'D2 VDD VSS dio_np'):
            with self.subTest(device=device):
                instance, _, _, model = device.split()
                self.assert_finding(self.report(device, manifest), SHORT, instance=f'xtop/{instance}', model=model)
        clamps = ('D_esd VSS VDD dio_np\nD_up VDD VDDIO dio_pn\nD_gnd VSS VSSIO diode\n'
                  '.connect alias VDD\nD_same VDD alias dio_pn')
        self.assert_clean(*self.report(clamps, manifest))

    def test_fixed_rail_mos_channels(self):
        shared = {**CORE, 'shared_ground': True}
        manifest = {'domains': {'core': shared, 'io': {**IO, 'ground': 'VSS'},
                                'aon': {**CORE, 'power': 'VDD_AON'}, 'gated': {**CORE, 'power': 'VDD_GATED'}}}
        cases = (('Mb VDD VSS VDDIO VDDIO pfet_thkox', 'Mb', 'io->core'),
            ('Mh VDD_GATED VSS VDD_AON VDD_AON pfet_core', 'Mh', 'aon->gated'),
            ('Mh VDD_GATED VDD_AON VDD_AON VDD_AON pfet_core', 'Mh', 'aon->gated'))
        for device, instance, domains in cases:
            with self.subTest(device=device):
                self.assert_finding(self.report(device, manifest), CROSSING, instance=f'xtop/{instance}',
                                    domain=domains)
