# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Observe public LVS dispatches for the documented invalid IO masks."""

from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from subprocess import CompletedProcess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from generators.klayout import release


EXPECTED_CALLS = tuple(
    (f'{pol}_{fault}', f'body_{pol}_{top}', cause)
    for pol in ('n', 'p')
    for fault, top, cause in (
        ('cut', 'gate', 'IO_TAP_CONTACT'),
        ('over_gate', 'gate', 'IO_AMBIGUOUS_TAP_SIDE'),
        ('far_strap', 'tied', 'IO_STRAP_OPPOSITE_TAP'),
        ('shared_well', 'same_rail', 'IO_SHARED_WELL'),
    )
)


@dataclass(frozen=True)
class Invocation:
    layout: Path
    cdl: Path
    top: str


class FirstMixedBank(Exception):
    pass


class RenamedCutOutput:
    def __init__(self, directory, stem):
        self.directory = directory
        self.stem = stem

    def mkdir(self, **options):
        self.directory.mkdir(**options)

    def __truediv__(self, filename):
        return self.directory / (self.stem + '.gds' if filename == 'p_cut.gds' else filename)


@unittest.skipUnless(release.kit_version() >= (1, 2), 'IO mask calls require kit 1.2')
class PublicMaskCalls(unittest.TestCase):
    def run_phase(self, *, rename_p_cut=None):
        from checks.lvs import thkox_body

        self.native_calls = []
        self.public_calls = []

        def compare(path, name, _text, cell, code=0, cause=None):
            invocation = Invocation(path, path.with_name(name + '.cdl'), cell)
            self.native_calls.append((invocation, cause))
            pol = name[0]
            if name == f'{pol}_mask_class':
                dimensions = (1000, 180, 1, 1)
                return (Counter({(f'{pol}fet_core', *dimensions): 1}),
                        Counter({(f'{pol}fet_thkox', *dimensions): 1}))
            if name == f'{pol}_bridge':
                shorted = {'n': 'LO_MIRROR_IN,VSS', 'p': 'HI_MIRROR_OUT,VDDIO'}[pol]
                return Counter({(shorted, shorted): 1}), Counter()

        def execute(argv, *, capture_output, text):
            self.assertEqual(argv[:2], [sys.executable, str(release.ROOT / 'tools/zpdk45_lvs.py')])

            def argument(flag):
                self.assertEqual(argv.count(flag), 1, argv)
                return argv[argv.index(flag) + 1]

            invocation = Invocation(Path(argument('--layout')), Path(argument('--mixed-netlist')),
                                    argument('--cell'))
            # Only native comparisons already completed can account for this call.
            self.public_calls.append((invocation, len(self.native_calls)))
            return CompletedProcess(argv, 2, '', 'Error: KLayout application failed\n')

        def stop_at_bank(path, _doc, _cases, **options):
            self.assertEqual(path, directory / 'bank.gds')
            raise FirstMixedBank

        build = release.ROOT / 'build'
        build.mkdir(exist_ok=True)
        with TemporaryDirectory(dir=build) as tmp:
            directory = Path(tmp)
            out = directory if rename_p_cut is None else RenamedCutOutput(directory, rename_p_cut)
            with (patch.object(thkox_body, 'selected_body_modes', return_value=['tied', 'separate']),
                  patch.object(thkox_body, 'coupon', autospec=True),
                  patch.object(thkox_body, 'compare', compare),
                  patch.object(thkox_body, 'subprocess', SimpleNamespace(run=execute)),
                  patch.object(thkox_body, 'bank', stop_at_bank)):
                thkox_body.run(out)

    def observe_witnesses(self):
        with self.assertRaises(FirstMixedBank):
            self.run_phase()

        witnesses = []
        for public, before in self.public_calls:
            stem = public.layout.stem
            self.assertEqual(public.layout.suffix, '.gds', stem)
            self.assertEqual(public.cdl, public.layout.with_suffix('.cdl'), stem)
            candidates = [(native, cause) for native, cause in self.native_calls[:before]
                          if native.layout == public.layout]
            self.assertEqual(len(candidates), 1,
                             f'{stem}: expected one preceding native comparison, got {len(candidates)}')
            (native, cause), = candidates
            self.assertEqual(public.cdl, native.cdl, stem)
            self.assertEqual(public.top, native.top, stem)
            witnesses.append((stem, public.top, cause))
        return witnesses

    def assert_public_matrix(self, witnesses):
        observed = Counter(witnesses)
        expected = Counter(EXPECTED_CALLS)
        if observed != expected:
            differences = [f'{call!r}: observed {observed[call]}, expected {expected[call]}'
                           for call in expected | observed if observed[call] != expected[call]]
            self.fail('Public mask refusal calls differ:\n' + '\n'.join(differences))

    def test_public_dispatch(self):
        self.assert_public_matrix(self.observe_witnesses())

    def test_production_inventory_guards(self):
        renamed = 'unexpected_p_cut'
        with self.assertRaisesRegex(AssertionError, r"^\('Incomplete public refusal matrix', "):
            self.run_phase(rename_p_cut=renamed)
        self.assertCountEqual([call.layout.stem for call, _ in self.public_calls],
                              [renamed if stem == 'p_cut' else stem for stem, _, _ in EXPECTED_CALLS])

        with self.assertRaisesRegex(AssertionError, r'^n_cut: repeated public refusal$'):
            self.run_phase(rename_p_cut='n_cut')
        aliases = [call.top for call, _ in self.public_calls if call.layout.stem == 'n_cut']
        self.assertEqual(aliases, ['body_n_gate', 'body_p_gate'])
        self.assertEqual(self.public_calls[-1][0].layout.stem, 'n_cut')

        self.assert_public_matrix(self.observe_witnesses())

    def assert_matrix_rejects(self, witnesses, differences):
        with self.assertRaises(AssertionError) as error:
            self.assert_public_matrix(witnesses)
        for witness, observed, expected in differences:
            self.assertIn(f'{witness!r}: observed {observed}, expected {expected}', str(error.exception))

    def test_independent_inventory_controls(self):
        witnesses = self.observe_witnesses()
        self.assert_public_matrix(reversed(witnesses))
        by_stem = {witness[0]: witness for witness in witnesses}

        shared_wells = [by_stem['n_shared_well'], by_stem['p_shared_well']]
        self.assert_matrix_rejects([call for call in witnesses if call not in shared_wells],
                                   [(call, 0, 1) for call in shared_wells])

        n_cut, p_cut = by_stem['n_cut'], by_stem['p_cut']
        self.assert_matrix_rejects([n_cut if call == p_cut else call for call in witnesses],
                                   [(p_cut, 0, 1), (n_cut, 2, 1)])

        far_strap = by_stem['n_far_strap']
        swapped = {n_cut: (*n_cut[:2], far_strap[2]), far_strap: (*far_strap[:2], n_cut[2])}
        self.assert_matrix_rejects([swapped.get(call, call) for call in witnesses],
                                   [(call, 0, 1) for call in swapped]
                                   + [(call, 1, 0) for call in swapped.values()])
