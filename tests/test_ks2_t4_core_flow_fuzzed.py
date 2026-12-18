# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exercise report boundaries and the handoffs between core design flows."""
from hashlib import sha256
import json
import os
import shutil
import subprocess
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
from generators.digital.flow.validate import (cell_contracts, connectivity, installed_libraries,
                                              resize_defect, same_function)
from generators.digital.techlef.generate import generate as tech_lef
from generators.fill import FillEngine
from generators.fill.gds import MAX_SIDE_NM, validate_metal, validate_region
from generators.io.frame import Frame
from generators.klayout import lvs, manifest, netlist_ref, pdk
from models.corner.generate import render as corner_library
from models.passive.generate import render as passive_library, render_inductor
from tests.sampling_support import fast
from tests import boundary_fuzzer
from tools import mirrored_block_closure as block
from tools.strict_io import parse_strict_json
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


class LiveElectricalRepairTests(unittest.TestCase):
    """Real synthesis, placement, electrical repair and merge on an installed 6.0 kit."""
    TOOLS = ('python', 'yosys', 'openroad', 'klayout')

    @classmethod
    def setUpClass(cls):
        missing = [name for name in cls.TOOLS if not Path(manifest.executable(name)).is_file()]
        if missing:
            raise unittest.SkipTest('requires pinned ' + ', '.join(missing))
        from generators.digital import library
        from generators.digital.platform import generate
        from generators.digital.stdcells import install
        cls.work = Path(cls.enterClassContext(TemporaryDirectory()))
        cls.kit = cls.work / 'kit'
        views = library.read(pdk.install_timing(cls.kit, root=ROOT, selected=(6, 0)))
        pdk.install_inputs(cls.kit)
        install.install_euler(cls.kit, characterized=views.record['provenance']['euler3cell_cdl_sha256'],
                              selected=(6, 0))
        library.check_euler_areas(cls.kit)
        generate.install(cls.kit)
        # One buffer drives the resets of sixteen flops, too many loads for BUF_X1.
        rtl = cls.work / 'probe.v'
        rtl.write_text('module probe(input CLK, RST, input [15:0] d, output [15:0] q);\n'
                       'wire rn; BUF_X1 rstbuf (.A(RST),.Y(rn));\n' +
                       ''.join(f'DFFR_X1 ff{i} (.D(d[{i}]),.CLK(CLK),.RN(rn),.Q(q[{i}]));\n' for i in range(16)) +
                       'endmodule\n')
        sdc = cls.work / 'probe.sdc'
        sdc.write_text('create_clock -name CLK -period 2 [get_ports CLK]\n')
        cls.out = cls.work / 'route'
        flow.run('probe', [rtl], sdc, cls.out, cls.kit, int(os.environ.get('ZPDK45_JOBS') or 1), timeout=300)

    def test_repair_upsizes_the_reset_buffer_and_merge_accepts_it(self):
        def strict(name):
            path = self.out / name
            return parse_strict_json(path.read_bytes(), str(path))
        synthesized = strict('synth.json')['modules']['probe']['cells']
        self.assertEqual(synthesized['rstbuf']['type'], 'BUF_X1')
        masters = {}
        for line in (self.out / 'inventory.tsv').read_text().splitlines():
            if line.startswith('CELL\t'):
                _, name, master = line.split('\t')
                masters[name] = master
        self.assertEqual(masters['rstbuf'], 'BUF_X2')      # repair changed this very instance
        report = strict('physical.json')
        self.assertGreater(report['cells_by_type']['BUF_X2'], 0)
        self.assertEqual(report['cells_by_type'].get('BUF_X1', 0), 0)
        # The library definitions come first in the file; only the top-level row names the instance.
        cdl = (self.out / 'routed.cdl').read_text().splitlines()
        top = cdl.index(next(line for line in cdl if line.startswith('.subckt probe ')))
        rows = [line.split() for line in cdl[top:cdl.index('.ends probe', top)]
                if line.startswith('X' + b'rstbuf'.hex() + ' ')]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][-1], 'BUF_X2')
        import klayout.db as db
        layout = db.Layout()
        layout.read(str(self.out / 'merged.gds'))
        self.assertIsNotNone(layout.cell('BUF_X2'))

    def test_merge_refuses_a_non_equivalent_master(self):
        for master, reason in (('INV_X1', 'family'), ('NOSUCH', 'unknown master NOSUCH')):
            with self.subTest(master=master), TemporaryDirectory() as directory:
                out = Path(directory) / 'route'
                shutil.copytree(self.out, out)
                text = (out / 'inventory.tsv').read_text().replace('CELL\trstbuf\tBUF_X2', f'CELL\trstbuf\t{master}')
                self.assertIn(master, text)
                (out / 'inventory.tsv').write_text(text)
                job = Path(directory) / 'merge.json'
                job.write_text(json.dumps(dict(pdk=str(self.kit), out=str(out), top='probe')))
                helper = ROOT / 'generators/digital/flow/physical.py'
                run = subprocess.run([manifest.executable('python'), '-B', str(helper), str(job)],
                                     capture_output=True, text=True, cwd=ROOT)
                self.assertNotEqual(run.returncode, 0)
                self.assertRegex(run.stderr, f'rstbuf expected master BUF_X1, observed {master}.*{reason}')


