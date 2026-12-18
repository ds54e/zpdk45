# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
from contextlib import redirect_stderr, redirect_stdout
import gzip, hashlib, io, json, re, shutil, stat, subprocess, sys, tempfile, unittest.mock
from pathlib import Path
from checks.digital import view_audit_card as card
from generators.digital import view_audit as audit
from generators.digital.stdcells import gds, generate, lef, verilog
from tools.strict_io import canonical_json

ROOT = Path(__file__).resolve().parents[1]
SHIPPED = ROOT / 'liberty/zpdk45_std__tt_1p00V_27C__max.lib'
CLI = 'from checks.digital.view_audit_card import main; raise SystemExit(main())'  # as the task file gives it
NAMES = 'ef01f2604af5f7e9e240f0807ad35cf767a6bfd34ef693a5fe4d1e5b9274b05c'  # "D01:slug ..." of the calibration receipts
MINI = ('library (l) {{ {} capacitive_load_unit (1, ff); lu_table_template (t) {{ variable_1 : input_net_transition; '
        'variable_2 : total_output_net_capacitance; }} cell (c) {{ pin (Y) {{ timing () {{ cell_rise (t) {{ '
        'index_1 ("{}"); index_2 ("1"); values ("{}"); }} }} }} }} }}')


class _ViewAuditCardMixin:  # not a TestCase: discovery never runs it directly
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.inputs, self.out = self.root / 'in', self.root / 'out/receipt.json'
        self.inputs.mkdir()

    def run_card(self, *argv):
        self.out.unlink(missing_ok=True)
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            status = card.main([*map(str, argv), '--out', str(self.out)])
        return status, json.loads(self.out.read_bytes()) if self.out.exists() else None

    def _prepare_one_cell_views(self, names=('INV_X1', 'DFF_X1')):
        head, *blocks = re.split(r'(?m)^(?=  cell \()', SHIPPED.read_text().replace('zpdk45_std__', 'audit_', 1))
        views = {}
        for cell in map(generate.build, names):
            (folder := self.inputs / cell.name).mkdir()
            (folder / 'c.gds').write_bytes(gds.encode(cell))
            views[cell.name] = {'c.lef': lef.generate((cell,)), 'c.cdl': generate.cdl(cell),
                                'c.v': verilog.render((cell.name,)),
                                'c.lib': head + next(b for b in blocks if b.startswith(f'  cell ({cell.name})')) + '}'}
        return views

    def harvest(self, folder, ident='D33', digest=None, slug=None, rows=None, **metrics):
        record = card._receipt('collected-receipts', True, 'x', (1, 1, 1, 1, 0), {}, [])
        counts = dict(cells_tested=4, defect_true_positives=4, clean_false_positives=0, waveform_bytes_retained=0)
        names = {'defect_slug': slug or audit.DEFECT_CATALOG.get(ident, {}).get('slug'), 'rows': rows}
        record.update({k: v for k, v in names.items() if v is not None}, defect_id=ident, metrics=counts | metrics)
        if digest != 'unsigned':
            record['sha256'] = digest or hashlib.sha256(canonical_json(record)[:-1]).hexdigest()
        (path := self.inputs / folder / f'{ident}.json.gz').parent.mkdir(exist_ok=True)
        path.write_bytes(gzip.compress(canonical_json(record)))
        return self.run_card('--receipts-dir', self.inputs)



