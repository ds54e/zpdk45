# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exercise the clock-driver handoff with generated views and deliberately broken bindings."""

from contextlib import redirect_stdout
from copy import deepcopy
from hashlib import sha256
from io import StringIO
from pathlib import Path
import re
from tempfile import TemporaryDirectory
import unittest

from checks.liberty.sram_clock_grid import candidate_grid
from checks.liberty.sram_clock_views import render_view
from generators.digital.liberty.config import CORNERS
from generators.digital.liberty.parse import parse
from generators.digital.library import LIBERTY_PATH
from generators.digital.power.liberty import clkbuf, tables
from generators.digital.rcx.routed import digest, json_text
from generators.digital.stdcells.gds import encode
from generators.digital.stdcells.generate import build, cdl
from generators.digital.stdcells.lef import generate as lef
from tests.test_sram_clock_load import clock_piece
from tools import clkbuf_handoff as handoff


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def write_json(path, value):
    write(path, json_text(value).encode('utf-8'))


class HandoffFixture:
    @classmethod
    def setUpClass(cls):
        cell = build('CLKBUF_X4')
        cls.physical = {'gds': encode(cell), 'lef': lef((cell,)).encode(), 'cdl': cdl(cell).encode()}
        cls.base_liberties, cls.timing = {}, {}
        grid = candidate_grid(26.0)
        for corner, (_, _, tag) in CORNERS.items():
            piece = clock_piece(corner, grid)
            for mode in ('min', 'max'):
                cls.base_liberties[f'zpdk45_std__{tag}__{mode}.lib'] = f'base {tag} {mode}\n'.encode()
                cls.timing[f'zpdk45_clock_driver__{tag}__{mode}.lib'] = render_view(piece, mode).encode('ascii')

    def setUp(self):
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.pdk = self.root / 'build/pdk'
        self.source = self.root / 'work'
        self.out = self.root / 'sealed'
        self.view = f'zpdk45_clock_driver__{CORNERS["ss"][2]}__max.lib'
        self.timing_path = Path('liberty') / self.view
        self.physical_paths = {kind: Path('physical/pdk') / LIBERTY_PATH.parent / kind / f'CLKBUF_X4.{kind}'
                               for kind in self.physical}
        for name, data in self.base_liberties.items():
            write(self.pdk / LIBERTY_PATH / name, data)
        write(self.pdk / 'technology.txt', b'base technology\n')
        for kind, path in self.physical_paths.items():
            write(self.source / path, self.physical[kind])
        for name, data in self.timing.items():
            write(self.source / 'liberty' / name, data)
        self.physical_result = dict(master='CLKBUF_X4', tapped_drc='pass', lvs='match', junction_geometry='match',
                                    truth_table='pass', netlist_sha256=sha256(self.physical['cdl']).hexdigest())
        write_json(self.source / 'physical/result.json', self.physical_result)
        write_json(self.source / 'electrical/result.json', {'master': 'CLKBUF_X4'})
        write_json(self.source / 'grid/summary.json', {'master': 'CLKBUF_X4'})
        write(self.source / 'grid/scratch.log', b'unsealed simulation output\n')
        self.qualification = dict(
            master='CLKBUF_X4', wire_ff=4,
            observations=[dict(corner=corner, design={'violations': []}) for corner in CORNERS],
            evidence_sha256={name: digest(self.source / name)
                             for name in ('physical/result.json', 'electrical/result.json', 'grid/summary.json')},
            base_liberty_sha256={name: sha256(data).hexdigest() for name, data in self.base_liberties.items()},
            candidates={name: sha256(data).hexdigest() for name, data in self.timing.items()},
        )
        write_json(self.source / 'qualification.json', self.qualification)

    def export(self, **kwargs):
        return handoff.export_handoff(self.source, self.out, self.pdk, **kwargs)

    def verify(self, **kwargs):
        return handoff.verify_handoff(self.out, self.pdk, **kwargs)


