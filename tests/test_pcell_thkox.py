# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Release selection, exact tied masks and independent thick-oxide netlist checks."""

from collections import Counter
from contextlib import contextmanager
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call, patch

from checks.kit.inventory.check import scan_contents
from checks.pcells import thkox as installed_check
from checks.pcells.thkox import _check_landing_contact, _net_names, dimensions, invalid_parameters, junction_mismatches
from checks.pcells.thkox import _compare_tied_cut
from checks.pcells.thkox import _mixed_cdl, _mixed_grid, _mixed_records, _MixedUnit
from checks.pcells.thkox import _check_mixed_lvs, _mixed_control, _mixed_grid_streams, _mixed_leaf, _place_mixed_lvs
from checks.schematic.thkox import check_wiring
from generators.klayout import netlist_ref, pdk, release
from generators.pcells import thkox, zpdk45_pcells as api
from generators.pcells.tapvia import Inputs
from tests.test_pcell_library import DB, Layout


ROOT = Path(__file__).resolve().parents[1]
DEVICES = ('nfet_thkox', 'pfet_thkox')
MODULE = 'generators/pcells/thkox.py'
REGISTRAR = 'generators/pcells/zpdk45_pcells.py'


@unittest.skipUnless(release.kit_version() >= (1, 2), 'thick-oxide channels require kit 1.2')
class ThickOxideChannelShapeTests(unittest.TestCase):
    @staticmethod
    def _polygon(points):
        xs, ys = zip(*points)
        left, bottom, right, top = min(xs), min(ys), max(xs), max(ys)
        bounds = SimpleNamespace(left=left, bottom=bottom, right=right, top=top)
        corners = {(left, bottom), (right, bottom), (right, top), (left, top)}
        return SimpleNamespace(bbox=lambda: bounds, is_box=lambda: set(points) == corners)

    def test_refuses_notched_channel_with_rectangular_bounds(self):
        rectangle = self._polygon(((0, 0), (360, 0), (360, 2000), (0, 2000)))
        notched = self._polygon(((0, 0), (360, 0), (360, 2000), (355, 2000),
                                 (355, 1995), (5, 1995), (5, 2000), (0, 2000)))
        self.assertEqual(rectangle.bbox(), notched.bbox())
        gate = SimpleNamespace(each_merged=lambda: iter((rectangle,)), bbox=rectangle.bbox)
        self.assertEqual(installed_check._channel_box(gate), rectangle.bbox())
        gate = SimpleNamespace(each_merged=lambda: iter((notched,)), bbox=notched.bbox)
        with self.assertRaisesRegex(AssertionError, '^Channel shape must be a single rectangle$'):
            installed_check._channel_box(gate)