class ViewAuditSuppliedViewsTest(_ViewAuditCardMixin, unittest.TestCase):
    def test_supplied_views(self):
        def mini(unit, slew=0.002, value=0.007):
            return audit.parse_liberty_cells(MINI.format(unit and f'time_unit : "{unit}";', slew, value))['c']
        for unit, factor in (('1fs', 1e6), ('1ps', 1e3), ('100ps', 10), ('1us', 1e-3), ('1ms', 1e-6), ('1s', 1e-9)):
            same = dict(lib=mini(unit, 0.002 * factor, 0.007 * factor), ref=mini('1ns'))  # one physical table
            self.assertEqual(audit._reference_errors(same, audit.DELAYS, 0.999, 1.001), [], unit)
        [self.assertRaisesRegex(ValueError, 'time_unit', mini, unit) for unit in ('', '1min', '2ns', 'ns')]
        for bad in ('W=-2n L=5n', 'W=2n L=-5n', 'W=0 L=5n', 'W=2n L=0', 'W=1e309 L=5n', 'W=nan L=5n', 'L=5n',
                    'W=2_00n L=5n', 'W=2n L=5_0n'):
            self.assertRaisesRegex(ValueError, 'finite and positive', audit.parse_cdl_subckts,
                                   f'.subckt c A\nM1 A A A A nfet_core {bad}\n.ends\n')
        for bad in ('DELVTO=1.5', 'NRD=1', 'AD=1f,DELVTO=1.5', 'PS=-1'):
            self.assertRaisesRegex(ValueError, 'instance parameter', audit.parse_cdl_subckts,
                                   f'.subckt c A\nM1 A A A A nfet_core W=2n L=5n {bad}\n.ends\n')
        for bad in ('M=0', 'M=-1', 'M=1.5', 'M=nan', 'M=inf', 'M=', 'NF=0', 'M=1 M=4'):
            self.assertRaisesRegex(ValueError, 'positive integers', audit.parse_cdl_subckts,
                                   f'.subckt c A\nM1 A A A A nfet_core W=2n L=5n {bad}\n.ends\n')
        self.assertRaisesRegex(ValueError, 'CDL card', audit.parse_cdl_subckts, '.option scale=2\n')
        self.assertRaisesRegex(ValueError, 'number', mini, '1ns', 0.002, '0.0_07')
        cells, library = tuple(map(generate.build, generate.ALL_NAMES)), SHIPPED.read_text()
        views = {'std.lef': lef.generate(cells), 'std.cdl': ''.join(map(generate.cdl, cells)),
                 'std.v': verilog.render(), 'std.lib': library}
        cell = audit.parse_liberty_cells(library)['DFF_X1']  # nested timing groups and pg_pins
        self.assertEqual((list(cell['signal_pins']), list(cell['pg_pins'])), (['D', 'CLK', 'Q'], ['VDD', 'VSS']))
        table = dict(pin='Y', kind='cell_fall', by_row=True, slew=[0.002, 0.16], reach=5 / 6)
        for rows, found in (([[1], [-0.005]], 0), ([[-0.001], [1]], 1), ([[1], [-0.2]], 1)):
            self.assertEqual(len(audit.impossible_negatives([dict(table, rows=rows)])), found, rows)
        clock = views['std.lef'].split('MACRO DFF_X1\n')[1].split('PIN CLK\n')[1].split('PORT')[0]
        rise = library[library.index('cell_rise', library.index('cell (INV_X1)')):]
        when = library[library.index('timing ()', library.index('cell (XOR2_X1)')):]  # one of two `when` groups
        setup = library[library.index('rise_constraint', library.index('cell (DFF_X1)')):]
        load = library[library.index('rise_capacitance', library.index('cell (INV_X1)')):].split(';')[0]
        nmos = '.subckt INV_X1' + views['std.cdl'].split('.subckt INV_X1')[1].split('M=1')[0]
        nand = '.subckt NAND2_X1' + views['std.cdl'].split('.subckt NAND2_X1')[1].split('.ends')[0]
        [(self.inputs / f'{c.name}.gds').write_bytes(gds.encode(c)) for c in cells]
        for name, old, new, slugs in (
                ('std.lib', '', '', ''),  # the shipped cells as they are
                ('std.lib', 'direction : input;', 'direction : output;', 'lef_lib_pin_direction_swap'),
                ('std.lef', clock, clock.replace('ANTENNAGATEAREA', 'PROPERTY'), 'lef_lib_antenna_area_zeroed'),
                ('std.cdl', '.subckt INV_X1 A Y', '.subckt INV_X1 Y', 'gds_cdl_swapped_input_pins_cdl'),
                ('std.cdl', 'INV_X1 A Y VDD VSS', 'INV_X1 A Y VSS VDD', 'gds_cdl_swapped_input_pins_cdl'),
                ('std.cdl', 'W=200n', 'W=280n', 'gds_cdl_transistor_width_mismatch'),
                ('std.cdl', 'MP1 VDD B Y', 'MP1 VDD B NX', 'gds_cdl_supply_short_in_cdl'),  # NAND2_X1 at A=1, B=0
                ('std.cdl', 'MP1 VDD B Y', 'MP1 VDD B nx', 'gds_cdl_supply_short_in_cdl'),  # SPICE: nx is NX
                ('std.cdl', nand, nand.replace('NX', 'V\u017f\u017f'), ''),  # str.upper reads VSS; ngspice does not
                ('std.v', 'assign Y = ~A;', 'assign Y = A;', 'lib_v_function_inverted'), ('std.lib', '"1ns"', '"1ps"',
                 'lib_cdl_delay_table_halved lib_cdl_delay_table_doubled lib_cdl_slew_table_corrupted'),
                ('std.lib', rise[:rise.index('rise_transition')], '', 'lib_v_missing_timing_arc'),
                ('std.lib', when[:when.index('timing ()', 1)], '', 'lib_v_missing_timing_arc'),
                ('std.lib', library[library.index('values ("'):][:10], 'values ("-', 'lib_cdl_negative_delay_entry'),
                ('std.lib', setup[:setup.index('fall_constraint')], '', 'lib_v_missing_timing_arc'),
                ('std.lib', 'setup_rising', 'setup_falling', 'lib_v_clock_edge_inverted'),
                ('std.lib', setup[:28], setup[:28].replace('(constraint)', '(absent)'), 'lib_v_missing_timing_arc'),
                ('std.v', "Q <= 1'b0;", "Q <= 1'b1;", 'lib_v_function_inverted'),
                ('std.v', 'if (!RN)', 'if (RN)', 'lib_v_function_inverted'),
                ('std.lib', load, 'rise_capacitance : 0.003', 'lib_cdl_input_cap_wrong_order'),
                ('std.lib', load, f'{load}; rise_capacitance_range (0.0003, 0.003)', 'lib_cdl_input_cap_wrong_order'),
                ('std.cdl', nmos + 'M=1', nmos + 'M=4', 'gds_cdl_missing_transistor_in_cdl')):
            self.assertIn(old, views[name])
            for file, text in views.items():
                (self.inputs / file).write_text(text.replace(old, new, 1) if file == name else text, 'utf-8')
            status, receipt = self.run_card('--views-dir', self.inputs)
            found = {f['defect_slug'] for f in receipt['findings']}
            exact = set(slugs.split()) <= found if slugs else not found
            self.assertEqual((status, receipt['metrics']['n_cells'], exact), (bool(slugs), 53, True), (slugs, found))
        for name, old, new in (  # each is read otherwise by synthesis or simulation than its text suggests
                ('std.v', 'posedge CLK)', '\n`define E \\\nposedge\nCLK)'),
                ('std.v', 'posedge CLK)', '\n// synthesis translate_off\nposedge\n// synthesis translate_on\nCLK)'),
                ('std.cdl', 'W=200n', 'W=2_00n'), ('std.cdl', '.subckt NAND2_X1', '.global NX\n.subckt NAND2_X1')):
            self.assertIn(old, views[name])
            for file, text in views.items():
                (self.inputs / file).write_text(text.replace(old, new, 1) if file == name else text)
            self.assertEqual(self.run_card('--views-dir', self.inputs)[0], 2, new)
        [path.unlink() for path in self.inputs.glob('*.gds')]
        self.assertEqual(self.run_card('--views-dir', self.inputs)[0], 2)  # no layout, no verdict

