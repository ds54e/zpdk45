# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Replay a relocated SRAM family in pinned OpenSTA and exercise refusals."""
from dataclasses import replace
from hashlib import sha256
from itertools import product
import json
from pathlib import Path
import re
from shutil import copytree
from tempfile import TemporaryDirectory, mkdtemp
import unittest
from unittest.mock import patch

from checks.sram.timing import family_replay
from checks.sram.timing.check import _release_kit
from generators.digital.liberty.characterize.identity import json_bytes
from generators.digital.liberty.config import CORNERS
from generators.sram.install import install_family
from generators.sram.liberty_release import MEASURED
from generators.sram.timing.stimulus import Point
from tests.test_sram_family_install import (
    LIBRARIES, LOADER, MASTER_4X2, MASTER_8X2, MASTER_8X4, PROVENANCE, ROOT,
    fixture_release, liberty, view,
)


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def snapshot(kit):
    return {p.relative_to(kit).as_posix(): digest(p) for p in kit.rglob('*') if p.is_file()}


def rebind_liberty(path):
    record = path.parent / 'record.json'
    data = json.loads(record.read_bytes())
    entry, = (entry for entry in data['files'] if entry['filename'] == path.name)
    entry['sha256'] = digest(path)
    record.write_bytes(json_bytes(data))


