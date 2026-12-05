# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check the sealed OpenRCX tables and exercise the independent native gate."""

import sys
sys.dont_write_bytecode = True
from env.python_requirement import require_python
require_python()

from dataclasses import replace
from decimal import Decimal
from hashlib import sha256
from itertools import islice
import json
from math import isclose
import os
from pathlib import Path
import stat
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from checks.common import single_thread_env
from generators.digital.techlef.generate import generate as generate_tech_lef
from tools import v22_openrcx_rules as rcx


METALS = tuple(f'metal{level}' for level in range(1, 11))
VIAS = tuple(f'via{level}' for level in range(1, 10))


class RulesTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        work = Path(cls.enterClassContext(TemporaryDirectory(prefix='openrcx-test-')))
        cls.generated = {}
        for seed in ('1', '42'):
            base = work / seed
            command = [sys.executable, '-B', '-c', '''\
from pathlib import Path
import sys
from tools.v22_openrcx_rules import generate_openrcx_rules
for corner in sys.argv[2:]:
    generate_openrcx_rules(Path(sys.argv[1]) / corner / 'tested.rules', corner)
''', str(base), *rcx.SELECTORS] if seed == '1' else [
                sys.executable, '-B', '-m', 'tools.v22_openrcx_rules', 'generate', str(base / 'typ' / 'tested.rules')]
            process = subprocess.run(command, cwd=rcx.ROOT, text=True, capture_output=True, timeout=1800,
                                     env=single_thread_env(extra={'PYTHONHASHSEED': seed}))
            if process.returncode:
                raise AssertionError(process.stdout + process.stderr)
            cls.generated[seed] = base
        cls.typ = cls.generated['1'] / 'typ' / 'tested.rules'
        cls.data = cls.typ.read_bytes()
        cls.seal = rcx.verify_rules_manifest(cls.typ)
        cls.typ_model = rcx.parse_openrcx_rules(cls.typ)

    def scratch(self):
        return Path(self.enterContext(TemporaryDirectory(prefix='openrcx-control-')))

    def write_control(self, data, *, reseal):
        path = self.scratch() / 'control.rules'
        path.write_bytes(data)
        seal = {**self.seal, 'openrcx_rules_sha256': sha256(data).hexdigest()} if reseal else self.seal
        path.with_name(rcx.MANIFEST).write_text(json.dumps(seal), encoding='ascii')
        return path

    def transform_rows(self, transform):
        lines = self.data.decode('ascii').splitlines()
        remaining = 0
        for index, line in enumerate(lines):
            words = line.split()
            if len(words) == 3 and words[0] == 'Metal':
                layer, family = int(words[1]), words[2]
            elif words[:2] == ['DIST', 'count']:
                remaining = int(words[2])
                width = float(words[4])
            elif remaining:
                lines[index] = transform(layer, family, width, words)
                remaining -= 1
        return ('\n'.join(lines) + '\n').encode('ascii')

    def test_round_trip(self):
        tech = rcx._technology(rcx._inputs())
        model = self.typ_model
        self.assertEqual(model.corner, 'typ')
        self.assertEqual(tuple(model.widths_um), tuple(range(1, 11)))
        self.assertEqual(tuple(model.vias), VIAS)
        self.assertEqual(self.seal['schema_version'], 1)
        self.assertEqual(self.seal['corner'], 'typ')
        for field, value in rcx._inputs().items():
            self.assertEqual(self.seal[f'{field}_sha256'], sha256(value).hexdigest())
        self.assertEqual(self.seal['openrcx_rules_sha256'], sha256(self.data).hexdigest())
        self.assertGreater(self.seal['mesh_convergence_max_pct'], 0.)
        self.assertLessEqual(self.seal['mesh_convergence_max_pct'], 1.)
        for level, metal in enumerate(tech.metals, 1):
            widths = tuple(w / 1000 for w in metal.widths)
            self.assertEqual(model.widths_um[level], widths)
            for width in widths:
                self.assertAlmostEqual(model.resistance[level, 0, width, 0, 0] * width * 1000, metal.sheet)
                isolated, fringe, _ = model.capacitance[level, 'OVER', 0, 0, width, rcx.ISOLATED_UM]
                self.assertEqual(isolated, 0.)
                self.assertGreater(fringe, 0.)
                for gap in (g / 1000 for g in metal.gaps):
                    cc, cg, _ = model.capacitance[level, 'OVER0', 0, 0, width, gap]
                    self.assertGreater(cc, 0.)
                    self.assertGreater(cg, 0.)
        for via in tech.vias:
            self.assertEqual(model.vias[via.name], via.ohms)
        lef = generate_tech_lef()
        self.assertEqual(tuple(line.split()[1] for line in lef.splitlines() if line.startswith('LAYER metal')),
                         METALS)
        units, = (int(line.split()[2]) for line in lef.splitlines() if line.lstrip().startswith('DATABASE MICRONS '))
        cuts = tuple(via.name.upper() + '_' for via in tech.vias)
        aliases = {line.split()[1] for line in lef.splitlines()
                   if line.startswith('VIA ') and line[4:].startswith(cuts)}
        self.assertEqual(set(model.via_aliases), aliases)
        for alias in sorted(aliases):
            body = lef.split(f'\nVIA {alias}\n', 1)[1].split(f'\nEND {alias}\n', 1)[0]
            rects = [tuple(map(Decimal, line.split()[1:5])) for line in body.splitlines() if 'RECT' in line]
            x0, y0, x1, y1 = zip(*rects, strict=True)
            self.assertEqual(model.via_aliases[alias], ((max(x1) - min(x0)) * units, (max(y1) - min(y0)) * units))
        missing_distance = self.write_control(self.data.replace(b'DIST count 15', b'DIST count 14', 1), reseal=True)
        with self.assertRaisesRegex(ValueError, 'Invalid OpenRCX rules'):
            rcx.parse_openrcx_rules(missing_distance)

    def test_corner_ordering(self):
        low, typ, high = (rcx.parse_openrcx_rules(self.generated['1'] / corner / 'tested.rules')
                          for corner in ('min', 'typ', 'max'))
        for key in typ.resistance:
            self.assertLess(low.resistance[key], typ.resistance[key])
            self.assertLess(typ.resistance[key], high.resistance[key])
        for key in typ.capacitance:
            for component in range(3):
                a, b, c = (model.capacitance[key][component] for model in (low, typ, high))
                if b == 0:
                    self.assertEqual((a, c), (0., 0.))
                else:
                    self.assertLess(a, b)
                    self.assertLess(b, c)
        for via in typ.vias:
            self.assertLess(low.vias[via], typ.vias[via])
            self.assertLess(typ.vias[via], high.vias[via])

    def test_determinism_and_permissions(self):
        other = self.generated['42'] / 'typ' / 'tested.rules'
        self.assertEqual(self.data, other.read_bytes())
        self.assertEqual(self.typ.with_name(rcx.MANIFEST).read_bytes(), other.with_name(rcx.MANIFEST).read_bytes())
        for rules in (self.typ, other):
            for path in (rules, rules.with_name(rcx.MANIFEST)):
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o644)

    @staticmethod
    def scale_metal2_cap(layer, family, width, words):
        if layer == 2 and family != 'RESOVER':
            words[1:3] = [str(float(value) * 1.25) for value in words[1:3]]
        return ' '.join(words)

    def test_corrupted_rules_cap(self):
        path = self.write_control(self.transform_rows(self.scale_metal2_cap), reseal=True)
        rcx.verify_rules_manifest(path)
        with self.assertRaisesRegex(ValueError, 'cap_correlation_exceeded: metal2'):
            rcx.correlate_with_native_rcx(path)

    def test_swapped_layer_res(self):
        model = self.typ_model
        sheet = {level: model.resistance[level, 0, width, 0, 0] * width * 1000
                 for level, (width, *_) in model.widths_um.items()}

        def swap(layer, family, width, words):
            if layer in (1, 4):
                words[-1] = str(sheet[5 - layer] / (width * 1000))
            return ' '.join(words)

        path = self.write_control(self.transform_rows(swap), reseal=True)
        rcx.verify_rules_manifest(path)
        with self.assertRaisesRegex(ValueError, 'res_correlation_exceeded: metal1'):
            rcx.correlate_with_native_rcx(path)

    def test_stale_manifest_digest(self):
        changed = bytes([self.data[0] ^ 1]) + self.data[1:]
        path = self.write_control(changed, reseal=False)
        with self.assertRaisesRegex(ValueError, 'stale_manifest_digest: openrcx_rules_sha256'):
            rcx.verify_rules_manifest(path)
        with self.assertRaisesRegex(ValueError, 'stale_manifest_digest'):
            rcx.correlate_with_native_rcx(path)

    def test_native_spef_overwrite_attempt(self):
        work = self.scratch()
        native, alternate = work / 'out.spef', work / 'out.openrcx.spef'
        native.write_bytes(b'canonical routed SPEF')
        with self.assertRaisesRegex(ValueError, 'must end in'):
            rcx.validate_openrcx_spef_path(native)
        self.assertEqual(rcx.validate_openrcx_spef_path(alternate), alternate)
        for link in (alternate.symlink_to, lambda target: os.link(target, alternate)):
            link(native)
            with self.assertRaisesRegex(ValueError, 'unaliased'):
                rcx.validate_openrcx_spef_path(alternate)
            alternate.unlink()
        self.assertEqual(native.read_bytes(), b'canonical routed SPEF')

    def test_native_and_fvm_correlation(self):
        report = rcx.correlate_with_native_rcx(self.typ)
        self.assertEqual(report['corner'], 'typ')
        self.assertEqual(report['mesh_convergence_max_pct'], self.seal['mesh_convergence_max_pct'])
        self.assertEqual(set(report['layers']), {*METALS, 'via'})
        self.assertEqual(report['layers']['via']['nets'], len(VIAS))
        for layer in METALS:
            row = report['layers'][layer]
            self.assertEqual(row['nets'], 22)
            self.assertLessEqual(row['r_native_bias_pct']['max_abs_pct'], 1.)
            self.assertLessEqual(row['c_total_fvm_bias_pct']['max_abs_pct'], 5.)
            self.assertLessEqual(row['c_total_native_bias_pct']['max_abs_pct'], 10.)
            self.assertLessEqual(row['c_c_native_bias_pct']['max_abs_pct'], 10.)
        self.assertGreater(report['nets']['metal2_1w_1']['n0']['c_c_F'], 0.)
        self.assertEqual(report['nets']['metal2_1w_isolated']['n0']['c_c_F'], 0.)
        controls = self.check_live_spef(report)
        print(json.dumps({key: report[key] for key in ('mesh_convergence_max_pct', 'layers', 'openroad')},
                         sort_keys=True), flush=True)
        print(json.dumps(controls, sort_keys=True), flush=True)

    def check_live_spef(self, report):
        live = report['openroad']
        self.assertEqual(live['status'], 'parsed')
        self.assertTrue(live['version'])
        self.assertEqual(live['resistance_scope'], 'min_width_only')
        self.assertEqual(
            live['openroad_scope'],
            'isolated minimum-width wires (no same-layer neighbour and no metal on another layer above or below) '
            'and 1×/1× minimum-width via routes (arms 128 wire widths long)',
        )
        limitations = live['known_binary_limitations']
        self.assertIn('calcRes0', ' '.join(limitations))
        self.assertIn(
            'OpenRCX 2.0 capacitance on via routes that are not 1× on both metals depends on which end drives '
            'the net and reads up to 22.5% low (straight single-via routes, '
            'including −18.8% on 4×/4× equal-width vias).',
            limitations,
        )
        self.assertIn(
            'Native v1.5 RCX remains canonical for wide wires and for every via route that is not 1× on both metals.',
            limitations,
        )
        self.assertIn(
            'The rules switch the OpenRCX diagonal model off, so OpenROAD ignores signal wires on other layers '
            'that run parallel to a wire. A minimum-width wire over or under minimum-pitch parallel wires reads '
            '14% to 31% low against native RCX two layers apart and up to 56% low on adjacent layers. '
            'Native v1.5 RCX remains canonical for every net with signal wires on another layer above or below it.',
            limitations,
        )
        wires = {f'{layer}_{factor}w_isolated': factor for layer in METALS for factor in (1, 2, 4)}
        vias = {f'{via}_1w' for via in VIAS}
        expected = wires.keys() | vias
        self.assertEqual(live['spef_nets'], len(expected))
        self.assertEqual(set(live['nets']), expected)
        for name in sorted(expected):
            with self.subTest(net=name):
                row = live['nets'][name]
                self.assertEqual(row['r_in_scope'], wires.get(name, 1) == 1)
                if row['r_in_scope']:
                    self.assertLessEqual(abs(row['r_native_bias_pct']), 1.)
                else:
                    self.assertAlmostEqual(row['r_ohm'] / row['native_r_ohm'], wires[name], delta=0.01)
                self.assertLessEqual(abs(row['c_total_native_bias_pct']), 10.)

        tech = rcx._technology(rcx._inputs())
        wire_coupons = tuple(coupon for coupon in rcx._coupons(tech) if coupon.name in wires)
        coupons = (*wire_coupons, *rcx._via_coupons(tech, minimum_width=True))
        native = {name: {'n0': (row['native_r_ohm'], rcx.Capacitance(row['native_c_total_F'], 0.))}
                  for name, row in live['nets'].items()}
        prefix = Path(os.environ.get('TOOLS_PREFIX') or Path(sys.executable).parent.parent).resolve()
        work = self.scratch()
        # Feed the modified model to OpenROAD before applying the SPEF gate.
        # The independent rules-table checker already has its own negative control.
        corrupted = self.transform_rows(self.scale_metal2_cap)
        with self.assertRaisesRegex(ValueError, 'openroad_cap_correlation_exceeded: metal2_1w_isolated') as exc:
            rcx._live_openroad(prefix, tech, corrupted, coupons, native, work)
        controls = {'corrupted_live_cap': str(exc.exception)}

        for change_min_width in (False, True):
            def scale_resover(layer, family, width, words):
                minimum = self.typ_model.widths_um[layer][0]
                if family == 'RESOVER' and (width == minimum) == change_min_width:
                    words[-1] = str(3 * float(words[-1]))
                return ' '.join(words)

            changed_rules = self.transform_rows(scale_resover)
            if change_min_width:
                with self.assertRaisesRegex(ValueError, 'openroad_res_correlation_exceeded: metal1_1w_isolated') as exc:
                    rcx._live_openroad(prefix, tech, changed_rules, coupons, native, work)
                controls['corrupted_live_res'] = str(exc.exception)
            changed = rcx._extract_openroad(prefix, tech, changed_rules, wire_coupons, work)
            multiplier = 3 if change_min_width else 1
            for name, row in changed['nets'].items():
                with self.subTest(net=name, min_width_tripled=change_min_width):
                    self.assertAlmostEqual(row['r_ohm'] / live['nets'][name]['r_ohm'], multiplier, delta=0.0001)
                    self.assertEqual(row['c_total_F'], live['nets'][name]['c_total_F'])
            controls['min_width_tripled' if change_min_width else 'wide_widths_tripled'] = {
                name: row['r_ohm'] for name, row in changed['nets'].items()}
        return controls


