# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Co-simulation equivalence accepts only deterministic SPICE decks."""
from dataclasses import asdict
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from tools import zpdk45_cosim as cosim

LIB = Path(__file__).resolve().parents[1] / 'models/lib'
REFUSAL = 'Co-simulation equivalence requires a deterministic SPICE circuit'
LIVE_BIAS = ('\nRload out 0 1k\nVclock clock 0 PULSE(0 1 1n 0.1n 0.1n 2n 5n)\n'
             'Vdd dd 0 1\nVkick kick 0 0\nVslew slew 0 0')
LIVE_ANALYSIS = cosim.Transient(
    1e-10, 1e-8, dict(timing='v(clock)', supply='v(dd)', victim='v(out)', kickback='v(kick)', slew='v(slew)'),
    0.5, 1.0)


class CosimDeterminismTests(unittest.TestCase):
    def snapshot(self, body):
        return cosim._snapshot(cosim.compose(body, {}))

    def check_guard(self, body, *, deterministic=False):
        fixed = 'Vout out 0 1'
        analysis = cosim.Transient(1e-10, 1e-9, dict.fromkeys(cosim._TERMINALS, 'v(out)'), 0.5, 1.0)
        reached = 'simulation reached'
        error, message = (RuntimeError, reached) if deterministic else (ValueError, REFUSAL)
        for victim, flat in ((body, fixed), (fixed, body)):
            with self.subTest(victim=victim, flat=flat), patch.object(cosim, '_simulate', side_effect=RuntimeError(reached)) as simulate:
                with self.assertRaisesRegex(error, message):
                    cosim.equivalence(cosim.compose(victim, {}), flat, analysis)
                self.assertEqual(simulate.call_count, int(deterministic))

    def check_live_equivalence(self, body, control):
        for victim, flat in ((body, control), (control, body)):
            with self.subTest(victim=victim, flat=flat):
                ledger, _ = cosim.equivalence(cosim.compose(victim + LIVE_BIAS, {}), flat + LIVE_BIAS, LIVE_ANALYSIS)
                self.assertEqual((ledger.victim_v, ledger.timing_s, ledger.droop_v), (0, 0, 0))

    def check_live_stochastic_source(self, body):
        native = cosim.Circuit(body + LIVE_BIAS, 'flat')
        first = cosim._simulate(native, LIVE_ANALYSIS, 'ngspice')[1]['victim']
        second = cosim._simulate(native, LIVE_ANALYSIS, 'ngspice')[1]['victim']
        self.assertNotEqual(first.tolist(), second.tolist())
        self.check_guard(body)

    def test_draws_on_either_side_fail_before_simulation(self):
        continuation = '\\' * 2
        draws = ('agauss(0,1,1)', 'GAUSS (0,1,1)', 'aunif(0,1)', 'unif(0,1)',
                 'sgauss(0)', 'sunif(0)', 'rnd()', 'agauss\n+ (0,1,1)',
                 f'agauss{continuation}\n+ (0,1,1)', f'1 {continuation}\n*agauss(1,1,1)',
                 f'1 {continuation}\n\n*agauss(1,1,1)', f'1 $ comment {continuation}\n*agauss(1,1,1)',
                 'agauss\n$ unused\n+ (1,1,1)', 'agauss\n// unused\n+ (1,1,1)',
                 'agauss\n# note\n+ (1,1,1)', 'agauss\n.title local model\n+ (1,1,1)',
                 '"trnoise(1m 1n 0 0)"', '"trnoise 1m 1n 0 0"', '"trrandom(1 1n 0 0.1)"', '"trrandom 1 1n 0 0.1"')
        for draw in draws:
            self.check_guard('.param x=' + draw + '\nVstim stim 0 {x}')

    def test_limit_and_transient_sources_fail_before_simulation(self):
        forms = (('.param x=limit', '1,0.1'), ('Vnoise out 0 trnoise', '1m 1n 0 0'),
                 ('Vrand out 0 trrandom', '1 10n 0 0.1'), ('Vsrc out 0 trrandom', '1 1n 0 0.1'),
                 ('I out 0 TRNOISE', '1m 1n 0 0'))
        gaps = ('', ' ', '\n+ ', *(width * '\\' + '\n' for width in (1, 2, 3)))
        with TemporaryDirectory() as directory:
            root = Path(directory)
            bundle = root / 'bundle.lib'
            (root / 'middle.inc').write_text('.inc draw.inc\n')
            for prefix, args in forms:
                statements = [f'{prefix}{gap}({args})' for gap in gaps]
                if not prefix.startswith('.param'):
                    source, keyword = prefix.rsplit(' ', 1)
                    name, nodes = source.split(' ', 1)
                    statements.extend(f'{prefix}{gap}{args}' for gap in (*gaps[1:], '=', '= ', '+', '\v', '\f'))
                    statements.extend(f'Rbias bias 0 1k\n{note}\n{prefix} {args}'
                                      for note in ('.title local title \\', '* local note \\\\', '.global extra \\'))
                    statements.extend(f'{source}{bias}"{keyword}{waveform}"' for bias in ('', ' ', ' DC ', ' DC 0 ', '\n+ ')
                                      for waveform in (f' {args}', f'({args})'))
                    statements.extend(f'{note}\n{card} stim="{keyword}({args})"\n{source} {{stim}}'
                                      for note in ('.global extra \\', '.title local title \\') for card in ('.param', '.parameters'))
                    statements += [f'{name}"{nodes} {keyword} {args}"',
                                   f'{source} DC 0 AC 1 SIN(0 1 1k) {keyword}={args}',
                                   f'{source} PWL(0 0) {keyword} {args}',
                                   f'{source} PWL(0+1 {keyword} {args})',
                                   f'.param t0="0 1"\n{source} PWL({{t0}} {keyword} {args})',
                                   f'.param t0:="0 1"\n{source} PWL({{t0}} {keyword} {args})',
                                   f'.param alias={{t0}}\n.param t0="0 1"\n{source} PWL({{alias}} {keyword} {args})',
                                   f'.parameters n=0,t0="0 1",alias={{t0}}\n{source} PWL({{alias}} {keyword} {args})']
                    statements.extend(f'.param {param}{assign}"0 1"\n{source} PWL({{{param}}} {keyword} {args})'
                                      for param in ('t[0]', 't.0', 'a$b') for assign in ('=', ':='))
                    statements.extend(f'.param {param}{assign}"0 1"\n{source} PWL({{{time}}} {keyword} {args})'
                                      for param, time in (('"t[0]"', 't[0]'), ('t.0', 't'))
                                      for assign in ('=', ':='))
                    statements.extend(f'{source} PWL({time} {keyword} {args})' for time in ('"0 1"', '(0 1)'))
                    statements.append(f'.parameters t[0]="0 1",t.0={{t[0]}}\n{source} PWL({{t.0}} {keyword} {args})')
                for statement in statements:
                    (root / 'draw.inc').write_text(statement + '\n')
                    bundle.write_text(f'.lib direct\n{statement}\n.endl\n'
                                      '.lib nested\n.inc middle.inc\n.endl\n')
                    for body in (statement, f'.lib "{bundle}" direct', f'.lib "{bundle}" nested'):
                        with self.subTest(statement=statement):
                            self.check_guard(body)

    def test_subcircuit_strings_propagate_to_sources(self):
        for waveform in ('trrandom 1 1n 0 .1', 'trnoise 1m 1n 0 0'):
            driver = f'.subckt drv p params: begin=0\nVsrc p 0 PWL({{begin}} {waveform})\n.ends\n'
            for binding in ('{args}', 'args', '"0 1"'):
                self.check_guard(f'.param args="0 1"\n{driver}Xdrv out drv begin={binding}')
            self.check_guard(driver.replace('begin=0', 'begin="0 1"') + 'Xdrv out drv')
            self.check_guard(f'.param begin="0 1"\n{driver.replace(" params: begin=0", "")}Xdrv out drv')
            self.check_guard('.param args="0 1"\n' + driver.replace('Vsrc', '.param alias={begin}\nVsrc')
                             .replace('PWL({begin}', 'PWL({alias}') +
                             '.subckt mid p params: start=0\nXleaf p drv begin={start}\n.ends mid\n'
                             'Xmid out mid\n+ start = {args}')

    def test_parenthesized_instance_parameters_check_the_called_source(self):
        fixed = 'Vsrc out 0 1'
        with TemporaryDirectory() as directory:
            spec = Path(directory) / 'spec.json'
            for call in ('Xdrv out drv (begin=0)', 'Xdrv out drv params: (begin=0)'):
                driver = '.subckt drv p params: begin=0\nVsrc p 0 {}\n.ends drv\n' + call
                self.check_live_equivalence(driver.format('1'), fixed)
                for waveform in ('TRNOISE 1m 1n 0 0', 'TRRANDOM 1 1n 0 .1'):
                    body = driver.format(waveform)
                    for victim, flat in ((body, fixed), (fixed, body)):
                        with self.subTest(victim=victim, flat=flat), patch.object(cosim, '_simulate') as simulate:
                            spec.write_text(json.dumps(dict(victim=victim + LIVE_BIAS, flat=flat + LIVE_BIAS,
                                                            analysis=asdict(LIVE_ANALYSIS))))
                            with patch('sys.stderr', new_callable=StringIO) as error, self.assertRaises(SystemExit) as status:
                                cosim.main(['equivalence', str(spec)])
                            self.assertEqual(status.exception.code, 2)
                            self.assertIn(REFUSAL, error.getvalue())
                            simulate.assert_not_called()

    def test_bare_instance_expressions_match_constant_sources(self):
        driver = '.subckt drv p params: gain=1\nVsrc p 0 {gain}\n.ends drv\nXdrv out drv gain='
        for expression, expected in (('sqrt(0.25)', 0.5), ('sqrt(0.81)', 0.9),
                                     ('abs(-0.75)', 0.75), ('(0.25+0.5)', 0.75),
                                     ('max(sqrt(0.25), 0.25)', 0.5), ('sqrt(0.25)+0.25', 0.75)):
            self.check_live_equivalence(driver + expression, f'Vsrc out 0 {expected}')
        self.check_guard(driver + 'abs(limit(0.75,0.1))')

    def test_instance_expressions_preserve_grouping_and_dependencies(self):
        driver = ('.param args="0 1"\n.subckt drv p params: extra=0 begin=0\n'
                  'Vsrc p 0 PWL({begin} trnoise 1m 1n 0 0)\n.ends drv\nXdrv out drv ')
        clean = '.param trnoise=3\n' + driver.replace('1m 1n 0 0', '1n 2')
        for prefix in ('', 'params: '):
            for args in ('extra=abs(-1) begin=max(0, abs(args))', '(extra=abs(-1) begin=(args) )'):
                self.check_guard(driver + prefix + args)
            self.check_live_equivalence(clean + prefix + '(begin=abs(args))',
                                        '.param trnoise=3\nVsrc out 0 PWL(0 trnoise 1n 2)')

    def test_malformed_instance_expressions_fail_before_simulation(self):
        driver = '.subckt drv p params: gain=1\nVsrc p 0 {gain}\n.ends drv\nXdrv out drv '
        for args in ('gain=', 'gain=sqrt(0.25', 'gain=abs(-0.75))', 'gain=()',
                     'gain=abs(1)bad', 'gain=max(0.25, )', 'gain=(0.25 gain=1)', '(gain=sqrt(0.25)'):
            self.check_guard(driver + args)

    def test_grouped_instance_bindings_use_ngspice_defaults_and_overrides(self):
        for prefix in ('', 'params: '):
            driver = ('.param args="0 1"\n.subckt drv p params: begin=0 extra=0\n'
                      'Vsrc p 0 PWL({begin} trnoise 1m 1n 0 0)\n.ends drv\nXdrv out drv ' + prefix)
            for group in ('(begin=0)', '(extra=0 begin:=0 )', '(extra=0 "begin"=0 )', '(extra=0,begin=0 )'):
                self.check_guard(driver.replace('begin=0', 'begin={args}') + group)
            self.check_guard('.param begin="0 1"\n' + driver.replace('begin=0 ', '') + '(extra=0 begin=0 )')
            self.check_guard(driver + '(extra=0 begin={args})')
            self.check_live_equivalence('.param trnoise=3\n' + driver.replace('1m 1n 0 0', '1n 2') + '(begin={args})',
                                        '.param trnoise=3\nVsrc out 0 PWL(0 trnoise 1n 2)')

    def test_unresolved_or_ambiguous_instances_fail_before_simulation(self):
        driver = '.subckt drv p params: begin=0\nVsrc p 0 1\n.ends drv\n'
        for call in ('Xdrv', 'Xdrv out missing', 'Xdrv out {drv}', 'Xdrv out drv (begin=0', 'Xdrv out drv params: bad'):
            self.check_guard(driver + call)
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'drivers.inc'
            path.write_text(driver + driver)
            self.check_guard(f'.include "{path}"\nXdrv out drv')

    def test_subcircuit_calls_use_the_effective_instance_environment(self):
        for waveform in ('trrandom 1 1n 0 .1', 'trnoise 1m 1n 0 0'):
            source = f'Vsrc p 0 PWL({{begin}} {waveform})\n'
            driver = f'.subckt drv p params: begin=0\n{source}.ends drv\n'
            top = '.param args="0 1"\n'
            self.check_guard(top + f'.subckt drv p\n{source}.ends drv\n'
                             '.subckt mid p params: begin=0\nXleaf p drv\n.ends mid\n'
                             'Xmid out mid begin={args}')
            for call in ('Xdrv out drv params:begin={args}',
                         '.global spare \\\nXdrv out drv begin={args}',
                         'Xscalar aux drv begin=0\nXdrv out drv begin={args}'):
                self.check_guard(top + driver + call)
            self.check_guard(driver.replace('params: begin=0', 'PaRaMs:begin="0 1"') + 'Xdrv out drv')

    def test_instance_override_replaces_string_default_for_body_aliases(self):
        driver = ('.param trnoise=3\n.subckt drv p params: t0="0 1"\n'
                  'Vsrc p 0 PWL({t0} trnoise 1n 2)\n.ends drv\nXdrv out drv t0=0')
        self.check_guard(driver, deterministic=True)
        self.check_guard(driver.replace('Vsrc', '.param t0="0 2"\n.param alias={t0}\nVsrc')
                         .replace('PWL({t0}', 'PWL({alias}'), deterministic=True)

    def test_subcircuit_parameters_resolve_dependencies_in_the_instance(self):
        for declarations in (' begin={start}\n', '\n.param begin={other}\n.param other={start}\n'):
            driver = f'.subckt drv p params: start=0{declarations}'
            for keyword, args in (('trrandom', '1 1n 0 .1'), ('trnoise', '1m 1n 0 0')):
                self.check_guard('.param args="0 1"\n' + driver +
                                 f'Vsrc p 0 PWL({{begin}} {keyword} {args})\n.ends drv\n'
                                 'Xdrv out drv start={args}')
                self.check_guard(f'.param start="0 1" other="0 1" {keyword}=3\n' + driver +
                                 f'Vsrc p 0 PWL({{begin}} {keyword} 1n 2)\n.ends drv\n'
                                 'Xdrv out drv start=0', deterministic=True)

    def test_header_defaults_can_read_body_bindings(self):
        self.check_guard('.subckt drv p params: begin={start}\n.param start="0 1"\n'
                         'Vsrc p 0 PWL({begin} trnoise 1m 1n 0 0)\n.ends drv\nXdrv out drv')

    def test_instance_overrides_can_read_sibling_overrides(self):
        for keyword, args in (('trrandom', '1 1n 0 .1'), ('trnoise', '1m 1n 0 0')):
            driver = ('.subckt drv p params: start=0 begin=0\n'
                      'Vsrc p 0 PWL({{begin}} {keyword} {args})\n.ends drv\nXdrv out drv ')
            for order in ('start={value} begin={{start}}', 'begin={{start}} start={value}'):
                with self.subTest(keyword=keyword, order=order):
                    active = ('.param args="0 1" start=0\n' + driver.format(keyword=keyword, args=args)
                              + order.format(value='{args}'))
                    self.check_guard(active)
                    native = cosim.Circuit(active + LIVE_BIAS, 'flat')
                    first = cosim._simulate(native, LIVE_ANALYSIS, 'ngspice')[1]['victim']
                    second = cosim._simulate(native, LIVE_ANALYSIS, 'ngspice')[1]['victim']
                    self.assertNotEqual(first.tolist(), second.tolist())
                    clean = (f'.param start="0 1" {keyword}=3\n' + driver.format(keyword=keyword, args='1n 2')
                             + order.format(value='0'))
                    self.check_live_equivalence(clean, f'.param {keyword}=3\nVsrc out 0 PWL(0 {keyword} 1n 2)')

    def test_instance_argument_reads_effective_header_default(self):
        call = '\n.ends drv\nXdrv out drv begin={start}'
        for keyword, args in (('trrandom', '1 1n 0 .1'), ('trnoise', '1m 1n 0 0')):
            self.check_guard('.param args="0 1" start=0\n.subckt drv p params: start={args} begin=0\n'
                             f'Vsrc p 0 PWL({{begin}} {keyword} {args})' + call)
            for header in ('start=0 begin=0', 'begin=0 start=0'):
                scalar = (f'.param start="0 1" {keyword}=3\n.subckt drv p params: {header}\n'
                          f'Vsrc p 0 PWL({{begin}} {keyword} 1n 2)' + call)
                self.check_live_equivalence(scalar, f'.param {keyword}=3\nVsrc out 0 PWL(0 {keyword} 1n 2)')

    def test_instance_argument_before_a_default_expression_reads_the_caller(self):
        for header in ('begin=0 start={args}', 'start={alias} begin=0 alias={args}',
                       'start=0 begin=0\n.param start={args}'):
            driver = (f'.subckt drv p params: {header}\n'
                      'Vsrc p 0 PWL({begin} trnoise 1m 1n 0 0)\n.ends drv\nXdrv out drv begin={start}')
            self.check_guard('.param start="0 1" args=0\n' + driver)
            self.check_live_equivalence('.param start=0 args="0 1" trnoise=3\n' + driver.replace('1m 1n 0 0', '1n 2'),
                                        '.param trnoise=3\nVsrc out 0 PWL(0 trnoise 1n 2)')

    def test_subcircuit_self_reads_use_inherited_parameters_or_functions(self):
        for caller, declaration, param, expected in (
                ('.param gain=4', ' params: gain={gain}', 'gain', 4),
                ('.param gain=4', '\n.param gain={gain*2}', 'gain', 8),
                ('.func scale(v) {2*v}', '\n.param scale={scale(3)}', 'scale', 6),
                ('.param gain=4', ' params: gain=2\n.param gain={gain*2}', 'gain', 8)):
            driver = (f'{caller}\n.subckt drv p{declaration}\nVsrc p 0 {{{param}}}\n'
                      '.ends drv\nXdrv out drv')
            self.check_live_equivalence(driver, f'.param expected={expected}\nVsrc out 0 {{expected}}')

    def test_parameter_cycles_are_checked_after_overrides(self):
        self.check_guard('.param tainted="0 1" first={tainted+first}\nVsrc out 0 1')
        driver = ('.param start=0 trnoise=3\n.subckt drv p params: start={begin}\n'
                  '.param begin={start}\nVsrc p 0 PWL({begin} trnoise 1n 2)\n.ends drv\n'
                  'Xdrv out drv')
        self.check_guard(driver)
        self.check_guard(driver + ' start={start}', deterministic=True)

    def test_recursive_subcircuit_fails_before_simulation(self):
        self.check_guard('.subckt loop p\nXagain p loop\n.ends loop\nXstart out loop')

    def test_quoted_subcircuit_waveforms_fail_before_simulation(self):
        for waveform in ('trnoise(1m 1n 0 0)', 'trrandom(1 1n 0 .1)'):
            driver = '.subckt drv p params: stim=0\nVsrc p 0 {stim}\n.ends drv\n'
            for prefix in ('', 'params:'):
                self.check_guard(driver + f'Xdrv out drv {prefix}stim="{waveform}"')
            self.check_guard(driver.replace('stim=0', f'stim="{waveform}"') + 'Xdrv out drv')

    def test_subcircuit_scalar_bindings_keep_their_scope(self):
        self.check_guard('.subckt dormant p\n.param t0="0 1"\nRstub p 0 1k\n.ends dormant\n'
                         '.param t0=0 trnoise=3\nVsrc out 0 PWL({t0} trnoise 1n 2)', deterministic=True)
        for local in (' params: t0=0\n', '\n.param t0=0\n'):
            self.check_guard(f'.param t0="0 1" trnoise=3\n.subckt drv p{local}'
                             '.param alias={t0}\nVsrc p 0 PWL({alias} trnoise 1n 2)\n.ends\n'
                             'Xdrv out drv', deterministic=True)
        self.check_guard('.subckt outer p\n.param t0=0 trnoise=3\n'
                         '.subckt inner p\n.param t0="0 1"\nRstub p 0 1k\n.ends\n'
                         'Vsrc p 0 PWL({t0} trnoise 1n 2)\n.ends outer\nXdrv out outer', deterministic=True)

    def test_deterministic_waveforms_are_admitted_on_either_side(self):
        for body in ('Vsrc out 0 "PWL(0 3 1n 2)"',
                     '.global extra \\\n.param stim="PWL(0 3 1n 2)"\nVsrc out 0 {stim}',
                     '.param t0=0 trnoise=3\nVsrc out 0 PWL({t0} trnoise 1n 2)\n'
                     '.param other="PWL(0 0 1n 1)"\nVother aux 0 {other}',
                     '.param t0="0" trnoise=3\nVsrc out 0 PWL({t0} trnoise 1n 2)',
                     '.param t[0]="0" trnoise=3\nVsrc out 0 PWL({t[0]} trnoise 1n 2)',
                     '.param trnoise=3 tnext=1n\nVsrc out 0 PWL(0 trnoise tnext 2)',
                     '.param t0=0 trnoise=3 tnext=1n\nVsrc out 0 PWL({t0} trnoise tnext 2)',
                     '.param trnoise=3 tnext=1n\nVsrc out 0 PWL(0\vtrnoise\ftnext,2)',
                     '.param trnoise=3 tnext[0]=1n\nVsrc out 0 PWL(0 trnoise tnext[0] {2})',
                     '.param trnoise=3 [next]=1n\nVsrc out 0 PWL(0 trnoise [next] 2)',
                     '.param trnoise=3 tnext=1n\nVsrc out 0 PWL((0) trnoise tnext "2")',
                     '.param trnoise=3\nVsrc out 0 PWL(0e0 trnoise 1n 2)',
                     '.param t0:="0e+0" alias={t0} trrandom=3\nIsrc out 0 PWL({alias} trrandom 1n 2)',
                     ".param t0=0 trnoise=3\nVsrc out 0 \"PWL('t0' trnoise 1n 2)\""):
            self.check_guard(body, deterministic=True)
        self.check_guard('.param trnoise=3 tnext=1n\nVsrc out 0 PWL(0 trnoise tnext)')

    def test_function_expansion_cannot_hide_transient_noise_sources(self):
        self.check_live_equivalence('.func wave() {level()}\n.func level() {1}\nVsrc out 0 {wave()}',
                                    'Vsrc out 0 1')
        with TemporaryDirectory() as directory:
            root = Path(directory)
            bundle = root / 'wave.lib'
            bundle.write_text('.lib clean\n.param unused=0\n.endl\n'
                              '.lib active\n.inc driver.inc\n.endl\n')
            driver = root / 'driver.inc'
            for name, args in (('TRNOISE', '1m 1n 0 0'), ('TRRANDOM', '1 1n 0 .1')):
                with self.subTest(name=name):
                    source = f'Vsrc out 0 wave() ({args})'
                    for alias in (f'{{{name}}}', f'{name[:2]} {name[2:]}', f'{{{name[:-3]} {name[-3:]}}}',
                                  f'{{{name[:2]}\t{name[2:]}}}', f'{{{name[:2]}\n+ {name[2:]}}}'):
                        self.check_live_stochastic_source(f'.func wave() {alias}\n{source}')
                    self.check_live_stochastic_source(f'.param base=1 leaf()={{{name}}}\n'
                                                      f'.func wave() {{leaf()}}\n{source}')
                    self.check_live_stochastic_source(f'.subckt drv p params: leaf()={{{name}}}\n'
                                                      f'Vsrc p 0 leaf() ({args})\n.ends\nXdrv out drv')
                    self.check_live_stochastic_source(f'.func identity(x) {{x}}\nVsrc out 0 identity({name}) ({args})')
                    (root / 'function.inc').write_text(f'.func leaf() {{{name}}}\n')
                    driver.write_text('.subckt drv p\n.inc function.inc\n.func wave() {leaf()}\n'
                                      f'Vsrc p 0 wave() ({args})\n.ends drv\n')
                    self.check_live_stochastic_source(f'.lib "{bundle}" ACTIVE\nXdrv out drv')
        self.check_guard('.func wave() {wave()}\nVsrc out 0 {wave()}')
        self.check_guard('.func outer() {inner()}\n.func inner() {outer()+gauss(0,1,1)}\nVsrc out 0 {outer()}')
        self.check_guard('.func unused() {TRNOISE}\nVsrc out 0 1')
        self.check_live_stochastic_source('.param wave() = {TRRANDOM}\nVsrc out 0 wave() (1 1n 0 .1)')
        self.check_live_equivalence('.param base=1 leaf()={2*base}\n.func wave() {leaf()}\nVsrc out 0 {wave()}',
                                    'Vsrc out 0 2')

    def test_limit_must_be_shadowed_by_a_deterministic_function(self):
        clamp = '.func limit(x,lo,hi) {max(lo,min(hi,x))}\n'
        draw = '.param level={limit(2,.1,1)}\nVsrc out 0 {level}'
        bounded = draw.replace('2,.1,1', '2,0,1')
        self.check_live_equivalence(clamp + bounded, 'Vsrc out 0 1')
        self.check_live_equivalence('.subckt drv p\n' + clamp + bounded.replace('out', 'p') +
                                    '\n.ends\nXdrv out drv', 'Vsrc out 0 1')
        native = cosim.Circuit(draw + LIVE_BIAS, 'flat')
        value = cosim._simulate(native, LIVE_ANALYSIS, 'ngspice')[1]['victim'][0]
        self.assertIn(round(value, 12), (1.0, 3.0))
        helper = '.param base=1 forward(f)={f(2,.1,1)}\n'
        self.check_live_equivalence(helper + '.func scale(a,b,c) {a+b+c}\n'
                                    + draw.replace('limit(2,.1,1)', 'forward(scale)'), 'Vsrc out 0 3.1')
        self.check_live_stochastic_source(helper + '.func limit(x,lo,hi) {forward(agauss)}\n' + draw)
        for definition, call in (('.func sample(a,b,c) {ag auss(a,b,c)}', 'sample(2,.1,1)'),
                                 ('.func sample(a,b) {un if(a,b)}', 'sample(2,.1)')):
            self.check_live_stochastic_source(definition + '\n' + draw.replace('limit(2,.1,1)', call))
        for definition, call in (('.func sample(a,b,c) {lim it(a,b,c)}', 'sample(2,.1,1)'),
                                 (helper, 'forward(limit)')):
            body = definition + '\n' + draw.replace('limit(2,.1,1)', call)
            native = cosim.Circuit(body + LIVE_BIAS, 'flat')
            value = cosim._simulate(native, LIVE_ANALYSIS, 'ngspice')[1]['victim'][0]
            self.assertIn(round(value, 12), (1.0, 3.0))
            self.check_guard(body)
        for body in (draw, draw.replace('2,.1,1', '2,.1'), clamp + draw.replace('2,.1,1', '2,.1'),
                     '.subckt drv p\n' + clamp + '.ends\n' + draw,
                     clamp + draw.replace('{limit(2,.1,1)}', '{1 ? limit(2,.1,1) : 1}'),
                     clamp.replace('max(lo,min(hi,x))', 'helper(x)') +
                     '.func helper(x) {aunif(x,.1)}\n' + bounded,
                     '.func forward(f) {f(2,.1,1)}\n' + draw.replace('limit(2,.1,1)', 'forward(limit)')):
            self.check_guard(body)

    def test_quoted_label_and_later_pwl_parameters_are_deterministic(self):
        body = '.param label="trnoise amplifier"\n.param trnoise=2 trrandom=1n\n'
        self.check_live_equivalence(body + 'Vsrc out 0 PWL(0 1 1n trnoise 3n 0)',
                                    'Vsrc out 0 PWL(0 1 1n 2 3n 0)')
        self.check_live_equivalence(body + 'Vsrc out 0 PWL(0 1 trrandom trnoise 3n 0)',
                                    '.param tnext=1n\nVsrc out 0 PWL(0 1 tnext 2 3n 0)')
        self.check_live_equivalence(body + '.func scalar(x) {x}\nVsrc out 0 PWL(0 1 1n {scalar(trnoise)} 3n 0)',
                                    'Vsrc out 0 PWL(0 1 1n 2 3n 0)')
        self.check_live_equivalence(body + 'Vsrc out 0 PWL(0 trnoise 1n 2 r=0)',
                                    'Vsrc out 0 PWL(0 2 1n 2 r=0)')
        self.check_live_stochastic_source(body + 'Vsrc out 0 PWL(0 1 1n trnoise 3n 0) TRNOISE(1m 1n 0 0)')
        for name, args in (('trnoise', '1m 1n 0 0'), ('trrandom', '1 1n 0 .1')):
            for label in (f'amplifier {name}', name, f'amplifier ; // $ leaf()={{{name}}}'):
                self.check_live_equivalence(f'.param label="{label}" {name}=2\nVsrc out 0 PWL(0 1 1n {name} 3n 0)',
                                            'Vsrc out 0 PWL(0 1 1n 2 3n 0)')
            self.check_live_stochastic_source(f'.param label="{name}" alias={{label}}\nVsrc out 0 {{alias}} ({args})')
            for binding in (f'{name}.foo', f'{name}:', f'"{name}"', f'base=1,{name}', f'params:{name}'):
                self.check_live_stochastic_source(f'.param {binding}=2\nVsrc out 0 PWL(0 1 {name} {args} 0)')
            driver = f'.subckt drv p params: {name}.foo=2\nVsrc p 0 PWL(0 1 {name} {args} 0)\n.ends\nXdrv out drv'
            self.check_live_stochastic_source(driver)
            self.check_guard(driver + f' {name}=2')

    def test_inactive_library_sections_do_not_load_nested_directives(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            bundle = root / 'bundle.lib'
            (root / 'source.inc').write_text('Vsrc out 0 1\n')
            bundle.write_text('.lib clean\n.lib bundle.lib source\n.endl\n'
                              '.lib source\n.inc source.inc\n.endl\n'
                              '.lib unused\n.lib bundle.lib CLEAN\n.inc absent.inc\n.endl\n'
                              '.lib loop\n.lib bundle.lib LOOP\n.endl\n')
            self.check_live_equivalence(f'.lib "{bundle}" CLEAN', 'Vsrc out 0 1')
            with self.assertRaisesRegex(ValueError, 'Cyclic SPICE library'):
                self.snapshot(f'.lib "{bundle}" LOOP')

    def test_macro_bodies_are_checked_like_subcircuits(self):
        driver = '.macro drv p\nVsrc p 0 {}\n.eom drv\nXdrv out drv'
        self.check_live_equivalence(driver.format('1'), 'Vsrc out 0 1')
        self.check_live_stochastic_source(driver.format('TRRANDOM(1 1n 0 .1)'))

    def test_caller_local_parameters_do_not_mask_sources_in_separate_definitions(self):
        for opening, closing in (('.macro', '.eom'), ('.subckt', '.ends')):
            for name, args in (('trnoise', '1m 1n 0 0'), ('trrandom', '1 1n 0 .1')):
                with self.subTest(declaration=opening, name=name):
                    driver = f'{opening} drv p\nVsrc p 0 PWL(0 1 {{}})\n{closing} drv\n'
                    caller = f'.subckt caller p\n.param {name}=2\nXdrv p drv\n.ends caller\nXcaller out caller'
                    self.check_live_stochastic_source(driver.format(f'{name} {args} 0') + caller)
                    nested = caller.replace('Xdrv p drv', driver.format(f'1n {name} 3n 0') + 'Xdrv p drv')
                    self.check_live_equivalence(nested, 'Vsrc out 0 PWL(0 1 1n 2 3n 0)')

    def test_callable_ternary_branches_refuse_stochastic_arguments(self):
        for expression in ('1 ? f(2,.1,1) : 0', '0 ? 0 : f(2,.1,1)'):
            with self.subTest(expression=expression):
                deck = (f'.func sample(f) {{{expression}}}\n'
                        '.param level={sample(DRAW)}\nVsrc out 0 {level}')
                self.check_live_stochastic_source(deck.replace('DRAW', 'agauss'))
                limit = deck.replace('DRAW', 'limit')
                native = cosim.Circuit(limit + LIVE_BIAS, 'flat')
                value = cosim._simulate(native, LIVE_ANALYSIS, 'ngspice')[1]['victim'][0]
                self.assertIn(round(value, 12), (1.0, 3.0))
                self.check_guard(limit)

    def test_callable_operators_refuse_stochastic_arguments(self):
        source = '\nVsrc out 0 {level}'
        for expression in ('1 && f(2,.1,1) > 2', '! f(1,1,1)'):
            with self.subTest(expression=expression):
                deck = f'.func sample(f) {{{expression}}}\n.param level={{sample(limit)}}' + source
                self.check_guard(deck)
                native = cosim.Circuit(deck + LIVE_BIAS, 'flat')
                value = cosim._simulate(native, LIVE_ANALYSIS, 'ngspice')[1]['victim'][0]
                self.assertIn(value, (0.0, 1.0))

        self.check_live_stochastic_source('.func sample(f) {5 % f(2,.1,1)}\n'
                                          '.func limit(x,lo,hi) {sample(agauss)}\n'
                                          '.param level={limit(2,.1,1)}' + source)
        # A wrapper can substitute the formal before the literal name is expanded.
        deck = ('.func 5%f(x,y,z) {1}\n.func sample(f) {5 % f(2,.1,1)}\n'
                '.func relay() {sample(limit)}\n.param level={relay()}' + source)
        self.check_guard(deck)
        native = cosim.Circuit(deck + LIVE_BIAS, 'flat')
        value = cosim._simulate(native, LIVE_ANALYSIS, 'ngspice')[1]['victim'][0]
        self.assertIn(value, (0.0, 2.0))

    def test_callable_names_can_contain_operator_characters(self):
        self.check_live_equivalence('.func sample(f) {5 % f(-2)}\n.func read%level(f) {sample(f)}\n'
                                    '.func level(f) {read%level(f)}\n'
                                    'Vsrc out 0 {level(abs)}', 'Vsrc out 0 1')
        self.check_live_stochastic_source('.func read%level(f) {f(2,.1,1)}\nVsrc out 0 {read%level(agauss)}')

    def test_quoted_parenthesized_labels_are_deterministic(self):
        control = 'Vsrc out 0 PWL(0 1 1n 2 3n 0)'
        for name in ('trnoise', 'trrandom'):
            label = f'"{name} (input)"'
            self.check_live_equivalence(f'.title {label}\n.param label={label}\n' + control, control)

    def test_unused_callable_function_does_not_taint_scalar_calls(self):
        body = ('.func forward(f) {f(2)}\n.func scalar(x) {x}\n.param trnoise=2\n'
                'Vsrc out 0 {scalar(trnoise)}')
        self.check_live_equivalence(body, 'Vsrc out 0 2')
        self.check_live_stochastic_source('.func relay(f) {sample(f)}\n'
                                          '.func sample(f) {f(2,.1,1)}\nVsrc out 0 {relay(agauss)}')

    def test_inherited_function_dependencies_resolve_in_child_scopes(self):
        relay = '.func relay(f) {sample(f)}\n'
        for opening, closing in (('.subckt', '.ends'), ('.macro', '.eom')):
            with self.subTest(declaration=opening):
                driver = (f'{opening} drv p\n'
                          '.func sample(f) {{f(2,.1,1)}}\n'
                          '{}Vsrc p 0 {{{}}}\n'
                          f'{closing} drv\nXdrv out drv')
                adder = driver.format('.func add(a,b,c) {a+b+c}\n', 'relay(add)')
                self.check_live_equivalence(relay + adder, 'Vsrc out 0 3.1')
                for wrapper, parameter, call in (
                        (relay, '.param level={relay(limit)}\n', 'level'),
                        ('.func relay() {sample(limit)}\n', '', 'relay()')):
                    with self.subTest(call=call):
                        body = wrapper + driver.format(parameter, call)
                        self.check_guard(body)
                        native = cosim.Circuit(body + LIVE_BIAS, 'flat')
                        value = cosim._simulate(native, LIVE_ANALYSIS, 'ngspice')[1]['victim'][0]
                        self.assertIn(round(value, 12), (1.0, 3.0))
                for definition, call in (('', 'relay(agauss)'),
                                         ('.func limit(x,lo,hi) {relay(agauss)}\n', 'limit(2,.1,1)')):
                    with self.subTest(call=call):
                        parameter = f'.param level={{{call}}}\n'
                        self.check_live_stochastic_source(relay + driver.format(definition + parameter, 'level'))
        self.check_live_equivalence(
            relay + '.subckt outer p\n.func sample(f) {1}\n.func fixed() {relay(limit)}\n'
            '.subckt inner q\n.func sample(f) {f(2,.1,1)}\nVsrc q 0 {fixed()}\n'
            '.ends inner\nXinner p inner\n.ends outer\nXouter out outer', 'Vsrc out 0 1')

    def test_callable_helper_checks_arguments_at_its_bound_call(self):
        helpers = '.func sample(f) {f(2,.1,1)}\n.func invoke(fn) {fn(limit)}\n'
        source = '.param level={invoke(sample)}\nVsrc out 0 {level}'
        body = helpers + source
        self.check_guard(body)
        native = cosim.Circuit(body + LIVE_BIAS, 'flat')
        value = cosim._simulate(native, LIVE_ANALYSIS, 'ngspice')[1]['victim'][0]
        self.assertIn(round(value, 12), (1.0, 3.0))

        adder = '.func add(a,b,c) {a+b+c}\n'
        self.check_live_equivalence(adder + helpers.replace('fn(limit)', 'fn(add)') + source,
                                    'Vsrc out 0 3.1')
        clamp = '.func limit(x,lo,hi) {max(lo,min(hi,x))}\n'
        self.check_live_equivalence(clamp + body, 'Vsrc out 0 1')
        self.check_guard(helpers + source.replace('invoke(sample)', 'invoke(unresolved)'))

    def test_inherited_callable_helper_checks_local_expansion(self):
        wrapper = '.func invoke(fn) {fn(agauss)}\n'
        for opening, closing in (('.macro', '.eom'), ('.subckt', '.ends')):
            with self.subTest(declaration=opening):
                driver = (f'{opening} drv p\n.func sample(f) {{f(2,.1,1)}}\n'
                          '.func limit(x,lo,hi) {invoke(sample)}\n'
                          '.param level={limit(2,.1,1)}\nVsrc p 0 {level}\n'
                          f'{closing} drv\nXdrv out drv')
                self.check_live_stochastic_source(wrapper + driver)
                clean = driver.replace('f(2,.1,1)', '2+.1+1')
                self.check_live_equivalence(wrapper + clean, 'Vsrc out 0 3.1')

    def test_forwarded_helper_binds_where_the_call_expands(self):
        helpers = ('.func sample(f) {2+.1+1}\n.func relay(f) {invoke(f)}\n'
                   '.func read() {relay(sample)}\n')
        invoke = '.func invoke(fn) {fn(agauss)}\n'
        driver = ('.macro drv p\n.func sample(f) {f(2,.1,1)}\n'
                  'Vsrc p 0 {read()}\n.eom drv\nXdrv out drv')
        self.check_live_equivalence(helpers + invoke + driver, 'Vsrc out 0 3.1')
        self.check_live_stochastic_source(helpers + driver.replace('Vsrc', invoke + 'Vsrc'))

    def test_transitive_includes_and_selected_sections(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'draws.inc').write_text('.param x=agauss\n$ unused\n+ (1,1,1)\n')
            middle = root / 'middle.inc'
            middle.write_text('.inc draws.inc\n')
            (root / 'nested.lib').write_text('.lib draw\n.inc middle.inc\n.endl\n')
            bundle = root / 'bundle.lib'
            bundle.write_text('.lib clean // nominal\n.param x=1\n.endl\n'
                              '.lib noisy\n.lib nested.lib draw\n.endl\n'
                              '.lib incomplete\n.param x=1\n')
            self.snapshot(f'.lib "{bundle}" CLEAN')
            for body in (f'.include "{middle}"', f'.lib "{bundle}" noisy'):
                with self.subTest(body=body), self.assertRaisesRegex(ValueError, REFUSAL):
                    self.snapshot(body)
            for section in ('absent', 'incomplete'):
                with self.subTest(section=section), self.assertRaisesRegex(ValueError, 'SPICE library section'):
                    self.snapshot(f'.lib "{bundle}" {section}')

    def test_shipped_sections(self):
        for name, section in (('zpdk45_mc.lib', 'tt'), ('zpdk45.lib', 'tt'), ('zpdk45_corner.lib', 'ff')):
            with self.subTest(name=name, section=section):
                self.snapshot(f'.lib "{LIB / name}" {section}')
        with self.assertRaisesRegex(ValueError, REFUSAL):
            self.snapshot(f'.lib "{LIB / "zpdk45_mc.lib"}" tt_mc')

    def test_comments_and_benign_identifiers_are_ignored(self):
        self.check_live_equivalence('.subckt trnoise p params: begin=0\nVsrc p 0 1\n.ends\n'
                                    'Xdrv out trnoise (begin=0)', 'Vsrc out 0 1')
        self.snapshot('* .param x=limit(1,0.1)\n.param v_limit=1\n.param limit=1\n// trnoise(1m 1n 0 0)\n$ trrandom(1 10n)\n'
                      'Vout trnoise 0 1 ,$ trrandom 1 10n 0 0.1\n'
                      'Iout trrandom 0 1 ; trnoise 1m 1n 0 0\n.param stim="PWL(0 3 1n 2)"\nVstim stim 0 {stim}')
        self.snapshot('Vsrc out limit (1)\nRout out 0 1k\nRlimit limit 0 1k\n'
                      '.param trnoise=1 trrandom=3 t0=0 tnext=1n\nVshape a 0 PWL(0 {trnoise +1} 1n 2)\n'
                      'Vnoise b 0 PWL(0 trnoise 1n 2)\nIrand c 0 PWL(0 trrandom 1n 2)\n'
                      'Vfirst d 0 PWL({t0} trnoise 1n 2)\nInext e 0 PWL(0 trrandom {tnext} 2)\n'
                      '.subckt limit (in out)\nRdiv in out 1k\n.ends limit\nXdiv a b limit')
        self.snapshot('  * .param x = agauss(0,1,1)\n.param x=1 // gauss(0,1,1)\n'
                      '# rnd()\n.title agauss(0,1,1)\n'
                      '$ rnd()\n// unif(1,1)\n.param y=1 $ rnd()\n.param z=1 ; aunif(1,1)')
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'gauss(0) $; values.inc'
            path.write_text('.param a=1\n')
            for quote in ('"', "'"):
                with self.subTest(quote=quote):
                    self.snapshot(f'.include {quote}{directory}//{path.name}{quote} // gauss(0,1,1)')