class SramFamilyReplay(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        output = ROOT / 'build/sram-family-replay/tests'
        output.mkdir(parents=True, exist_ok=True)
        cls.output = Path(mkdtemp(prefix='suite-', dir=output))
        cls.fixtures = Path(cls.enterClassContext(TemporaryDirectory(prefix='fixtures-', dir=cls.output)))
        sources = {MASTER_4X2: ROOT / 'sram/liberty'}
        for master in PROVENANCE:
            sources[master] = cls.fixtures / master
            fixture_release(sources[master], master)
        cls.source = cls.fixtures / 'original kit'
        _release_kit(cls.source)
        install_family(cls.source, sources, provenance=PROVENANCE)

    def setUp(self):
        self.work = self.output / self.id().rsplit('.', 1)[-1]
        case = Path(self.enterContext(TemporaryDirectory(dir=self.fixtures)))
        self.kit = copytree(self.source, case / 'copied kit', symlinks=True).rename(case / 'relocated kit')
        # Fault injection through a library alias must only edit the copied generation.
        generations = self.kit.resolve() / 'libs.ref/.sram-generations'
        for relative in LIBRARIES.values():
            library = self.kit / relative
            self.assertTrue(library.is_symlink(), library)
            self.assertTrue(library.resolve(strict=True).is_relative_to(generations), library)

    def replay(self, **kwargs):
        return family_replay.qualify_family(self.work, self.kit, **({'provenance': PROVENANCE} | kwargs))

    def assert_preflight_refusal(self, code, detail, **options):
        before = snapshot(self.kit)
        with (patch.object(family_replay, '_run_sta') as sta,
              self.assertRaisesRegex(family_replay.FamilyReplayRefusal, detail) as error):
            self.replay(**options)
        self.assertEqual(error.exception.code, code)
        sta.assert_not_called()
        self.assertEqual(snapshot(self.kit), before)

    def assert_replayed(self, point):
        before = snapshot(self.kit)
        receipt = self.replay(point=point)
        self.assertTrue(receipt.is_relative_to(self.work))
        self.assertEqual(snapshot(self.kit), before)
        data = json.loads(receipt.read_bytes())
        self.assertEqual(data['opensta'], '3.1.0')
        self.assertEqual(data['opensta_units'], {'time': '1ns', 'capacitance': '1pF', 'voltage': '1v'})
        self.assertEqual(data['loader_sha256'], digest(self.kit / LOADER))
        self.assertEqual(data['point'], {field: getattr(point, field)
                                        for field in ('clock_slew_ps', 'data_slew_ps', 'load_ff')})
        self.assertEqual(set(data['masters']), set(LIBRARIES))
        for master, member in data['masters'].items():
            library = self.kit / LIBRARIES[master]
            self.assertEqual(member['provenance'], PROVENANCE.get(master, MEASURED))
            for field, name in (('contract_sha256', 'macro.json'), ('manifest_sha256', 'views.json'),
                                ('liberty_record_sha256', 'liberty/record.json')):
                self.assertEqual(member[field], digest(library / name))
            self.assertEqual(len(member['view_sha256']), 5)
            self.assertEqual(len(member['liberty_sha256']), 6)
            for name, expected in (member['view_sha256'] | member['liberty_sha256']).items():
                self.assertEqual(digest(self.kit / name), expected)

        inventory = [(p['corner'], tuple(p['instances'].values())) for p in data['probes']]
        self.assertCountEqual(inventory, product(CORNERS, [*((m,) for m in LIBRARIES), tuple(LIBRARIES)]))
        # Counts per instance include disabled paths and both Liberty sides.
        paths = {MASTER_4X2: 112, MASTER_8X2: 128, MASTER_8X4: 192}
        arcs = {MASTER_4X2: 78, MASTER_8X2: 94, MASTER_8X4: 118}
        slews = {MASTER_4X2: 36, MASTER_8X2: 40, MASTER_8X4: 56}
        for probe in data['probes']:
            corner, masters = probe['corner'], tuple(probe['instances'].values())
            with self.subTest(corner=corner, masters=masters):
                self.assertEqual(probe['checks']['instance'], len(masters))
                self.assertEqual(probe['checks']['clock'], 3 * len(masters))
                self.assertEqual(probe['checks']['unit'], 3)
                self.assertEqual(probe['checks']['arc'], sum(arcs[master] for master in masters))
                self.assertEqual(probe['checks']['path'], sum(paths[master] for master in masters))
                self.assertEqual(probe['checks']['slew'], sum(slews[master] for master in masters))
                for check in ('pin', 'lib_pin', 'load'):
                    self.assertGreater(probe['checks'][check], 0)
                loads = probe['liberty_loads']
                self.assertEqual([load['side'] for load in loads], ['min', 'max'] * (1 + len(masters)))
                self.assertEqual([load['file'] for load in loads[2:]],
                                 [liberty(self.kit, master, corner, side).relative_to(self.kit).as_posix()
                                  for master, side in product(masters, ('min', 'max'))])
                self.assertTrue((receipt.parent / probe['log']).is_file())

    def test_relocated_single_and_mixed_designs_at_rated_load(self):
        self.assert_replayed(Point(clock_slew_ps=160, data_slew_ps=2, load_ff=4))

    def test_relocated_single_and_mixed_designs_between_grid_points(self):
        self.assert_replayed(Point(clock_slew_ps=31, data_slew_ps=13, load_ff=3))

    def test_dereferenced_copy_is_refused_before_opensta(self):
        self.kit = copytree(self.kit, self.kit.with_name('dereferenced kit'), symlinks=False)
        self.assert_preflight_refusal('installed-integrity',
                                      r'zpdk45_sram: expected a relative SRAM generation link')

    def test_swapped_liberty_even_with_refreshed_file_binding(self):
        early = [liberty(self.kit, m, 'tt', 'min') for m in (MASTER_8X2, MASTER_8X4)]
        original = [path.read_bytes() for path in early]
        for target, raw in zip(early, reversed(original), strict=True):
            target.write_bytes(raw)
            rebind_liberty(target)
        self.assert_preflight_refusal('installed-integrity',
                                      rf'{MASTER_8X2}.*{early[0].name}.*Expected SRAM library')

    def test_swapped_lef_even_with_refreshed_view_binding(self):
        lefs = [view(self.kit, m, 'lef') for m in (MASTER_8X2, MASTER_8X4)]
        original = [path.read_bytes() for path in lefs]
        for target, raw in zip(lefs, reversed(original), strict=True):
            target.write_bytes(raw)
            library = target.parent.parent
            manifest = library / 'views.json'
            data = json.loads(manifest.read_bytes())
            data['files'][target.relative_to(library).as_posix()] = digest(target)
            manifest.write_bytes(json_bytes(data))
        self.assert_preflight_refusal('installed-integrity',
                                      rf'{MASTER_8X2}.*{lefs[0].name}.*expected a LEF block')

    def test_corrupted_cell_rise_delay_even_with_refreshed_file_binding(self):
        path = liberty(self.kit, MASTER_4X2, 'tt', 'max')
        text, count = re.subn(r'(cell_rise \(delay\) \{\s*values \(\s*")([\d.]+)',
                              lambda m: m[1] + f'{float(m[2]) + 0.01:.9f}',
                              path.read_text(encoding='ascii'), count=1)
        self.assertEqual(count, 1)
        path.write_text(text, encoding='ascii')
        rebind_liberty(path)
        self.assert_preflight_refusal(
            'installed-integrity',
            rf"{MASTER_4X2}.*{path.name}.*DOUT\[1\].*cell_rise differs from regenerated record.json evidence",
        )

    def test_missing_min_or_max_side_is_refused_before_opensta(self):
        for side in ('min', 'max'):
            with self.subTest(side=side):
                path = liberty(self.kit, MASTER_8X4, 'ff', side)
                raw = path.read_bytes()
                path.unlink()
                try:
                    self.assert_preflight_refusal('missing-corner-side', f'{MASTER_8X4} ff/{side}: .*{path.name}')
                finally:
                    path.write_bytes(raw)

    def test_tampered_manifest_contract_hash(self):
        path = self.kit / LIBRARIES[MASTER_8X4] / 'views.json'
        record = json.loads(path.read_bytes())
        record['contract_sha256'] = '0' * 64
        path.write_bytes(json_bytes(record))
        self.assert_preflight_refusal('installed-integrity',
                                      rf'{MASTER_8X4}.*macro.json: SHA-256 differs from views.json')

    def test_driver_slew_outside_grid(self):
        for values, driver in (({'clock_slew_ps': 161}, 'clock'), ({'data_slew_ps': 1}, 'data'),
                               ({'clock_slew_ps': float('nan')}, 'clock')):
            with self.subTest(values=values):
                self.assert_preflight_refusal('slew-out-of-grid', f'{driver} driver slew .* outside',
                                              point=replace(Point(), **values))

    def test_receiver_load_outside_grid_or_output_rating(self):
        for load in (0.24, 16.01, float('inf')):
            with self.subTest(load=load):
                self.assert_preflight_refusal('load-out-of-grid', 'receiver load .* outside',
                                              point=Point(load_ff=load))
        self.assert_preflight_refusal('load-over-rating', f'{MASTER_4X2}/DOUT: 5 fF exceeds 4 fF',
                                      point=Point(load_ff=5))

    def test_synthetic_records_require_explicit_provenance(self):
        self.assert_preflight_refusal('installed-integrity', f'{MASTER_8X2}.*expected measured provenance',
                                      provenance=None)

    def test_receipt_location_inside_kit_is_refused(self):
        before = snapshot(self.kit)
        with self.assertRaisesRegex(family_replay.FamilyReplayRefusal, 'unsafe-output'):
            family_replay.qualify_family(self.kit / 'replay', self.kit)
        self.assertFalse((self.kit / 'replay').exists())
        self.assertEqual(snapshot(self.kit), before)

    def assert_native_refusal(self, code, detail, change_script, **options):
        run_sta = family_replay._run_sta

        def run_fault(binary, args, log):
            if args[-1].endswith('.tcl'):
                script = Path(args[-1])
                original = script.read_text(encoding='ascii')
                changed = change_script(original)
                self.assertNotEqual(changed, original)
                script.write_text(changed, encoding='ascii')
            return run_sta(binary, args, log)

        before = set(self.work.glob('replay-*/receipt.json'))
        with (patch.object(family_replay, '_run_sta', side_effect=run_fault),
              self.assertRaisesRegex(family_replay.FamilyReplayRefusal, detail) as error):
            self.replay(**options)
        self.assertEqual(error.exception.code, code)
        self.assertEqual(set(self.work.glob('replay-*/receipt.json')), before)

    def test_reversed_corner_sides_in_opensta(self):
        def fault(script):
            # Reverse the installed loader's TT pair after sourcing the verified loader.
            loader_call = f'zpdk45::load_sram tt {{{MASTER_4X2}}}'
            change = f'''
set pair [dict get $zpdk45::sram_macros {MASTER_4X2} tt]
dict set zpdk45::sram_macros {MASTER_4X2} tt [concat [lrange $pair 2 3] [lrange $pair 0 1]]
'''
            return script.replace(loader_call, change + loader_call, 1)

        self.assert_native_refusal('early-late-selection', 'tt-.*loaded different Liberty pairs', fault)

    def test_opensta_numeric_oracle_refuses_wrong_arrival(self):
        def fault(script):
            return script.replace('set value [$path data_arrival_time]',
                                  'set value [expr {[$path data_arrival_time] + 1e-12}]', 1)

        self.assert_native_refusal('opensta-value', r"mem0.*read.*DOUT\[1\].*min.*rise", fault)

    def test_opensta_refuses_control_slew_outside_grid(self):
        setup = 'set_input_delay -clock [get_clocks {mem0}]'
        for pin, side, edge in product(('CS', 'WE'), ('min', 'max'), ('rise', 'fall')):
            with self.subTest(pin=pin, side=side, edge=edge):
                def fault(script):
                    transition = f'set_input_transition -{side} -{edge} 0.2 [get_ports {{mem0_{pin}}}]'
                    return script.replace(setup, transition + '\n' + setup, 1)

                self.assert_native_refusal('slew-out-of-grid', rf'mem0/{pin} {side} {edge}: .*outside',
                                           fault, point=Point(data_slew_ps=20))