class ViewAuditOneCellFaultsViewsTest(_ViewAuditCardMixin, unittest.TestCase):
    def test_one_cell_faults_views(self):  # faults that Yosys, OpenSTA or ngspice would read other than the audit did
        views = self._prepare_one_cell_views()
        def judge(name, file, old, new):
            self.assertIn(old, views[name][file])
            for each, text in views[name].items():
                (self.inputs / name / each).write_text(text.replace(old, new, 1) if each == file else text)
            return audit.audit_views(*audit.load_views(self.inputs / name).values())['detected_slugs']
        cap = re.search(r' capacitance : [0-9.]+;', views['INV_X1']['c.lib'])[0]
        nmos, spaced = 'MIN Y A VSS VSS nfet_core', 'input_voltage (g) { vil : 0.3 * VDD; } cell ('
        for file, old, new in (('c.v', '~A;', "(1'b0 ? A : ~A);"), ('c.cdl', nmos, f'X{nmos[1:]}_x'),
                               ('c.lib', 'cell (', spaced)):
            self.assertEqual(judge('INV_X1', file, old, new), [], new)
        for file, old, new, error in (
                ('c.v', '~A;', '(~1 ? A : ~A);', 'expression'), ('c.v', '~A;', '~A & 1;', 'expression'),
                ('c.lib', cap, f'{cap[:-3]} {cap[-3:]}', 'split'), ('c.lib', cap, f'{cap[:-3]}/**/{cap[-3:]}', 'split'),
                ('c.lib', cap, f'{cap} rise_capacitance_range (0.0 01, 0.002);', 'split'),
                ('c.lib', 'area : ', 'cell_leakage_power : 1 2; area : ', 'split'),
                ('c.lib', 'area : ', 'area : - ', 'split'), ('c.cdl', nmos, f'{nmos}_x', 'instance'),
                ('c.cdl', nmos, f'X{nmos[1:]}', 'instance'), ('c.cdl', nmos, f'{nmos} DELVTO=1.5', 'parameter'),
                ('c.cdl', 'MIP', 'Min', 'repeated CDL instance'), ('c.v', 'output ', 'output integer ', 'port decl')):
            self.assertRaisesRegex(ValueError, error, judge, 'INV_X1', file, old, new)
        edge = 'lib_v_clock_edge_inverted'  # no shipped library is named audit_*
        for stated in ('timing_type : rising_edge;', ''):
            self.assertEqual(judge('DFF_X1', 'c.lib', 'timing_type : rising_edge;', stated), [], stated)
        for kind in 'falling_edge combinational combinational_rise clear three_state_disable'.split():
            self.assertIn(edge, judge('DFF_X1', 'c.lib', ': rising_edge', f': {kind}'), kind)
        views['DFF_X1']['c.lib'] = views['DFF_X1']['c.lib'].replace('audit_', 'zpdk45_std__', 1)  # now referenced
        self.assertEqual(judge('DFF_X1', 'c.lib', 'timing_type : rising_edge;', ''), [])
        whole, table = views['INV_X1']['c.lib'], r'\b(cell_\w+|\w+_transition) \(\w+\) \{[^}]*\}'
        arc = re.search(r'(?s)timing \(\) \{.*fall_transition[^}]*\}\s*\}', whole)[0]
        rise = arc.replace(': combinational;', ': combinational_rise;')
        for new, found in ((rise + rise.replace('al_rise;', 'al_fall;'), []), (rise, ['lib_v_missing_timing_arc']),
                           (rise.replace('negative_', 'positive_'),
                            ['lib_v_missing_timing_arc', 'lib_v_timing_sense_flipped'])):
            self.assertEqual(judge('INV_X1', 'c.lib', arc, new), found, new[:99])
        views['INV_X1']['c.lib'] = std = whole.replace('audit_', 'zpdk45_std__', 1)  # referenced: by arc and by axis
        self.assertEqual(judge('INV_X1', 'c.lib', arc, rise + rise.replace('al_rise;', 'al_fall;')), [])
        template = re.search(r'lu_table_template \(delay\) \{[^}]*\}', std)[0]  # now load first, then slew
        swapped = std.replace(template, re.sub(r'_([12])\b', lambda m: f'_{3 - int(m[1])}', template))
        turned = re.sub(r'values \(("[^)]*)\)', lambda m: 'values (%s)' % ', '.join('"%s"' % ','.join(c) for c in zip(
            *(row.split(',') for row in re.findall('"([^"]*)"', m[1])))), swapped)  # and the values transposed
        for text, found in ((turned, []), (swapped, sorted(audit.SLUGS[28:31] + audit.SLUGS[34:35]))):
            self.assertEqual(judge('INV_X1', 'c.lib', std, text), found)
        axis = 'lu_table_template (s) { variable_1 : input_net_transition; index_1 ("0.002, 0.16"); } cell ('
        slewed = re.sub(table, lambda m: f'{m[1]} (s) {{ values ("0.1, {"-" * ("cell" in m[1])}0.001"); }}', whole)
        views['INV_X1']['c.lib'] = slewed.replace('cell (', axis, 1)  # one slew axis, at a fixed load
        for new, found in (('"0.1, -0.001"', []), ('"-0.001, 0.1"', ['lib_cdl_negative_delay_entry'])):
            self.assertEqual(judge('INV_X1', 'c.lib', '"0.1, -0.001"', new), found, new)
        views['INV_X1']['c.lib'], count = re.subn(table, r'\1 (scalar) { values ("0.1"); }', whole)
        self.assertEqual(count, 4)  # tables without any axis are judged for negative entries too
        for value, found in (('0.1', []), ('-0.1', ['lib_cdl_negative_delay_entry'])):
            self.assertEqual(judge('INV_X1', 'c.lib', 'values ("0.1")', f'values ("{value}")'), found)