class ClkbufHandoffTests(HandoffFixture, unittest.TestCase):
    def test_exact_inventory_manifest_and_cli(self):
        stdout = StringIO()
        with redirect_stdout(stdout):
            self.assertEqual(handoff.main(['export', '--source', str(self.source), '--out', str(self.out),
                                           '--pdk', str(self.pdk)]), 0)
            self.assertEqual(handoff.main(['verify', '--handoff-dir', str(self.out), '--pdk', str(self.pdk)]), 0)
        manifest = self.verify()
        files = {path.relative_to(self.out).as_posix() for path in self.out.rglob('*') if path.is_file()}
        expected = {'qualification.json', 'physical/result.json', *(p.as_posix() for p in self.physical_paths.values()),
                    *(f'liberty/{name}' for name in self.timing)}
        self.assertEqual(files, expected | {'handoff-manifest.json'})
        self.assertEqual(len(files), 12)
        base = {path.relative_to(self.pdk).as_posix(): digest(path)
                for path in self.pdk.rglob('*') if path.is_file()}
        self.assertEqual(manifest, dict(
            schema_version=1, master='CLKBUF_X4', wire_ff=4, driver_rating_ff=32,
            pdk_sha256=sha256(json_text(base).encode()).hexdigest(),
            qualification_sha256=digest(self.source / 'qualification.json'),
            physical_result_sha256=digest(self.source / 'physical/result.json'),
            netlist_sha256=sha256(self.physical['cdl']).hexdigest(),
            timing_views_sha256=self.qualification['candidates'],
            files={name: digest(self.source / name) for name in expected},
        ))
        self.assertEqual((self.out / handoff.MANIFEST).read_bytes(), json_text(manifest).encode())
        for line in stdout.getvalue().splitlines():
            self.assertIn('12 files', line)
            self.assertIn(manifest['qualification_sha256'], line)
            self.assertIn(digest(self.out / handoff.MANIFEST), line)

    def test_missing_slow_max_view_in_export_and_verify(self):
        self.export()
        (self.source / self.timing_path).unlink()
        (self.out / self.timing_path).unlink()
        with self.assertRaisesRegex(ValueError, self.view):
            handoff.export_handoff(self.source, self.root / 'second', self.pdk)
        with self.assertRaisesRegex(ValueError, self.view):
            self.verify()


def generated_power(parents):
    """Build the same pair of output tables and state leakage at every corner."""
    grid = clkbuf.timing_grid(parents[clkbuf.filename('tt', 'min')].decode('ascii'), 'tt', 'min')
    values = {edge: tuple(tuple((i + j + offset)*1e-15 for j in range(len(grid.loads_ff)))
                          for i in range(len(grid.slews_ps))) for edge, offset in (('rise', 1), ('fall', 2))}
    table = tables.Table('Y', 'A', '', grid.slews_ps, grid.loads_ff, values)
    cells = {clkbuf.MASTER: ((table,), (('!A', 2e-9), ('A', 4e-9)))}
    views = {name: tables.overlay(raw.decode('ascii'), cells, grid=grid) for name, raw in parents.items()}
    return grid, views


class PowerFixture(HandoffFixture):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.grid, cls.views = generated_power(cls.timing)
        cls.parents = {name: raw.decode('ascii') for name, raw in cls.timing.items()}

    def setUp(self):
        super().setUp()
        self.power = self.root / 'power'
        self.manifest = self.export()
        self.pair = tuple(handoff.TIMING_NAMES['ss'].values())
        self.bind()

    def bind(self, *, parents=None, views=None, grid=None):
        """Refresh both trees and all referring digests, including the sealed manifest."""
        parents = self.parents if parents is None else parents
        views = self.views if views is None else views
        hashes = {name: sha256(text.encode('ascii')).hexdigest() for name, text in parents.items()}
        self.qualification['candidates'] = hashes
        for root in (self.source, self.out):
            for name, text in parents.items():
                write(root / 'liberty' / name, text.encode('ascii'))
            write_json(root / handoff.QUALIFICATION, self.qualification)
        sha = digest(self.out / handoff.QUALIFICATION)
        self.manifest.update(qualification_sha256=sha, timing_views_sha256=hashes)
        self.manifest['files'] = {str(path): digest(self.out / path) for path in handoff.PAYLOAD}
        write_json(self.out / handoff.MANIFEST, self.manifest)
        keys = {(corner, mode): clkbuf.filename(corner, mode) for corner in CORNERS for mode in clkbuf.VIEWS}
        timing = clkbuf.Timing(sha, grid or self.grid, {key: parents[name] for key, name in keys.items()})
        clkbuf.write_views(self.power, timing, {key: views[name] for key, name in keys.items()})

    def change(self, originals, names, old, new):
        changed = dict(originals)
        for name in names:
            self.assertIn(old, originals[name])
            changed[name] = originals[name].replace(old, new, 1)
        return changed

    def check_both(self, error=None, *, with_power=True):
        kwargs = dict(power_dir=self.power) if with_power else {}
        with TemporaryDirectory(dir=self.root) as scratch:
            fresh = Path(scratch) / 'export'
            if error is None:
                self.assertEqual(handoff.export_handoff(self.source, fresh, self.pdk, **kwargs), self.manifest)
                self.assertEqual(self.verify(**kwargs), self.manifest)
            else:
                with self.assertRaisesRegex(ValueError, error):
                    handoff.export_handoff(self.source, fresh, self.pdk, **kwargs)
                self.assertFalse(fresh.exists())
                with self.assertRaisesRegex(ValueError, error):
                    self.verify(**kwargs)