class ThickOxidePCellTests(unittest.TestCase):
    def test_default_tied_geometry_on_the_full_grid(self):
        inputs = Inputs()
        docs = api.contracts(ROOT)
        modes = release.selected_body_modes(ROOT / 'tech')
        metal = inputs.layers['metal1']['gds_layer']
        for name in DEVICES:
            lengths = Counter()
            for values in dimensions(docs[name], inputs):
                lengths[values['L']] += 1
                default = thkox.thkox(name, **values)
                tied = thkox.thkox(name, **values, body='tied')
                self.assertEqual(default, tied)
                self.assertEqual({r.layer for pads in tied.terminals.values() for r in pads}, {metal})
                self.assertEqual(tied.rectangles[-1].layer, metal)
                if 'separate' in modes:
                    separate = thkox.thkox(name, **values, body='separate')
                    self.assertEqual(tied.terminals, separate.terminals)
                    self.assertEqual(tied.rectangles[:-1], separate.rectangles)
            self.assertEqual(lengths, {180: 101, 1800: 101})

    def test_declarations_and_parameter_refusals(self):
        modes = release.selected_body_modes(ROOT / 'tech')
        lib = api.register(DB, ROOT)
        invalid = list(invalid_parameters())
        if 'separate' not in modes:
            invalid.append(('body', dict(W=1000, L=180, NF=1, M=1, body='separate'), "Invalid body: 'separate'$"))
        for name in DEVICES:
            self.assertNotIn(name, lib.declarations)
            params = {p.name: p for p in lib.layout().declarations[name].params}
            self.assertEqual(set(params), {'W', 'L', 'NF', 'M', 'body', 'dummies'})
            self.assertEqual((params['L'].type, params['L'].default, params['L'].choices),
                             ('double', 180.0, [(180, 180), (1800, 1800)]))
            self.assertEqual((params['body'].default, params['body'].choices),
                             ('tied', [(mode, mode) for mode in modes]))
            self.assertEqual((params['dummies'].default, params['dummies'].choices, params['dummies'].hidden),
                             ('off', [('off', 'off')], True))
            self.assertEqual(api.create(Layout(), name, {}).rectangles,
                             api.create(Layout(), name, {'body': 'tied'}).rectangles)
            for key, bad, reason in invalid:
                with self.subTest(device=name, key=key, values=bad):
                    with self.assertRaisesRegex(ValueError, '^' + reason):
                        api.create(Layout(), name, bad)
                    with self.assertRaisesRegex(ValueError, '^' + reason):
                        thkox.thkox(name, **bad)
            with self.assertRaisesRegex(ValueError, '^Invalid dummies:'):
                Layout().create_cell(name, 'ZPDK45', {'dummies': 'on'})

    def test_projected_registrar_and_planted_module_at_1_1(self):
        with tempfile.TemporaryDirectory() as folder:
            kit = Path(folder)
            pdk.install_inputs(kit, release.Projection(selected=(1, 1)))
            self.assertFalse((kit / MODULE).exists())
            self.assertNotIn('thkox', (kit / REGISTRAR).read_text())
            script = """
import sys
sys.path.insert(0, '.')
from generators.pcells import zpdk45_pcells
assert not {'nfet_thkox', 'pfet_thkox'}.intersection(zpdk45_pcells.contracts('.'))
"""
            def probe():
                return subprocess.run([sys.executable, '-IB', '-c', script], cwd=kit,
                                      capture_output=True, text=True)
            result = probe()
            self.assertEqual(result.returncode, 0, result.stderr)
            # The unprojected import would break this same kit before it could register.
            shutil.copyfile(ROOT / REGISTRAR, kit / REGISTRAR)
            result = probe()
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("cannot import name 'thkox'", result.stderr)
            (kit / REGISTRAR).write_text(release.installed_text(REGISTRAR, (1, 1)))
            shutil.copyfile(ROOT / MODULE, kit / MODULE)
            _, faults = scan_contents(kit, (1, 1))
            self.assertIn(MODULE, faults)


