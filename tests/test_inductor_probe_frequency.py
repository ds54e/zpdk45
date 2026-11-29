# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check the frequency and port conversions in the isolated-coil probe."""

from dataclasses import dataclass
from decimal import Decimal
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from generators.klayout.release import kit_version


ROOT = Path(__file__).resolve().parents[1]
MEASUREMENT_HZ = 1000  # The specified low-frequency measurement.
LEGACY_HZ = 100_000_000
NUMBER = r'(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:e[+-]?[0-9]+)?'


def only(items, label):
    if len(items) != 1:
        raise ValueError(f'expected one {label}, found {len(items)}')
    return items[0]


def active_deck(text):
    # The first physical line is the SPICE title.
    lines = [line.strip(' \t') for line in text.split('\n')[1:]]
    lines = [line for line in lines if line and (not line.startswith('*') or line.startswith('*#'))]
    if '.control' not in lines:
        raise ValueError('missing probe .control block')
    start = lines.index('.control')
    commands = []
    for line in lines[start + 1:]:
        if line == 'quit':
            return lines[:start], commands
        if line.split(maxsplit=1)[0].lower() in {'quit', '.endc', '.end'}:
            break
        commands.append(line)
    raise ValueError('missing active probe quit command')


def check_fixture(cards, library, coils):
    if cards[:1] != [f'.lib "{library}" typ'] or len(cards) != 1 + 2 * len(coils):
        raise ValueError('expected the nominal library and paired probe fixture cards')
    for index, expected in enumerate(coils):
        source, instance = cards[1 + 2 * index:3 + 2 * index]
        port = f'p{index}'
        if source != f'I{index} 0 {port} 1 AC 1':
            raise ValueError(f'{port} needs a one-ampere DC and AC source')
        prefix = f'X{index} {port} 0 ind_spiral '
        if not instance.startswith(prefix):
            raise ValueError(f'{port} needs its isolated ind_spiral call')
        parameters = {}
        for token in instance[len(prefix):].split(' '):
            match = re.fullmatch(rf'([A-Z]+)=({NUMBER})', token)
            if not match or match[1] in parameters:
                raise ValueError(f'{port} has an invalid or repeated instance parameter {token!r}')
            parameters[match[1]] = Decimal(match[2])
        if parameters != expected:
            raise ValueError(f'{port} has unexpected fixture parameters {parameters}')


@dataclass(frozen=True)
class Request:
    start_hz: Decimal
    stop_hz: Decimal
    divisor_hz: tuple[Decimal, ...]

    def require_measurement(self):
        if (self.start_hz, self.stop_hz) != (MEASUREMENT_HZ, MEASUREMENT_HZ):
            raise ValueError(f'AC request start {self.start_hz:f} Hz, stop {self.stop_hz:f} Hz; '
                             f'expected both at {MEASUREMENT_HZ} Hz')
        for index, hz in enumerate(self.divisor_hz):
            if hz != MEASUREMENT_HZ:
                raise ValueError(f'p{index} divisor uses {hz:f} Hz; expected {MEASUREMENT_HZ} Hz')


