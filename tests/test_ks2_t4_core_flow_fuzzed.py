# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exercise report boundaries and the handoffs between core design flows."""
from hashlib import sha256
import json
from math import inf, nan, nextafter
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from checks.contract_core import ContractResult
from checks.digital.dft import fault_check
from checks.digital.paths.clock_wires import synchronous_setup
from checks.digital.paths.physical import read_spef
from checks.digital.scan_insertion import qualify as scan
from checks.drc.verify import verify as verify_markers
from checks.models import qualification_matrix as qualification
from checks.techlef.oracle import check_lef
from checks.top.pin_tests import expected_pad_centre
from examples.analog.sim import netlist
from generators.digital.flow import run as flow, scripts
from generators.digital.techlef.generate import generate as tech_lef
from generators.fill import FillEngine
from generators.fill.gds import MAX_SIDE_NM, validate_metal, validate_region
from generators.io.frame import Frame
from generators.klayout import lvs, manifest, netlist_ref, pdk
from models.corner.generate import render as corner_library
from models.passive.generate import render as passive_library, render_inductor
from tests.sampling_support import fast
from tools import boundary_fuzzer, mirrored_block_closure as block
from tools._receipt_io import RECEIPT, canonical, stage_output, write_private_file

ROOT = Path(__file__).resolve().parents[1]


def block_fixture(root):
    package = root / 'block'
    package.mkdir(mode=0o700)
    output = root / 'out' / 'views'
    output.parent.mkdir(mode=0o700)
    # The receipt reader treats views as opaque bytes and binds each by name and hash.
    views = {'block.cdl': b'.subckt tiny A Y\n.ends tiny\n', 'block.gds': b'stream bytes'}
    for name, raw in views.items():
        write_private_file(package / name, raw)
    record = dict(schema=1, baseline=block.BASE_COMMIT, rail_profile=block.PROFILE,
                  artifacts=block.artifact_hashes(views), geometry={'rows': 4},
                  kit={}, erc={}, invariance={}, drc=None, lvs=None, controls=None)
    write_private_file(package / RECEIPT, block.receipt_raw(record))
    return boundary_fuzzer.BoundaryFixture(package / RECEIPT, output)


def export_views(fixture):
    try:
        _, views = block.read_publication(fixture.input.parent, allow_partial=True)
        with stage_output(fixture.output) as stage:
            for name, raw in views.items():
                write_private_file(stage / name, raw)
    except (ValueError, block.Regression, FileExistsError) as error:
        return ContractResult(1, 'refused', (str(error),), {})
    return 0


def reseal(record, encode=canonical):
    payload = {key: value for key, value in record.items() if key != 'receipt_sha256'}
    record['receipt_sha256'] = sha256(encode(payload)).hexdigest()