class ViewAuditOneCellFaultsSealedTest(_ViewAuditCardMixin, unittest.TestCase):
    def test_one_cell_faults_sealed(self):  # a sealed release, through the card
        views = self._prepare_one_cell_views(('INV_X1',))
        whole = views['INV_X1']['c.lib']
        arc = re.search(r'(?s)timing \(\) \{.*fall_transition[^}]*\}\s*\}', whole)[0]
        rise = arc.replace(': combinational;', ': combinational_rise;')
        std = whole.replace('audit_', 'zpdk45_std__', 1)
        title, sealed = 'zpdk45_v50_tt_1p00V_27C', self.root / 'liberty'  # a sealed release, through the card
        sealed.mkdir()
        for path in (*SHIPPED.parent.glob('zpdk45_std__*.lib'), SHIPPED.parent / 'record.json'):
            shutil.copyfile(path, sealed / path.name)
        (library := sealed / f'v50/{title}.lib').parent.mkdir()
        library.write_text(new := std.replace(SHIPPED.stem, title))
        def seal(path, text, corner='tt'):
            path.parent.mkdir(exist_ok=True)
            path.write_text(text)
            view = audit.kit_select._published_view(path.name)
            entry = dict(sha256=hashlib.sha256(text.encode()).hexdigest(), corner=corner, view=view)
            (path.parent / 'record.json').write_bytes(canonical_json({'files': {path.name: entry}}))
        seal(library, new)
        doubled = re.sub(r'(cell_rise \(\w+\) \{\s*values \()([^)]*)', lambda m: m[1] + re.sub(
            r'\d[\d.e-]*', lambda v: str(2 * float(v[0])), m[2]), new, count=1)
        drawn = (folder := self.inputs / 'INV_X1').joinpath('c.gds').read_bytes().decode('latin-1')
        self.enterContext(unittest.mock.patch.object(audit, 'LIBERTY', sealed))
        for text, name, *want in ((new, 'INV_X1', 0, 'PASS', []), (doubled, 'INV_X1', 1, 'FAIL', [audit.SLUGS[29]]), (
                new.replace(title, 'x'), 'INV_X1', 1, 'INCONCLUSIVE', []), (new, 'INV_A1', 1, 'INCONCLUSIVE', [])):
            for file, view in {**views['INV_X1'], 'c.gds': drawn, 'c.lib': text}.items():
                (folder / file).write_bytes(view.replace('INV_X1', name).encode('latin-1'))
            status, found = self.run_card('--views-dir', folder)
            self.assertEqual([status, found['verdict'], [f['defect_slug'] for f in found['findings']]], want, name)

        def sealed_run(text, lib='c.lib'):
            [path.unlink() for path in folder.glob('*.lib')]
            for file, view in {**views['INV_X1'], 'c.gds': drawn, 'c.lib': text}.items():
                (folder / (lib if file == 'c.lib' else file)).write_bytes(view.encode('latin-1'))
            status, found = self.run_card('--views-dir', folder)
            return found and [status, found['verdict'], [f['defect_slug'] for f in found['findings']]] or status
        self.assertIn(model := 'delay_model : table_lookup;', new)
        bare = new.replace(model, '')  # then: another model, none, and one declared after the cells
        for text in (new.replace(model, 'delay_model : piecewise_cmos;'), bare, bare.rstrip()[:-1] + model + '\n}\n'):
            self.assertEqual(sealed_run(text), [1, 'FAIL', ['lib_delay_model_unsupported']], text[-80:])
        seal(other := sealed / f'v60/{title}.lib', doubled)  # another release is never the reference of a v50 name
        self.assertEqual(sealed_run(doubled), [1, 'FAIL', [audit.SLUGS[29]]])
        library.unlink()
        self.assertEqual(sealed_run(doubled), [1, 'INCONCLUSIVE', []])
        shutil.rmtree(other.parent)
        library.write_text(new)
        entry = dict(sha256=hashlib.sha256(new.encode()).hexdigest(), corner='tt', view='default')
        for kept, stated, want in (  # the name of the seal fixes the entry form, not the type of the entry
                ('record.json', entry['sha256'], 2), ('record.json', {**entry, 'corner': None}, 2),
                ('record.json', {k: entry[k] for k in ('sha256', 'corner')}, 2), ('assembly_manifest.json', entry, 2),
                ('assembly_manifest.json', entry['sha256'], [0, 'PASS', []])):
            [path.unlink() for path in library.parent.glob('*.json')]
            (library.parent / kept).write_bytes(canonical_json({'files': {library.name: stated}}))
            self.assertEqual(sealed_run(new), want, (kept, stated))
        (library.parent / 'assembly_manifest.json').unlink()
        quick = 'zpdk45_std__ff_1p10V_m40C__max.lib'
        top, *cells = re.split(r'(?m)^(?=  cell \()', (ROOT / 'liberty' / quick).read_text())
        fast = top + next(b for b in cells if b.startswith('  cell (INV_X1)')) + '}'  # holds a negative delay
        self.assertEqual(fast.count('-0.001344704'), 1)
        self.assertEqual(sealed_run(fast), [0, 'PASS', []])
        # A second file of a top-level name: a wrong record beside it is refused, a right one makes the name ambiguous.
        for corner, want in (('ss', 2), ('ff', [1, 'INCONCLUSIVE', []])):
            seal(other := sealed / f'v49/{quick}', (sealed / quick).read_text(), corner)
            self.assertEqual(sealed_run(fast), want, corner)
        shutil.rmtree(other.parent)
        early = fast.replace('-0.001344704', '-0.100000000')  # inside the input ramp: only the reference can tell
        self.assertEqual(sealed_run(early), [1, 'FAIL', [audit.SLUGS[28]]])
        for name, extra in (('zpdk45_std__ss_0p90V_125C__max', audit.SLUGS[28:31:2]), ('zpdk45_v50_ss_0p90V_125C', ())):
            with self.subTest(name=name):  # fast corner under the name of a slow one
                result = sealed_run(fast, f'{name}.lib')
                self.assertIsInstance(result, list, f'Expected a receipt, got status {result}')
                status, verdict, found = result
                self.assertEqual((status, verdict, sorted(found)),
                                 (1, 'FAIL', sorted(['lib_file_name_mismatch', *extra])))
        seal(library, split := new.replace(arc, rise + rise.replace('al_rise;', 'al_fall;')))  # all tables twice
        first, second = (m.start() for m in re.finditer(r'timing \(\)', split))
        idle = r'\b(cell_{0}|{0}_transition) \(\w+\) \{{[^}}]*\}}'.format
        active = (split[:first] + re.sub(idle('fall'), '', split[first:second])
                  + re.sub(idle('rise'), '', split[second:]))
        self.assertEqual(sealed_run(active), [0, 'PASS', []])
        slower = re.sub(r'(cell_rise \(\w+\) \{\s*values \()([^)]*)', lambda m: m[1] + re.sub(
            r'\d[\d.e-]*', lambda v: str(2 * float(v[0])), m[2]), active, count=1)
        self.assertEqual(sealed_run(slower), [1, 'FAIL', [audit.SLUGS[29]]])
        library.write_text(new + '\n')  # no longer the sealed bytes
        self.assertRaisesRegex(ValueError, 'seals', audit.shipped_library, title)