class BaseSweepShardTests(unittest.TestCase):
    def check_shard(self, index):
        tech = rcx._technology(rcx._inputs())
        cases = tuple(dict.fromkeys(rcx._sections(tech)))
        count = rcx.BASE_SWEEP_SHARDS
        expected = cases[index::count]
        self.assertTrue(expected)
        if rcx.SWEEP_STORE_ENV not in os.environ:
            others = [cases[other::count] for other in range(count) if other != index]
            self.assertTrue(set(expected).isdisjoint(case for shard in others for case in shard))
            self.assertEqual(len(expected) + sum(map(len, others)), len(cases))
            return
        values, delta = rcx.solve_base_sweep_shard(tech, index, count)
        self.assertEqual(tuple(values), expected)
        self.assertLessEqual(delta, rcx.MAX_MESH_DELTA)

    def test_base_sweep_shard_0(self):
        self.check_shard(0)

    def test_base_sweep_shard_1(self):
        self.check_shard(1)

    def test_base_sweep_shard_2(self):
        self.check_shard(2)

    def test_base_sweep_shard_3(self):
        self.check_shard(3)

    def test_base_sweep_shard_4(self):
        self.check_shard(4)

    def test_base_sweep_shard_5(self):
        self.check_shard(5)

    def test_base_sweep_shard_6(self):
        self.check_shard(6)

    def test_base_sweep_shard_7(self):
        self.check_shard(7)