class ThickOxideCheckTests(unittest.TestCase):
    def test_placement_inventory_tied_only(self):
        self._check_placement_records(('tied',), 'tied', 404)

    def test_placement_inventory_with_separate_body(self):
        self._check_placement_records(('tied', 'separate'), 'separate', 808)

    def test_placement_inventory_refuses_boolean_count(self):
        self._check_bad_placement_field(
            'NF', True, 'NF must be an integer, got True')

    def test_placement_inventory_refuses_string_width(self):
        self._check_bad_placement_field(
            'W', '1250', "W must be a real number, got '1250'")

    def test_placement_inventory_reports_unexpected_width(self):
        for modes in (('tied',), ('tied', 'separate')):
            mode = modes[-1]
            rows = self._placement_rows(modes)
            rows[-1]['values']['W'] = 1249.0
            missing = ('pfet_thkox', mode, 1250.0, 1800, 1, 1)
            unexpected = ('pfet_thkox', mode, 1249.0, 1800, 1, 1)
            with (self.subTest(mode=mode),
                  self._score_placement_records(modes) as (score, _)):
                with self.assertRaises(installed_check._PlacementInventoryError) as caught:
                    score(rows)
                self.assertEqual(caught.exception.differences,
                                 dict(missing={missing: 1}, unexpected={unexpected: 1}, repeated={}))
                self.assertEqual(
                    str(caught.exception),
                    'Drawn placement inventory (device, body mode, W in nm, L in nm, NF, M). '
                    f'missing={{{missing!r}: 1}}, unexpected={{{unexpected!r}: 1}}, repeated={{}}',
                )

    def test_placement_inventory_diagnostic_sorts_mixed_key_types(self):
        missing = ('pfet_thkox', 'separate', 1250.0, 1800, 1, 1)
        off_grid = ('pfet_thkox', 'separate', 1249.0, 1800, 1, 1)
        string_width = ('pfet_thkox', 'separate', '1250', 1800, 1, 1)
        mixed = {off_grid: 2, string_width: 3}
        error = installed_check._PlacementInventoryError(
            missing={missing: 1}, unexpected=mixed, repeated=mixed)
        detail = f'{{{string_width!r}: 3, {off_grid!r}: 2}}'
        self.assertEqual(
            str(error),
            'Drawn placement inventory (device, body mode, W in nm, L in nm, NF, M). '
            f'missing={{{missing!r}: 1}}, unexpected={detail}, repeated={detail}',
        )

    def _check_bad_placement_field(self, field, value, diagnostic):
        modes = ('tied', 'separate')
        rows = self._placement_rows(modes)
        rows[-1]['values'][field] = value
        with (self._score_placement_records(modes) as (score, _),
              patch.object(installed_check, '_placement_inventory_control', return_value='') as control,
              self.assertRaises(AssertionError) as caught):
            score(rows)
        control.assert_not_called()
        self.assertEqual(str(caught.exception),
                         f'Drawn placement inventory row 807 (pfet_thkox, separate): {diagnostic}')

    @staticmethod
    def _placement_rows(modes):
        return [
            dict(device=device, mode=mode, values=dict(W=1000 + 2.5 * i, L=length, NF=1, M=1),
                 junctions=dict.fromkeys(('as', 'ps', 'ad', 'pd'), 0))
            for device in DEVICES for mode in modes for length in (180, 1800) for i in range(101)
        ]

    @contextmanager
    def _score_placement_records(self, modes):
        class ReachedMixedLVS(Exception):
            pass

        with (tempfile.TemporaryDirectory() as directory,
              patch.object(installed_check, 'selected_body_modes', return_value=modes),
              patch.object(installed_check.subprocess, 'run') as place,
              patch.object(installed_check, '_check_mixed_lvs', side_effect=ReachedMixedLVS)):
            root = Path(directory)
            kit = root / 'build/pdk'
            kit.mkdir(parents=True)
            for name in ('tech', 'devices'):
                (kit / name).symlink_to(ROOT / name, target_is_directory=True)
            out = root / 'results'

            def score(grid):
                place.return_value = SimpleNamespace(
                    returncode=0, stderr='', stdout=json.dumps({'grid': grid}))
                try:
                    installed_check.check(out)
                except ReachedMixedLVS:
                    return
                self.fail('Installed check did not reach mixed LVS')

            with patch.object(installed_check, 'ROOT', root):
                yield score, out

    def _check_placement_records(self, modes, fault_mode, total):
        rows = self._placement_rows(modes)
        missing = ('pfet_thkox', fault_mode, 1250.0, 1800, 1, 1)
        repeated = ('pfet_thkox', fault_mode, 1247.5, 1800, 1, 1)
        damaged = rows.copy()
        damaged[-1] = damaged[-2].copy()
        expected_groups = Counter({(device, mode): 202 for device in DEVICES for mode in modes})
        for grid in (rows, damaged):
            self.assertEqual(len(grid), total)
            self.assertEqual(Counter((row['device'], row['mode']) for row in grid), expected_groups)
        diagnostic = (
            'Drawn placement inventory (device, body mode, W in nm, L in nm, NF, M). '
            f'missing={{{missing!r}: 1}}, unexpected={{}}, repeated={{{repeated!r}: 2}}'
        )

        with self._score_placement_records(modes) as (score, out):
            # Isolate the inventory gate on the returned stream from its own control.
            with (patch.object(installed_check, '_placement_inventory_control', return_value='') as control,
                  self.assertRaises(installed_check._PlacementInventoryError) as caught):
                score(damaged)
            control.assert_not_called()
            self.assertEqual(caught.exception.differences,
                             dict(missing={missing: 1}, unexpected={}, repeated={repeated: 2}))
            self.assertEqual(str(caught.exception), diagnostic)
            score(rows)
            self.assertEqual((out / 'thkox/placement-inventory-control.log').read_text(),
                             diagnostic + '\n')
            score(rows[::-1])

    def test_tied_body_landing_still_needs_its_own_contact(self):
        for device in DEVICES:
            terminals = thkox.thkox(device, W=1250, L=180, NF=1, M=1, body='tied').terminals
            body, = terminals['B']
            source, = terminals['S']
            cuts = {pin: SimpleNamespace(inside=lambda claimed, actual=pad: claimed == actual)
                    for pin, pad in [('B', body), ('S', source)]}
            rails = _net_names(device, 'tied')
            self.assertEqual(rails['B'], rails['S'])
            _check_landing_contact('B', body, cuts)
            _check_landing_contact('S', source, cuts)
            with self.subTest(device=device), self.assertRaisesRegex(
                    AssertionError, '^B landing does not match its traced contact$'):
                _check_landing_contact('B', source, cuts)

    def test_independent_wiring_dimensions_and_selectors(self):
        directory = Path('libs')
        selectors = ['.lib libs/zpdk45_thkox.lib tt', '.lib libs/zpdk45_mc.lib tt',
                     '.lib libs/zpdk45_hvt_x.lib tt', '.end']
        for device in DEVICES:
            instance = f"Xdut d g s b {device}_x w='1012.5*1*1e-9' l='1800*1e-9' nf=1 m=1"
            baseline = '\n'.join([instance, *selectors])
            check_wiring(baseline, device, 1012.5, 1800, directory)
            check_wiring(baseline.replace("w='1012.5*1*1e-9'", 'w=+1.0125E-6'), device, 1012.5, 1800, directory)
            short_width = baseline.replace('1012.5', '1000')
            check_wiring(short_width, device, 1000, 1800, directory)
            with self.assertRaisesRegex(ValueError, "invalid SPICE number '0.00000_1'"):
                check_wiring(short_width.replace("w='1000*1*1e-9'", 'w=0.00000_1'), device, 1000, 1800, directory)
            for changed, reason in (
                (baseline.replace('d g s b', 'd g b s'), 'ordered D/G/S/B'),
                (baseline.replace('d g s b', 'g d s b'), 'ordered D/G/S/B'),
                (baseline.replace('Xdut', 'Mdut'), 'guarded Xdut'),
                (baseline.replace('s b', 's'), 'four ordered'),
                (baseline.replace(device + '_x', device), 'guarded wrapper'),
                (baseline.replace('1012.5', '1010'), 'w/l/nf/m mismatch'),
                (baseline.replace('l=\'1800', 'l=\'180'), 'w/l/nf/m mismatch'),
                (baseline.replace('nf=1', 'nf=2'), 'w/l/nf/m mismatch'),
                (baseline.replace('m=1', 'm=2'), 'w/l/nf/m mismatch'),
                (baseline.replace('thkox.lib tt', 'thkox.lib ss'), 'selector mismatch'),
                (baseline.replace(selectors[1] + '\n', ''), 'selector mismatch'),
            ):
                with self.subTest(device=device, reason=reason), self.assertRaisesRegex(ValueError, reason):
                    check_wiring(changed, device, 1012.5, 1800, directory)

    def test_junction_mismatch_identifies_only_the_changed_terminal(self):
        resolved = dict(as_=1.65e-13, ps=2.33e-6, ad=1.65e-13, pd=2.33e-6)
        resolved['as'] = resolved.pop('as_')
        self.assertEqual(junction_mismatches(resolved, resolved), [])
        self.assertEqual(junction_mismatches(dict(resolved, pd=2.34e-6), resolved), ['pd'])
        self.assertEqual(junction_mismatches({**resolved, 'as': 1.66e-13}, resolved), ['as'])