class ViewAuditCardContractsTest(_ViewAuditCardMixin, unittest.TestCase):
    @classmethod
    def setUpClass(cls):  # The runner keeps a class with a fixture in one process group: these five run under 20 s together.
        super().setUpClass()

    def test_built_in_views_pass_and_output_is_private(self):
        names = ' '.join(f"{ident}:{rule['slug']}" for ident, rule in audit.DEFECT_CATALOG.items())
        self.assertEqual(hashlib.sha256(names.encode()).hexdigest(), NAMES)
        categories = 'LEF-Liberty CDL-Liberty Verilog-CrossView Antenna-Physical Timing-NLDM Seq-Scan-ICG'.split()
        self.assertEqual({r['category'] for r in audit.DEFECT_CATALOG.values()}, set(categories))
        run = subprocess.run([sys.executable, '-Bc', CLI, '--out', self.out], cwd=ROOT, capture_output=True, check=True)
        self.assertEqual(run.stdout[:5], b'PASS:')
        found = json.loads(self.out.read_bytes())['metrics']
        keys = ('n_defects_checked', 'false_positive_count', 'waveform_bytes_retained', 'detected_count')
        self.assertEqual([found[k] for k in keys], [36, 0, 0, found['expected_detected_count']])
        self.assertEqual([stat.S_IMODE(p.stat().st_mode) for p in (self.out.parent, self.out)], [0o700, 0o600])
        for mode in (0o755, 0o750, 0o770, 0o1700, 0o1777):  # an existing directory open to others is refused
            (shared := self.root / f'{mode:o}').mkdir()
            shared.chmod(mode)
            self.assertRaisesRegex(ValueError, '0700', audit.write_receipt, shared / 'va.json', {})
            self.assertEqual(list(shared.iterdir()), [])
        views, slug = audit.fixture_views(), 'lib_v_clock_edge_inverted'
        self.assertEqual(audit.audit_views(views)['applicable'][slug], 'DFFR_X1 DFF_X1 DLH_X1 ICG_X1 SDFF_X1'.split())
        views['v']['INV_X1']['edges'] = [('posedge', 'A')]  # a clock that only one view claims is still judged
        self.assertEqual(audit.audit_views(views)['detected_slugs'], [slug])

    def test_static_short_through_internal_nets(self):
        # N is the inverse of A, so only a value found on an internal net, or passed on from an input, shows the path.
        cell = '.subckt c A VDD VSS\nM1 N {} VSS VSS nfet_core W=1n L=1n\nM2 P A VDD VDD pfet_core W=1n L=1n\n{}.ends\n'
        path = 'M3 VDD N X VDD pfet_core W=1n L=1n\nM4 X A VSS VSS nfet_core W=1n L=1n\n'
        passed = 'M5 A VDD G VSS nfet_core W=1n L=1n\nM6 VDD VDD H VSS nfet_core W=1n L=1n\n' \
                 'M7 H G VSS VSS nfet_core W=1n L=1n\n'  # G follows A through a pass transistor
        for gate, extra, short in (('A', path, True), ('F', path, False), ('A', passed, True), ('A', '', False)):
            found = dict(cdl=audit.parse_cdl_subckts(cell.format(gate, extra))['c'], inputs=['A'],
                         lib=dict(state=None, icg=None))
            self.assertEqual(bool(audit._static_short(found)), short, (gate, extra))

    def test_unusable_tables_and_event_controls(self):
        axis = 'lu_table_template ({}) {{ variable_1 : {}; index_1 ("1, 2"); }}'.format
        text = ('library (l) {{ time_unit : "1ns"; capacitive_load_unit ({}, ff); {} cell (c) {{ pin (D) {{ timing () '
                '{{ timing_type : setup_rising; rise_constraint ({}) {{ {} values ("{}"); }} }} }} }} {} }}')
        early = axis('c', 'related_pin_transition') + axis('d', 'input_net_transition')
        late = axis('late', 'related_pin_transition')
        for name, index, values, usable in (
                ('c', '', '1, 2', True), ('scalar', '', '1', True), ('absent', '', '1, 2', False), ('', '', '1', False),
                ('late', '', '1, 2', False), ('d', '', '1, 2', False), ('c', '', '1', False),
                ('scalar', '', '1, 2', False), ('c', 'index_1 ("2, 1");', '1, 2', False)):
            cell = audit.parse_liberty_cells(text.format(1, early, name, index, values, late))['c']
            self.assertEqual(('D', 'unusable rise_constraint') not in [(p[1], p[3]) for p in cell['partial_arcs']],
                             usable, (name, index, values))
        nan = text.format('nan', early, 'c', '', '1, 2', '')
        self.assertRaisesRegex(ValueError, 'finite', audit.parse_liberty_cells, nan)
        module = 'module c(input CLK, input D, output reg Q); always @({}) Q <= D; endmodule'
        for event in ('posedge CLK & D', 'posedge (CLK | D)', 'posedge CLK iff D', 'posedge CLK[0]', 'posedge CLK `G'):
            self.assertRaisesRegex(ValueError, 'event control|macro', audit.parse_verilog_modules, module.format(event))
        found = audit.parse_verilog_modules(module.format('posedge CLK or negedge D'))['c']['edges']
        self.assertEqual(found, [('negedge', 'D'), ('posedge', 'CLK')])
        text = verilog.render(('DFFR_X1',))  # keeps its power-pin header and its asynchronous reset
        shipped = audit.parse_verilog_modules(text)['DFFR_X1']
        self.assertEqual((shipped['edges'], 'VDD' in shipped['ports']), ([('negedge', 'RN'), ('posedge', 'CLK')], True))
        for guard in ('`ifdef E\nposedge\n`endif\n', '`ifndef E\n`else\nposedge\n`endif\n',
                      '`ifdef USE_POWER_PINS\nposedge\n`endif\n'):  # no view of one macro setting is judged
            self.assertRaisesRegex(ValueError, 'conditional', audit.parse_verilog_modules, module.format(guard + 'CLK'))
        for extra in ('`celldefine posedge', '`default_nettype none if (D)', '`define\nX', '/* x \\ */ \\a/* ;',
                      'localparam P = "\n";', '/\r/ x', '/*\nsynthesis translate_off */', 'if (0) wire w;',
                      'buf (Q, D);', 'wire integer Q;', 'reg signed Q;',
                      'assign Q = D; assign Q = CLK;', 'generate endgenerate'):
            body = f'module c(output Q);\n{extra}\n endmodule'
            self.assertRaisesRegex(ValueError, 'unsupported|drivers', audit.parse_verilog_modules, body)
        for ports in ('output integer Q', 'output signed Q', 'input A, integer B', 'Q); output integer Q; (', '{A, B}'):
            self.assertRaisesRegex(ValueError, 'port', audit.parse_verilog_modules, f'module c({ports}); endmodule')
        flat = 'module c({}); input A; output Y; assign Y = A; endmodule'.format  # header and body list one set
        self.assertEqual(audit.parse_verilog_modules(flat('Y, A'))['c']['ports'], dict(A='input', Y='output'))
        for ports in ('A', 'Y', '', 'A, Y, B', 'A, A, Y', 'A, , Y'):
            self.assertRaisesRegex(ValueError, 'port list', audit.parse_verilog_modules, flat(ports))
        ansi, parse = 'module c(input A, output Y); wire n; reg r; {} endmodule'.format, audit.parse_verilog_modules
        self.assertEqual(list(parse(ansi(''))['c']['ports']), ['A', 'Y'])  # body nets yes, body ports no
        [self.assertRaisesRegex(ValueError, 'ANSI', parse, ansi(p)) for p in ('input A;', 'inout B;', 'output Y;')]
        plain = '`timescale 1ns / 1ps\n`default_nettype none // x\n`celldefine\r\n' + text + '`endcelldefine\n`resetall'
        self.assertEqual(audit.parse_verilog_modules(plain)['DFFR_X1'], shipped)
        views = audit.fixture_views()  # a level term beside the edges is no flip-flop that synthesis takes
        views['v'] |= audit.parse_verilog_modules(verilog.render(('DFF_X1',)).replace('CLK)', 'CLK or D)'))
        views['v']['INV_X1']['assigns']['A'] = "1'b0"  # and an input that the Verilog drives
        found = [(f['defect_id'], f['cell']) for f in audit.audit_views(views)['findings']]
        self.assertEqual(found, [('D28', 'DFF_X1'), ('D22', 'INV_X1')])

    def test_clear_preset_priority_and_gate_fingers(self):
        state = dict(kind='ff', names=('IQ', 'IQN'), clocked_on='CLK', next_state='D', clear='!R', preset='!S')
        for var, first, then, differs in (('L', 'R', 'S', False), ('H', 'R', 'S', True), ('H', 'S', 'R', False)):
            body = ''.join(f"if (!{pin}) Q <= 1'b{int(pin == 'S')}; else " for pin in (first, then))
            module = audit.parse_verilog_modules(f'module c(output Q); always @(posedge CLK) {body}Q <= D; endmodule')
            cell = dict(v=module['c'], lib=dict(state=dict(state, clear_preset_var1=var),
                                                signal_pins=dict(Q=dict(function='IQ'))))
            self.assertEqual(audit._state_differs(cell, 'Q'), differs, (var, first))
        cdl = audit.parse_cdl_subckts('.subckt c A\nM1 A A A A nfet_core W=400n L=50n NF=2 M=3\n.ends\n')['c']
        views = dict(sites={}, cdl=cdl, gds=None, lef=dict(site=None), lib=dict(signal_pins={}, state=None, tables=[]))
        self.assertEqual(audit._facts(views)['fets'], {('n', 0.05, 0.2): 6})  # W is the total of the NF fingers

    def test_collector_fails_closed(self):
        for path in (self.inputs, f'{self.inputs}/../in'):  # no vacuous PASS, no '..'
            self.assertEqual(self.run_card('--receipts-dir', path)[0], 2)
        self.assertEqual(self.harvest('w01')[0], 0)
        status, receipt = self.harvest('w02')  # an identical second copy counts once
        self.assertEqual((status, receipt['metrics']['detected_count']), (0, 4))
        complete = ('--receipts-dir', self.inputs, '--require-all-36')
        self.assertEqual(self.run_card(*complete)[0], 1)
        for code, bad in ((1, dict(clean_false_positives=1)), (1, dict(defect_true_positives=3)),
                          (1, dict(waveform_bytes_retained=8)), (2, dict(digest='0' * 64)),
                          (2, dict(slug='lib_cdl_unknown_defect')), (2, dict(detected_count=3))):
            self.assertEqual(self.harvest('w01', 'D34', **bad)[0], code, bad)
        slug, dirty = audit.DEFECT_CATALOG['D34']['slug'], dict(clean_pass=False, clean_findings=['x'])
        row = dict(clean_pass=True, clean_findings=[], defect_detected=True, defect_findings=[slug])
        rows = [dict(row, cell=f'C{n}') for n in range(4)]
        self.assertEqual(self.harvest('w01', 'D34', 'unsigned', rows=rows)[0], 0)  # a digest is checked when present
        for change, false, expected in (
                (dict(clean_pass=False), 0, 2), (dict(clean_findings=['x']), 1, 2), (dict(clean_findings=''), 0, 2),
                (dict(defect_findings=f'other_{slug}'), 0, 2), (dict(defect_findings=[1]), 0, 2), ({}, 1, 2),
                (dirty, 0, 2), (dirty, 1, 1)):
            status = self.harvest('w01', 'D34', rows=[rows[0] | change, *rows[1:]], clean_false_positives=false)[0]
            self.assertEqual(status, expected, (change, false))
        self.assertEqual(self.harvest('w01', 'D34')[0], 0)
        self.assertEqual(self.harvest('w02', 'D34', cells_tested=5, defect_true_positives=5)[0], 2)
        (self.inputs / 'w02/D34.json.gz').unlink()
        [self.harvest('w01', ident) for ident in audit.DEFECT_CATALOG]
        self.assertEqual(self.run_card(*complete)[0], 0)
        (self.inputs / 'w01/D07.json.gz').unlink()
        self.assertEqual([(code, r['missing_defects']) for code, r in [self.run_card(*complete)]], [(1, ['D07'])])
        self.assertEqual(self.harvest('w02', 'D37')[0], 2)  # an unknown number without a name
        (self.inputs / 'bomb.json.gz').write_bytes(gzip.compress(b' ' * (audit.SIZE_LIMIT + 1)))
        self.assertRaisesRegex(ValueError, 'exceeds', audit.collect_harvested_receipts, self.inputs)
        (self.inputs / 'link.json').symlink_to(SHIPPED)
        self.assertRaisesRegex(ValueError, 'link or special', audit.collect_harvested_receipts, self.inputs)