class PowerHandoffTests(PowerFixture, unittest.TestCase):
    def scalar_only(self, views):
        return views | {name: re.sub(r'(?ms)^    leakage_power \(\) \{\n.*?^    \}\n', '', views[name])
                        for name in self.pair}

    def test_generated_and_scalar_leakage_projection_preserves_the_original(self):
        clkbuf.read_views(self.power, clkbuf.read_timing(self.source))
        self.check_both()
        marker = 'cell (CLKBUF_X4) {'
        parents = self.change(self.parents, self.pair, marker, marker + '\n    cell_leakage_power : 3;')
        views = self.change(self.views, self.pair, marker, marker + '\n    cell_leakage_power : 4;')
        views = self.change(views, self.pair, 'function : "(A)"', 'function : "A"')
        for parent, candidate in ((parents, self.views), (self.parents, views), (parents, views)):
            self.bind(parents=parent, views=candidate)
            self.check_both()
        scalar_only = self.scalar_only(views)
        self.assertNotIn('leakage_power ()', scalar_only[self.view])
        self.bind(views=scalar_only)
        self.check_both()
        self.bind(views=self.change(views, (self.view,), 'cell_leakage_power : 4;', 'cell_leakage_power : 5;'))
        self.check_both('power payloads differ')
        source = parse(views[self.view])
        before = deepcopy(source)
        projected = handoff._timing_ast(source)
        self.assertEqual(projected, handoff._timing_ast(parse(parents[self.view])))
        self.assertNotIn('cell_leakage_power', projected.children('cell')[0].attrs)
        projected.children('cell')[0].attrs.clear()
        projected.children('cell')[0].groups.clear()
        self.assertEqual(source, before)

    def test_timing_parent_must_be_free_of_internal_power_and_templates(self):
        marker = '  cell (CLKBUF_X4) {'
        template = tables.templates(self.grid)
        for old, addition in (('pin (Y) {', '\n      internal_power () {}'),
                              (marker, template), (marker, template.replace('0.005', '0.002'))):
            with self.subTest(addition=addition):
                new = addition + old if old == marker else old + addition
                self.bind(parents=self.change(self.parents, (self.view,), old, new))
                for power in (True, False):
                    self.check_both('timing parent contains', with_power=power)

    def test_input_output_inventory_directions_and_function(self):
        function = 'function : "(A)";'
        changes = [('direction : input;', 'direction : output;', 'pin directions'),
                   ('direction : output;', 'direction : input;', 'pin directions'),
                   (function, '', 'buffer function'),
                   *((function, f'function : "{value}";', 'buffer function')
                     for value in ('0', '1', '!A', "A'", '(A', 'B'))]
        for old, new, error in changes:
            for names in ((self.view,), self.pair):
                with self.subTest(change=(old, new), modes=names):
                    self.bind(views=self.change(self.views, names, old, new))
                    self.check_both(error)
                    self.bind(parents=self.change(self.parents, names, old, new))
                    self.check_both(error)
        for extra in ('A', 'Y', 'Z'):
            marker = 'pin (A) {'
            new = f'pin ({extra}) {{ direction : input; }}\n    ' + marker
            self.bind(views=self.change(self.views, self.pair, marker, new))
            self.check_both('pin directions')
            self.bind(parents=self.change(self.parents, self.pair, marker, new))
            self.check_both('pin directions')

    def test_input_pin_cannot_define_a_function(self):
        marker = 'direction : input;'
        for value in ('0', '1', 'A'):
            for names in ((self.view,), self.pair):
                with self.subTest(value=value, modes=names):
                    new = marker + f'\n      function : "{value}";'
                    parents = self.change(self.parents, names, marker, new)
                    views = self.change(self.views, names, marker, new)
                    self.bind(views=views)
                    self.check_both('input pin A.*function')
                    self.bind(parents=parents, views=views)
                    self.check_both('input pin A.*function')
                    self.check_both('input pin A.*function', with_power=False)

    def test_real_tables_required_and_payload_comparison_precedes_projection(self):
        self.bind(views=self.parents)
        self.check_both('internal_power')
        self.bind(views=self.views | {self.view: self.parents[self.view]})
        self.check_both('power payloads differ')
        for old, new, error in (
                ('related_pin : "A";', 'related_pin : "Y";', 'internal_power'),
                ('rise_power (power_output)', 'other (power_output)', 'internal_power'),
                ('values ("0.001, ', 'values ("NaN, ', 'power number'),
                ('values ("0.001, ', 'values ("3.5e38, ', 'overflows'),
                ('values ("0.001, ', 'values ("', 'column count'),
                ('max_capacitance : 0.032;', 'max_capacitance : 0.031;', 'timing AST')):
            with self.subTest(change=new):
                self.bind(views=self.change(self.views, self.pair, old, new))
                self.check_both(error)
        views = self.change(self.views, (self.view,), 'cell (CLKBUF_X4)', 'cell (BUF_X4)')
        views = self.change(views, (clkbuf.filename('tt', 'min'),), 'max_capacitance : 0.032;',
                            'max_capacitance : 0.031;')
        self.bind(views=views)
        self.check_both('power payloads differ')

    def test_templates_must_precede_the_cell_that_uses_them(self):
        def move_after_cell(text, header):
            start = text.index('  ' + header + ' {')
            end = text.index('\n  }\n', start) + len('\n  }\n')
            close = text.rindex('}')
            return text[:start] + text[end:close] + text[start:end] + text[close:]

        for names in ((self.view,), self.pair):
            with self.subTest(modes=names):
                late = {n: move_after_cell(self.views[n], 'power_lut_template (power_output)') for n in names}
                self.bind(views=self.views | late)
                self.check_both('power_lut_template.*before')
        # A late unused template is harmless, but its axes must still be valid.
        unused = {n: move_after_cell(self.views[n], 'power_lut_template (power_input)') for n in self.pair}
        self.bind(views=self.views | unused)
        self.check_both()
        delay = f'lu_table_template ({handoff.DELAY_TEMPLATE})'
        self.bind(parents=self.parents | {self.view: move_after_cell(self.parents[self.view], delay)})
        self.check_both('lu_table_template.*before', with_power=False)

    def relocate_unit(self, views, names, unit, *, late=True):
        changed = dict(views)
        for name in names:
            text = views[name]
            declaration = re.search(rf'^  {unit} .*?;\n', text, re.MULTILINE)[0]
            rest = text.replace(declaration, '')
            offset = rest.rindex('}') if late else rest.index('  cell (CLKBUF_X4)')
            changed[name] = rest[:offset] + declaration + rest[offset:]
            self.assertEqual(parse(changed[name]), parse(text))
        return changed

    def test_leakage_unit_precedes_scalar_and_grouped_leakage(self):
        marker = 'cell (CLKBUF_X4) {'
        unit = 'leakage_power_unit'
        for scalar in (False, True):
            parents, views = self.parents, self.views
            if scalar:
                new = marker + '\n    cell_leakage_power : 3;'
                parents = self.scalar_only(self.change(parents, self.pair, marker, new))
                views = self.scalar_only(self.change(views, self.pair, marker, new))
            self.bind(parents=self.relocate_unit(parents, self.pair, unit, late=False),
                      views=self.relocate_unit(views, self.pair, unit, late=False))
            self.check_both()
            for names in ((self.view,), self.pair):
                with self.subTest(scalar=scalar, modes=names):
                    self.bind(parents=parents, views=self.relocate_unit(views, names, unit))
                    self.check_both(unit + '.*before')
                    self.bind(parents=self.relocate_unit(parents, names, unit), views=views)
                    self.check_both(unit + '.*before', with_power=False)

    def test_all_library_units_must_be_declared_before_the_cell(self):
        for unit in ('time_unit', 'capacitive_load_unit', 'voltage_unit', 'current_unit',
                     'pulling_resistance_unit'):
            with self.subTest(unit=unit):
                self.bind(views=self.relocate_unit(self.views, self.pair, unit))
                self.check_both(unit + '.*before')
                self.bind(parents=self.relocate_unit(self.parents, self.pair, unit))
                self.check_both(unit + '.*before', with_power=False)

    def test_unit_order_uses_library_statements_only(self):
        marker = '  cell (CLKBUF_X4) {'
        decoy = '  /* cell (CLKBUF_X4) { } */\n  comment : "cell (CLKBUF_X4) {";\n'
        decorated = self.change(self.parents, self.pair, marker, decoy + marker)
        self.bind(parents=self.relocate_unit(decorated, self.pair, 'time_unit', late=False))
        self.check_both(with_power=False)
        late = self.relocate_unit(decorated, self.pair, 'time_unit')
        marker = 'operating_conditions (ss) {'
        fake = ' // time_unit : "1ns";\n    time_unit : "1ns";'
        self.bind(parents=self.change(late, self.pair, marker, marker + fake))
        self.check_both('time_unit.*before', with_power=False)

    def bind_energies(self, rise, fall, overrides=None):
        overrides = overrides or {}
        pairs = [overrides.get((slew, load), (rise, fall))
                 for slew in self.grid.slews_ps for load in self.grid.loads_ff]

        def fill(match):
            values = iter(next(samples))
            return re.sub(r'[\d.]+', lambda _: next(values), match[0])

        views = dict(self.views)
        for name in self.pair:
            before, group = views[name].split('internal_power () {')
            body, after = group.split('\n      }', 1)
            samples = iter(zip(*pairs))
            body, count = re.subn(r'values \(.+\);', fill, body)
            self.assertEqual(count, 2)
            views[name] = before + 'internal_power () {' + body + '\n      }' + after
        self.bind(views=views)

    def test_each_grid_point_needs_positive_paired_energy(self):
        error = 'average is zero or negative'
        for rise, fall, expected in (('0.0005', '-0.0005', error), ('-0.0005', '-0.0005', error),
                                     ('0.001', '-0.0005', None)):
            with self.subTest(rise=rise, fall=fall):
                self.bind_energies(rise, fall, {(2, 0.25): ('0.002', '0.002')})
                self.check_both(expected)
        self.bind_energies('0', '0', {(160, 32): ('0.001', '0.001')})
        self.check_both(error)
        # Isolated failures, including one endpoint of the 25 fF interpolation.
        for point, pair in (((20, 24), ('0.00046000009', '-0.00046000008')), ((160, 32), ('1e-33', '0'))):
            with self.subTest(point=point):
                self.bind_energies('0.001', '-0.0005', {point: pair})
                self.check_both(error)

    def test_positive_grid_pairs_can_cancel_after_interpolation(self):
        from checks.liberty.power import clkbuf as qualification

        self.assertEqual(handoff.POWER_LOOKUPS, tuple((qualification.SLEW_PS, load)
                                                     for load in qualification.LOADS_FF))
        # The assigned 20 ps slew is just above its binary32 Liberty coordinate.
        pair = ('0.00075786264', '-0.0007578626')
        for point in ((40, 4), (40, 8)):
            with self.subTest(point=point):
                self.bind_energies('1e-33', '1e-33', {point: pair})
                self.check_both('cancellation margin')
                self.bind_energies('0.001', '-0.0005', {point: pair})
                self.check_both('cancellation margin')
        # At 25 fF the two interpolated magnitudes round to identical joules.
        self.bind_energies('0.00010571389', '-0.00010571388', {(20, 26): ('0.0008109128', '-0.00081091275')})
        self.check_both('cancellation margin')

    def test_margin_uses_the_largest_edge_in_each_neighboring_cell(self):
        from fractions import Fraction

        # A small positive sample is safe on its own. Only the diagonally
        # opposite corner of the final 2x2 cell raises its required margin.
        scale = Fraction(1, 2**50)
        step = scale / 2**23
        for large, small in ((4, 8), (5, 7), (7, 5), (8, 4)):
            rise = [scale / 4] * 9
            fall = [0] * 9
            fall[large] = scale
            rise[small] = 4 * step
            with self.subTest(large=large, small=small):
                with self.assertRaisesRegex(ValueError, 'cancellation margin'):
                    handoff._check_energy_margin((rise, fall), 3)
                rise[small] = 5 * step
                handoff._check_energy_margin((rise, fall), 3)
        # A distant maximum must not inflate the margin of an unrelated cell.
        rise = [4 * step] + [scale / 4] * 8
        fall = [0] * 8 + [scale]
        handoff._check_energy_margin((rise, fall), 3)

    def test_subnormal_margin_is_strict(self):
        # Rounded to joules these pairs add to four and five subnormal steps.
        self.bind_energies('3e-33', '3e-33')
        self.check_both('cancellation margin')
        self.bind_energies('3e-33', '4e-33')
        self.check_both()

    def test_empty_energy_payload_rejected_with_valid_dimensions(self):
        self.bind_energies('0', '0')
        self.check_both('average is zero or negative')

    def test_effective_signed_internal_energy(self):
        for rise, fall, error in (
                ('1e-36', '1e-36', 'underflows'), ('1e-37', '1e-37', 'underflows'),
                ('0.0005', '-0.0005', 'average is zero or negative'),
                ('0.000500000001', '-0.0005', 'average is zero or negative'),
                # Distinct raw magnitudes round to the same binary32 joules.
                ('0.00046000009', '-0.00046000008', 'average is zero or negative'),
                ('1e-33', '0', 'average is zero or negative'),  # Half a subnormal after averaging.
                ('-0.005', '-0.005', 'invalid internal_power'), ('-1', '-1', 'invalid internal_power'),
                ('0.01', '-0.001000001', 'invalid internal_power'),
                ('-0.0005', '0.0004', 'negative'), ('0.001', '-0.0005', None), ('-0.001', '0.002', None)):
            with self.subTest(rise=rise, fall=fall):
                self.bind_energies(rise, fall)
                self.check_both(error)

    def test_grouped_leakage_requires_both_input_states_once(self):
        for replacement in ('when : "B";', 'when : "A";', 'when : "1";', ''):
            with self.subTest(replacement=replacement):
                self.bind(views=self.change(self.views, self.pair, 'when : "!A";', replacement))
                self.check_both('leakage_power')
        self.bind(parents=self.change(self.parents, self.pair, 'when : "!A";', 'when : "B";'))
        self.check_both('leakage_power')
        missing = re.search(r'leakage_power \(\) \{[^}]+\}', self.views[self.view])[0]
        self.bind(views=self.change(self.views, self.pair, missing, 'cell_leakage_power : 3;'))
        self.check_both('leakage_power')

    def test_power_inventory_bindings_and_record_types(self):
        record = handoff._read_object(handoff._tree(self.power)[0], handoff.POWER_RECORD)
        path = self.power / handoff.POWER_RECORD
        path.unlink()
        self.check_both('Missing required')
        write_json(path, {key: value for key, value in record.items() if key != 'grid'})
        self.check_both('record keys')
        for key, value, error in (
                ('extra', 0, 'keys'), ('schema', True, 'schema'), ('schema', 1.0, 'schema'),
                ('schema', 2, 'schema'), ('master', 'BUF_X4', 'master'),
                ('grid', dict(record['grid'], extra=[]), 'grid'),
                ('grid', dict(record['grid'], slews_ps=[True]), 'grid'),
                ('grid', dict(record['grid'], loads_ff=[1]), 'grid'),
                ('qualification_sha256', '0'*64, 'qualification SHA-256'),
                ('files', {}, 'inventory'), ('files', dict(record['files'], extra={}), 'inventory')):
            with self.subTest(key=key, value=value):
                write_json(path, record | {key: value})
                self.check_both(error)
        for key, error in (('extra', 'entry keys'), ('timing_sha256', 'timing parent SHA-256'),
                           ('candidate_sha256', 'candidate SHA-256')):
            broken = deepcopy(record)
            broken['files'][self.view][key] = '0'*64
            write_json(path, broken)
            self.check_both(error)
        write_json(path, record)
        extra = self.power / 'stray'
        extra.mkdir()
        self.check_both('Unexpected paths')
        extra.rmdir()
        extra.write_bytes(b'')
        self.check_both('Unexpected paths')
        extra.unlink()
        (self.power / self.view).unlink()
        self.check_both('Missing required')

    def bind_both(self, names, old, new, *, views=None, parents=None):
        """Apply the same edit to the chosen timing parents and power candidates."""
        self.bind(parents=self.change(self.parents if parents is None else parents, names, old, new),
                  views=self.change(self.views if views is None else views, names, old, new))

    def test_signal_ports_are_a_closed_inventory(self):
        marker = 'cell (CLKBUF_X4) {'
        errors = 'only pin, pg_pin and leakage_power'
        for group in ('bundle (Y) { members(A); direction : input; }', 'bus (Z) { bus_type : t; }',
                      'bundle (B) { }', 'test_cell () { }', 'memory () { }'):
            for names in ((self.view,), self.pair):
                with self.subTest(group=group, modes=names):
                    self.bind_both(names, marker, marker + '\n    ' + group)
                    for power in (True, False):
                        self.check_both(errors, with_power=power)
                    # A candidate alone must fail too, whatever its timing parent says.
                    self.bind(views=self.change(self.views, names, marker, marker + '\n    ' + group))
                    self.check_both(errors)
        nested = 'pin (Y) {'
        self.bind_both(self.pair, nested, nested + '\n      bundle (Y) { members(A); }')
        self.check_both(errors)
        self.check_both(errors, with_power=False)
        self.bind()
        self.check_both()

    def test_output_pin_cannot_override_its_capacitance(self):
        marker = 'direction : output;'
        error = 'capacitance override'
        for decl in ('capacitance : 0.008;', 'capacitance : -0.025;', 'capacitance : 0;', 'capacitance : 1e90;',
                     'rise_capacitance : 0.008;', 'fall_capacitance : 0.008;',
                     'rise_capacitance_range (0.001, 0.002);', 'fall_capacitance_range (0.001, 0.002);'):
            for names in ((self.view,), self.pair):
                with self.subTest(decl=decl, modes=names):
                    self.bind_both(names, marker, marker + ' ' + decl)
                    self.check_both(error)
                    self.check_both(error, with_power=False)
        # The library default would load every output pin without an own capacitance.
        for decl in ('default_output_pin_cap : 0.008;', 'default_inout_pin_cap : 0.008;'):
            with self.subTest(decl=decl):
                self.bind_both(self.pair, '  nom_process', '  ' + decl + '\n  nom_process')
                self.check_both(error)
                self.check_both(error, with_power=False)
        # The 32 fF rating on Y and the input capacitance on A are the generated model.
        self.assertIn('max_capacitance : 0.032;', self.views[self.view])
        self.bind()
        self.check_both()

    def test_supply_rails_match_the_corner_and_ground(self):
        marker = '  cell (CLKBUF_X4) {'
        output = 'direction : output;'

        def mapped(value, rail='VDD'):
            return marker.replace('  cell', f'  voltage_map ({rail}, {value});\n  cell')

        # Matching single-supply bindings, with and without the output rail binding, stay accepted.
        for names in ((self.view,), self.pair):
            for value in ('0.9', '0.90'):
                self.bind_both(names, marker, mapped(value))
                self.check_both()
                self.bind_both(names, output, output + ' related_power_pin : VDD; related_ground_pin : VSS;',
                               parents=self.change(self.parents, names, marker, mapped(value)),
                               views=self.change(self.views, names, marker, mapped(value)))
                self.check_both()
        self.bind_both(self.pair, marker, mapped('0', 'VSS'))
        self.check_both()
        self.bind_both(self.pair, output, output + ' related_power_pin : VDD;')
        self.check_both()
        error = 'voltage_map'
        for decl, rail_error in ((mapped('0'), error), (mapped('1.8'), error), (mapped('0.91'), error),
                                 (mapped('-0.9'), error), (mapped('1e90'), error), (mapped('0.5', 'VSS'), error),
                                 (mapped('0.9', 'VSS'), error), (mapped('0', 'VDDX'), error),
                                 (mapped('VDD'), error), (marker.replace('  cell', '  voltage_map (VDD);\n  cell'), error)):
            for names in ((self.view,), self.pair):
                with self.subTest(decl=decl, modes=names):
                    for extra in ('', output + ' related_power_pin : VDD;'):
                        parents = self.change(self.parents, names, marker, decl)
                        views = self.change(self.views, names, marker, decl)
                        if extra:
                            parents = self.change(parents, names, output, extra)
                            views = self.change(views, names, output, extra)
                        self.bind(parents=parents, views=views)
                        self.check_both(rail_error)
                        self.check_both(rail_error, with_power=False)
        for old, new in ((output, output + ' related_power_pin : VSS;'), (output, output + ' related_power_pin : VDDX;'),
                         (output, output + ' related_ground_pin : VDD;'), (output, output + ' related_ground_pin : GND;'),
                         ('direction : input;', 'direction : input; related_power_pin : VSS;')):
            with self.subTest(change=new):
                self.bind_both(self.pair, old, new)
                self.check_both('related_(power|ground)_pin')
                self.check_both('related_(power|ground)_pin', with_power=False)
        for old, new in (('voltage_name : "VDD"', 'voltage_name : "VSS"'), ('primary_ground', 'primary_power'),
                         ('primary_power', 'primary_ground'), ('pg_type : primary_ground;', 'pg_type : other;')):
            with self.subTest(pg=new):
                self.bind_both(self.pair, old, new)
                self.check_both('pg_pin')
        self.bind_both(self.pair, 'pin (A) {', 'voltage_map (VDD, 0);\n    pin (A) {')
        self.check_both('voltage_map belongs to the library')
        self.bind()
        self.check_both()

    def test_unequal_rise_and_fall_slews_cannot_cancel(self):
        from fractions import Fraction

        error = 'cancellation margin'
        # Signed control: the two edge minima stay far above four steps of the larger magnitude.
        self.bind_energies('0.001', '-0.0005')
        self.check_both()
        # Each aligned pair is +0.0005 or +0.001 pJ, but the rise lookup at a low slew and
        # the fall lookup at a high slew sum to zero in OpenSTA.
        overrides = {(slew, load): ('0.002', '-0.001') for slew in self.grid.slews_ps if slew >= 40
                     for load in self.grid.loads_ff}
        self.bind_energies('0.001', '-0.0005', overrides)
        self.check_both(error)
        # The same cancellation through a single load column, and a rising or falling ramp over slews.
        self.bind_energies('0.001', '-0.0005', {(slew, 4): ('0.002', '-0.001') for slew in self.grid.slews_ps[3:]})
        self.check_both(error)
        self.bind_energies('0.001', '-0.0005', {(slew, load): ('0.0015', '-0.001') for slew in self.grid.slews_ps[:1]
                                                for load in self.grid.loads_ff})
        self.check_both(error)
        # Direct bound over a 2 x 2 grid: aligned sums are positive, minima are not.
        unit = Fraction(1, 2**50)
        handoff._check_energy_margin(([unit]*4, [-unit/2]*4), 2)
        handoff._check_energy_margin(([unit, unit, 2*unit, 2*unit], [-unit/2, -unit/2, -unit/4, -unit/4]), 2)
        with self.assertRaisesRegex(ValueError, error):
            handoff._check_energy_margin(([unit, unit, 2*unit, 2*unit], [-unit/2, -unit/2, -unit, -unit]), 2)
        with self.assertRaisesRegex(ValueError, error):
            handoff._check_energy_margin(([unit, 2*unit, 2*unit, unit], [-unit/2, -unit, -unit, -unit/2]), 2)
        # Three columns: the second interval sees the cancelling rows.
        with self.assertRaisesRegex(ValueError, error):
            handoff._check_energy_margin(([unit, unit, unit, 2*unit, 2*unit, 2*unit],
                                          [-unit/2, -unit/2, -unit/2, -unit, -unit, -unit]), 3)

    def test_load_dependent_energies_share_the_load_weight(self):
        loads = self.grid.loads_ff
        slews = self.grid.slews_ps
        # OpenSTA evaluates rise and fall at one load, so a table whose edges both
        # rise with load is safe even though a rise at one load and a fall at the
        # next would cancel if paired across columns.
        for label, base, above, split in (
                ('step at 8 fF', ('0.001', '-0.0005'), ('0.002', '-0.001'), lambda load: load >= 8),
                ('step at 26 fF', ('0.001', '-0.0005'), ('0.0015', '-0.001'), lambda load: load >= 26),
                ('positive swap', ('0.001', '1e-10'), ('1e-10', '0.001'), lambda load: load >= 26)):
            with self.subTest(label):
                self.bind_energies(*base, {(s, f): above for s in slews for f in loads if split(f)})
                self.check_both()
        # The direct bound uses column sums: 2 columns of 2 rows each.
        from fractions import Fraction

        unit = Fraction(1, 2**50)
        handoff._check_energy_margin(([unit, 2*unit, unit, 2*unit], [-unit/2, -unit, -unit/2, -unit]), 2)

    def test_timing_parent_leakage_is_converted_and_unit_checked(self):
        def edit(token, names, unit='1nW'):
            parents = {name: re.sub(r'value : [^;]+;', f'value : {token};', text) for name, text in self.parents.items()
                       if name in names}
            parents = self.parents | parents
            return {name: text.replace('leakage_power_unit : "1nW"', f'leakage_power_unit : "{unit}"')
                    if name in names else text for name, text in parents.items()}

        error = 'underflows|vanishes'
        for token, accepted in (('7e-37', False), ('8e-37', False), ('3e-36', True), ('0', True), ('0.05', True)):
            for names in ((self.view,), self.pair):
                for with_power in (False, True):
                    with self.subTest(token=token, modes=len(names), power=with_power):
                        parents = edit(token, names)
                        self.bind(parents=parents)
                        self.check_both(None if accepted else error, with_power=with_power)
        for names in ((self.view,), self.pair):
            for with_power in (False, True):
                with self.subTest(unit='1pW', modes=len(names), power=with_power):
                    self.bind(parents=edit('1e-35', names, '1pW'))
                    self.check_both('leakage_power_unit', with_power=with_power)
        # A scalar value on a timing parent needs the nW unit too.
        marker = 'cell (CLKBUF_X4) {'
        parents = self.change(self.parents, self.pair, marker, marker + '\n    cell_leakage_power : 1e-35;')
        parents = {name: text.replace('leakage_power_unit : "1nW"', 'leakage_power_unit : "1pW"')
                   for name, text in parents.items()}
        self.bind(parents=parents)
        self.check_both('leakage_power_unit', with_power=False)

    def test_positive_leakage_must_survive_binary32_watts(self):
        marker = 'cell (CLKBUF_X4) {'
        error = 'underflows|vanishes'

        def leakage(values):
            first, second = values
            return {name: self.views[name].replace('value : 2;', f'value : {first};', 1)
                    .replace('value : 4;', f'value : {second};', 1) for name in self.pair}

        def scalar(value):
            views = self.scalar_only(self.views)
            return {name: views[name].replace(marker, f'{marker}\n    cell_leakage_power : {value};', 1)
                    for name in self.pair}

        # Scalar: one converted value is enough. Grouped: the half weight at 50% duty must survive too.
        for build, value, accepted in (
                (scalar, '7e-37', False), (scalar, '8e-37', True), (scalar, '3e-36', True), (scalar, '3', True),
                (scalar, '0', True),
                (leakage, ('7e-37', '7e-37'), False), (leakage, ('8e-37', '8e-37'), False),
                (leakage, ('0', '8e-37'), False), (leakage, ('8e-37', '0'), False),
                (leakage, ('3', '7e-37'), False), (leakage, ('7e-37', '3'), False),
                (leakage, ('3e-36', '3e-36'), True), (leakage, ('0', '3e-36'), True),
                (leakage, ('3', '3'), True), (leakage, ('0', '0'), True), (leakage, ('2', '4'), True)):
            with self.subTest(build=build.__name__, value=value):
                self.bind(views=self.views | build(value))
                self.check_both(None if accepted else error)
        # A timing parent may carry scalar leakage, but a vanishing value is still refused.
        self.bind(parents=self.change(self.parents, self.pair, marker, marker + '\n    cell_leakage_power : 7e-37;'))
        self.check_both(error, with_power=False)
        self.bind(parents=self.change(self.parents, self.pair, marker, marker + '\n    cell_leakage_power : 3e-36;'))
        self.check_both(with_power=False)