class MeshTests(unittest.TestCase):
    def test_unqualified_mesh_refuses(self):
        with patch.object(rcx, '_field', side_effect=lambda _, resolution: rcx.Capacitance(resolution, 0.)):
            with self.assertRaisesRegex(ValueError, 'mesh_convergence_exceeded'):
                rcx._qualify('nonconverging section')

    def test_direct_fvm_determinism_across_hash_seeds(self):
        fixture = '''\
from itertools import islice
from tools import v22_openrcx_rules as rcx
for section in islice(rcx._sections(rcx._technology(rcx._inputs())), 2):
    cap, delta = rcx._qualify(section)
    print(cap.ground.hex(), cap.mutual.hex(), delta.hex())
'''
        results = []
        for seed in ('1', '42'):
            env = single_thread_env(extra={'PYTHONHASHSEED': seed})
            env.pop(rcx.SWEEP_STORE_ENV, None)
            result = subprocess.run([sys.executable, '-B', '-c', fixture], cwd=rcx.ROOT,
                                    check=True, env=env, capture_output=True, timeout=30)
            results.append(result.stdout)
        self.assertEqual(len(results[0].splitlines()), 2)
        self.assertEqual(*results)


class SweepStoreTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tech = rcx._technology(rcx._inputs())
        cls.cases = tuple(islice(rcx._sections(cls.tech), 4))

    def scratch(self):
        return Path(self.enterContext(TemporaryDirectory()))

    def use_store(self, path):
        return patch.dict(os.environ, {rcx.SWEEP_STORE_ENV: str(path)})

    def test_base_sweep_preserves_exact_values(self):
        local = rcx._qualified_sweep_local
        local.cache_clear()
        self.addCleanup(local.cache_clear)
        tech = rcx._technology(rcx._inputs())
        cases = tuple(dict.fromkeys(rcx._sections(tech)))[:9]

        def exact(result):
            values, delta = result
            return [(section, cap.ground.hex(), cap.mutual.hex()) for section, cap in values.items()], delta.hex()

        with (patch.dict(os.environ), patch.object(rcx, '_sections', return_value=cases),
              patch.object(rcx, 'ProcessPoolExecutor', side_effect=AssertionError('unexpected process pool'))):
            os.environ.pop(rcx.SWEEP_STORE_ENV, None)
            with patch.object(rcx, 'job_budget', return_value=2):
                direct = exact(rcx._qualified_sweep(tech))
            with self.use_store(self.scratch()):
                rcx.solve_base_sweep_shard(tech, 0)
                self.assertEqual(exact(rcx._qualified_sweep(tech)), direct)
                with patch.object(rcx, '_qualify', side_effect=AssertionError('unexpected solve')):
                    self.assertEqual(exact(rcx._qualified_sweep(tech)), direct)

    def test_refuses_unsafe_store_paths(self):
        root = self.scratch()
        link, regular = root / 'link', root / 'regular'
        link.symlink_to(root, target_is_directory=True)
        regular.touch()
        shared = root / 'shared'
        shared.mkdir()
        private = root / 'nested' / 'private'
        private.parent.mkdir()
        private.mkdir(mode=0o700)
        for path in ('', link, f'{link}/', regular, root / 'missing', link / 'nested/private',
                     shared / '..' / 'nested/private', 'nested/private'):
            with self.subTest(path=path), self.use_store(path), self.assertRaises(ValueError):
                rcx._open_sweep_store()
        for mode in (0o755, 0o775, 0o777):
            shared.chmod(mode)
            with self.subTest(mode=oct(mode)), self.use_store(shared), self.assertRaises(ValueError):
                rcx._open_sweep_store()

    def test_refuses_corrupt_shard(self):
        root = self.scratch()
        items = self.cases[:1]
        key = rcx._sweep_cache_key(self.tech, items)
        with self.use_store(root), rcx._sweep_store() as store:
            rcx._cooperative_sweep(store, 'base', self.tech, items,
                                   lambda _: (rcx.Capacitance(1.0, 0.0), 0.5), 1)
            shard = root / key / 'base-00-of-01.json'
            for corrupted in ('[', '{}', '[]', '[[1.0, 0.0]]', '[[true, 0.0, 0.5]]',
                              '[[NaN, 0.0, 0.5]]', '[[1.0, 1e999, 0.5]]',
                              '[[1.0, 0.0, 1.01]]', '[[1.0, 0.0, -0.5]]'):
                with (self.subTest(corrupted=corrupted),
                      self.assertRaisesRegex(ValueError, 'Invalid OpenRCX sweep shard')):
                    shard.write_text(corrupted, encoding='utf-8')
                    rcx._cooperative_sweep(store, 'base', self.tech, items,
                                           lambda _: self.fail('unexpected solve'), 1)

    def test_refuses_mutual_capacitance_inconsistent_with_base_geometry(self):
        root = self.scratch()
        items = self.cases[:2]
        with self.use_store(root), patch.object(rcx, '_sections', return_value=items):
            rcx.solve_base_sweep_shard(self.tech, 0, shard_count=1)
            shard = root / rcx._sweep_cache_key(self.tech, items) / 'base-00-of-01.json'
            valid = json.loads(shard.read_bytes())
            self.assertIsNone(items[0].gap)
            self.assertIsNotNone(items[1].gap)
            for index, ground, mutual in ((0, 1.0, 1.0), (1, 1.0, 0.0), (1, 1.0, -0.5),
                                          (0, 0.0, 0.0), (1, -0.5, 1.0), (1, 1e308, 1e308)):
                with self.subTest(index=index, ground=ground, mutual=mutual):
                    rows = valid.copy()
                    rows[index] = [ground, mutual, 0.5]
                    shard.write_text(json.dumps(rows), encoding='utf-8')
                    with (patch.object(rcx, '_qualify', side_effect=AssertionError('unexpected solve')),
                          self.assertRaisesRegex(ValueError, 'Invalid OpenRCX sweep shard row')):
                        rcx.solve_base_sweep_shard(self.tech, 0, shard_count=1)

    def test_refuses_loose_or_nonregular_shard_and_lock_files(self):
        root = self.scratch()
        items = self.cases[:1]
        directory = root / rcx._sweep_cache_key(self.tech, items)
        directory.mkdir(mode=0o700)
        for suffix, kind in (('json', 'shard'), ('lock', 'lock')):
            path = directory / f'base-00-of-01.{suffix}'
            for file_type in ('shared file', 'FIFO', 'symlink'):
                with self.subTest(kind=kind, file_type=file_type):
                    if file_type == 'shared file':
                        path.write_text('[[1.0, 0.0, 0.5]]', encoding='utf-8')
                        path.chmod(0o660)
                    elif file_type == 'FIFO':
                        os.mkfifo(path, 0o600)
                    else:
                        path.symlink_to(directory)
                    with (self.use_store(root), patch.object(rcx, '_sections', return_value=items),
                          patch.object(rcx, '_qualify', side_effect=AssertionError('unexpected solve')),
                          self.assertRaisesRegex(ValueError, f'Invalid OpenRCX sweep {kind}')):
                        rcx.solve_base_sweep_shard(self.tech, 0, shard_count=1)
                    path.unlink()

    def test_changed_solver_source_uses_a_new_key(self):
        extra = rcx.ROOT / 'tools/v22_openrcx_diagmodel.py'
        read_bytes = Path.read_bytes

        def changed_bytes(path):
            data = read_bytes(path)
            return data + b'\n' if path == source else data

        for source, extra_paths in ((rcx.ROOT / 'generators/pex/rules.py', ()), (extra, (extra,))):
            with self.subTest(source=source.name):
                first = rcx._sweep_cache_key(self.tech, self.cases, extra_paths=extra_paths)
                with patch.object(Path, 'read_bytes', changed_bytes):
                    self.assertNotEqual(first, rcx._sweep_cache_key(self.tech, self.cases, extra_paths=extra_paths))

    def test_base_cache_key_includes_technology_and_ordered_geometries(self):
        first = rcx._sweep_cache_key(self.tech, self.cases)
        self.assertEqual(first, rcx._sweep_cache_key(replace(self.tech), list(self.cases)))
        self.assertNotEqual(first, rcx._sweep_cache_key(replace(self.tech, grid=self.tech.grid * 2), self.cases))
        self.assertNotEqual(first, rcx._sweep_cache_key(self.tech, self.cases[::-1]))
        changed = (replace(self.cases[0], width=self.cases[0].width * 2), *self.cases[1:])
        self.assertNotEqual(first, rcx._sweep_cache_key(self.tech, changed))

    def test_base_sweep_recomputes_for_doubled_dielectrics(self):
        scaled_tech = replace(self.tech, bands=tuple((low, high, 2 * eps) for low, high, eps in self.tech.bands))
        sections = rcx._sections
        root = self.scratch()
        with (self.use_store(root),
              patch.object(rcx, '_sections', side_effect=lambda tech: islice(sections(tech), 2))):
            original, _ = rcx.solve_base_sweep_shard(self.tech, 0, shard_count=1)
            scaled, _ = rcx._qualified_sweep(scaled_tech, shard_count=1)
            with patch.object(rcx, '_qualify', side_effect=AssertionError('unexpected solve')):
                self.assertEqual(rcx._qualified_sweep(self.tech, shard_count=1)[0], original)
                self.assertEqual(rcx.solve_base_sweep_shard(scaled_tech, 0, shard_count=1)[0], scaled)
        self.assertEqual(len(list(root.iterdir())), 2)
        for before, after in zip(original.values(), scaled.values(), strict=True):
            self.assertTrue(isclose(after.ground, 2 * before.ground))
            self.assertTrue(isclose(after.mutual, 2 * before.mutual))

    def test_steals_available_work_before_recovering_uncommitted_shard(self):
        root = self.scratch()
        items = tuple(replace(self.cases[0], width=index + 1.0) for index in range(4))
        key = rcx._sweep_cache_key(self.tech, items)
        directory = root / key
        directory.mkdir(mode=0o700)
        lock_path = directory / 'base-00-of-02.lock'
        with open(os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600), 'wb') as peer:
            flock = rcx.fcntl.flock
            flock(peer.fileno(), rcx.fcntl.LOCK_EX)
            solved = []

            def qualify(item):
                solved.append(item)
                return rcx.Capacitance(item.width, 0.0), 0.5

            def release_peer(fd, operation):
                if operation == rcx.fcntl.LOCK_SH:
                    self.assertEqual(solved, list(items[1::2]))
                    flock(peer.fileno(), rcx.fcntl.LOCK_UN)
                flock(fd, operation)

            with (self.use_store(root), rcx._sweep_store() as store,
                  patch.object(rcx.fcntl, 'flock', side_effect=release_peer)):
                values, delta = rcx._cooperative_sweep(store, 'base', self.tech, items, qualify, 2)
        self.assertEqual(solved, [*items[1::2], *items[::2]])
        self.assertEqual(tuple(values), items)
        self.assertEqual(delta, 0.5)

    def test_private_modes_and_no_temporary_files_under_both_umasks(self):
        for mask in (0o022, 0o002):
            with self.subTest(mask=oct(mask)), TemporaryDirectory() as name:
                root = Path(name)
                items = self.cases[:1]
                key = rcx._sweep_cache_key(self.tech, items)
                old_umask = os.umask(mask)
                try:
                    with self.use_store(root), rcx._sweep_store() as store:
                        def solver(_):
                            return rcx.Capacitance(1.0, 0.0), 0.5

                        with patch.object(rcx.os, 'replace', side_effect=OSError('planted write failure')):
                            with self.assertRaisesRegex(OSError, 'planted write failure'):
                                rcx._cooperative_sweep(store, 'base', self.tech, items, solver, 1)
                        self.assertEqual([path.suffix for path in (root / key).iterdir()], ['.lock'])
                        rcx._cooperative_sweep(store, 'base', self.tech, items, solver, 1)
                finally:
                    observed = os.umask(old_umask)
                self.assertEqual(observed, mask)
                for directory in (root, root / key):
                    self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o700)
                files = {path.name: stat.S_IMODE(path.stat().st_mode) for path in (root / key).iterdir()}
                self.assertEqual(files, {'base-00-of-01.json': 0o600, 'base-00-of-01.lock': 0o600})

    def test_runner_restores_environment_and_removes_store(self):
        from tests import run_tests

        root = self.scratch()
        inherited = str(root / 'caller-store')
        created = []

        def plan(*args, **kwargs):
            self.assertEqual(os.environ.get(rcx.SWEEP_STORE_ENV), inherited)
            return []

        def collect(*args, stats, **kwargs):
            store = Path(os.environ[rcx.SWEEP_STORE_ENV])
            self.assertEqual(store.parent, root / 'build/tmp')
            self.assertEqual(stat.S_IMODE(store.stat().st_mode), 0o700)
            self.assertTrue(store.name.startswith('openrcx-sweep-'))
            self.assertEqual(list(store.iterdir()), [])
            created.append(store)
            (store / 'shard').touch()
            if len(created) == 2:
                raise RuntimeError('planted collection failure')
            stats['peak_processes'] = 1
            return [], ''

        with (self.use_store(inherited), patch.object(run_tests, 'ROOT', root),
              patch.object(run_tests.tempfile, 'tempdir', run_tests.tempfile.tempdir),
              patch('sys.argv', ['run_tests.py', '--mode', 'fast']), patch.object(run_tests, 'plan', side_effect=plan),
              patch.object(run_tests, 'collect_jobs', side_effect=collect)):
            self.assertEqual(run_tests.run(), 0)
            self.assertEqual(os.environ.get(rcx.SWEEP_STORE_ENV), inherited)
            with self.assertRaisesRegex(RuntimeError, 'planted collection failure'):
                run_tests.run()
            self.assertEqual(os.environ.get(rcx.SWEEP_STORE_ENV), inherited)
        self.assertEqual(len(set(created)), 2)
        self.assertEqual(list((root / 'build/tmp').iterdir()), [])