def read_request(text, library, coils):
    cards, commands = active_deck(text)
    ports = range(len(coils))

    def candidates(prefix):
        return [(index, line) for index, line in enumerate(commands)
                if re.match(prefix, line, re.ASCII | re.IGNORECASE)]

    # Count commands by their verb or destination before reading their operands.
    ac_index, ac = only(candidates(r'ac\b'), 'AC request')
    _, r_write = only(candidates(r'wrdata[ \t]+r\.dat\b'), 'r.dat write')
    l_index, l_write = only(candidates(r'wrdata[ \t]+l\.dat\b'), 'l.dat write')
    definitions = [only(candidates(rf'let[ \t]+l{index}\b'), f'p{index} (l{index}) definition')
                   for index in ports]

    request = re.fullmatch(rf'ac lin 1 ({NUMBER}) ({NUMBER})', ac)
    if not request:
        raise ValueError(f'invalid AC request {ac!r}; expected one linear point')

    divisors = []
    for index, (position, line) in enumerate(definitions):
        match = re.fullmatch(rf'let l{index}=imag\(v\(p{index}\)\)/\(2\*pi\*({NUMBER})\)', line)
        if not match:
            raise ValueError(f'p{index} needs its own imaginary voltage in l{index}: {line!r}')
        if not ac_index < position < l_index:
            raise ValueError(f'p{index} definition must run after the AC request and before the l.dat write')
        divisors.append(Decimal(match[1]))

    columns = l_write.split(' ')[2:]
    for index in ports:
        actual = columns[index] if index < len(columns) else '<missing>'
        if actual != f'l{index}':
            raise ValueError(f'l.dat column for p{index} needs l{index}, found {actual!r}')
    if l_write != 'wrdata l.dat ' + ' '.join(f'l{index}' for index in ports):
        raise ValueError(f'invalid l.dat write {l_write!r}')
    if r_write != 'wrdata r.dat ' + ' '.join(f'v(p{index})' for index in ports):
        raise ValueError(f'invalid r.dat write {r_write!r}')
    if commands != ['set numdgt=17', 'set wr_singlescale', 'op', r_write, ac,
                    *(line for _, line in sorted(definitions)), l_write, 'rusage all']:
        raise ValueError('unexpected command or order in the isolated probe')

    check_fixture(cards, library, coils)
    return Request(Decimal(request[1]), Decimal(request[2]), tuple(divisors))