class ElectricalRepairResizeTests(unittest.TestCase):
    """A repaired buffer may become a drive-strength variant, nothing else."""
    FLOPS = 16

    @classmethod
    def setUpClass(cls):
        cls.contracts = cell_contracts(ROOT / 'liberty')

    def design(self):
        # One synthesized reset buffer drives the reset pin of sixteen flops.
        bit = {'CLK': 2, 'RST': 3, 'RN': 4}
        cells = {'rstbuf': {'type': 'BUF_X1', 'connections': {'A': [3], 'Y': [4]},
                            'port_directions': {'A': 'input', 'Y': 'output'}}}
        ports = {'CLK': {'direction': 'input', 'bits': [2]}, 'RST': {'direction': 'input', 'bits': [3]}}
        masters = {'rstbuf': 'BUF_X1'}
        pins = {'rstbuf': {'A': 'RST', 'Y': 'RN', 'VDD': 'VDD', 'VSS': 'VSS'}}
        for i in range(self.FLOPS):
            d, q = 10 + i, 40 + i
            cells[f'ff{i}'] = {'type': 'DFFR_X1', 'connections': {
                'D': [d], 'CLK': [2], 'RN': [4], 'Q': [q]},
                'port_directions': {'D': 'input', 'CLK': 'input', 'RN': 'input', 'Q': 'output'}}
            ports[f'd{i}'], ports[f'q{i}'] = ({'direction': 'input', 'bits': [d]},
                                              {'direction': 'output', 'bits': [q]})
            masters[f'ff{i}'] = 'DFFR_X1'
            pins[f'ff{i}'] = {'D': f'd{i}', 'CLK': 'clk_leaf', 'RN': 'RN', 'Q': f'q{i}',
                              'VDD': 'VDD', 'VSS': 'VSS'}
        masters['clkbuf'] = 'CLKBUF_X2'
        pins['clkbuf'] = {'A': 'CLK', 'Y': 'clk_leaf', 'VDD': 'VDD', 'VSS': 'VSS'}
        for i in range(self.FLOPS + 2):
            masters[f'tap{i}'], pins[f'tap{i}'] = 'TAPCELL_X1', {'VDD': 'VDD', 'VSS': 'VSS'}
        layout = [(name, 'M2', (0, 0, 1, 1)) for name in (*ports, 'VDD', 'VSS')]
        return {'modules': {'top': {'cells': cells, 'ports': ports}}}, masters, pins, layout

    def check(self, masters, pins, layout, synth, **options):
        return connectivity(synth, 'top', masters, pins, layout, 'TAPCELL_X1',
                            contracts=self.contracts, **options)

    def test_unchanged_design_is_accepted(self):
        synth, masters, pins, layout = self.design()
        self.assertEqual(self.check(masters, pins, layout, synth), dict(clock_buffers=1, taps=18))

    def test_equivalent_drive_strength_resize_is_accepted(self):
        for master in ('BUF_X2', 'BUF_X4', 'BUF_X8'):
            with self.subTest(master=master):
                synth, masters, pins, layout = self.design()
                masters['rstbuf'] = master
                self.assertEqual(self.check(masters, pins, layout, synth),
                                 dict(clock_buffers=1, taps=18))

    def test_resize_needs_the_library_contract(self):
        synth, masters, pins, layout = self.design()
        masters['rstbuf'] = 'BUF_X2'
        with self.assertRaisesRegex(ValueError, 'rstbuf expected master BUF_X1, observed BUF_X2'):
            connectivity(synth, 'top', masters, pins, layout, 'TAPCELL_X1')

    def test_non_equivalent_master_changes_are_refused(self):
        for master, reason in (('INV_X1', 'family'), ('CLKBUF_X1', 'family'), ('AND2_X1', 'family'),
                               ('BUF_X16', 'unknown master BUF_X16'), ('NOSUCH', 'unknown master NOSUCH'),
                               ('DFFR_X1', 'family')):
            with self.subTest(master=master):
                synth, masters, pins, layout = self.design()
                masters['rstbuf'] = master
                with self.assertRaisesRegex(ValueError, f'rstbuf expected master BUF_X1, observed {master}.*{reason}'):
                    self.check(masters, pins, layout, synth)

    def test_sequential_cells_are_never_resized(self):
        synth, masters, pins, layout = self.design()
        masters['ff0'] = 'DFFR_X2'
        with self.assertRaisesRegex(ValueError, 'ff0 expected master DFFR_X1, observed DFFR_X2.*only combinational'):
            self.check(masters, pins, layout, synth)

    def test_function_and_pin_set_must_match(self):
        contracts = {name: {key: dict(value) if isinstance(value, dict) else value
                            for key, value in contract.items()} for name, contract in self.contracts.items()}
        contracts['BUF_X2']['functions']['Y'] = '(!A)'
        contracts['BUF_X4']['pins']['B'] = 'input'
        for master, reason in (('BUF_X2', 'Boolean function differs'), ('BUF_X4', 'pin set or pin directions differ')):
            with self.subTest(master=master):
                synth, masters, pins, layout = self.design()
                masters['rstbuf'] = master
                with self.assertRaisesRegex(ValueError, reason):
                    connectivity(synth, 'top', masters, pins, layout, 'TAPCELL_X1', contracts=contracts)

    def test_physical_pin_set_must_match_the_library(self):
        synth, masters, pins, layout = self.design()
        masters['rstbuf'] = 'BUF_X2'
        pins['rstbuf']['B'] = 'RST'
        with self.assertRaisesRegex(ValueError, 'rstbuf expected master BUF_X1, observed BUF_X2.*physical pins'):
            self.check(masters, pins, layout, synth)

    def test_dropped_or_added_instances_are_refused(self):
        synth, masters, pins, layout = self.design()
        del masters['ff3'], pins['ff3']
        with self.assertRaisesRegex(ValueError, r'Synthesis instances changed: missing ff3 \(expected master DFFR_X1\)'):
            self.check(masters, pins, layout, synth)
        synth, masters, pins, layout = self.design()
        masters['extra'], pins['extra'] = 'INV_X1', {'A': 'RST', 'Y': 'stray', 'VDD': 'VDD', 'VSS': 'VSS'}
        masters['tap18'], pins['tap18'] = 'TAPCELL_X1', {'VDD': 'VDD', 'VSS': 'VSS'}   # taps stay balanced
        with self.assertRaisesRegex(ValueError, r'Unexpected physical cells: extra \(observed master INV_X1\)'):
            self.check(masters, pins, layout, synth)
        synth, masters, pins, layout = self.design()
        masters['tap18'], pins['tap18'] = 'TAPCELL_X1', {'VDD': 'VDD', 'VSS': 'VSS'}
        with self.assertRaisesRegex(ValueError, 'Unexpected physical cells or missing taps'):
            self.check(masters, pins, layout, synth)

    def test_resized_synthesis_pins_must_match_the_library(self):
        # The synthesized interface fixes what may drive the reset: a pin missing from it
        # cannot be replaced by whatever the physical flow connected there.
        def missing_a(cell, pins):
            del cell['connections']['A'], cell['port_directions']['A']
            pins['rstbuf']['A'] = 'd0'

        def extra_b(cell, pins):
            cell['connections']['B'], cell['port_directions']['B'] = [10], 'input'

        def flipped(cell, pins):
            cell['port_directions']['A'] = 'output'

        def undeclared_direction(cell, pins):
            del cell['port_directions']['A']

        def no_directions(cell, pins):
            del cell['port_directions']

        def missing_output(cell, pins):
            del cell['connections']['Y'], cell['port_directions']['Y']

        for change in (missing_a, extra_b, flipped, undeclared_direction, no_directions, missing_output):
            with self.subTest(change=change.__name__):
                synth, masters, pins, layout = self.design()
                masters['rstbuf'] = 'BUF_X2'
                change(synth['modules']['top']['cells']['rstbuf'], pins)
                with self.assertRaisesRegex(
                        ValueError, 'rstbuf expected master BUF_X1, observed BUF_X2.*synthesized pin'):
                    self.check(masters, pins, layout, synth)

    def test_supply_pins_are_required_on_a_resized_cell(self):
        for missing in (('VDD',), ('VSS',), ('VDD', 'VSS')):
            with self.subTest(missing=missing):
                synth, masters, pins, layout = self.design()
                masters['rstbuf'] = 'BUF_X2'
                for pin in missing:
                    del pins['rstbuf'][pin]
                with self.assertRaisesRegex(
                        ValueError, 'rstbuf expected master BUF_X1, observed BUF_X2.*missing ' + ', '.join(missing)):
                    self.check(masters, pins, layout, synth)

    def test_supply_contract_of_the_two_masters_must_match(self):
        contracts = {name: dict(contract) for name, contract in self.contracts.items()}
        contracts['BUF_X2'] = dict(contracts['BUF_X2'], supplies={'VDD': 'primary_power'})
        contracts['BUF_X4'] = dict(contracts['BUF_X4'], supplies={})
        for master in ('BUF_X2', 'BUF_X4'):
            with self.subTest(master=master):
                synth, masters, pins, layout = self.design()
                masters['rstbuf'] = master
                with self.assertRaisesRegex(ValueError, 'rstbuf expected master BUF_X1, observed '
                                            + master + r'.*supply pin'):
                    connectivity(synth, 'top', masters, pins, layout, 'TAPCELL_X1', contracts=contracts)
        self.assertEqual(self.contracts['BUF_X2']['supplies'],
                         {'VDD': 'primary_power', 'VSS': 'primary_ground'})

    def test_boolean_functions_are_compared_semantically(self):
        pins = {'A', 'B', 'C'}
        for first, second in (('(A)', 'A'), ('((A))', 'A'), ('A & B', '(B)*(A)'), ('A B', 'A&B'),
                              ('!(A & B)', '!A | !B'), ("(A & B)'", '!A + !B'), ('A ^ B', '(!A & B) | (A & !B)'),
                              ('A | B & C', '(A | (B & C))'), ('!!A', 'A'), ('1', '(1)')):
            with self.subTest(first=first, second=second):
                self.assertTrue(same_function(first, second, pins))
                self.assertTrue(same_function(second, first, pins))
        for first, second in (('A', '!A'), ('(A)', '(!A)'), ('A & B', 'A | B'), ('!(A & B)', '!A & !B'),
                              ('A | B & C', '(A | B) & C'), ('A', 'B'), ('A', 'Z'), ('1', '0'),
                              ('A ^ B', 'A | B')):
            with self.subTest(first=first, second=second):
                self.assertFalse(same_function(first, second, pins))
        for broken in ('(A', 'A &', 'A )', '& A', 'A $ B'):
            with self.subTest(broken=broken), self.assertRaises(ValueError):
                same_function(broken, 'A', pins)

    def test_euler_clock_buffer_drive_strengths_are_equivalent(self):
        # The shipped Euler Liberty writes `(A)` for CLKBUF_X1 and CLKBUF_X2 and `A` for CLKBUF_X4.
        contracts = cell_contracts(ROOT / 'liberty/v50')
        self.assertEqual({contracts[m]['functions']['Y'] for m in ('CLKBUF_X1', 'CLKBUF_X2')}, {'(A)'})
        self.assertEqual(contracts['CLKBUF_X4']['functions']['Y'], 'A')
        for old, new in (('CLKBUF_X1', 'CLKBUF_X2'), ('CLKBUF_X1', 'CLKBUF_X4'), ('CLKBUF_X2', 'CLKBUF_X4'),
                         ('CLKBUF_X4', 'CLKBUF_X1'), ('CLKBUF_X4', 'CLKBUF_X2'), ('CLKBUF_X2', 'CLKBUF_X1')):
            with self.subTest(old=old, new=new):
                synth, masters, pins, layout = self.design()
                synth['modules']['top']['cells']['rstbuf']['type'] = old
                masters['rstbuf'] = new
                self.assertEqual(connectivity(synth, 'top', masters, pins, layout, 'TAPCELL_X1',
                                              contracts=contracts), dict(clock_buffers=1, taps=18))
        # An inverted function in the same family, and cross-family changes, stay refused.
        inverted = {name: dict(value) for name, value in contracts.items()}
        inverted['CLKBUF_X4']['functions'] = {'Y': '(!A)'}
        for old, new, table, reason in (('CLKBUF_X1', 'CLKBUF_X4', inverted, 'Boolean function differs'),
                                        ('CLKBUF_X4', 'CLKBUF_X2', inverted, 'Boolean function differs'),
                                        ('BUF_X1', 'INV_X1', contracts, 'family'),
                                        ('AND2_X1', 'OR2_X1', contracts, 'family')):
            with self.subTest(old=old, new=new):
                self.assertIn(reason, resize_defect(table, old, new, {'A', 'Y', 'VDD', 'VSS'}) or '')

    def test_euler_resize_pairs_follow_the_library_functions(self):
        # Every ordered pair of cells in one `_X<n>` family that the Euler library gives the same
        # contract is accepted; the accepted set is the library's own, with no hand-kept list.
        contracts = cell_contracts(ROOT / 'liberty/v50')
        accepted = set()
        for old in contracts:
            for new in contracts:
                if old != new and resize_defect(contracts, old, new, set(contracts[new]['pins']) | set(
                        contracts[new]['supplies']), {pin: d for pin, d in contracts[old]['pins'].items()}) is None:
                    accepted.add((old, new))
        for family in (('BUF_X1', 'BUF_X2', 'BUF_X4', 'BUF_X8'), ('INV_X1', 'INV_X2', 'INV_X4'),
                       ('CLKBUF_X1', 'CLKBUF_X2', 'CLKBUF_X4')):
            for old in family:
                for new in family:
                    self.assertEqual((old, new) in accepted, old != new, (old, new))
        self.assertTrue(all(old.rsplit('_X', 1)[0] == new.rsplit('_X', 1)[0] for old, new in accepted))

    def test_unexpected_repair_cells_name_instance_and_master(self):
        def extra_cell():
            synth, masters, pins, layout = self.design()
            masters['extra'], pins['extra'] = 'INV_X1', {'A': 'RST', 'Y': 'stray', 'VDD': 'VDD', 'VSS': 'VSS'}
            masters['tap18'], pins['tap18'] = 'TAPCELL_X1', {'VDD': 'VDD', 'VSS': 'VSS'}   # taps stay balanced
            return synth, masters, pins, layout
        for option in ('design_buffers', 'clock_repair'):
            with self.subTest(reported_in=option):
                synth, masters, pins, layout = extra_cell()
                with self.assertRaisesRegex(
                        ValueError, r'Unexpected wire repair cells: extra \(observed master INV_X1\)'):
                    self.check(masters, pins, layout, synth, **{option: ['extra']})
        synth, masters, pins, layout = extra_cell()
        with self.assertRaisesRegex(ValueError, r'Unexpected physical cells: extra \(observed master INV_X1\)'):
            self.check(masters, pins, layout, synth)

    def test_installed_liberty_selection(self):
        # Kits 5.0 to 6.0 install the Euler v2 files under their release-record names, with
        # the legacy min/max views beside them; both profiles must supply the contract.
        legacy = cell_contracts(ROOT / 'liberty')
        with TemporaryDirectory() as directory:
            for selected, name in (((6, 0), 'zpdk45_v50_tt_1p00V_27C.lib'), ((4, 0), 'zpdk45_std__tt_1p00V_27C__max.lib')):
                kit = Path(directory) / f'kit{selected[0]}'
                folder = pdk.install_timing(kit, root=ROOT, selected=selected)
                with self.subTest(release=selected):
                    libraries = installed_libraries(kit)
                    self.assertEqual(libraries.path('tt'), folder / name)
                    contracts = cell_contracts(libraries)
                    self.assertEqual(cell_contracts(folder), contracts)
                    for family, drives in (('BUF', (2, 4, 8)), ('INV', (2, 4))):
                        for drive in drives:
                            self.assertIsNone(resize_defect(
                                contracts, f'{family}_X1', f'{family}_X{drive}', {'A', 'Y', 'VDD', 'VSS'},
                                dict(A='input', Y='output')))
                    self.assertEqual(contracts['BUF_X1']['functions'], legacy['BUF_X1']['functions'])
                    for old, new in (('BUF_X1', 'INV_X1'), ('AND2_X1', 'OR2_X1')):
                        self.assertIn('family', resize_defect(contracts, old, new, set()) or '')
                    synth, masters, pins, layout = self.design()
                    masters['rstbuf'] = 'BUF_X2'
                    self.assertEqual(connectivity(synth, 'top', masters, pins, layout, 'TAPCELL_X1',
                                                  contracts=contracts), dict(clock_buffers=1, taps=18))

    def test_empty_or_missing_liberty_contract_is_refused(self):
        with TemporaryDirectory() as directory:
            empty = Path(directory) / 'empty'
            empty.mkdir()
            with self.assertRaises(ValueError):
                cell_contracts(empty)
            folder = Path(directory) / 'v50'
            shutil.copytree(ROOT / 'liberty/v50', folder)
            (folder / 'zpdk45_v50_tt_1p00V_27C.lib').write_text('library (empty) {\n}\n')
            with self.assertRaisesRegex(ValueError, 'declares no cells'):
                cell_contracts(folder)
        self.assertEqual(resize_defect({}, 'BUF_X1', 'BUF_X2', set()), 'no library function contract')

    def test_resized_buffer_still_needs_matching_connectivity(self):
        synth, masters, pins, layout = self.design()
        masters['rstbuf'] = 'BUF_X2'
        pins['ff0']['RN'] = 'RST'
        with self.assertRaises(ValueError):
            self.check(masters, pins, layout, synth)

    def test_installed_liberty_declares_the_drive_strength_families(self):
        contracts = self.contracts
        for family in (('BUF_X1', 'BUF_X2', 'BUF_X4', 'BUF_X8'), ('INV_X1', 'INV_X2', 'INV_X4')):
            for master in family:
                self.assertEqual(contracts[master]['functions'], contracts[family[0]]['functions'])
                self.assertEqual(contracts[master]['pins'], contracts[family[0]]['pins'])
        self.assertNotEqual(contracts['BUF_X1']['functions'], contracts['INV_X1']['functions'])
