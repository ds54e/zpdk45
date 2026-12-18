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
from generators.digital.stdcells.hvt_library import build_hvt, cdl_hvt
from generators.klayout import netlist_ref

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
DOWN_DOMAINS = {'domains': {'core': CORE, 'io': IO}, 'boundary_cells': {'LS_DOWN': {'IN_IO': 'io', 'OUT_1V0': 'core'}}}
DOWN_INSTANCE = 'Xls PAD_1V8 OUT_1V0 VDD VSS LS_DOWN'

def subcircuit(header, *elements):
    return "\n".join((f".subckt {header}", *elements, ".ends", ""))

def inject(line):
    return DUAL.replace('.ENDS xtop', line + '\n.ENDS xtop', 1)

def audit(netlist, manifest=DOMAINS, top='xtop'):
    return power_erc.audit(netlist, top, json.dumps(manifest))

def clamp(device):
    return DUAL.replace('.ends\n.subckt io_inv', f'{device}\n.ends\n.subckt io_inv', 1)

def cli_args(netlist, domains, out, top='xtop'):
    args = ['--netlist', str(netlist), '--domains', str(domains), '--out', str(out)]
    return args if top is None else [*args, '--top', top]

def scratch(**options):
    build_dir = ROOT / 'build'
    build_dir.mkdir(exist_ok=True)
    return tempfile.TemporaryDirectory(dir=build_dir, **options)