@unittest.skipUnless(kit_version() >= (1, 2), 'requires the spiral inductor from kit 1.2')
class InductorProbeFrequency(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from checks.models.inductor import check
        from examples.inductor.tank import bench, design
        from generators.inductor.segments import inductance_h

        cls.check = check
        cls.library = ROOT / 'models/lib' / check.LIBRARY
        cls.coils = (design.COIL, dict(design.COIL, DOUT=80002.5, N=3))
        tank = bench.components()
        other = check.ind_spiral(**cls.coils[1])
        cls.reference = ((tank.r, tank.l),
                         (check.resistance(check.Inputs(), other), inductance_h(other.segments)))

    def setUp(self):
        build = ROOT / 'build'
        build.mkdir(exist_ok=True)
        self.work = Path(subprocess.check_output(['mktemp', '-d'], text=True,
                                                 env={**os.environ, 'TMPDIR': str(build)}).strip())
        self.addCleanup(shutil.rmtree, self.work)

    def read(self, text):
        return read_request(text, self.library, self.coils)

    def acquire(self, label):
        captures = []

        def invoke(tool, args, directory, log_label):
            self.assertEqual(tool, 'ngspice')
            text = (directory / args[-1]).read_text()
            request = self.read(text)
            omega = 2 * math.pi * float(request.start_hz)
            # A one-ampere source gives Vdc=R and Im(Vac)=omega*L.
            (directory / 'r.dat').write_text('0 ' + ' '.join(str(r) for r, _ in self.reference) + '\n')
            inductances = [omega * l / (2 * math.pi * float(divisor))
                           for (_, l), divisor in zip(self.reference, request.divisor_hz, strict=True)]
            (directory / 'l.dat').write_text(f'{request.start_hz} ' + ' '.join(map(str, inductances)) + '\n')
            captures.append((text, request))
            return subprocess.CompletedProcess(args, 0, 'No. of Data Rows : 1\n' * 2
                                               + 'Subckt and Param expansion time = 0\n', '')

        native = SimpleNamespace(work=self.work, invoke=invoke)
        deck = self.check.deck(self.library, 'typ', self.coils)
        measured, _ = self.check.simulate(native, label, deck, len(self.coils))
        (text, request), = captures
        return text, request, measured

    def compare_rl(self, measured):
        return [self.check.compare(values, reference, (self.check.R_REL, self.check.L_REL))
                for values, reference in zip(measured, self.reference, strict=True)]

    def test_nominal_probe_requests_one_kilohertz(self):
        _, request, measured = self.acquire('nominal')
        request.require_measurement()
        self.compare_rl(measured)
        for first, second in zip(*self.reference, strict=True):
            self.assertNotEqual(first, second)

    def test_coordinated_legacy_frequency_passes_the_rl_comparison(self):
        _, nominal, measured = self.acquire('nominal')
        nominal.require_measurement()
        nominal_errors = self.compare_rl(measured)
        with patch.object(self.check, 'PROBE_HZ', LEGACY_HZ):
            _, legacy, legacy_measured = self.acquire('legacy')
        self.assertEqual(legacy.divisor_hz, (LEGACY_HZ, LEGACY_HZ))
        self.assertEqual(self.compare_rl(legacy_measured), nominal_errors)
        with self.assertRaisesRegex(ValueError, r'AC request start 100000000 Hz, stop 100000000 Hz'):
            legacy.require_measurement()
        _, restored, restored_measured = self.acquire('restored')
        self.assertEqual(restored, nominal)
        restored.require_measurement()
        self.assertEqual(restored_measured, measured)

    def test_independent_stop_divisor_and_column_controls(self):
        text, request, _ = self.acquire('nominal')
        request.require_measurement()
        for altered, diagnosis in (
            (re.sub(r'(?m)^(ac lin 1 \S+) \S+$', r'\g<1> 100000000', text),
             r'AC request .*stop 100000000 Hz'),
            (re.sub(r'(?m)^(let l1=.*\*)[^)]+\)$', r'\g<1>100000000)', text),
             r'p1 divisor uses 100000000 Hz'),
            (text.replace('wrdata l.dat l0 l1', 'wrdata l.dat l0 l0'),
             r"l.dat column for p1 needs l1, found 'l0'"),
        ):
            with self.subTest(diagnosis=diagnosis), self.assertRaisesRegex(ValueError, diagnosis):
                self.read(altered).require_measurement()
        self.read(text).require_measurement()

    def test_only_active_commands_count(self):
        text, _, _ = self.acquire('nominal')
        ac = next(line for line in text.splitlines() if line.startswith('ac '))
        l1 = next(line for line in text.splitlines() if line.startswith('let l1='))
        write = 'wrdata l.dat l0 l1'
        for altered, diagnosis in (
            (text.replace(ac, f'{ac}\nac malformed'), 'one AC request, found 2'),
            (text.replace(ac, 'ac lin 2 1000 1000'), 'expected one linear point'),
            (text.replace(ac, 'ac dec 1 1000 1000'), 'expected one linear point'),
            (text.replace(l1, f'{l1}\nlet l1=malformed'), r'one p1 \(l1\) definition, found 2'),
            (text.replace(write, f'{write}\nwrdata l.dat'), 'one l.dat write, found 2'),
            (text.replace(text.splitlines()[0], ac, 1).replace(f'\n{ac}\n', f'\n* {ac}\n'),
             'one AC request, found 0'),
            (text.replace(l1, l1.replace('l1=', 'unused=')), r'one p1 \(l1\) definition, found 0'),
            (text.replace(l1, l1.replace('v(p1)', 'v(p0)')), 'p1 needs its own imaginary voltage'),
            (text.replace(f'{l1}\n{write}', f'{write}\n{l1}'), 'p1 definition must run'),
            (text.replace(write + '\n', '').replace('quit\n', f'quit\n{write}\n'), 'one l.dat write, found 0'),
        ):
            with self.subTest(diagnosis=diagnosis), self.assertRaisesRegex(ValueError, diagnosis):
                self.read(altered)

    def test_numeric_operands_and_instance_parameters(self):
        text, _, _ = self.acquire('nominal')
        ac = next(line for line in text.splitlines() if line.startswith('ac '))
        self.read(text.replace(ac, 'ac lin 1 1e+03 1000.0')).require_measurement()
        self.read(text.replace('DOUT=80002.5', 'DOUT=8.00025e+04')).require_measurement()
        for operand in ('1_000', '１０００', '1000.', '+1000', '1k'):
            with self.subTest(operand=operand), self.assertRaisesRegex(ValueError, 'invalid AC request'):
                self.read(text.replace(ac, f'ac lin 1 1000 {operand}'))
        for field in ('DOUT=80_000', 'DOUT=80000 DOUT=80000'):
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, 'p0 .* instance parameter'):
                self.read(text.replace('DOUT=80000', field))
