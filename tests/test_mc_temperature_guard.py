# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Verify Monte Carlo temperature, corner, and spatial variation behavior."""
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from uuid import UUID

import numpy as np

from models.mc import v40_injector
from tools.zpdk45_mc import FAMILIES, _strip_inline_comments, build_deck, circuit_body

PARAMETERS = dict(correlation_length=1e-6, families={
    family: dict(avt=0, amu=0, spatial_vt=0, spatial_mu=0) for family in FAMILIES
})
QUOTED_RESISTOR = '.param resistance="1k"\nRread port 0 {resistance} tc1=0.01'
PARAMETERIZED_OPTIONS = (
    '.param nominal="tnom"\n.options {nominal}=85',
    '.param nominal="tnom"\n.options klu\n* comment\n+ {nominal}=85',
    '.param opt="tnom=85"\n.options {opt}',
    '.param opt="tnom"\n.options \'opt\'=85',
    '.param opt="tnom=85"\n.options \'opt\'',
    '.param nominal="tnom"\n.options {nominal} \'85\'',
    '.param nominal="tnom"\n.options {nominal} 85',
    '.param opt="tnom=85"\n.options reltol {opt}',
    '.param opt="tnom=85"\n.options reltol \'opt\'',
    '.param stuff="1e-4 tnom=85"\n.options reltol={stuff}',
    '.param stuff="1e-4 tnom=85"\n.options reltol=\'stuff\'',
    '.param stuff="1e-4,tnom=85"\n.options klu $ note\n\n* c\n+ reltol={stuff}',
    '.param s="tnom=85"', '.param s="1e-4', '.param k="tnom"',
)
BENIGN_OPTIONS = (
    '.param tol="1e-4"\n.options reltol={tol}',
    '.param stuff=1e-4\n.options reltol={stuff}',
    '.param tnom=1e-4\n.options reltol={tnom}', '.param tnom=200\n.options itl1={tnom}',
    ".param stuff='1e-5 * 10'\n.options reltol={stuff}",
    '.func stuff(x) {x*10}\n.options reltol={stuff(1e-5)}',
    '.options ignored=(tnom)', '.options temp_custom=1', '.options attempt=1',
    '.options x-temp=1', '.options ignored=x.temp', '.options klu-tnom=85', '.options klu.tnom=85',
)
TITLE_OPTIONS = '.options klu\n.title nominal TT\n'
TITLE_PARAMETER = '\n.param arg="1e-4 tnom=85"\n.options reltol={arg}'
TITLE_OVERRIDES = (
    TITLE_OPTIONS + '+ tnom=85', '.options klu\n+ tnom=85',
    *('.title test ' + '\\' * count + TITLE_PARAMETER for count in (0, 1, 2)),
    *('.options klu\n' + title + '\n+ tnom=85' for title in (
        '  \t.TiTlE nominal TT', '.title', '.title,nominal TT', '.title;nominal TT',
        r'.title\nominal TT', '.titlecase nominal TT',
    )),
    *('.options klu ' + '\\' * count + '\n.title nominal TT\n+ tnom=85' for count in (1, 2)),
    r'.options klu \\' '\n.title tnom=85',
    r'.options klu \\' '\n' r'.title test \\ ; note' + TITLE_PARAMETER,
    r'.options klu ; note \\' '\n\n.title tnom=85',
    r'.options klu \\' '\n' r'.title nominal \\' '\ntnom=85',
)
TITLE_CONTROLS = (
    TITLE_OPTIONS + '+ reltol=1e-4',
    r'.title test \\' '\n.param arg="1e-4"\n.options reltol={arg}',
    '.options klu \\\n.title tnom=85\n+ reltol=1e-4',
    r'.options klu \\' '\n.title reltol=1e-4',
    r'.options klu \\ ; note' '\n.title tnom=85\n+ reltol=1e-4',
)
INLINE_OPTIONS = tuple(f'.options klu {mark} note' for mark in (';', '$', '//'))
SINGLE_BACKSLASH = ' \\'
DOUBLE_BACKSLASH = r' \\'
CONTINUED_OVERRIDES = (
    *(f'{options}{ending}\n{tail}' for options in INLINE_OPTIONS for ending, tail in (
        (DOUBLE_BACKSLASH, 'tnom=85'), (DOUBLE_BACKSLASH + ' \t', '* tnom=85'), ('', '+ tnom=85'),
        (DOUBLE_BACKSLASH, '.title tnom=85'), (DOUBLE_BACKSLASH, '.opt tnom=85'),
        (DOUBLE_BACKSLASH, '.temp 85\n+ tnom=85'), (DOUBLE_BACKSLASH, '.param arg="1e-4 tnom=85"'),
        (DOUBLE_BACKSLASH, f'* note{DOUBLE_BACKSLASH}\n\ntnom=85'), (SINGLE_BACKSLASH, '.temp 85'),
    )),
    *(f'.options klu\n{mark} note{DOUBLE_BACKSLASH}\n{tail}' for mark, tail in (
        ('*', '.temp 85'), ('$', '.temp 85'), ('#', 'tnom=85'), ('//', 'tnom=85'),
    )),
    f'.options ignored={DOUBLE_BACKSLASH}\né"tnom=85"',
    *(f'.options {head}{DOUBLE_BACKSLASH}\n{indent}$ {name}=85'
      for head in ('klu', 'ignored=') for indent in ' \t' for name in ('tnom', 'temp')),
)
CONTINUATION_CONTROLS = (
    *(f'{options}{ending}\n{tail}' for options in INLINE_OPTIONS for ending, tail in (
        (DOUBLE_BACKSLASH, 'reltol=1e-4'), ('', '* tnom=85'), (DOUBLE_BACKSLASH, '.temp 85'),
        (DOUBLE_BACKSLASH, '.opt reltol=1e-4'), (DOUBLE_BACKSLASH, '.param arg="1k"'),
        (SINGLE_BACKSLASH, '* tnom=85'), (SINGLE_BACKSLASH, '.title tnom=85'),
    )),
    f'.options klu\n; note{DOUBLE_BACKSLASH}\n.temp 85',
    f'.options ignored={DOUBLE_BACKSLASH}\né"reltol=1e-4"',
    f'.options klu{DOUBLE_BACKSLASH}\nétnom=85',
    *(f'.options klu{DOUBLE_BACKSLASH}\n{indent}$ reltol=1e-4' for indent in ' \t'),
    '.options klu $ tnom=85', '.options klu\n+ $ tnom=85',
)
# A bare tnom card reaches ngspice as an invalid transmission line.
UNFOLDED_TNOM = (
    *(f'{options}{SINGLE_BACKSLASH}\ntnom=85' for options in INLINE_OPTIONS),
    f'.options klu\n* note{DOUBLE_BACKSLASH}\ntnom=85',
)
QUOTED_OVERRIDES = (
    '.options method="trap"; tnom=85',
    '.options klu\n+ method="trap"; tnom=85',
    '.options "klu"; tnom=85',
)
QUOTED_CONTROLS = ('.options method="trap" ; tnom=85', '.options klu; tnom=85')
EXTENDED_CARD_PREFIXES = '\u00a0\u2002\ufeff\x08\x1c'
PLUS_PREFIXES = EXTENDED_CARD_PREFIXES + '\u200b\u00b5\u00e9\u03b1\u0130\u212a'
WHITESPACE_OVERRIDES = (
    *(f'.options klu\n{prefix}+ tnom=85' for prefix in PLUS_PREFIXES),
    *(r'.options klu\\' + f'{suffix}\n.temp 85' for suffix in EXTENDED_CARD_PREFIXES),
    *(r'.options klu\\' + f'{space}\ntnom=85' for space in ' \t\v\f'),
    r'.options klu ; note \\' '\f\ntnom=85',
    *(body for space in '\v\f' for body in (
        f'.options klu{space}$ tnom=85',
        f'.options method="trap"{space}$ tnom=85',
        f'.temp{space}85', f'.opt{space}tnom{space}={space}85',
        r'.options klu\\' + f'\n{space}\n.temp 85',
    )),
    '\v.temp 85', '\v.opt tnom=85',
)
WHITESPACE_CONTROLS = (
    *(f'.options klu\n{prefix}+ reltol=1e-4' for prefix in PLUS_PREFIXES),
    *(f'.options klu{char}tnom=85' for char in EXTENDED_CARD_PREFIXES),
    r'.options klu\\' '\f\nreltol=1e-4',
    *(f'.options method="trap"{space}; tnom=85' for space in '\v\f'),
)
LEADING_FORM_FEED = ('\f.temp 85', '\f.opt tnom=85')