@contextmanager
def cli_inputs(out='report.json', *, source=DUAL, manifest=DOMAINS):
    with scratch() as directory:
        root = Path(directory)
        netlist, domains = source, root / 'domains.json'
        if isinstance(source, str):
            netlist = root / 'input.cdl'
            netlist.write_text(source, encoding='utf-8')
        domains.write_text(json.dumps(manifest), encoding='utf-8')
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
        with cli_inputs(source=netlist, manifest=manifest) as (_, netlist_path, domains, out):
            proc = run_script(cli_args(netlist_path, domains, out, top),
                              env={**os.environ, 'PYTHONHASHSEED': seed})
            self.assertTrue(out.is_file(), proc.stderr)
            contents = out.read_bytes()
        return proc.returncode, json.loads(contents), contents

    def report(self, netlist, manifest=DOMAINS, **options):
        return self.cli(netlist, manifest, **options)[:2]

    def test_netlist_readers_use_strict_spice_line_endings(self):
        source = subcircuit('xtop IN OUT VDD VSS', '* comment', 'Mn OUT IN VSS VSS nfet_core W=90n ; width', '+ L=50n')
        reference, definitions, erc = netlist_ref.parse(source, 'xtop'), netlist_ref.subcircuits(source), audit(source)
        self.assert_clean(*erc, devices=1)
        error = 'INVALID_NETLIST_LINE_SEPARATOR'
        with scratch() as directory:
            path = Path(directory) / 'input.cdl'
            for separator in ('\n', '\r\n', *'\f\r\v\x1c\x1d\x1e\u0085\u2028\u2029'):
                valid = separator.endswith('\n')
                text = source.replace('\n', separator) if valid else source.replace('comment\n', 'comment' + separator)
                path.write_bytes(text.encode('utf-8'))
                for reader, args, expected in (
                    (netlist_ref.parse, (text, 'xtop'), reference), (netlist_ref.subcircuits, (text,), definitions),
                    (netlist_ref.parse_hierarchical, (text, 'xtop'), reference),
                    (netlist_ref.load, (path, 'xtop'), reference), (netlist_ref.load_hierarchical, (path, 'xtop'), reference),
                    (audit, (text,), erc),
                ):
                    with self.subTest(separator=ascii(separator), reader=reader.__name__):
                        if valid:
                            self.assertEqual(reader(*args), expected)
                        else:
                            error_type = power_erc.InputError if reader is audit else ValueError
                            self.assertRaisesRegex(error_type, error, reader, *args)
                with self.subTest(separator=ascii(separator), reader='power_erc CLI'):
                    if valid:
                        self.assertEqual(self.report(path), erc)
                    else:
                        self.assert_error(error, path)

    def assert_error(self, error, netlist, manifest=DOMAINS, **options):
        code, result = self.report(netlist, manifest, **options)
        self.assertEqual((code, result['status']), (2, 'fail'), result)
        self.assertIn(error, result['error'])

    def rule(self, code, result, rule):
        self.assertEqual((code, result['status']), (1, 'fail'), result)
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
        source = subcircuit('TOP PAD_1V8 OUT_1V0 VDD VSS', DOWN_INSTANCE, 'Mbypass VSS PAD_1V8 VSS VSS nfet_core') + LS_DOWN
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
        for connection, source in (('direct', direct), ('external resistor', external), ('internal resistor', internal)):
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
                rows = self.reported_violations(BULK, DUAL.replace('MupY Y YB VDDIO VDDIO', f'MupY Y YB VDDIO {bulk}'))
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
                rows = self.reported_violations(CROSSING, inject(feed).replace('xdriver SHIFTED OUT', f'xdriver {gate} OUT'))
                self.assertEqual({(row['instance'], row['terminal'], row['net'], row['domain']) for row in rows},
                                 {(f'xtop/xdriver/{mos}', 'G', gate, 'core->io') for mos in ('Mpu', 'mPd')})

    def test_fault_rail_bridge(self):
        for bridge, location in (('rBridge VDD VDDIO 0.1', 'xtop/rBridge'),
                                 ('.CONNECT VDD VDDIO', 'xtop/line 8'), ('Xshort VDD VDDIO tied', 'xtop/Xshort/P')):
            with self.subTest(bridge=bridge):
                rows = self.reported_violations(SHORT, inject(bridge).replace('.end\n', '.subckt tied P P\n.ends\n.end\n'))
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
                 ('scale=0.25', 'unsupported subcircuit instance parameter'), ('m=1 m=4', 'unsupported subcircuit instance parameter'))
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
                self.assertEqual(row['detail'].split(' via ')[1].split(', '), [f'xtop/R{side}{n}' for side in 'ab' for n in 'abcd'])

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
        cases = ('Ra VDD VDDIO 2.2\nRb VDDIO VDD 2.2', 'Ra VDD VDDIO 1.5\nRb VDDIO VDD 3', 'Rlead VDD N 0.4\nRa N VDDIO 1.2\nRb N VDDIO 1.2',
                 '.connect VDD a\nRz VDDIO b 0\nRa a b 1.5\nRb VDD VDDIO 3')
        for bridge in cases:
            with self.subTest(bridge=bridge):
                self.assert_clean(*self.report(inject(bridge)), devices=12)

    def test_forward_diodes_propagate_overvoltage_and_crossings(self):
        conduits = ('D_FWD VDDIO gate_n d_esd', 'D2 n1 gate_n d_esd\nD1 VDDIO n1 d_esd', 'Rfeed n1 gate_n 1k\nD_FWD SHIFTED n1 d_esd')
        for conduit in conduits:
            with self.subTest(conduit=conduit):
                code, result, _ = self.cli(inject(conduit + '\nMprobe VSS gate_n VSS VSS nfet_core'))
                voltage, = self.rule(code, result, VOLTAGE)
                crossing, = self.rule(code, result, CROSSING)
                self.assertEqual((voltage['instance'], voltage['terminal'], voltage['domain']), ('xtop/Mprobe', 'G', 'io'))
                self.assertEqual((crossing['instance'], crossing['domain']), ('xtop/Mprobe', 'io->core'))

    def test_forward_diode_propagates_declared_input_voltage(self):
        source = subcircuit('TOP IN_1V8 OUT_1V0 VDD VSS', 'D_FWD IN_1V8 gate_n d_esd',
            'Mn OUT_1V0 gate_n VSS VSS nfet_core', 'Mp OUT_1V0 gate_n VDD VDD pfet_core')
        manifest = {'domains': {'core': CORE, 'io': IO}, 'boundary_cells': {'TOP': {'IN_1V8': 'io', 'OUT_1V0': 'core'}}}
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
        source = subcircuit('xtop VDD VDDIO VSS', 'Mcore VSS VDD VSS VSS nfet_core', 'Mio VSS VDDIO VSS VSS nfet_thkox')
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
        self.assertEqual({(r['terminal'], r['net'], r['domain']) for r in rows}, {('G', 'bus', 'io'), ('B', 'VDDIO', 'io')})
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
        self.assertIn(('xtop/Xshift/MdownYb', 'xtop/Xshift/CORE_SENSE'), {(row['instance'], row['net']) for row in rows})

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
        code, result = audit(source, {'domains': {'core': CORE}})
        self.assert_clean(code, result, devices=4)
        self.assertEqual(result['nets_checked'], 8)

    def test_flat_deck(self):
        source = '.title flat inverter\nm1 Y A 0 0 nfet_core\nM2 Y A VDD VDD pfet_core\n.end\n'
        manifest = {'domains': {'core': {**CORE, 'ground': '0'}}}
        self.assert_clean(*self.report(source, manifest, top=None), devices=2)
        with self.assertRaisesRegex(power_erc.InputError, "missing top subcircuit 'xtop'"):
            audit(source, manifest)
    def test_explicit_top_must_exist_even_with_outer_elements(self):
        source = '.subckt DUT vdd vss\nRa vdd vss 0\n.ends\nRload vdd vss 1Meg\n'
        manifest = {'domains': {'core': CORE}}
        code, result = self.report(source, manifest, top='DXT')
        self.assertEqual((code, result['error']), (2, "missing top subcircuit 'DXT'"), result)
        self.assert_clean(*self.report(source, manifest, top=None), devices=0)

    def test_refuses_commented_ground_before_joining_continuations(self):
        manifest = {'domains': {'core': {**CORE, 'ground': '0'}}}
        for marker in ('//', ';', ' $ '):
            with self.subTest(marker=marker):
                deck = f'.subckt xtop vdd\nRa vdd GND{marker}return\n+ 0.5\n.ends\n'
                self.assert_error("subcircuit 'xtop' uses bare 'gnd'", deck, manifest)
    def test_refuses_unported_subcircuit_ground(self):
        for ground in ('gnd', 'GND'):
            for card in ('Mn y a {net} vss nfet_core', 'Ra y {net} 1k', 'Ra (a {net}) 1k', 'Ra(a,{net})1k',
                         '.alias {net} vss', '.connect a vss {net}',
                         'Xa a {net} child', 'Da y {net} diode', 'Ca y {net} 1p'):
                with self.subTest(ground=ground, card=card):
                    subckt = '.subckt blk a y vss\n' + card.format(net=ground) + '\n.ends\n'
                    with self.assertRaisesRegex(power_erc.InputError, "subcircuit 'blk' uses bare 'gnd'"):
                        power_erc.parse_netlist('.subckt xtop a y vss\nXa a y vss blk\n.ends\n' + subckt, 'xtop')

    def test_thermal_diode_ground_and_two_terminal_model_name(self):
        source = ('.model clamp D(is=1e-14 rth0=1e6)\n.model d_gnd_clamp D(is=1e-14)\n'
                  '.subckt xtop a y\nDa a y GND clamp thermal\n.ends\n.model gnd D(is=3e-13)\n')
        self.assert_error("subcircuit 'xtop' uses bare 'gnd'", source)
        self.assert_error("subcircuit 'xtop' uses bare 'gnd'",
                          source.replace('clamp thermal', '2x').replace('.model clamp', '.model 2x'))
        for card, nodes, model in (('Da a y d_gnd_clamp', ('a', 'y'), 'd_gnd_clamp'),
                                   ('Da a y d_gnd_clamp 2 off', ('a', 'y'), 'd_gnd_clamp'),
                                   ('Da a y gnd off', ('a', 'y'), 'gnd'),
                                   ('Da a y gnd area=2 m=2 temp=27 dtemp=0 ic=0', ('a', 'y'), 'gnd'),
                                   ('Da a y 0 clamp thermal', ('a', 'y', '0'), 'clamp')):
            deck = source.replace('Da a y GND clamp thermal', card)
            with self.subTest(card=card):
                selected, _, _, _ = power_erc.parse_netlist(deck, 'xtop')
                diode, = selected.elements
                self.assertEqual((diode.nodes, diode.model), (nodes, model))
                self.assert_clean(*audit(deck, {'domains': {'core': CORE}}), devices=0)
    def test_refuses_unported_diode_ground_before_positional_number(self):
        source = '.subckt DUT a y\nDa a y gnd {}\n.ends\n.model gnd D(is=3e-13)\n'
        manifest = {'domains': {'core': {**CORE, 'ground': '0'}}}
        self.assert_error("subcircuit 'DUT' uses bare 'gnd'", source.format('2'), manifest, top='DUT')
        for option in ('area=2', 'off'):
            with self.subTest(option=option):
                self.assert_clean(*self.report(source.format(option), manifest, top='DUT'), devices=0)

    def test_ground_refusal_follows_only_the_selected_top_closure(self):
        leaf = '.subckt leaf a y\nRa a gnd 1k\n.ends\n'
        mid = '.subckt mid a y\nXleaf a y LEAF\n.ends\n'
        top = '.subckt xtop a y\nXmid a y MID\n.ends\n'
        outer = 'Xmid a y MID\n'
        manifest = {'domains': {'core': CORE}}
        unused = leaf.replace('.subckt leaf', '.subckt unused')
        self.assert_clean(*self.report(top + mid + leaf.replace('gnd', '0') + unused, manifest), devices=0)
        idle = '.subckt xtop a y\n.ends\n'
        self.assert_clean(*audit(outer + idle + mid + leaf, manifest), devices=0)
        self.assert_error("subcircuit 'leaf' uses bare 'gnd'", top + mid + leaf, manifest)
        self.assert_error("subcircuit 'leaf' uses bare 'gnd'", outer + mid + leaf, manifest, top=None)
        selected, _, _, _ = power_erc.parse_netlist(leaf)
        self.assertEqual(selected.elements, [])
    def test_accepts_explicit_subcircuit_ground_and_flat_ground(self):
        body = 'Mn y a GND GND nfet_core\nMp y a vdd vdd pfet_core\n'
        manifest = {'domains': {'core': {**CORE, 'ground': 'gnd'}}}
        unported = '.subckt blk a y vdd\n' + body + '.ends\n'
        for source in (unported.replace('vdd\n', 'vdd gnd\n', 1), '.global gnd\n' + unported, unported + '.GLOBAL GND\n'):
            with self.subTest(source=source):
                self.assert_clean(*audit(source, manifest, top='blk'), devices=2)
        self.assert_clean(*audit(body, manifest, top=None), devices=2)
        manifest['domains']['core']['ground'] = '0'
        self.assert_clean(*audit(unported.replace('GND', '0'), manifest, top='blk'), devices=2)
    def test_ground_check_only_looks_at_net_names(self):
        source = ('.subckt blk a y vgnd\nXgnd a y vgnd gnd\n'
                  'Mn y a vgnd vgnd gnd v_gnd=0\n.ends\n')
        selected, _, _, _ = power_erc.parse_netlist(source, 'blk')
        self.assertEqual([element.model for element in selected.elements], ['gnd', 'gnd'])

    def test_unknown_model_can_only_be_used_with_explicit_rating(self):
        source = DUAL.replace('mPd Y a N N nfet_thkox', 'mPd Y a N N custom')
        code, result = self.report(source)
        self.assertEqual((code, result['status']), (2, 'fail'), result)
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
        manifest = {'domains': {'wide': {**IO, 'power': 'VDD_WIDE', 'ground': 'VSS_WIDE', 'nominal_v': 1.0}, 'core': CORE}}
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
                self.assertEqual((netlist.read_bytes(), domains.read_bytes()), (netlist_bytes, domain_bytes))
                with patch.object(Path, 'open', side_effect=AssertionError), redirect_stderr(StringIO()):
                    self.assertEqual(power_erc.main(args), 2)

    def test_cli_creates_report_with_umask(self):
        with cli_inputs() as (_, netlist, domains, out):
            proc = run_script(cli_args(netlist, domains, out, 'xtop'), umask=0o027)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(stat.S_IMODE(out.stat().st_mode), 0o640)
    def test_cli_writes_to_special_outputs(self):
        with cli_inputs() as (root, netlist, domains, _):
            for out in ('/dev/null', '/dev/stdout'):
                with self.subTest(out=out):
                    proc = run_script(cli_args(netlist, domains, out, 'xtop'))
                    self.assertEqual(proc.returncode, 0, proc.stderr)
                    if out == '/dev/stdout':
                        self.assert_clean(0, json.loads(proc.stdout), devices=12)
                    else:
                        self.assertEqual(proc.stdout, '')
            args = cli_args(netlist, domains, '/dev/stdout', 'xtop')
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
                with (self.subTest(operation=operation),
                      patch.object(os, operation, side_effect=OSError('injected write failure')),
                      redirect_stderr(StringIO()) as stderr):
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
                self.assert_finding(self.report(subcircuit('xtop VDD VSS VDDIO VSSIO VDD_AON VDD_GATED', device), manifest), SHORT, instance=f'xtop/{instance}', model=model)
        clamps = ('D_esd VSS VDD dio_np\nD_up VDD VDDIO dio_pn\nD_gnd VSS VSSIO diode\n'
                  '.connect alias VDD\nD_same VDD alias dio_pn')
        self.assert_clean(*self.report(subcircuit('xtop VDD VSS VDDIO VSSIO', clamps), manifest))

    def test_fixed_rail_mos_channels(self):
        shared = {**CORE, 'shared_ground': True}
        manifest = {'domains': {'core': shared, 'io': {**IO, 'ground': 'VSS'},
                                'aon': {**CORE, 'power': 'VDD_AON'}, 'gated': {**CORE, 'power': 'VDD_GATED'}}}
        cases = (('Mb VDD VSS VDDIO VDDIO pfet_thkox', 'Mb', 'io->core'),
            ('Mh VDD_GATED VSS VDD_AON VDD_AON pfet_core', 'Mh', 'aon->gated'),
            ('Mh VDD_GATED VDD_AON VDD_AON VDD_AON pfet_core', 'Mh', 'aon->gated'))
        for device, instance, domains in cases:
            with self.subTest(device=device):
                self.assert_finding(self.report(subcircuit('xtop VDD VSS VDDIO VSSIO VDD_AON VDD_GATED', device), manifest), CROSSING, instance=f'xtop/{instance}',
                                    domain=domains)

    def test_input_clamp_does_not_make_a_boundary_input_an_output(self):
        clamp = DUAL.replace('.ends\n.subckt io_inv', 'Mclamp A VSS VSS VSS nfet_core\n.ends\n.subckt io_inv', 1)
        self.assert_clean(*audit(clamp))
        self.assert_clean(*audit(clamp.replace('Mclamp A VSS VSS VSS nfet_core', 'Mclamp A VDD VDD VDD pfet_core')))
        # The input still seeds its own boundary paths: an undeclared input or a bypass gate is a crossing.
        undeclared = deepcopy(DOMAINS)
        del undeclared['boundary_cells']['LEVEL_SHIFTER']['A']
        self.assert_finding(audit(clamp, undeclared), CROSSING, instance='xtop/Xshift/MdownYb', domain='core->io')
        bypass = clamp.replace('Mclamp A', 'MbadY Y2 A VSSIO VSSIO nfet_thkox\nRq VDDIO Y2 1k\nMclamp A', 1)
        self.assert_finding(audit(bypass), CROSSING, instance='xtop/Xshift/MbadY', domain='core->io')

    PASS_SHIFTER = """.subckt xtop IN OUT VDD VSS VDDIO VSSIO
Xcore IN IN_1V0 VDD VSS core_inv
Xls IN_1V0 OUT_1V8 VDD VSS VDDIO VSSIO PASS_LS
xdriver OUT_1V8 OUT VDDIO VSSIO io_inv
.ends xtop
.subckt core_inv A Y P N
Mpu Y A P P pfet_core
Mpd Y A N N nfet_core
.ends
.subckt io_inv A Y P N
Mpu Y A P P pfet_thkox
Mpd Y A N N nfet_thkox
.ends
.subckt PASS_LS IN_1V0 OUT_1V8 VDD VSS VDDIO VSSIO
Mpass OUT_1V8 VDD IN_1V0 VSS nfet_thkox
Rpull VDDIO OUT_1V8 10k
.ends
"""
    PASS_DOMAINS = {'domains': {'core': CORE, 'io': IO}, 'boundary_cells': {'PASS_LS': {
        'IN_1V0': 'core', 'OUT_1V8': 'io', 'VDD': 'core', 'VSS': 'core', 'VDDIO': 'io', 'VSSIO': 'io'}}}

    def test_common_gate_pass_level_shifter_keeps_domains_apart(self):
        self.assert_clean(*audit(self.PASS_SHIFTER, self.PASS_DOMAINS))
        # Genuine errors still fail: an undeclared core gate on an IO device, a gate that is not a rail,
        # a core driver on the IO output and a core device on the IO side.
        bad = {'undeclared crossing': self.PASS_SHIFTER.replace('.ends xtop', 'Mx2 X IN_1V0 VSSIO VSSIO nfet_thkox\nRx VDDIO X 1k\n.ends xtop'),
               'signal gate': self.PASS_SHIFTER.replace('Mpass OUT_1V8 VDD IN_1V0', 'Mpass OUT_1V8 IN_1V0 IN_1V0'),
               'core driver on io': self.PASS_SHIFTER.replace('xdriver OUT_1V8 OUT VDDIO VSSIO io_inv', 'xdriver OUT_1V8 OUT VDD VSS core_inv')}
        for name, source in bad.items():
            with self.subTest(name=name):
                self.assertEqual(audit(source, self.PASS_DOMAINS)[0], 1)
        self.assertEqual(self.rule(*audit(self.PASS_SHIFTER.replace('nfet_thkox\nRpull', 'nfet_core\nRpull'), self.PASS_DOMAINS), VOLTAGE)[0]['instance'],
                         'xtop/Xls/Mpass')

    def test_capacitive_mos_under_a_higher_gate_needs_a_matching_well(self):
        manifest = {'domains': {'core': CORE, 'io': IO}}
        cap = subcircuit('xtop VDD VSS VDDIO VSSIO', 'C1 VDDIO GATE_1V8 1p', 'Mcap NODE GATE_1V8 NODE VDD pfet_thkox')
        driven = cap.replace('C1 VDDIO GATE_1V8 1p', 'Mdrv GATE_1V8 VSSIO VDDIO VDDIO pfet_thkox')
        for source in (cap, driven):
            with self.subTest(source=source):
                row, = self.rule(*audit(source, manifest, 'xtop'), BULK)
                self.assertEqual((row['instance'], row['domain']), ('xtop/Mcap', 'io'))
        for bulk, gate in (('VDDIO', 'VDDIO'), ('VDD', 'VDD'), ('VDDIO', 'VDD')):
            with self.subTest(bulk=bulk, gate=gate):
                source = cap.replace('C1 VDDIO GATE_1V8', f'C1 {gate} GATE_1V8').replace('NODE VDD pfet', f'NODE {bulk} pfet')
                self.assert_clean(*audit(source, manifest, 'xtop'))

    def test_guarded_wrappers_and_parameterized_passives(self):
        manifest = {'domains': {'core': CORE}}
        guarded = cdl_hvt(build_hvt('INV_X1_HVT'))
        self.assertIn(' W=200n L=50n ', guarded)
        self.assert_clean(*audit(guarded, manifest, 'INV_X1_HVT'), devices=2)
        wrappers = ''.join(f'.subckt {kind}fet_hvt_x d g s b w=9e-8 l=5e-8 nf=1 m=1\nM1 d g s b {kind}fet_hvt\n.ends\n' for kind in 'np')
        self.assert_clean(*audit(wrappers + guarded, manifest, 'INV_X1_HVT'), devices=2)
        passives = ('.subckt xp A B VDD VSS\nXr A B res_poly W=300 L=9000 M=1\nXc A B cap_mom bottom=1 top=2 fingers=8 L=1640\n.ends\n'
                    '.subckt res_poly A B params: W=-1 L=-1\nR1 A B 1k\n.ends\n'
                    '.subckt cap_mom A B params: bottom=-1 top=-1 fingers=-1 L=-1\nC1 A B 1f\n.ends\n')
        self.assert_clean(*audit(passives, manifest, 'xp'))
        formal = '.subckt rc P N gain=1\nR1 P N 2\n.ends\n.subckt xq P N\nXb P N rc gain=2.5\n.ends\n'
        self.assert_clean(*audit(formal, manifest, 'xq'))
        for text, change in (('NF=1 M=1', 'NF=1 M=2'), ('NF=1 M=1', 'NF=1 M=1.5'), ('W=200n', 'W=abc'), ('W=200n', 'W=nan'),
                             ('W=200n', 'WIDTH=200n'), ('W=200n', 'W=200n junk'), ('W=200n', 'W=1u W=2u')):
            with self.subTest(change=change), self.assertRaises(power_erc.InputError):
                audit(guarded.replace(text, change, 1), manifest, 'INV_X1_HVT')
        for source, top in ((passives.replace('L=9000 M=1', 'L=9000 M=2'), 'xp'), (formal.replace('gain=2.5', 'gain=abc'), 'xq')):
            with self.assertRaises(power_erc.InputError):
                audit(source, manifest, top)

    def violations(self, source, manifest=DOMAINS, top='xtop'):
        code, result = audit(source, manifest, top)
        self.assertEqual(code, int(bool(result['violations'])), result)
        return {(row['rule'], row['instance'], row['terminal'], row['domain']) for row in result['violations']}

    def test_pass_exemption_needs_an_nmos_gated_by_the_low_side_rail(self):
        # A fixed core gate and a pulled-up IO side: the input is a 10 Mohm pull to the core rail, not a driver.
        base = self.PASS_SHIFTER.replace('Xcore IN IN_1V0 VDD VSS core_inv', 'Rcore VDD IN_1V0 10meg')
        self.assertEqual(self.violations(base, self.PASS_DOMAINS), set())
        for alias in ('.connect IN_1V0 IN_ALIAS\nMpass OUT_1V8 VDD IN_ALIAS VSS nfet_thkox',
                      '.connect n IN_1V0\nMpass OUT_1V8 VDD n VSS nfet_thkox',
                      'Rz IN_1V0 n 0\nMpass OUT_1V8 VDD n VSS nfet_thkox'):
            with self.subTest(alias=alias):
                for deck in (base, self.PASS_SHIFTER):
                    self.assertEqual(self.violations(deck.replace('Mpass OUT_1V8 VDD IN_1V0 VSS nfet_thkox', alias),
                                                     self.PASS_DOMAINS), set())
        # The same cell without an external driver (primary input, or an open-drain core output) stays clean.
        self.assertEqual(self.violations(self.PASS_SHIFTER.replace('Xcore IN IN_1V0 VDD VSS core_inv', '')
                                         .replace('xtop IN OUT', 'xtop IN_1V0 OUT'), self.PASS_DOMAINS), set())
        self.assertEqual(self.violations(self.PASS_SHIFTER.replace('Mpu Y A P P pfet_core\n', '', 1), self.PASS_DOMAINS), set())
        for device in ('Mpass OUT_1V8 VDDIO IN_1V0 VSS nfet_thkox',    # high gate: the low side can rise toward IO
                       'Mpass OUT_1V8 VDD IN_1V0 VDDIO pfet_thkox',    # PMOS polarity
                       'Mpass OUT_1V8 VSS IN_1V0 VSS nfet_thkox'):     # grounded gate is not a power rail
            for deck in (self.PASS_SHIFTER, base):
                with self.subTest(device=device, driven=deck is self.PASS_SHIFTER):
                    found = self.violations(deck.replace('Mpass OUT_1V8 VDD IN_1V0 VSS nfet_thkox', device),
                                            self.PASS_DOMAINS)
                    self.assertTrue({row[0] for row in found} & {CROSSING}, found)
                    self.assertIn((CROSSING, 'xtop/Xls', 'IN_1V0', 'io->core'), found)
                    if deck is self.PASS_SHIFTER:
                        self.assertIn((VOLTAGE, 'xtop/Xcore/Mpd', 'D', 'io'), found)
        # A short between the two formals or one external net on both pins is never a declared pass.
        self.assertTrue(self.violations(self.PASS_SHIFTER.replace('Mpass', '.connect IN_1V0 OUT_1V8\nMpass'), self.PASS_DOMAINS))
        self.assertTrue(self.violations(self.PASS_SHIFTER.replace('Xls IN_1V0 OUT_1V8', 'Xls IN_1V0 IN_1V0'), self.PASS_DOMAINS))

    def test_clamp_exemption_follows_polarity_and_rail_bias(self):
        # Off clamps, including a PMOS clamp to the higher rail, leave the core input a core input globally.
        for device in ('Mclamp A VSS VSS VSS nfet_core', 'Mclamp A VDD VDD VDD pfet_core',
                       'Mclamp VSS VSS A VSS nfet_core', 'Mclamp A VDDIO VDDIO VDDIO pfet_thkox'):
            with self.subTest(device=device):
                self.assertEqual(self.violations(clamp(device)), set())
        # The opposite tie conducts when the signal swings away from the rail: a load, never a clamp.
        for device in ('Mload A VDD VDD VSS nfet_core', 'Mload VDD VDD A VSS nfet_core',
                       'Mload A VSS VSS VDD pfet_core', 'Mload VSS VSS A VDD pfet_core'):
            with self.subTest(device=device):
                self.assertIn((CROSSING, 'xtop/Xshift/MdownYb', 'G', 'core->io'), self.violations(clamp(device)))
        # Device voltage and well checks stay in force for a clamp.
        self.assertIn((BULK, 'xtop/Xshift/Mclamp', 'B', 'io'), self.violations(clamp('Mclamp A VDDIO VDDIO VDD pfet_thkox')))
        self.assertIn((VOLTAGE, 'xtop/Xshift/Mclamp', 'G', 'io'), self.violations(clamp('Mclamp A VDDIO VDDIO VDDIO pfet_core')))

    def test_capacitive_gate_evidence_is_authoritative_for_fixed_wires_and_nonzero_values(self):
        def bulk(gate, well, *others):
            found = self.cap_violations(*others, f'Mcap NODE {gate} NODE {well} pfet_thkox')
            return {row[3] for row in found if row[0] == BULK}
        for gate, capacitor in (('VDD', 'Cdec VDDIO VDD 1p'), ('VSS', 'Cdec VDDIO VSS 1p'), ('VDD', 'Cdec VDD VDDIO 1p')):
            self.assertEqual(bulk(gate, 'VDD', capacitor), set(), capacitor)
        # Zero capacitance couples nothing; an unresolvable value is an input error, never a substitute capacitance.
        for value in ('0', '0.0', 'c=0', '0f', '0.000e3', 'c=0p'):
            self.assertEqual(bulk('G', 'VDD', f'C0 VDDIO G {value}'), set(), value)
        for value in ('1p', 'c=1f', '0.5p'):
            self.assertEqual(bulk('G', 'VDD', f'C1 VDDIO G {value}'), {'io'}, value)
        for value in ('{CVAL}', 'CVAL', 'c=1p m=0', 'm=1 m=2'):
            with self.assertRaises(power_erc.InputError, msg=value):
                bulk('G', 'VDD', f'C1 VDDIO G {value}')
        self.assertEqual(bulk('G', 'VDD', 'C1 VDDIO G 1f m=1000'), {'io'})
        # Coupling passes through floating intermediate nodes and every signal driver counts.
        self.assertEqual(bulk('G', 'VDD', 'C1 VDDIO MID 2p', 'C2 MID G 2p'), {'io'})
        # Both supplies can rise together: an equal divider between them gives (1.8 + 1.1) / 2 V, above the well.
        self.assertEqual(bulk('G', 'VDD', 'C1 VDDIO MID 2p', 'C2 VDD MID 2p', 'C3 MID G 2p'), {'io'})
        self.assertEqual(bulk('G', 'VDD', 'C1 VDDIO MID 6p', 'C2 VDD MID 2p', 'C3 MID G 2p'), {'io'})
        self.assertEqual(bulk('G', 'VDDIO', 'C1 VDDIO MID 2p', 'C2 MID G 2p'), set())
        self.assertEqual(bulk('G', 'VDD', 'Mdrv G ctl VSSIO VSSIO nfet_thkox'), {'io'})
        self.assertEqual(bulk('G', 'VDD', 'Mdrv G VSSIO VDDIO VDDIO pfet_thkox'), {'io'})
        self.assertEqual(bulk('G', 'VDD', 'Mdrv G ctl VSS VSS nfet_core'), set())
        self.assertEqual(bulk('VDD', 'VDD', 'C1 VDDIO VDD 1p', 'C2 VDDIO G 1p'), set())

    def test_parameter_expression_resistors_keep_their_connection(self):
        manifest = {'domains': {'core': CORE}}
        library = Path('models/lib/zpdk45_passive.lib').read_text(encoding='utf-8')
        for cell, parameters in (('res_poly', 'W=300 L=9000 M=1'), ('cap_mom', 'bottom=1 top=2 fingers=8 L=1640')):
            with self.subTest(cell=cell):
                body = re.search(rf'^\.subckt {cell}\b.*?^\.ends {cell}', library, re.M | re.S).group()
                top = subcircuit('xtop VDD VSS A B', f'Xpart A B {cell} {parameters}')
                self.assertEqual(self.violations(top + body + '\n', manifest), set())
        # The expression resistor is a link: it joins two rails without shorting them but still ties signals.
        body = '.subckt r2 A B params: W=1\n.param k={W*2}\nR1 A B r={k*(W+max(W,1))}\n.ends\n'
        top = subcircuit('xtop VDD VSS A', 'Xr VDD A r2 W=2', 'Mx Y VSS A VSS nfet_core', 'Mgate Y A VSS VSS nfet_core')
        self.assertEqual(self.violations(top + body, manifest), set())
        code, result = audit(subcircuit('xtop VDD VSS', 'Xr VDD VSS r2 W=2') + body, manifest, 'xtop')
        self.assertEqual((code, result['violations']), (0, []))
        for expression in ('{UNDECLARED*2}', "'W*nope'", '{(W}', 'abc'):
            with self.subTest(expression=expression), self.assertRaises(power_erc.InputError):
                audit(subcircuit('xtop VDD VSS', 'Xr VDD VSS r2 W=2') + body.replace('{k*(W+max(W,1))}', expression),
                      manifest, 'xtop')

    def test_pass_exemption_needs_a_pull_up_to_the_high_side_rail(self):
        # Only the declared higher rail restores the high level: absent, grounded or low-rail pulls are no source.
        pull = 'Rpull VDDIO OUT_1V8 10k'
        for replacement in ('', 'Rpull VSSIO OUT_1V8 10k', 'Rpull VDD OUT_1V8 10k', 'Rload OUT_1V8 VSSIO 10meg'):
            with self.subTest(pull=replacement):
                found = self.violations(self.PASS_SHIFTER.replace(pull, replacement), self.PASS_DOMAINS)
                self.assertIn((CROSSING, 'xtop/Xls', 'OUT_1V8', 'core->io'), found)
                self.assertIn((CROSSING, 'xtop/xdriver/Mpu', 'G', 'core->io'), found)
        self.assertEqual(self.violations(self.PASS_SHIFTER.replace(pull, 'Rpull VDDIO OUT_1V8 {10k*2}'),
                                         self.PASS_DOMAINS), set())

    def test_pmos_clamp_to_the_lower_rail_conducts_from_a_higher_signal(self):
        self.assertEqual(self.violations(clamp('Mclamp Y VDDIO VDDIO VDDIO pfet_thkox')), set())
        for device in ('Mclamp Y VDD VDD VDD pfet_thkox', 'Mclamp VDD VDD Y VDD pfet_thkox',
                       'Xclamp Y VDD VDD VDD pfet_thkox_x W=1u L=180n NF=1 M=1'):
            with self.subTest(device=device):
                found = self.violations(clamp(device))
                name = device.split()[0]
                self.assertIn((BULK, f'xtop/Xshift/{name}', 'B', 'core,io'), found)
                self.assertIn((CROSSING, f'xtop/Xshift/{name}', 'G', 'core->io'), found)
        # The same device on a pad pulled to the IO rail, and a core-rated clamp on a pad declared IO.
        for model in ('pfet_thkox', 'pfet_core'):
            deck = subcircuit('xtop VDD VSS VDDIO VSSIO', 'Rpull VDDIO PAD 10k', f'Mclamp PAD VDD VDD VDD {model}')
            self.assertEqual({BULK, CROSSING} - {row[0] for row in self.violations(deck)}, set())
        deck = subcircuit('xtop VDD VSS VDDIO VSSIO', 'Rpull VDD PAD 10k', 'Mclamp PAD VDD VDD VDD pfet_core')
        self.assertEqual(self.violations(deck), set())

    def test_capacitive_coupling_follows_an_io_ground_driver(self):
        for coupling, gate in (('', 'MID'), ('C1 MID G 1p', 'G')):
            found = self.cap_violations('Mdrv MID ctl VSSIO VSSIO nfet_thkox', coupling, f'Mcap NODE {gate} NODE VDD pfet_thkox')
            self.assertIn((BULK, 'xtop/Mcap', 'B', 'io'), found)

    def test_native_resistor_expressions_are_evaluated(self):
        manifest = {'domains': {'core': CORE}}
        library = Path('models/lib/zpdk45_passive.lib').read_text(encoding='utf-8')
        body = re.search(r'^\.subckt res_poly\b.*?^\.ends res_poly', library, re.M | re.S).group()
        part = 'Xr{} VDD VSS res_poly W=5000 L=500 M=1'
        # 16.78 ohm each: one is no short, twenty in parallel (0.839 ohm) are, and so is a 1.01 ohm shunt.
        for count, shunt, short in ((1, [], False), (20, [], True), (1, ['Ra VDD VSS 1.01'], True)):
            deck = subcircuit('xtop VDD VSS', *shunt, *(part.format(n) for n in range(count))) + body
            self.assertEqual(SHORT in {row[0] for row in self.violations(deck, manifest)}, short, (count, shunt))
        # Instance overrides, formal defaults, deck and cell parameters all feed the same value.
        cell = '.subckt foo P N rval=2\n.param scale=1\nR1 P N {rval*scale}\n.ends\n'
        top = '.param gain=1\n' + subcircuit('xtop VDD VSS', 'Xr VDD VSS foo rval=0.25')
        for value, short in (('rval=0.25', True), ('rval=2', False)):
            deck = top.replace('rval=0.25', value) + cell
            self.assertEqual(SHORT in {row[0] for row in self.violations(deck, manifest)}, short, value)
        deck = '.param tiny=0.25\n' + subcircuit('xtop VDD VSS', 'Rb VDD VSS {tiny}')
        self.assertIn(SHORT, {row[0] for row in self.violations(deck, manifest)})
        # Series branches add up, so two 0.6 ohm expression resistors are not a short but two 0.4 ohm ones are.
        for ohms, short in ((0.6, False), (0.4, True)):
            deck = subcircuit('xtop VDD VSS', f'Rseries VDD M {{{ohms}*1}}', f'Rtail M VSS {{{ohms}+0}}')
            self.assertEqual(SHORT in {row[0] for row in self.violations(deck, manifest)}, short, ohms)
        for value in ('{}', '{rval+}', '{(rval}', '{rval rval}', '{no_such_function(rval)}', '{sin(rval)}', '{1/0}',
                      '{-1}', '{sqrt(-1)}', '{rval ? 1}', '{9e999}', '{undeclared}', "'rval*'", '{rval==}'):
            with self.subTest(value=value), self.assertRaises(power_erc.InputError):
                audit(subcircuit('xtop VDD VSS', 'Xr VDD VSS foo rval=2') + cell.replace('{rval*scale}', value),
                      manifest, 'xtop')
        with self.assertRaises(power_erc.InputError):
            audit('.param a={b} b={a}\n' + subcircuit('xtop VDD VSS', 'Rb VDD VSS {a}'), manifest, 'xtop')
        for text, expected in (('2+3*4**2', 50), ('-2**2', -4), ('1k*2', 2000), ('1meg/1k', 1000), ('(1>2)||(3>=3)', 1),
                               ('1 ? 2 : sqrt(-1)', 2), ('max(1,2,3)+abs(-1)', 4), ('floor(2.5+0.5)', 3), ('!0&&2', 1)):
            with self.subTest(expression=text):
                self.assertEqual(power_erc.evaluate(power_erc.parse_expression(text), {}), expected)

    def test_pass_pull_up_must_not_be_shunted_to_another_rail(self):
        pull = 'Rpull VDDIO OUT_1V8 10k'
        for extra, clean in (('', True), ('Rload OUT_1V8 VSSIO 1meg', True), ('Rload OUT_1V8 VSSIO 100', False),
                             ('Rload OUT_1V8 VSS 100', False), ('Rload OUT_1V8 MID 10\nRmid MID VSSIO 100', False),
                             ('Rload OUT_1V8 0 100', False)):
            self.check_pass_load(pull, extra, clean)
        shunt = self.PASS_SHIFTER.replace(pull, f'{pull}\nRload OUT_1V8 gnd 100')
        self.assertIn(CROSSING, {row[0] for row in self.violations('.global gnd\n' + shunt, self.PASS_DOMAINS)})

    def test_pass_pull_up_level_uses_the_effective_network(self):
        pull = 'Rpull VDDIO OUT_1V8 10k'
        cases = (
            # Series pull legs and multipliers change the divider; equivalent loads give equal verdicts.
            ('Rpull VDDIO MID 100\nRseries MID OUT_1V8 10meg\nRload OUT_1V8 VSSIO 1k', False),
            ('Rpull VDDIO tap 10\nRseries tap OUT_1V8 10k\nRload OUT_1V8 VSSIO 100', False),
            (f'{pull}\nRseries OUT_1V8 MID 10meg\nRload MID VSSIO 100', True),
            (f'{pull}\nRload OUT_1V8 tap 1meg\nRtail tap VSSIO 100', True),
            *((f'{pull}\nRload OUT_1V8 VSSIO {load}', False) for load in ('1meg m=10000', '100k m=1000', '100')),
            *((f'{pull}\nRload OUT_1V8 VSSIO {load}', True) for load in ('1meg m=1', '100meg m=2')),
            # A conducting MOS channel on the pin leaves the level unestablished; an off clamp does not.
            (f'{pull}\nXload OUT_1V8 VDDIO VSSIO VSSIO nfet_thkox_x W=1u L=180n', False),
            (f'{pull}\nMload OUT_1V8 VDDIO VSSIO VSSIO nfet_thkox', False),
            (f'{pull}\nMoff OUT_1V8 VSSIO VSSIO VSSIO nfet_thkox', True),
            ('Rpull VDD OUT_1V8 10k', False))
        for body, clean in cases:
            source, load = (pull, body.removeprefix(pull + '\n')) if body.startswith(pull + '\n') else (body, '')
            self.check_pass_load(source, load, clean)

    def test_off_clamp_neither_blocks_coupling_nor_invents_a_domain(self):
        coupling, cap = ('C1 VDDIO MID 2p', 'C2 MID G 2p'), 'Xcap NODE G NODE VDD pfet_thkox_x'
        def bulk(*cards):
            return {row for row in self.cap_violations(*cards) if row[0] == BULK}

        expected = {(BULK, 'xtop/Xcap', 'B', 'io')}
        for clamp in ('Xclamp MID VSS VSS VSS nfet_thkox_x', 'Mclamp MID VSS VSS VSS nfet_thkox',
                      'Mclamp VSS VSS MID VSS nfet_thkox'):
            self.assertEqual(bulk(*coupling, clamp, cap), expected, clamp)
        # With no IO excitation the clamp's ground tie makes no driver; an active IO pull-down still does.
        self.assertEqual(bulk('C2 MID G 2p', 'Xclamp MID VSSIO VSSIO VSSIO nfet_thkox_x', cap), set())
        self.assertEqual(bulk('C2 MID G 2p', 'Mdrv MID ctl VSSIO VSSIO nfet_thkox', cap), expected)
        self.assertEqual(bulk(*coupling, 'Xclamp MID VSS VSS VSS nfet_thkox_x', cap.replace('VDD pfet', 'VDDIO pfet')), set())
        for load in ('Xload MID VSS MID VSS nfet_thkox_x', 'Mload MID VSS MID VSS nfet_thkox'):
            for clamp in ('Xclamp MID VSS VSS VSS nfet_thkox_x', 'Mclamp MID VSS VSS VSS nfet_thkox'):
                self.assertEqual(bulk(*coupling, clamp, load, cap), expected, (clamp, load))
        # A core-ground driver beside an IO-ground off clamp swings only the core domain.
        for clamp in ('Xclamp MID VSSIO VSSIO VSSIO nfet_thkox_x', 'Mclamp MID VSSIO VSSIO VSSIO nfet_thkox'):
            self.assertEqual(bulk('Mdrv MID CTL VSS VSS nfet_core W=90n L=50n', clamp, 'C2 MID G 2p', cap), set(), clamp)
            self.assertEqual(bulk('Mdrv MID ctl VSS VSS nfet_thkox', clamp, 'C2 MID G 2p', cap), set(), clamp)
            # An active IO pull-down is still IO evidence beside a core one: the IO swing, not the core 1.0 V, needs the well.
            self.assertEqual(bulk('Mdrv MID ctl VSSIO VSSIO nfet_thkox', 'Mcore MID ctl VSS VSS nfet_thkox', clamp,
                                  'C2 MID G 2p', cap), expected)

    def core_short(self, deck):
        return any(row[0] == SHORT for row in self.violations(deck, {'domains': {'core': CORE}}))

    def test_parameter_scopes_survive_empty_cells_and_sibling_instances(self):
        # Parameter-free intermediate cells keep the enclosing scopes; a dummy parameter changes nothing.
        for base, local in ((2, 0.25), (0.25, 2)):
            for dummy in ('', '.param dummy=7'):
                deck = (f'.param rval={base}\n' + subcircuit('xtop VDD VSS', f'.param rval={local}', 'Xmid VDD VSS middle')
                        + subcircuit('middle P N', dummy, 'Xleaf P N leaf') + subcircuit('leaf P N', 'Rb P N {rval}'))
                self.assertEqual(self.core_short(deck), local < 1, (base, local, dummy))
        # Sibling instances with different overrides are resolved independently, in both orders, and repeatedly.
        part = subcircuit('part p n k=3', 'Rb p n {k}')
        for first, second in ((10, 0.25), (0.25, 10), (1.5, 10), (10, 1.5), (10, 10)):
            deck = subcircuit('xtop VDD VSS', f'X0 VDD VSS part k={first}', f'X1 VDD VSS part k={second}') + part
            parallel = 1 / (1 / first + 1 / second)
            for _ in range(8):
                self.assertEqual(self.core_short(deck), parallel < 1, (first, second))
        # Differently sized native passives in parallel, beside a fixed shunt, are a short in either order.
        library = Path('models/lib/zpdk45_passive.lib').read_text(encoding='utf-8')
        body = re.search(r'^\.subckt res_poly\b.*?^\.ends res_poly', library, re.M | re.S).group()
        cells = ('Xslow VDD VSS res_poly W=100 L=10000', 'Xfast VDD VSS res_poly W=5000 L=500')
        for order in (cells, cells[::-1]):
            deck = subcircuit('xtop VDD VSS', 'Rshunt VDD VSS 1.03', *order) + body
            for _ in range(8):
                self.assertTrue(self.core_short(deck), order)

    def test_parameter_scopes_follow_their_definition_and_powers_group_left(self):
        part = subcircuit('part p n k=3', 'Rb p n {rval}')
        # A deck expression is evaluated in the deck, whatever the called cell binds.
        for base, override, ohms in ((0.25, 2, 0.25), (2, 0.25, 2)):
            deck = f'.param k={base}\n.param rval={{k}}\n' + subcircuit('xtop VDD VSS', f'X1 VDD VSS part k={override}') + part
            self.assertEqual(self.core_short(deck), ohms < 1, (base, override))
        deck = '.param scale=0.25 resistor={scale}\n' + subcircuit('xtop VDD VSS', 'X1 VDD VSS foo') + subcircuit(
            'foo P N', '.param scale=2', 'Rb P N {resistor}')
        self.assertTrue(self.core_short(deck))
        # An enclosing cell's parameter shadows the deck's and stays visible in the callee.
        for deck_value, parent_value in ((2, 0.25), (0.25, 2)):
            deck = (f'.param rval={deck_value}\n' + subcircuit('xtop VDD VSS', f'.param rval={parent_value}', 'X1 VDD VSS part')
                    + subcircuit('part p n', 'Rb p n {rval}'))
            self.assertEqual(self.core_short(deck), parent_value < 1, (deck_value, parent_value))
        # A name that no enclosing scope defines, or a cycle through scopes, is an error.
        for deck in ('.param rval={k}\n' + subcircuit('xtop VDD VSS', 'X1 VDD VSS part') + subcircuit('part p n', 'Rb p n {rval}'),
                     '.param k={k}\n' + subcircuit('xtop VDD VSS', 'Rb VDD VSS {k}')):
            with self.assertRaises(power_erc.InputError):
                audit(deck, {'domains': {'core': CORE}})
        # ngspice reads a chain of powers from the left; parentheses override that.
        for text, value in (('2**3**2/100', 0.64), ('2^3^2/100', 0.64), ('(2**3)**2/100', 0.64), ('2**(3**2)/100', 5.12), ('2**-1*100', 50)):
            with self.subTest(expression=text):
                self.assertAlmostEqual(power_erc.evaluate(power_erc.parse_expression(text), {}), value)
                self.assertEqual(self.core_short(subcircuit('xtop VDD VSS', f'Rb VDD VSS {{{text}}}')), value < 1)

    def check_pass_load(self, source, load, clean, library=''):
        base = self.PASS_SHIFTER.replace('Rpull VDDIO OUT_1V8 10k', source)
        for anchor in ((source, '.ends xtop') if load else (source,)):
            with self.subTest(source=source, load=load, anchor=anchor):
                insert = f'{source}\n{load}' if anchor == source else f'{load}\n{anchor}'
                found = self.violations(base.replace(anchor, insert) + library, self.PASS_DOMAINS)
                self.assertEqual(not found, clean, found)
                self.assertTrue(clean or CROSSING in {row[0] for row in found})

    def test_pass_pull_up_ignores_shorted_diffusions_and_forward_diodes_defeat_it(self):
        pull = 'Rpull VDDIO OUT_1V8 10k'
        library = Path('models/lib/zpdk45_passive.lib').read_text(encoding='utf-8')
        dio_np = re.search(r'^\.subckt dio_np\b.*?^\.ends dio_np', library, re.M | re.S).group() + '\n'
        model = '.model load_diode D(IS=1e-14 N=1)\n'
        cap = 'Xcap OUT_1V8 VSSIO OUT_1V8 VDDIO pfet_thkox_x W=1u L=180n'
        cases = (
            # A shorted source and drain connect the pin to itself, whatever the gate: the pull-up still wins.
            (cap, True, ''), ('Xload OUT_1V8 VDDIO OUT_1V8 VSSIO nfet_thkox_x', True, ''),
            ('Xload OUT_1V8 VSSIO OUT_1V8 VSSIO nfet_thkox_x', True, ''), (cap.replace('Xcap', 'Mcap')
             .replace('pfet_thkox_x W=1u L=180n', 'pfet_thkox'), True, ''),
            # A forward diode to a lower rail shunts the pull-up, directly or behind a series resistor.
            ('Dload OUT_1V8 VSSIO load_diode', False, model), ('Dload OUT_1V8 VSS load_diode', False, model),
            ('Rseries OUT_1V8 TAP 100\nDload TAP VSSIO load_diode', False, model), ('Xshunt OUT_1V8 VSSIO dio_np W=10000 L=10000', False, dio_np),
            ('Xshunt OUT_1V8 VSSIO dio_pn W=10000 L=10000', False, dio_np.replace('dio_np', 'dio_pn')),
            ('Rseries OUT_1V8 TAP 100\nXshunt TAP VSSIO dio_np W=10000 L=10000', False, dio_np),
            # A reverse-biased protection diode, or one into the pin's own rail, leaves the pull-up alone.
            ('Dload VSSIO OUT_1V8 load_diode', True, model), ('Dload OUT_1V8 VDDIO load_diode', True, model),
            ('Rseries OUT_1V8 TAP 100\nDload VSSIO TAP load_diode', True, model), ('Xshunt VSSIO OUT_1V8 dio_np W=10000 L=10000', True, dio_np))
        for load, clean, extra in cases:
            self.check_pass_load(pull, load, clean, extra)

    def test_pass_pull_up_solves_forward_diodes_in_the_resistor_network(self):
        model = '.model load_diode D(IS=1e-14 N=1)\n'
        cases = (
            # The clamp returns to the IO rail through a resistor: both ends sit at 1.8 V, the diode never conducts.
            ('Rseries VDDIO TAP 100\nDclamp OUT_1V8 TAP load_diode', True),
            # A 20 Mohm series path leaves 1.782 V on the pin even with the diode as a short to ground.
            ('Rseries OUT_1V8 TAP 20meg\nDload TAP VSSIO load_diode', True),
            ('Rseries OUT_1V8 TAP 100\nDload TAP VSSIO load_diode', False), ('Dload OUT_1V8 VSSIO load_diode', False),
            ('Drev VSSIO OUT_1V8 load_diode', True), ('Dself OUT_1V8 OUT_1V8 load_diode', True),
            ('Rseries OUT_1V8 TAP 100\nDself TAP TAP load_diode', True), ('Dfirst OUT_1V8 MID load_diode\nDsecond MID VSSIO load_diode', False))
        for ohms in ('10k', '200k'):
            for load, clean in cases:
                self.check_pass_load(f'Rpull VDDIO OUT_1V8 {ohms}', load, clean, model)

    def test_pass_pull_up_is_a_directed_lower_bound_on_the_pin(self):
        library = Path('models/lib/zpdk45_passive.lib').read_text(encoding='utf-8')
        dio_np = re.search(r'^\.subckt dio_np\b.*?^\.ends dio_np', library, re.M | re.S).group() + '\n'
        pull, cell = 'Rpull VDDIO OUT_1V8 10k', 'W=115 L=115'
        feed = '\n'.join(('X0 T0 T1 dio_np W=10000 L=10000', 'Ra T1 VSSIO 10meg', 'X1 T1 T2 dio_np W=10000 L=10000',
                          'Rb T2 VSSIO 10meg', 'X2 T2 OUT_1V8 dio_np W=10000 L=10000', 'Rc OUT_1V8 VSSIO 10meg'))
        hold = 'Rtap TAP VSSIO 100\nXpd TAP VDDIO VSSIO VSSIO nfet_thkox_x W=1u L=180n'
        cases = (
            # A diode into the pin never sources it: the 100 ohm rail feed behind two diodes leaves 0.6 V.
            ('Rpull VDDIO OUT_1V8 200k', f'Rshunt OUT_1V8 VSSIO 100k\nRref VDDIO REF 100\nXboost1 REF MID dio_np {cell}\n'
             f'Rrefmid MID VSSIO 1g\nXboost2 MID OUT_1V8 dio_np {cell}', False),
            # Three diodes in series feed the pin from the rail; only a 100 Mohm resistor reaches it directly.
            ('Rpull VDDIO T0 200k', feed, False), ('Rpull VDDIO T0 200k\nRweak VDDIO OUT_1V8 100meg', feed, False),
            # A reverse-biased diode cannot couple the pull-down on its anode onto the pin, in either placement.
            ('Rpull VDDIO OUT_1V8 200k', f'{hold}\nXrev TAP OUT_1V8 dio_np {cell}', True), (pull, f'{hold}\nXrev TAP OUT_1V8 dio_np {cell}', True),
            ('Rpull VDDIO OUT_1V8 200k', f'{hold}\nXfwd OUT_1V8 TAP dio_np {cell}', False))
        for source, load, clean in cases:
            self.check_pass_load(source, load, clean, dio_np)

    def cap_violations(self, *cards, library=''):
        return self.violations(subcircuit('xtop VDD VSS VDDIO VSSIO', *cards) + library, {'domains': {'core': CORE, 'io': IO}})

    def test_capacitive_charge_divider_sets_the_gate_stress(self):
        nmos, pmos = 'nfet_core_x W=200n L=50n M=1', 'pfet_thkox_x W=1u L=180n M=1'
        oxide, bulk = {(VOLTAGE, 'xtop/Xcap', 'G', 'io')}, {(BULK, 'xtop/Xcap', 'B', 'io')}
        found, sh = self.cap_violations, 'Cshunt G VSSIO 1p'
        for coupling, shunt, expected in (('1f', sh, set()), ('1p', sh, set()), ('3p', sh, oxide),
                                          ('1p', 'Cshunt G VSS 1p', set()), ('1p', '', oxide), ('1p', 'Rleak G VSSIO 100meg', oxide)):
            with self.subTest(coupling=coupling, shunt=shunt):
                self.assertEqual(found(f'C1 VDDIO G {coupling}', shunt, 'C2 NODE VSSIO 1p', f'Xcap NODE G NODE VSSIO {nmos}'), expected)
        # Grounded diffusions leave the gate swing in place; a fixed gate wire and the core swing stay clean.
        self.assertEqual(found('C1 VDDIO G 1p', f'Xcap VSS G VSS VSS {nmos}'), oxide)
        self.assertEqual(found('C1 VDD G 1p', f'Xcap VSS G VSS VSS {nmos}'), set())
        self.assertEqual(found('C1 VDDIO VSS 1p', f'Xcap VSS VSS VSS VSS {nmos}'), set())
        # With VDD already on, the IO edge lifts G above even the thick-oxide limit.
        bias = ('C1 VDDIO MID 2p', 'Rbias MID VDD 100meg', 'C3 MID G 2p', 'C2 NODE VSS 1p')
        cap = f'Xcap NODE G NODE VSS {nmos}'
        self.assertEqual(found(*bias, cap), oxide | {(BULK, 'xtop/Xcap', 'B', 'core,io')})
        self.assertEqual(found(bias[0], 'Rbias MID VSS 100meg', *bias[2:], cap), oxide | bulk)
        self.assertEqual(found(*bias, f'Xcap NODE G NODE VDD {pmos}'), oxide | bulk)
        self.assertEqual(found(*bias, f'Xcap NODE G NODE VDDIO {pmos}'), oxide | {(BULK, 'xtop/Xcap', 'B', 'core')})
        self.assertEqual(found('C1 VDD G 1p', f'Xcap NODE G NODE VDD {pmos}'), set())
        self.assertEqual(found('C1 VDDIO G 1f', 'Cshunt G VSS 1p', f'Xcap NODE G NODE VDD {pmos}'), set())
        self.assertEqual(found('C1 VDDIO G 1p', f'Xcap NODE G NODE VDD {pmos}'), bulk)
        # A capacitor to a conducting IO driver holds the node at the swing of its own domain only.
        self.assertEqual(found('Mdrv MID ctl VSSIO VSSIO nfet_thkox', 'C1 MID G 1p', f'Xcap NODE G NODE VDD {pmos}'), bulk)

    def test_subcircuit_parameters_must_stay_finite_as_floats(self):
        manifest = {'domains': {'core': CORE}}
        guarded = cdl_hvt(build_hvt('INV_X1_HVT'))
        formal = '.subckt rc P N gain=1\nR1 P N 2\n.ends\n.subckt xq P N\nXb P N rc gain=2.5\n.ends\n'
        for value in ('1e309', '1e308k', '1e400', '-1e309'):
            with self.subTest(value=value):
                with self.assertRaisesRegex(power_erc.InputError, 'out of range|finite'):
                    audit(guarded.replace('W=200n', f'W={value}', 1), manifest, 'INV_X1_HVT')
                with self.assertRaisesRegex(power_erc.InputError, 'out of range|finite'):
                    audit(formal.replace('gain=2.5', f'gain={value}'), manifest, 'xq')
        with self.assertRaises(power_erc.InputError):
            audit(guarded.replace('NF=1 M=1', 'NF=1 M=1.00000000000000000001', 1), manifest, 'INV_X1_HVT')
        self.assert_clean(*audit(guarded.replace('W=200n', 'W=1e300', 1), manifest, 'INV_X1_HVT'), devices=2)

    def test_signal_gate_load_does_not_turn_the_pin_into_a_fixed_wire(self):
        pull = 'Rpull VDDIO OUT_1V8 10k'
        thin = self.PASS_SHIFTER.replace('Mpass OUT_1V8 VDD IN_1V0 VSS nfet_thkox', 'Mpass OUT_1V8 VDD IN_1V0 VSS nfet_core')
        load = 'Xload OUT_1V8 OUT_1V8 VSSIO VSSIO nfet_thkox_x W=1u L=180n'
        for where in ('inside', 'outside'):
            with self.subTest(where=where):
                place = (lambda deck, text: deck.replace(pull, f'{pull}\n{text}') if where == 'inside'
                         else deck.replace('.ends xtop', f'{text}\n.ends xtop'))
                # A thin pass keeps its drain overvoltage with a diode-connected load on the same wire.
                found = self.violations(place(thin, load), self.PASS_DOMAINS)
                self.assertIn((VOLTAGE, 'xtop/Xls/Mpass', 'D', 'io'), found)
                # A thick pass withheld by the load keeps its crossing.
                found = self.violations(place(self.PASS_SHIFTER, load).replace('10k', '100k'), self.PASS_DOMAINS)
                self.assertIn(CROSSING, {row[0] for row in found})
                self.assertIn((CROSSING, 'xtop/Xls', 'OUT_1V8', 'core->io'), found)

    def test_off_clamp_on_the_capacitor_diffusions_keeps_the_gate_swing(self):
        clamps = ('', 'Xclamp NODE VSS VSS VSS nfet_thkox_x', 'Mclamp NODE VSS VSS VSS nfet_thkox',
                  'Xclamp NODE VSSIO VSSIO VSSIO nfet_thkox_x', 'Xclamp MID VSS VSS VSS nfet_thkox_x')
        for well in ('VDD', 'VDDIO'):
            expected = {(BULK, 'xtop/Xcap', 'B', 'io')} if well == 'VDD' else set()
            for clamp in clamps:
                with self.subTest(well=well, clamp=clamp):
                    mid = 'C2 MID G 2p' if 'MID' in clamp else ''
                    found = self.cap_violations('C1 VDDIO G 2p', mid, clamp, f'Xcap NODE G NODE {well} pfet_thkox_x')
                    self.assertEqual({row for row in found if not clamp or row[1] == 'xtop/Xcap'}, expected)

    def test_capacitive_networks_use_effective_values_isolation_and_joint_supply_bounds(self):
        part = '.subckt capx A B params: n=1\nC1 A B {n*1f}\n.ends\n'
        nmos, pmos, thick = ('VSS nfet_core_x W=200n L=50n M=1', 'VDD pfet_thkox_x W=1u L=180n M=1', 'VSS nfet_thkox_x W=1u L=180n M=1')
        def found(*cards, device=nmos):
            return self.cap_violations(*cards, 'Cnode NODE VSS 1p', f'Xcap NODE G NODE {device}', library=part)
        io, shunt, oxide = 'C1 VDDIO G 1p', 'Cs G VSS 1p', {(VOLTAGE, 'xtop/Xcap', 'G', 'io')}
        stress, bulk = oxide | {(BULK, 'xtop/Xcap', 'B', 'io')}, {(BULK, 'xtop/Xcap', 'B', 'io')}
        # A subcircuit parameter, a global parameter, m= and scale= set the divider; a zero capacitor couples nothing.
        for cards, device, expected in (((io, 'Xs G VSS capx n=1'), nmos, stress), ((io, 'Xs G VSS capx n=1000'), nmos, set()),
                                        ((io, '.param cs=1f', 'Cs G VSS {cs}'), nmos, stress), ((io, shunt), nmos, set()),
                                        (('C1 VDDIO G 1p m=4', shunt), nmos, stress), ((io, 'C2 VDD G 1p'), nmos, oxide),
                                        (('C1 VDDIO G 1p scale=4', shunt), nmos, stress), ((io, shunt + ' scale=0.1'), nmos, stress),
                                        (('C1 VDDIO G 1p scale=4', shunt), pmos, bulk), (('C1 VDDIO G 0',), nmos, set()),
                                        (('C1 VDDIO G 1p m=2 scale=2', shunt), nmos, stress),
                                        ((io, shunt + ' scale=1 ic=0', 'Cz G VSS 0'), nmos, set())):  # Both supplies can rise together.
            with self.subTest(cards=cards, device=device):
                self.assertEqual(found(*cards, device=device), expected)
        # A negative value, a nonpositive multiplier or scale and any other value option are rejected, not ignored.
        for card in ('-0.75p', '1p m=0', '1p scale=0', '1p scale=-1', '1p tc1=1', '1p scale=1 scale=2'):
            with self.subTest(card=card), self.assertRaises(power_erc.InputError):
                found(io, shunt, f'Cn G VSS {card}')
        self.assertEqual((found(io, 'Cs G 0 1p'), found(io, 'Cs G 0 1p', device=pmos)), (set(), set()))
        self.assertEqual(found(io, 'Rbias G D 100meg', 'Xdrv D VDD VSS VSS nfet_core_x W=200n L=50n M=1'), oxide | {(BULK, 'xtop/Xcap', 'B', 'core,io')})
        self.assertEqual(found(io, 'Rbias G VDD 100meg', device=thick), oxide | {(BULK, 'xtop/Xcap', 'B', 'core,io')})
        self.assertLessEqual(oxide, found(io, 'Rbias G VDD 100meg', 'Rweak G VDDIO 1g', device=thick))
        # A PMOS well at core nominal sits below a gate lifted by IO; a gate on its own well supply is clean.
        self.assertEqual(found(io, 'Cs G VSSIO 680f', device=pmos), bulk)
        self.assertEqual((found(io, 'Cs G VSSIO 680f', device=pmos.replace('VDD ', 'VDDIO ')), found('Cc VDD G 1p', device=pmos)), (set(), set()))
        # Dangling leaves and series nodes drop out exactly, however many.
        chain = [f'Ct{i} {f"P{i - 1}" if i else "G"} P{i} 1f' for i in range(60)]
        bank = [card for i in range(60) for card in (f'Ca{i} G Q{i} 1f', f'Cb{i} Q{i} VSS 1f')]
        self.assertEqual((found(io, shunt, *chain), found(io, shunt, *bank)), (set(), set()))
        pairs = [card for i in range(59) for card in (f'Ca{i} VDDIO P{i} 1p', f'Cb{i} P{i} VSSIO 1p')]
        self.assertEqual(found('C1 VDD G 1p', *pairs), set())
        self.assertEqual(found(io, device=thick), bulk)
        self.assertEqual(found(io, device=thick.replace('VSS ', 'VSSIO ')), set())

    def test_infix_powers_use_the_magnitude_of_the_base_and_pow_keeps_its_sign(self):
        manifest = {'domains': {'core': CORE}}
        evaluate = lambda text, table={}: power_erc.evaluate(power_erc.parse_expression(text), table)
        # ngspice 44.2 computes abs(base)**exponent for ** and ^ but a signed power for pow().
        for text, value in (('(-2)**3', 8), ('(-2)^3', 8), ('(-2)**2', 4), ('(-2)**-1', 0.5), ('(-8)**(1/3)', 2),
                            ('(-2)**3**2', 64), ('(-2)**2**3', 64), ('-2**3', -8), ('2**3', 8), ('(0-2)^3', 8),
                            ('pow(-2,3)', -8), ('pow(-2,2)', 4), ('pow(-2,3.0)', -8), ('pow(2,-1)', 0.5), ('pow(-2,-3)', -0.125)):
            with self.subTest(expression=text):
                self.assertAlmostEqual(evaluate(text), value)
        self.assertEqual(evaluate('(k-3)**3', {'k': 2.0}), 1)
        self.assertEqual(evaluate('pow(k-3,3)', {'k': 2.0}), -1)
        def short(expression, parameter=''):
            deck = subcircuit('xtop VDD VSS', f'Xr VDD VSS part {parameter}') + subcircuit('part p n k=4', f'Rb p n {{{expression}}}')
            return SHORT in {row[0] for row in self.violations(deck, manifest)}
        # Resistances (ohms) from ngspice with a 1 V source; the short threshold is below 1 ohm.
        for expression, ohms in (('8.5-(-2)**3', 0.5), ('8.5-(-2)^3', 0.5), ('8.5-2**3', 0.5), ('8.5-pow(-2,3)', 16.5),
                                 ('8.5+pow(-2,3)', 0.5), ('1.5-(k-3)**3', 0.5), ('1.5-(k-3)^3', 0.5),
                                 ('1.5+(k-3)**3', 2.5), ('1.5-pow(k-3,3)', 2.5), ('1.5-(3-k)**3', 0.5), ('1.5-(k-3)**2', 0.5)):
            with self.subTest(expression=expression):
                self.assertEqual(short(expression, 'k=2'), ohms < 1)
        # Domain errors are input errors, not a silent verdict.
        for expression in ('pow(-2,0.5)', 'pow(-2,2.5)', '0**-1', 'pow(0,-1)', '(-2)**1e400'):
            with self.subTest(expression=expression), self.assertRaises(power_erc.InputError):
                short(expression)

    def test_capacitor_excitation_paths_syntax_and_linear_well(self):
        manifest = {'domains': {'core': CORE, 'io': IO, 'aux': ANALOG}}
        nmos, pmos = 'Xcap NODE G NODE VSSIO nfet_core_x W=200n L=50n M=1', 'Xcap NODE G NODE VDD pfet_thkox_x W=1u L=180n M=1'
        oxide, bulk = {(VOLTAGE, 'xtop/Xcap', 'G', 'io')}, {(BULK, 'xtop/Xcap', 'B', 'io')}
        io, drv = 'Cio VDDIO G 1p', 'Xdrv D VSSIO VDDIO VDDIO pfet_thkox_x W=1u L=180n M=1'
        def found(*cards, device=nmos, domains=manifest):
            return self.violations(subcircuit('xtop VDD VSS VDDIO VSSIO VDDA VSSA', *cards, 'Cnode NODE VSS 1p', device), domains)
        # A forward diode, a driver or rail behind 100 ohm, and a plate behind 100 Mohm; a dummy with one diffusion drives nothing.
        diode = ('.model DFEED D(IS=1n)', 'Rtap TAP VSS 100meg', 'Cfeed TAP G 1p', 'Csh G VSS 10f')
        for device, hit in ((nmos, oxide), (pmos, bulk)):
            self.assertEqual((found('Ddrive VDDIO TAP DFEED', *diode, device=device), found('Ddrive TAP VDDIO DFEED', *diode, device=device),
                              found(drv, 'Rfeed D A 100', 'Cio A G 1p', device=device), found('Rfeed VDDIO A 100', 'Cio A G 1p', device=device),
                              found('Rfeed VDDIO A 100meg', 'Cio A G 1p', device=device)), (hit, set(), hit, hit, hit))
            self.assertLessEqual({row[:3] for row in hit}, {row[:3] for row in found(
                io, 'Rbias G VSS 100meg', 'Xdummy G VSS G VSS nfet_thkox_x W=1u L=180n M=1', device=device)})
        # The well meets the gate with its own supplies at nominal and every other supply at its maximum.
        pair, tight = (io, 'Ccore VDD G 1p'), {'domains': {**manifest['domains'], 'core': {**CORE, 'nominal_v': 1.1}}}
        for shunt, domains, expected in (('700f', manifest, bulk), ('500f', manifest, bulk), ('900f', manifest, set()), ('700f', tight, set())):
            self.assertEqual(found(*pair, f'Cs G VSS {shunt}', device=pmos, domains=domains), expected)
        self.assertEqual(found(io, 'Caux VDDA G 1p', 'Csh G VSS 950f', device=pmos), bulk)
        self.assertEqual(found(io, 'Caux VSS G 1p', 'Csh G VSS 950f', device=pmos), set())
        kick = ('Cio VDDIO A 1p', 'Dlim A VDD d', 'Rbleed A VSS 1meg', 'Rbias VDD MID 100k',
                'Ckick A MID 1p', 'C3 MID G 1p', 'Cm MID VSS 1p')
        precharge = ('Rbias VDDIO A 100k', 'Cpre A G 1p', 'Ckick B G 1p', 'Ccore VDD B 10p', 'Rbleed B VSS 1k', 'Csh G VSS 200f')
        for cards, plate in ((kick, 'MID'), (precharge, 'A')):
            for load, expected in (('', bulk), (f'Rhold {plate} VSS 100', set()), ('Cshunt G VSS 1p', set())):
                self.assertEqual(found(*cards, load, device=pmos), expected, (plate, load))
        isolated = ('Dz Z VDDIO d', 'Drev Z G d', 'Rz Z VSS 100')
        self.assertEqual(found('Caux VDDA A 1p', *kick[1:], *isolated, device=pmos), {(BULK, 'xtop/Xcap', 'B', 'aux')})
        # IO settles first, then the well and auxiliary rail rise together.
        rails = {**DOMAINS['domains'], 'aux': dict(IO, power='VDDA', ground='VSSA')}
        mixed = ('Rbias VDDIO A 100k', 'Cpre A G 1p', 'Ckick P G 1p', 'Ccore VDD P 10p',
                 'Caux VDDA P 10p', 'Rbleed P VSS 1k', 'Csh G VSS 1p')
        self.assertEqual(found(*mixed, device=pmos, domains={'domains': rails}), {(BULK, 'xtop/Xcap', 'B', 'aux,io')})
        # Two clamped rails together lift the gate. The higher rail is isolated by its diode.
        rails['high'] = dict(power='VDDH', ground='VSSH', nominal_v=2.5, max_v=2.5)
        joint = subcircuit('xtop VDD VSS VDDIO VSSIO VDDA VSSA VDDH VSSH', *kick[:-1], 'Cm MID VSS 600f', 'Csh G VSS 500f',
                           'Caux VDDA F 1p', 'Dlim2 F VDD d', 'Rbleed2 F VSS 1meg', 'Ckick2 F MID 1p',
                           'Dz Z VDDH d', *isolated[1:], 'Cnode NODE VSS 1p', pmos)
        self.assertEqual(self.violations(joint, {'domains': rails}), {(BULK, 'xtop/Xcap', 'B', 'aux,io')})
        # Exercise ramp peaks, series charging, DC bias and reverse-current release on both device types.
        bias = ('Csh G VSS 1p', 'Rbias G VDD 1k')
        clamp = ('Ca VDDIO A 1p', 'Dfeed A G d', 'Dground A VSS d')
        feeds = ('Rfeed VDDIO A 100', 'Dio A TAP d', 'Dcore VDD TAP d', 'Cio TAP G 1p', 'Rtap TAP VSS 100meg')
        for foreign, expected in ((1.05, bulk), (1.10, bulk), (0.95, set())):
            self.assertEqual(found(io, device=pmos, domains={'domains': {**manifest['domains'], 'io': {**IO, 'nominal_v': foreign, 'max_v': foreign}}}), expected)
        weak = ('Rweak VDDIO A 100meg', 'Cio A G 1p', 'Cs G VSS 100f')
        for device, hit in ((nmos.replace('VSSIO nfet', 'VSS nfet'), oxide), (pmos, bulk)):
            for cards in ((io, *bias), (io, 'Rhold G VSS 1.4k'), (io, 'Rhold G VSS 1.2k'), (io, *clamp, 'Cs G VSS 300f'),
                          ('Rfeed VDDIO A 2k', 'Cio A G 1p', 'Cs G VSS 400f'), (*feeds, 'Cs G VSS 100f'),
                          (io, 'Rbias G VDD 10k'), (io, 'Rbias G VDD 5k'), (io, '.model DFEED D(IS=1n)', 'Dfeed VDD G DFEED'),
                          ('Cio VDDIO A 1p', 'Rfeed A G 100', 'Cs G VSS 100f')):
                self.assertLessEqual({row[:3] for row in hit}, {row[:3] for row in found(*cards, device=device)}, cards)
            for cards in (bias, (io, 'Rhold G VSS 500'), (io, *clamp, 'Cs G VSS 1p'), (io, 'Cs G VSS 1p', 'Drev Z G d'),
                          (io, 'Cs G VSS 1p', 'Dlow VSS Z d', 'Drev Z G d'), ('Rfeed VDDIO A 2k', 'Cio A G 1p', 'Cs G VSS 1p'),
                          (io, 'Csh G TAP 1p', 'Rtap TAP VSS 100'), ('Cio VDDIO A 1p', 'Rfeed A G 100', 'Cs G VSS 1p'),
                          (*weak, 'Rhold A VSS 100'), (*weak, 'Rhold A 0 100'), (*weak, 'Rhold A VDD 100')):
                self.assertEqual({row for row in found(*cards, device=device) if row[0] == next(iter(hit))[0]}, set(), cards)
        # Declared global gnd is a held 0 V node like node 0; duplicate, stray and precharged capacitor fields are rejected.
        self.assertEqual((found('.global gnd', io, 'Csh G gnd 1p'), found(io, 'Csh G VSS 1p ic=0')), (set(), set()))
        for card in ('1p scale 4', '1p m 4', 'c=1p c=4p', '1p ic=0.5', '1p ic=-0.5', 'c=1p m', 'c=1p scale', '1p scale=1 m', '1p m=1 scale'):
            with self.subTest(card=card), self.assertRaises(power_erc.InputError):
                found(io, f'Cn G VSS {card}')

    def test_precharged_gate_peak_at_end_of_ramp(self):
        manifest = power_erc.parse_manifest(json.dumps(DOMAINS))
        deck = subcircuit('xtop VDD VSS VDDIO VSSIO', 'Rbias G VDD 1k', 'Cio VDDIO G 1p', 'Csh G VSS 1p', 'Mcap VSS G VSS VSS nfet_core')
        circuit = power_erc.flatten(deck, 'xtop', manifest)
        gate = circuit.mos[0].terminals[1].net
        self.assertAlmostEqual(float(power_erc.Connectivity(circuit, manifest).coupled[''][gate]), 1.808245, delta=0.001)

    def test_slow_series_feed_charges_the_gate_to_the_divider_voltage(self):
        # 800 fF reaches exactly 1 V. The 1e35 ohm feed barely moves in the first 20 ps.
        cases = (('20k', '400f', True), ('100k', '100f', True), ('1meg', '100f', True), ('100meg', '1f', True),
                 ('1e35', '100f', True), ('20k', '1p', False), ('100k', '1p', False), ('100k', '800f', False))
        for feed, shunt, stressed in cases:
            self.check_gate_stress(stressed, f'Rfeed VDDIO A {feed}', 'Cio A G 1p', f'Cs G VSS {shunt}')

    def test_series_capacitor_preserves_bias_before_io_rises(self):
        coupled = ('C1 VDDIO MID 300f', 'Cm MID VSS 1p', 'C3 MID G 1p')
        for bias in ('Rbias MID VDD 100k', 'Rbias MID VDD 1meg', 'Dbias VDD MID d'):
            self.check_gate_stress(True, bias, *coupled)
        self.check_gate_stress(False, 'Rbias MID VSS 100k', *coupled)

    def check_gate_stress(self, stressed, *cards):
        for device, rule, pin in (('VSS G VSS VSS nfet_core_x', VOLTAGE, 'G'), ('NODE G NODE VDD pfet_thkox_x', BULK, 'B')):
            with self.subTest(cards=cards, device=device):
                found = self.cap_violations(*cards, 'Cnode NODE VSS 1p', f'Xcap {device}')
                self.assertEqual(found, {(rule, 'xtop/Xcap', pin, 'io')} if stressed else set())