class ThickOxideMixedLVSTests(unittest.TestCase):
    def test_grid_has_every_size_and_ordered_body_mode(self):
        inputs = Inputs()
        separate = {
            'nfet_thkox': ('DN', 'GN', 'LO_MIRROR_IN', 'VSS'),
            'pfet_thkox': ('DP', 'GP', 'HI_MIRROR_OUT', 'VDDIO'),
        }
        thin = {'nfet_core', 'pfet_core', 'nfet_hvt', 'pfet_hvt'}
        for modes in (('tied', 'separate'), ('tied',)):
            banks = _mixed_grid(inputs, modes)
            self.assertEqual(len(banks), 8)
            observed = Counter()
            for bank in banks:
                self.assertEqual(Counter(unit.device for unit in bank if unit.device not in DEVICES),
                                 Counter(thin))
                self.assertEqual({(unit.device, 'tied' if unit.nets[2] == unit.nets[3] else 'separate')
                                  for unit in bank if unit.device in DEVICES},
                                 {(device, mode) for device in DEVICES for mode in modes})
                observed.update(unit for unit in bank if unit.device in DEVICES)
            expected = Counter()
            for model, (d, g, s, b) in separate.items():
                for length in (180, 1800):
                    for i in range(101):
                        width = 1000 + 2.5 * i
                        expected[_MixedUnit(model, width, length, (d, g, b, b))] += 1
                        if 'separate' in modes:
                            expected[_MixedUnit(model, width, length, (d, g, s, b))] += 1
            self.assertEqual(observed, expected)

    def test_grid_placement_writes_both_formats_for_each_frame(self):
        inputs = Inputs()
        with (tempfile.TemporaryDirectory() as directory,
              patch('checks.pcells.thkox._mixed_layout') as place,
              patch('checks.pcells.thkox._mixed_fault'),
              patch('checks.pcells.thkox._check_tied_cut_pair')):
            _place_mixed_lvs(None, None, None, inputs, Path(directory), ('tied',))

        streams = [call for call in place.call_args_list if call.args[5].stem.startswith('grid_')]
        self.assertEqual(len(streams), 16)
        self.assertEqual({call.args[5].stem: call.kwargs for call in streams}, {
            name: dict(frame=frame, flat=flat)
            for frame in range(8)
            for name, flat in ((f'grid_{frame}', False), (f'grid_{frame}_flat', True))
        })
        banks = {call.args[5].stem: call.args[4] for call in streams}
        for frame in range(8):
            self.assertIs(banks[f'grid_{frame}'], banks[f'grid_{frame}_flat'])
        defaults = {call.args[5].stem: call.kwargs for call in place.call_args_list
                    if call.args[5].stem.endswith('_default')}
        self.assertEqual(defaults, {f'{device}_default': dict(omit_body=True, expect_default=True)
                                    for device in DEVICES})

    def test_tap_cuts_use_the_matching_serialized_coupons(self):
        inputs = Inputs()
        with (tempfile.TemporaryDirectory() as directory,
              patch('checks.pcells.thkox._mixed_layout'),
              patch('checks.pcells.thkox._mixed_fault') as fault,
              patch('checks.pcells.thkox._check_tied_cut_pair') as check_pair):
            out = Path(directory)
            for modes in (('tied', 'separate'), ('tied',)):
                with self.subTest(modes=modes):
                    fault.reset_mock()
                    check_pair.reset_mock()
                    _place_mixed_lvs(None, None, None, inputs, out, modes)
                    expected = []
                    expected_pairs = []
                    for device in DEVICES:
                        pair = call(None, inputs, device, out / f'{device}_default.gds',
                                    out / f'{device}_tied_cut.gds')
                        expected.append(pair)
                        expected_pairs.append(pair)
                        if 'separate' in modes:
                            base = out / f'{device}_separate.gds'
                            expected.extend((call(None, inputs, device, base, out / f'{device}_cut.gds'),
                                             call(None, inputs, device, base, out / f'{device}_bridge.gds',
                                                  bridge=True)))
                    self.assertEqual(fault.call_args_list, expected)
                    self.assertEqual(check_pair.call_args_list, expected_pairs)

    def test_tied_cut_reports_the_shape_cell_and_layer(self):
        inputs = Inputs()
        for event, side, cell, datatype in (
            ('text', 'b', 'TOP', 1),
            ('box', 'b', 'IO_LEAF', 0),
            ('text', 'a', 'IO_LEAF', 1),
            (None, None, None, None),
        ):
            with self.subTest(event=event, side=side, cell=cell):
                db, good, faulty = Mock(), Mock(), Mock()
                diff = db.LayoutDiff.return_value
                contacts = Mock()
                empty = Mock(is_empty=lambda: True)
                db.Region.return_value.__sub__ = Mock(return_value=empty)
                contacts.__and__ = Mock(return_value=empty)

                def compare(*args):
                    if event:
                        diff.layer_index_b.return_value = 0 if side == 'b' else -1
                        getattr(diff, f'cell_{side}').return_value = SimpleNamespace(name=cell)
                        getattr(diff, f'layer_info_{side}').return_value = SimpleNamespace(layer=11, datatype=datatype)
                        getattr(diff, f'on_begin_{event}_differences')()
                    return False

                diff.compare.side_effect = compare
                with (patch('checks.pcells.thkox._mixed_io_leaf'),
                      patch('checks.pcells.thkox.region', return_value=contacts),
                      self.assertRaises(AssertionError) as error):
                    _compare_tied_cut(db, inputs, 'nfet_thkox', good, faulty, dict(B=Mock(), S=Mock()))

                expected = 'nfet_thkox: tied-cut layout differs beyond B contact removal'
                if event:
                    expected += f' in cell {cell} on layer 11/{datatype}'
                self.assertEqual(str(error.exception), expected)
                diff.compare.assert_called_once_with(good, faulty.dup.return_value,
                                                     db.LayoutDiff.DontSummarizeMissingLayers, 0)

    def test_grid_comparison_requires_all_distinct_streams(self):
        inputs = Inputs()
        modes = ('tied',)
        streams = list(_mixed_grid_streams(_mixed_grid(inputs, modes)))
        other_streams = [stream for stream in streams if stream[2] != 'grid_7_flat']
        _, _, name, units = next(stream for stream in streams if stream[2] == 'grid_7_flat')
        duplicate_frame = [*other_streams, (7, False, name, units)]

        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory)
            kit = out / 'pdk'
            lvs = kit / 'libs.tech/klayout/lvs'
            lvs.mkdir(parents=True)
            for filename in ('zpdk45_lvs.rb', 'zpdk45.lvs', 'zpdk45_reference.py'):
                (lvs / filename).touch()
            with (patch('generators.pcells.tapvia.Inputs', return_value=inputs),
                  patch('tools.zpdk45_lvs.deck', return_value=lvs / 'zpdk45.lvs'),
                  patch('checks.pcells.thkox._mixed_compare') as compare):
                for selected, outcomes in ((modes, (21, 2, 2)), (('tied', 'separate'), (23, 10, 4))):
                    with self.subTest(modes=selected):
                        compare.reset_mock()
                        counts = _check_mixed_lvs(out, kit, selected)
                        self.assertEqual(tuple(counts['lvs_' + key] for key in ('matches', 'mismatches', 'refusals')),
                                         outcomes)
                        self.assertEqual(counts['lvs_grid_hierarchical_frames'], 8)
                        self.assertEqual(counts['lvs_grid_flat_frames'], 8)
                        calls = {c.args[3]: c for c in compare.call_args_list}
                        self.assertEqual({name for name in calls if name.startswith('grid_')},
                                         {stream[2] for stream in streams})
                        expected_refusals = set()
                        for device in DEVICES:
                            cases = [(f'{device}_tied_cut', f'{device}_default')]
                            if 'separate' in selected:
                                cases.append((f'{device}_cut', f'{device}_separate'))
                            for cut, clean in cases:
                                expected_refusals.add(cut)
                                self.assertEqual(calls[cut], call(out, kit, inputs, cut, cut, calls[clean].args[5],
                                                                 None, reverse_thin=False, cause='IO_TAP_CONTACT'))
                        self.assertEqual({name for name, c in calls.items() if c.kwargs['cause']}, expected_refusals)
                for fault, plan in (('missing comparison', other_streams), ('duplicate frame', duplicate_frame)):
                    with (self.subTest(fault=fault),
                          patch('checks.pcells.thkox._mixed_grid_streams', return_value=plan),
                          self.assertRaisesRegex(AssertionError, r'grid stream coverage.*grid_7_flat')):
                        _check_mixed_lvs(out, kit, modes)

    def test_skipped_grid_write_cannot_leave_a_stale_stream(self):
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory)
            stale = out / 'grid_7_flat.gds'
            stale.write_bytes(b'old stream')

            def place(db, api, thkox, inputs, units, path, **options):
                if path != stale:
                    path.write_bytes(b'new stream')

            with (patch('checks.pcells.thkox._mixed_layout', side_effect=place),
                  patch('checks.pcells.thkox._mixed_fault'),
                  patch('checks.pcells.thkox._check_tied_cut_pair')):
                _place_mixed_lvs(None, None, None, Inputs(), out, ('tied',))
            self.assertEqual((out / 'grid_7.gds').read_bytes(), b'new stream')
            with self.assertRaises(FileNotFoundError):
                stale.read_bytes()

    def test_mixed_default_checks_the_arguments_at_the_pcell_call(self):
        db, layout = Mock(), Mock()
        generator = Mock(return_value=SimpleNamespace(terminals={}))
        inputs = Inputs()
        parameters = dict(W=1000, L=180, NF=1, M=1)
        for device in DEVICES:
            unit = _mixed_control(device, 'tied')
            _mixed_leaf(db, None, generator, inputs, layout, unit, 0, True, expect_default=True)
            layout.create_cell.assert_called_with(device, 'ZPDK45', parameters)
            with self.assertRaisesRegex(AssertionError, f'{device}: default PCell call included body'):
                _mixed_leaf(db, None, generator, inputs, layout, unit, 0, False, expect_default=True)
            layout.create_cell.assert_called_with(device, 'ZPDK45', dict(parameters, body='tied'))

    def test_hierarchical_cdl_keeps_parallel_units_and_thin_reversal(self):
        io = _MixedUnit('pfet_thkox', 1002.5, 1800, ('DP', 'GP', 'HI_MIRROR_OUT', 'VDDIO'))
        thin = _MixedUnit('pfet_hvt', 1000, 180, ('OUT', 'GATE', 'SRC', 'VCORE'))
        units = (io, io, thin)
        for reverse in (False, True):
            cdl = _mixed_cdl(units, reverse_thin=reverse)
            self.assertEqual(cdl.count('.subckt'), 3)
            spec, ignored = netlist_ref.parse_hierarchical(cdl, 'TOP')
            self.assertEqual(ignored, [])
            self.assertEqual({n for n, in spec['expected_nets']},
                             {'DP', 'GP', 'LO_MIRROR_IN', 'HI_MIRROR_OUT', 'VDDIO', 'VSS',
                              'VCORE', 'OUT', 'GATE', 'SRC'})
            first, second, third = spec['devices']
            for device in (first, second):
                self.assertEqual(device['device'], 'pfet_thkox')
                self.assertEqual(device['terminals'], dict(zip('DGSB', io.nets)))
                self.assertEqual(device['parameters'], dict(W=1002.5, L=1800, NF=1, M=1))
            self.assertNotEqual(first['name'], second['name'])
            self.assertEqual(third['device'], 'pfet_hvt')
            self.assertEqual(third['terminals'], dict(D='SRC' if reverse else 'OUT', G='GATE',
                                                     S='OUT' if reverse else 'SRC', B='VCORE'))

    def test_expected_records_keep_io_order_and_exact_unit_counts(self):
        dbu = Inputs().dbu_nm
        io = _MixedUnit('nfet_thkox', 1002.5, 1800, ('DN', 'GN', 'LO_MIRROR_IN', 'VSS'))
        thin = _MixedUnit('nfet_core', 1000, 180, ('OUT', 'GATE', 'SRC', 'VSS'))
        io_record = ('nfet_thkox', 2005, 3600, 1, 1, *io.nets)
        parallel = _mixed_records((io, io, thin), dbu)
        self.assertEqual(parallel[io_record], 2)
        self.assertEqual(parallel - _mixed_records((io, thin), dbu), Counter({io_record: 1}))

        reversed_thin = thin._replace(nets=('SRC', 'GATE', 'OUT', 'VSS'))
        self.assertEqual(parallel, _mixed_records((io, io, reversed_thin), dbu))
        for nets in (('LO_MIRROR_IN', 'GN', 'DN', 'VSS'), ('DN', 'GN', 'VSS', 'LO_MIRROR_IN')):
            swapped = _mixed_records((io._replace(nets=nets), io, thin), dbu)
            self.assertEqual(parallel - swapped, Counter({io_record: 1}))
            self.assertEqual(swapped - parallel, Counter({io_record[:5] + nets: 1}))