def build(circuit):
    return build_deck([], 'tt', 0, PARAMETERS, terminals={}, circuit=circuit)


class MonteCarloTemperatureTests(unittest.TestCase):
    def test_continued_cards_are_checked_after_folding(self):
        for circuit, message in (
            ('.model\n+ nfet_core.1 nmos (level=54)', 'self-contained'),
            ('.MoDeL,\n  * model name follows\n  + NFeT_CORE.1 nmos (level=54)', 'self-contained'),
            ('.param sample = {agauss\n+ (0, 0.1, 3)}', 'self-contained'),
            ('.temp\n+ 85', 'fixes temperature at 27 C'),
            ('.control\n+ echo example', 'Reserved SPICE statement'),
            *((f'.param sample = {{{name}\n* arguments follow\n+ (0, 0.1, 3)}}', 'self-contained')
              for name in ('agauss', 'gauss', 'aunif', 'unif', 'limit', 'rnd', 'sunif', 'sgauss')),
        ):
            with self.subTest(circuit=circuit), self.assertRaisesRegex(ValueError, message):
                circuit_body(circuit, monte_carlo=True)

    def test_continued_model_directive_prefixes(self):
        for directive in ('.MoDeLx', '.model:', '.models'):
            for name in ('nfet_core.1', 'zpdk45_nfet_core.1', 'nfet_core.2'):
                circuit = f'{directive}\n* model name follows\n\t+ {name} nmos (level=54)'
                with self.subTest(circuit=circuit), self.assertRaisesRegex(ValueError, 'self-contained'):
                    circuit_body(circuit, monte_carlo=True)
            local = f'{directive}\n* model name follows\n\t+ localmod nmos (level=54)'
            with self.subTest(circuit=local):
                self.assertEqual(circuit_body(local, monte_carlo=True), local)

    def test_continuations_keep_comments_and_semicolon_card_boundaries(self):
        for circuit in (
            '.model,\n* .model nfet_core.1 nmos (level=54)\n+ localmod R (rsh=100)',
            '.model\n; standalone card\n+ nfet_core.1 nmos (level=54)',
            '.param sample = 1\n; standalone card\n+ agauss(0, 0.1, 3)',
            '.param sample =\n* ignored agauss(0, 0.1, 3)\n+ {abs(1)}',
        ):
            with self.subTest(circuit=circuit):
                self.assertEqual(circuit_body(circuit, monte_carlo=True), circuit)

    def test_body_initial_continuation_cards_are_rejected(self):
        # The runner injects mismatch cards before the body, so a leading plus would fold onto them.
        for circuit in ('+ delvto=0', '+ m=2\nRload a b 1', '* note\n+ m=2', '.title t\n+ m=2',
                        '.title t\n* note\n+ m=2', '\u00a0+ m=2', '* note\n\u00a0+ m=2'):
            with self.subTest(circuit=circuit), self.assertRaises(ValueError):
                circuit_body(circuit, monte_carlo=True)

    def test_swallowed_card_then_implicit_continuation_is_rejected(self):
        # A raw trailing backslash pair on a card that adds no body card still folds the next line.
        for head in ('// note \\\\', '# note \\\\', '\\\\', '\u00a0* note \\\\'):
            for tail in ('m=2', 'delvto=0', '+ m=2'):
                with self.subTest(head=head, tail=tail), self.assertRaises(ValueError):
                    circuit_body(f'{head}\n{tail}', monte_carlo=True)
        with self.assertRaises(ValueError):
            build('// note \\\\\nm=2')

    def test_implicit_continuation_after_real_or_semicolon_card_remains_accepted(self):
        for circuit in ('Rload a b 1 \\\\\ntc1=0.01', '; standalone\n+ m=2', ';\n+ m=2\nRload a b 1',
                        'Rload a b 1\n// note \\\\'):
            with self.subTest(circuit=circuit):
                circuit_body(circuit, monte_carlo=True)
                build(circuit)

    def test_ordinary_and_semicolon_leading_cards_remain_accepted(self):
        for circuit in ('Rload a b 1\n+ tc1=0.01\n+ m=2', '* note\nRload a b 1\n* c\n+ tc1=0.01',
                        '.title t\nRload a b 1\n+ tc1=0.01', '; standalone\n+ m=2\nRload a b 1'):
            with self.subTest(circuit=circuit):
                self.assertEqual(circuit_body(circuit, monte_carlo=True), circuit)

    def test_inline_comment_boundaries_match_ngspice(self):
        for quote in ('"', "'"):
            quoted = f'.options reltol={quote}1e-4{quote}'
            for suffix, expected in (
                ('; tnom=85', '; tnom=85'), ('$ tnom=85', '$ tnom=85'), ('// tnom=85', ''),
                ('\t; tnom=85', '\t'), (' ; tnom=85', ' '), (' $ tnom=85', ' '), (',$ tnom=85', ','),
                ('\v; tnom=85', '\v'), ('\f; tnom=85', '\f'),
                ('\v$ tnom=85', '\v$ tnom=85'), ('\f$ tnom=85', '\f$ tnom=85'),
            ):
                with self.subTest(quote=quote, suffix=suffix):
                    self.assertEqual(_strip_inline_comments(quoted + suffix), quoted + expected)
            for line in (f'.options reltol={quote}1e-4; $ //{quote}',
                         f'.options reltol={quote}1e-4{DOUBLE_BACKSLASH}{quote} ; tnom=85'):
                with self.subTest(line=line):
                    self.assertEqual(_strip_inline_comments(line), line)
        self.assertEqual(_strip_inline_comments('.options ""; tnom=85'), '.options ""; tnom=85')

    def test_temperature_directives_are_rejected(self):
        continued = r'.options klu \\' '\n'
        for circuit in (
            '.options temp=85', '.options tnom=85', '.option TEMP = 85', '.opt klu temp=125',
            '.opti temp=85', '.opti tnom=85', '.optio tnom=85', '.options( tnom=85 )',
            '.options (temp=85)', '.options tnom,=85', '.options klu\n+ temp=85', '.opt klu\n+ tnom=85',
            '.OpTiOnS klu\n\n  * comment\n  + TNOM\n+ = 85',
            '.options klu\n// comment\n$ comment\n+temp=85',
            '.opt klu\n# comment\n+ tnom=85', '.options klu ; comment\n+ tnom=85',
            continued + 'tnom=85', continued + '\ntnom=85', continued + '.model trial R tnom=85',
            continued + '* tnom=85', continued + '# tnom=85', continued + '\n$ tnom=85',
            '.options klu \\\n temp=85', '.options klu \\\n.temp 85',
            'Rread port 0 1k ; note \\\n.options tnom=85',
            'Rread port 0 1k $ note \\\n.options tnom=85',
            '.options reltol=1e-4,temp=85', '.options "tnom"=85', '.options"tnom"=85', '.options "tnom=85"',
            '.options method="trap"tnom=85', '.options "klu"tnom=85', '.options klu"tnom"=85',
            '.options reltol=1e-4"tnom"=85', ".options klu'tnom'=85", '.param tref=85\n.options tnom{tref}',
            '.options tnom {85}', '.options tnom{27+58}', r'.options tno\m=85', r'.options tnom\=85',
            ".options tnom '85'", r'.options tnom\,=85', r'.options tnom\\,=85', r'.options t\nom=85',
            ".param tref=85\n.options klu\n+ tnom 'tref'", '.options,tnom=85', ".options 'tnom'=85", '.options temp',
            '.options tnom"="85', '.options "tnom""=85"', '.options tnom""=85', r'.opt te\mp {85}',
            '.optionsX tnom=85', '.optionz tnom=85', '.opt1 tnom=85',
            '.options reltol={tnom} tnom=85', ".options reltol={tnom} temp '85'",
            '.options method="trap tnom=85"', '.options "klu tnom=85"',
            '.options reltol="1e-4 tnom=85"', '.options method="trap,tnom=85"',
            '.options ignored=%,tnom=85', '.options a= tnom=85',
            '.options ignored= "tnom=85 tnom=85"',
            '.options klu&tnom=85', '.options klu<tnom=85', '.options klu>tnom=85',
            '.temp 85', '.TEMP 27', '.TEMP 85', '.temp+85', '.temp-20', '.temp{85}', '.temp"85"', ".temp'85'",
            '.param d=85\n.temp{d}', '.param d=85\n.temp {d}', '.param d=".temp 85"\n.temp {d}',
            '.param cmd=".temp 85"', '.par stuff="tnom=85"', '.PaRaM stuff=\n* comment\n+ "1e-4 tnom=85"',
            '.param a="1k" b="tnom"', '.param a="1k" b="0.5',
            *(f'.param s="{value}"' for value in ('', '1TEMP', '1ktnom', '1,2', '1;2', '{1}', "1'2", r'1\k')),
            '.param tnom=1e-4\n.options reltol {tnom}', ".param tnom=1e-4\n.options reltol 'tnom'",
            *PARAMETERIZED_OPTIONS, *TITLE_OVERRIDES, *CONTINUED_OVERRIDES, *QUOTED_OVERRIDES,
            *WHITESPACE_OVERRIDES,
        ):
            with self.subTest(circuit=circuit, entry_point='circuit_body'):
                with self.assertRaisesRegex(ValueError, 'fixes temperature at 27 C'):
                    circuit_body(circuit, monte_carlo=True)
            with self.subTest(circuit=circuit, entry_point='build_deck'):
                with self.assertRaisesRegex(ValueError, 'fixes temperature at 27 C'):
                    build(circuit)
            with self.subTest(circuit=circuit, entry_point='non-Monte Carlo circuit_body'):
                self.assertEqual(circuit_body(circuit, monte_carlo=False), circuit)

    def test_comments_and_unrelated_options_pass_through(self):
        for circuit in (
            '* .options temp=85\n  * .temp 85', '* tnom=85', '.options reltol=1e-4', '.options abstol=1e-12',
            '.options(temp_custom=1)', '.options temp_custom,=1',
            '.optionsX "temp_custom"=1', '.options "attempt"=1', '.options "temp_custom=1"',
            '.options klu"temp_custom"=1', '.options klu"attempt"=1', '.options klu', '.options method=gear',
            '.options klu\n  + attempt=1', '.options method="trap"attempt=1', '.options klu\n+ attempt=1 // temp=85',
            '.options t"n"om=85', '.options klu ; temp=85',
            '.options reltol={temp}', ".options reltol='tnom'",
            '.options reltol=tnom', '.options ignored= "tnom=85"', '.options ignored= "tnom" "=85"',
            '.param stuff=1e-4 ; comment with "quotes"\n.options reltol={stuff}',
            QUOTED_RESISTOR, '.par stuff="1e-4"', '.param a="-2.5u" b="0.5"',
            *BENIGN_OPTIONS, *TITLE_CONTROLS, *CONTINUATION_CONTROLS, *UNFOLDED_TNOM,
            *QUOTED_CONTROLS, *WHITESPACE_CONTROLS, *LEADING_FORM_FEED,
            *(f'.options klu \\\n{blank}{mark} tnom=85' for mark in '*#$' for blank in ('', '\n')),
            r'.options klu \\' '\n; model follows\n.model localmod R (tnom=85 tc1=0.01)',
            r'.options klu \\' '\n// model follows\n.model localmod R (tnom=85 tc1=0.01)',
        ):
            with self.subTest(circuit=circuit):
                self.assertEqual(circuit_body(circuit, monte_carlo=True), circuit)
                deck = build(circuit).text
                self.assertIn(f'\n{circuit}\n', deck)
                self.assertIn('\n.temp 27\n', deck)
                self.assertEqual(circuit_body(circuit, monte_carlo=False), circuit)

    def test_cli_rejects_temperature_overrides_with_live_spice_controls(self):
        root = Path(__file__).resolve().parents[1]
        spec = dict(devices=[], corner='tt', seed=0, parameters=PARAMETERS, terminals=[],
                    wafer_origin_mm=[0, 0], save=['i(vread)'])
        resistor = 'Rread port 0 1k tc1=0.01'
        rejected = (f'{resistor}\n{options}' for options in (
            *PARAMETERIZED_OPTIONS, *TITLE_OVERRIDES, *CONTINUED_OVERRIDES, *QUOTED_OVERRIDES,
            *WHITESPACE_OVERRIDES,
        ))
        accepted = (QUOTED_RESISTOR, *(f'{resistor}\n{options}' for options in (
            *BENIGN_OPTIONS, *TITLE_CONTROLS, *CONTINUATION_CONTROLS, *QUOTED_CONTROLS,
            *WHITESPACE_CONTROLS,
        )))
        unfolded = (f'{resistor}\n{options}' for options in UNFOLDED_TNOM)
        warned = (f'{resistor}\n{options}' for options in LEADING_FORM_FEED)
        with TemporaryDirectory() as work:
            path = Path(work) / 'spec.json'
            for expected, diagnostic, fixtures in (
                (2, 'fixes temperature at 27 C', rejected),
                (2, 'transmission line z0 must be given', unfolded),
                (2, 'Unusual leading characters', warned),
                (0, '', accepted),
            ):
                for body in fixtures:
                    with self.subTest(body=body):
                        circuit = f'Vread port 0 1\n{body}'
                        path.write_text(json.dumps(dict(spec, circuit=circuit)), encoding='utf-8')
                        result = subprocess.run(
                            [sys.executable, '-B', '-m', 'tools.zpdk45_mc', str(path)],
                            cwd=root, capture_output=True, text=True, timeout=30)
                        self.assertEqual(result.returncode, expected, result.stderr)
                        if expected == 2:
                            self.assertIn(diagnostic, result.stderr)
                            self.assertEqual(result.stdout, '')
                        else:
                            data = json.loads(result.stdout)
                            probe = data['columns'].index('i(vread)')
                            currents = [f'{1000 * row[probe]:.6f}' for row in data['samples']]
                            self.assertEqual(currents, ['-1.000000'] * 4)

    def test_includes_are_rejected_after_backslashes(self):
        for prefix in ('', '.options klu \\\n', r'.options klu \\' '\n'):
            circuit = prefix + '.include "fixture.inc"'
            with self.subTest(circuit=circuit, entry_point='circuit_body'):
                with self.assertRaisesRegex(ValueError, 'self-contained'):
                    circuit_body(circuit, monte_carlo=True)
            with self.subTest(circuit=circuit, entry_point='build_deck'):
                with self.assertRaisesRegex(ValueError, 'self-contained'):
                    build(circuit)

    def test_schema_global_overrides_are_refused(self):
        parameters = json.loads((v40_injector.ROOT / 'tech/variation.json').read_text(encoding='utf-8'))
        parameters['spatial']['vt_magnitude_sigma_mv'] = 4
        origin = [0, 0]
        build_deck([], 'ss', 0, parameters, terminals={}, wafer_origin_mm=origin)
        v40_injector.injected_cards([], 0, corner='ss', config=parameters, wafer_origin_mm=origin)
        parameters['global']['corner_shifts_sigma']['ss']['n'] = 2
        diagnostic = 'Global corner shifts are fixed by the shipped static corner library cards'
        with self.assertRaisesRegex(ValueError, diagnostic):
            build_deck([], 'ss', 0, parameters, terminals={}, wafer_origin_mm=origin)
        with self.assertRaisesRegex(ValueError, diagnostic):
            v40_injector.injected_cards([], 0, corner='ss', config=parameters, wafer_origin_mm=origin)

    def test_v40_spatial_fields_are_independent_by_quantity_and_design(self):
        config = dict(local_delvto_v=0., local_log_mulu0=0.)
        first, second = ([v40_injector.Device(UUID(int=design), UUID(int=i), 0, 30 * (i % 8), 30 * (i // 8))
                          for i in range(40)] for design in (1, 2))
        draws = v40_injector.mc_draws(first, 0, config=config)
        combined = v40_injector.mc_draws(first + second, 0, config=config)
        np.testing.assert_array_equal(draws, combined[:len(first)])
        self.assertTrue(np.all(np.max(abs(draws - combined[len(first):]), axis=0) > 0))
        self.assertLess(abs(np.corrcoef(draws[:, 0], np.log(draws[:, 1]))[0, 1]), 0.5)