class CoreFlowTests(unittest.TestCase):
    def test_verilog_include_receipts(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        top, cfg, leaf, b = (root / name for name in ('rtl/top.v', 'cfg.vh', 'rtl/sub/leaf.vh', 'rtl/b.vh'))
        runner = flow.Runner(leaf.parent/'out', [top], 1)
        top.write_bytes(b'// \xff\r/*\r\n`define MSG(name) `"value `\\`"name`\\`" here`"\nmodule top(input a, b, output y);\n'
                        b'wire \\x/* ;\n`include "sub/cfg.vh"\n`include "b.vh"\nassign y = `USE_AND ? a & b : a | b;\nendmodule\n')
        cfg.write_text('`define COMMENT_TEXT "/*"\n// `include "missing.vh"\n`include "leaf.vh"\n')
        leaf.with_name('cfg.vh').symlink_to(cfg)
        b.write_text('/*\n`include "missing.vh"\n*/\n`include "sub/leaf.vh"\n')
        for name, error in (('missing.vh', 'Missing'), ('cfg.vh', 'Cyclic')):
            leaf.write_text(f'`include "{name}"\n')
            with self.assertRaisesRegex(ValueError, f'{error} Verilog include'):
                flow.verilog_includes([top])
        liberty = ROOT/'liberty/zpdk45_std__tt_1p00V_27C__max.lib'
        command = [manifest.executable('yosys'), '-p', scripts.synthesis('top', [top], liberty).replace('\n', '; ')]
        for use_and, cell in ((1, 'AND2_X1'), (0, 'OR2_X1')):
            leaf.write_text(f'`define USE_AND {use_and}\n')
            with self.assertRaisesRegex(ValueError, 'Inputs must be outside the output directory'):
                flow.run('top', [top], root/'sdc', leaf.parent, root/'pdk', 1)
            if fast() and not Path(command[0]).is_file():
                self.skipTest('requires pinned yosys')
            runner.stage('synthesis', command, [liberty], ['synth.v'])
            row = json.loads((runner.out/'flow.json').read_text())['stages'][-1]
            self.assertEqual(row['inputs'], {str(p): sha256(p.read_bytes()).hexdigest() for p in (top, liberty, cfg, leaf, b)})
            netlist = (runner.out/'synth.v').read_bytes()
            self.assertEqual(row['outputs']['synth.v'], sha256(netlist).hexdigest())
            self.assertIn(f'{cell} '.encode(), netlist)
        self.assertNotEqual(*(row['outputs']['synth.v'] for row in runner.receipt['stages']))
        (runner.out/'leaf.vh').write_text('`define USE_AND 1\n')
        with self.assertRaisesRegex(ValueError, 'is shadowed'):
            runner.stage('synthesis', command, [liberty], ['synth.v'])

    def test_block_receipt_boundaries(self):
        spec = boundary_fuzzer.ContractSpec(
            build=block_fixture, verify=export_views, directory_output=True,
            integer_field=('schema',), required_field=('geometry',),
            digest_field=('receipt_sha256',), refresh=reseal, refresh_numeric=reseal,
            refusals={
                'duplicate_json_key': "duplicate JSON key 'schema'",
                'json_nan_constant': "non-finite JSON number 'NaN'",
                'json_infinity_constant': "non-finite JSON number 'Infinity'",
                'json_float_overflow_1e999': "non-finite JSON number '1e999'",
                'bool_for_int_field': 'non-integer measurement or boolean',
                'missing_required_field': 'Invalid receipt fields',
                'unexpected_extra_field': 'Invalid receipt fields',
                'stale_sha256_digest': 'Receipt SHA-256 mismatch',
                'symlink_input_leaf': r'Symlink: receipt\.json',
                'symlink_input_parent': r'Symlink in artifact path: .*/block$',
                'dangling_symlink_output': r'Symlink in artifact path: .*/views$',
                'existing_output_clobber': 'Output already exists',
                'world_writable_parent_0777': 'Unsafe receipt parent owner or mode',
                'non_canonical_receipt_bytes': 'noncanonical block receipt',
            })
        self.assertEqual(boundary_fuzzer.run(spec), len(boundary_fuzzer.FAULTS))

    def test_block_receipt_binds_each_view(self):
        with TemporaryDirectory() as directory:
            fixture = block_fixture(Path(directory))
            self.assertEqual(export_views(fixture), 0)
            for name in ('block.cdl', 'block.gds'):
                with self.subTest(view=name):
                    source = fixture.input.parent / name
                    original = source.read_bytes()
                    self.assertEqual((fixture.output / name).read_bytes(), original)
                    source.write_bytes(original + b'!')
                    with self.assertRaisesRegex(block.Regression, 'GDS or CDL digest differs'):
                        block.read_publication(source.parent, allow_partial=True)
                    source.write_bytes(original)

    def test_technology_lef(self):
        lef = tech_lef()
        self.assertEqual(check_lef(lef)['fixed_vias'], 12)
        for tag, broken in (('missing', lef.removesuffix('END LIBRARY\n')),
                            ('repeated', lef + 'END LIBRARY\n')):
            with self.subTest(tag=tag), self.assertRaisesRegex(AssertionError, tag + ' END LIBRARY'):
                check_lef(broken)

    def test_drc_markers_belong_to_their_tile(self):
        rule = 'METAL1.1'
        tiles = [dict(rule=rule, case_id=name, expected=[rule], bbox_um=[x, 0, x + 10, 10])
                 for name, x in (('left', 0), ('right', 20))]
        left = dict(rule=rule, values=['box: (4,4;6,6)'])
        right = dict(rule=rule, values=['box: (24,4;26,6)'])
        self.assertEqual(verify_markers([right, left], tiles), {'left': [rule], 'right': [rule]})
        for markers in ([left], [right], [left, left]):
            with self.subTest(markers=markers), self.assertRaisesRegex(AssertionError, 'case_mismatches'):
                verify_markers(markers, tiles)

    def test_fill_geometry_boundaries(self):
        engine = FillEngine()
        validate_region(engine, [0, 0, MAX_SIDE_NM, MAX_SIDE_NM])
        validate_metal(engine, [0, 0, 100, 100])
        for check, rect, error in (
                (validate_region, [0, 0, MAX_SIDE_NM + 2.5, 100], 'EXTENT'),
                (validate_region, [0, 0, 100, MAX_SIDE_NM + 2.5], 'EXTENT'),
                (validate_metal, [1, 0, 1, 100], 'ZERO_AREA'),
                (validate_metal, [1, 0, 101, 100], 'OFF_GRID')):
            with self.subTest(rect=rect), self.assertRaisesRegex(ValueError, f'^{error}$'):
                check(engine, rect)

    def test_lvs_requires_the_installed_inputs(self):
        with TemporaryDirectory() as directory:
            kit = Path(directory) / 'kit'
            pdk.install_inputs(kit)
            self.assertEqual(lvs.fingerprint(lvs.load_tech(kit / 'tech')), lvs.fingerprint(lvs.load_tech()))
            for name in ('devices/res_poly.json', 'tech/hvt.json'):
                with self.subTest(name=name):
                    path = kit / name
                    saved = path.read_bytes()
                    path.unlink()
                    with self.assertRaises(FileNotFoundError) as caught:
                        lvs.load_tech(kit / 'tech')
                    self.assertEqual(Path(caught.exception.filename), path)
                    path.write_bytes(saved)

    def test_shipped_model_libraries(self):
        for name, render in (('corner', corner_library), ('passive', passive_library),
                             ('inductor', render_inductor)):
            with self.subTest(name=name):
                self.assertEqual(render(ROOT), (ROOT / 'models/lib' / f'zpdk45_{name}.lib').read_text())

    def test_mos_qualification_boundaries(self):
        matrix = qualification.load_matrix()
        for polarity in ('n', 'p'):
            for family, corner, temp, supply in (
                    ('core', 'ss', -40, 1.1), ('core', 'ff', 125, 1.1),
                    ('hvt', 'tt', 27, 1.0), ('thkox', 'tt', 25, 1.8), ('thkox', 'tt', 27, 1.8)):
                device = f'{polarity}fet_{family}'
                point = dict(corner=corner, temperature_c=temp, vdd_v=supply)
                with self.subTest(device=device, point=point):
                    qualification.require_qualified(device, matrix=matrix, **point)
                    for excess in (nextafter(supply, inf), 0, True):
                        with self.subTest(supply=excess), self.assertRaisesRegex(
                                qualification.QualificationError, 'supply'):
                            qualification.require_qualified(device, matrix=matrix, **dict(point, vdd_v=excess))

    def test_nominal_only_rejects_unqualified_points(self):
        matrix = qualification.load_matrix()
        for device, temp, supply, reason in (
                ('nfet_hvt', 27, 1.1, 'supply'),
                ('pfet_hvt', 27, 0.01, 'supply'),
                ('nfet_thkox', 26.0, 1.8, 'temperature'),
                ('pfet_thkox', 25, 0.01, 'supply'),
                ('pfet_thkox', 25.5, 1.8, 'temperature'),
                ('pfet_thkox', True, 1.8, 'temperature'),
                ('pfet_thkox', nan, 1.8, 'temperature'),
                ('pfet_thkox', inf, 1.8, 'temperature')):
            with self.subTest(device=device, temp=temp, supply=supply), self.assertRaisesRegex(
                    qualification.QualificationError, reason):
                qualification.require_qualified(device, corner='tt', temperature_c=temp, vdd_v=supply, matrix=matrix)

    def test_analog_netlist_round_trip(self):
        for name in ('inv', 'mirror', 'ota5t', 'comparator'):
            with self.subTest(name=name):
                design = netlist.load(name)
                spice = netlist.render(design)
                self.assertIn('.subckt ' + ' '.join([name.upper(), *design['pins']]), spice.splitlines())
                parsed, ignored = netlist_ref.parse(spice, name.upper())
                self.assertFalse(ignored)
                fields = ('name', 'device', 'terminals', 'parameters')
                self.assertEqual(parsed['devices'],
                                 [{key: part[key] for key in fields} for part in design['devices']])
                self.assertEqual({net for net, in parsed['expected_nets']}, set(design['nets']))
                design['pins'].append(design['pins'][0])
                with self.assertRaisesRegex(ValueError, 'DUPLICATE_PORT'):
                    netlist.render(design)

    def test_spef_units_and_pin_capacitance(self):
        template = ('*SPEF "ieee 1481-1999"\n*DESIGN_FLOW {policy}\n*DELIMITER :\n'
                    '*C_UNIT 1 {unit}\n*R_UNIT 1 OHM\n*PORTS\nq O\n*D_NET q 2\n'
                    '*CONN\n*P q O\n*CAP\n1 q 2\n*END\n')
        for unit, ff in (('FF', 2.), ('PF', 2000.)):
            with self.subTest(unit=unit):
                text = template.format(policy='"PIN_CAP NONE"', unit=unit)
                self.assertEqual(read_spef(text).wires['q'].capacitors, {'q': ff})
        for policy in ('"NAME_SCOPE LOCAL"', '"PIN_CAP INPUT_OUTPUT"', '"PIN_CAP NONE" "PIN_CAP NONE"'):
            with self.subTest(policy=policy), self.assertRaisesRegex(ValueError, 'PIN_CAP'):
                read_spef(template.format(policy=policy, unit='FF'))

    def test_setup_slack_is_read_from_the_setup_block(self):
        template = ('SYNCHRONOUS_SETUP\n{rows}END_SYNCHRONOUS_SETUP\n'
                    'WIRE_PATH overall\n -0.010 slack (VIOLATED)\n')
        for row, ps in (('0.031 slack (MET)', 31), ('-0.007 slack (VIOLATED)', -7)):
            with self.subTest(row=row):
                self.assertEqual(synchronous_setup(template.format(rows=row + '\n')), ps)
        for rows in ('', '1e999 slack (MET)\n', '1 slack (MET)\n2 slack (MET)\n'):
            with self.subTest(rows=rows), self.assertRaisesRegex(ValueError, 'one finite synchronous setup slack'):
                synchronous_setup(template.format(rows=rows))

    def test_scan_fault_reaches_serial_output(self):
        order = [3, 1, 0, 2]
        stimuli = scan.vectors('0010', 1)
        for fault, stream in ((None, '0110'), (fault_check.Fault('Q', 1, 0), '0100')):
            with self.subTest(fault=fault):
                trace = fault_check.reference(order, stimuli, fault)
                self.assertEqual(scan.unload(trace), stream)

    def test_pad_centres_on_a_rectangular_die(self):
        frame = Frame()
        left, bottom, right, top = frame.plate_box
        centre = ((left + right) // 2, (bottom + top) // 2)
        for side, expected in (('north', (180000, 434000)), ('south', (420000, 46000)),
                               ('west', (46000, 180000)), ('east', (554000, 300000))):
            with self.subTest(side=side):
                self.assertEqual(expected_pad_centre((600000, 480000), side, 0, frame.pitch, centre), expected)
