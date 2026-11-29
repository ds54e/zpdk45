# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check that the installed tank receives one pulse and then rings freely."""
from dataclasses import dataclass
import math
from pathlib import Path
import re
import tempfile
import unittest

from generators.klayout.release import checked_release, kit_version, reached, read


ROOT = Path(__file__).resolve().parents[1]
TECH = ROOT / 'tech'
NUMBER = re.compile(r'[+-]?(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?')
PROBE = re.compile(rf'DC[ \t]+(\S+)[ \t]+AC[ \t]+{NUMBER.pattern}[ \t]+PULSE\(([^()]*)\)',
                   re.IGNORECASE | re.ASCII)
DRIVE_OVERRIDE = re.compile(r'''(?:alter(?:mod|param)?[ \t]+['"]?@?|let[ \t]+@)([^\s\[='"]+)''',
                            re.IGNORECASE | re.ASCII)


def spiral_selected():
    marker, = (layer for layer in read(TECH / 'layers.json')['layers'] if layer['name'] == 'inductor')
    return reached(checked_release(marker['release'], 'inductor'), kit_version(TECH))


def deck_cards(text):
    """Collect top-level circuit cards and control commands before validating them."""
    circuit, commands = [], []
    control, depth = False, 0
    previous = None
    for line in text.split('\n')[1:]:  # The first line is the SPICE title.
        card = line.strip()
        if not card or card.startswith(('*', '#')):
            continue
        comment = r';|//|\$ ' if control else r';|//|(?:^|(?<=[ \t,]))\$'
        card = re.split(comment, card, maxsplit=1)[0].rstrip()
        if not card:
            continue
        if card.startswith('+'):
            # Keep the continuation marker so the selected operands reject this spelling.
            if previous is not None:
                previous[-1] += ' ' + card
            continue
        previous = None
        head = card.split(maxsplit=1)[0].lower()
        if head == '.control':
            control = True
        elif head == '.endc':
            control = False
        elif control:
            previous = commands
        elif head == '.subckt':
            depth += 1
        elif head == '.ends':
            depth -= 1
        elif head == '.end' and depth == 0:
            return circuit, commands
        elif depth == 0:
            previous = circuit
        if previous is not None:
            previous.append(card)
    raise AssertionError('expected a final top-level .end')


def drives_tank(card):
    name, *words = re.split(r'[ \t(),]+', card.lower(), maxsplit=3)
    # The nominal instance connects the tank across p and ground. Include the
    # named probe even if a damaged card is missing one or both terminals.
    nodes = {'0' if node == 'gnd' else node for node in words[:2]}
    return name == 'iprobe' or (name.startswith(('i', 'v', 'b', 'e', 'f', 'g', 'h')) and nodes == {'0', 'p'})


def finite_number(token, field):
    if not NUMBER.fullmatch(token) or not math.isfinite(value := float(token)):
        raise AssertionError(f'{field} expected a finite ASCII decimal, observed {token!r}')
    return value


@dataclass(frozen=True)
class PulseWindow:
    end: float
    cutoff: float
    next_onset: float
    stop: float


def check_pulse_window(path, cutoff):
    """Compare the requested drive and record in seconds."""
    circuit, commands = deck_cards(path.read_text(encoding='utf-8'))
    drives = [card for card in circuit if drives_tank(card)]
    transients = [card for card in commands if card.split()[0].lower() in ('tran', '.tran')]
    transients.extend(card for card in circuit if card.split()[0].lower() == '.tran')
    if len(drives) != 1:
        raise AssertionError(f'{path.name}: expected one top-level tank drive, found {len(drives)}')
    if len(transients) != 1:
        raise AssertionError(f'{path.name}: expected one transient request, found {len(transients)}')

    name, *source = drives[0].split(maxsplit=3)
    if len(source) != 3 or not name.lower().startswith('i') or not (probe := PROBE.fullmatch(source[2])):
        raise AssertionError(f'{path.name}: unsupported tank drive card {drives[0]!r}')
    for command in commands:
        if (override := DRIVE_OVERRIDE.match(command)) and override[1].lower() == name.lower():
            raise AssertionError(f'{path.name}: unsupported tank drive override {command!r}')

    fields = ('initial level', 'pulse level', 'delay', 'rise', 'fall', 'plateau width', 'repetition period')
    operands = probe[2].split()
    if len(operands) != len(fields) or not probe[2].isascii():
        raise AssertionError(f'{path.name}: expected seven ASCII PULSE operands, observed {probe[2]!r}')
    initial, level, delay, rise, fall, width, period = (
        finite_number(token, f'PULSE {field}') for field, token in zip(fields, operands, strict=True)
    )
    if finite_number(probe[1], 'drive DC level') != 0 or initial != 0 or level == 0:
        raise AssertionError(f'{path.name}: expected a nonzero pulse from a zero baseline')
    for field, value in zip(fields[3:], (rise, fall, width, period), strict=True):
        if value <= 0:
            raise AssertionError(f'{path.name}: PULSE {field} must be positive, observed {value:.17g} s')

    request = transients[0]
    command, *times = request.split()
    if command.lower() != 'tran' or len(times) != 4 or not request.isascii():
        raise AssertionError(f'{path.name}: expected tran step stop start maxstep in control scope, observed {request!r}')
    _, stop, start, _ = (finite_number(token, f'tran {field}')
                         for field, token in zip(('step', 'stop', 'start', 'maxstep'), times, strict=True))

    end, next_onset = delay + rise + width + fall, delay + period
    if not math.isfinite(end) or not math.isfinite(next_onset):
        raise AssertionError(f'{path.name}: nonfinite pulse end or next onset')
    if not 0 <= start <= delay < end:
        raise AssertionError(f'{path.name}: record start {start:.17g} s must include pulse onset '
                             f'{delay:.17g} s before pulse end {end:.17g} s')
    if end > cutoff:
        raise AssertionError(f'{path.name}: pulse returns to zero at {end:.17g} s after crest cutoff {cutoff:.17g} s')
    if cutoff >= stop:
        raise AssertionError(f'{path.name}: record stop {stop:.17g} s must follow crest cutoff {cutoff:.17g} s')
    # The source is still at zero at the instant the next rise begins.
    if next_onset < stop:
        raise AssertionError(f'{path.name}: second rising edge at {next_onset:.17g} s before record stop {stop:.17g} s')
    return PulseWindow(end, cutoff, next_onset, stop)


@unittest.skipUnless(spiral_selected(), 'spiral inductor is unavailable in the selected kit')
class InductorPulseWindowTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from examples.inductor.tank import bench
        from examples.inductor.tank.generate import install
        from generators.symbols.generate import generate as generate_symbols

        build = ROOT / 'build'
        build.mkdir(exist_ok=True)
        private = Path(cls.enterClassContext(tempfile.TemporaryDirectory(prefix='pulse-window-', dir=build)))
        kit = private / 'kit'
        generate_symbols(kit)
        cls.deck = install(kit) / 'sim/nominal.cir'
        cls.clean = cls.deck.read_bytes()
        f0 = bench.components().f0
        cls.period = 1 / f0
        cls.cutoff = 0.5 / f0

    def check_installed(self):
        return check_pulse_window(self.deck, self.cutoff)

    def test_installed_pulse_leaves_the_record_free(self):
        self.check_installed()

    def pulse_operands(self):
        pulse, = re.finditer(rb'(?im)^Iprobe[ \t]+[^\r\n]*\bPULSE\(([^()\r\n]*)\)', self.clean)
        return [
            (pulse.start(1) + field.start(), pulse.start(1) + field.end())
            for field in re.finditer(rb'\S+', pulse[1])
        ]

    def change_pulse_operand(self, index, value):
        first, last = self.pulse_operands()[index]
        return self.clean[:first] + str(value).encode('utf-8') + self.clean[last:]

    def pulse_values(self):
        return [float(self.clean[first:last]) for first, last in self.pulse_operands()]

    def compare_copy(self, text, error=None):
        with tempfile.NamedTemporaryFile(prefix='control-', suffix='.cir', dir=self.deck.parent) as control:
            control.write(text)
            control.flush()
            copy = Path(control.name)
            if error is None:
                result = check_pulse_window(copy, self.cutoff)
            else:
                with self.assertRaisesRegex(AssertionError, error):
                    check_pulse_window(copy, self.cutoff)
                result = None
        self.assertEqual(self.deck.read_bytes(), self.clean)
        self.check_installed()
        return result

    def test_rejects_repeat_and_late_return(self):
        clean = self.check_installed()
        _, _, delay, rise, fall, _, _ = self.pulse_values()
        repetition = 3 * self.period
        next_onset = delay + repetition
        late_end = delay + rise + self.cutoff + fall
        self.compare_copy(self.change_pulse_operand(6, repetition), re.escape(
            f'second rising edge at {next_onset:.17g} s before record stop {clean.stop:.17g} s'))
        self.compare_copy(self.change_pulse_operand(5, self.cutoff), re.escape(
            f'pulse returns to zero at {late_end:.17g} s after crest cutoff {self.cutoff:.17g} s'))

    def test_accepts_other_legal_times_and_onset_at_stop(self):
        clean = self.check_installed()
        *_, width, repetition = self.pulse_values()
        shorter = self.compare_copy(self.change_pulse_operand(5, width / 2))
        self.assertLess(shorter.end, clean.end)
        later = self.compare_copy(self.change_pulse_operand(6, 2 * repetition))
        self.assertGreater(later.next_onset, clean.next_onset)
        at_stop, edits = re.subn(rb'(?m)^(tran \S+ )\S+',
                                 lambda m: m[1] + str(clean.next_onset).encode('ascii'), self.clean)
        self.assertEqual(edits, 1)
        boundary = self.compare_copy(at_stop)
        self.assertEqual(boundary.stop, boundary.next_onset)

    def test_counts_active_cards_before_parsing_operands(self):
        for fault, error in (
            (self.clean.replace(b'.endc\n', b'.endc\nIextra p 0 DC 1e-6\n'), 'tank drive, found 2'),
            (self.clean.replace(b'.endc\n', b'.endc\nVextra p 0 broken\n'), 'tank drive, found 2'),
            (self.clean.replace(b'.endc\n', b'.endc\n.tran broken\n'), 'transient request, found 2'),
            (self.clean.replace(b'\ntran ', b'\ntran broken\ntran '), 'transient request, found 2'),
        ):
            with self.subTest(error=error, fault=fault.splitlines()[-3:-1]):
                self.compare_copy(fault, error)

    def test_rejects_malformed_operands_and_drive_overrides(self):
        for value in ('1_0e-9', '1e999', '3n', '３e-9'):
            with self.subTest(repetition=value):
                self.compare_copy(self.change_pulse_operand(6, value), 'ASCII PULSE operands|finite ASCII decimal')
        for fault, error in (
            (self.change_pulse_operand(3, 0), 'PULSE rise must be positive'),
            (self.clean.replace(b' PULSE(', b' DC 0 PULSE('), 'unsupported tank drive card'),
            (re.sub(rb'(?m)(^Iprobe .*)$', rb'\1 m=0', self.clean), 'unsupported tank drive card'),
            (self.clean.replace(b'\n.control', b'\n+ DC 0\n.control'), 'unsupported tank drive card'),
            (self.clean.replace(b'\ntran ', b'\nalter @Iprobe[pulse] = 0\ntran '), 'unsupported tank drive override'),
            (re.sub(rb'(?m)^(tran \S+ )\S+', rb'\g<1>1_0e-9', self.clean), 'tran stop expected a finite ASCII decimal'),
        ):
            with self.subTest(error=error):
                self.compare_copy(fault, error)

    def test_record_covers_pulse_onset_and_crest_cutoff(self):
        _, _, delay, *_ = self.pulse_values()
        for start, stop, error in (
            (delay, self.period, None),
            ((delay + self.cutoff) / 2, self.period, 'record start .* must include pulse onset'),
            (0, self.cutoff, 'record stop .* must follow crest cutoff'),
        ):
            with self.subTest(start=start, stop=stop):
                request = re.sub(rb'(?m)^(tran \S+ )\S+ \S+',
                                 lambda m: m[1] + f'{stop} {start}'.encode('ascii'), self.clean)
                self.compare_copy(request, error)

    def test_ignores_inactive_cards_and_output_precision(self):
        precision = self.clean.replace(b'set numdgt=16', b'* Output precision\nset numdgt=14')
        self.assertNotEqual(precision, self.clean)
        self.assertEqual(self.compare_copy(precision), self.check_installed())
        _, _, body = self.clean.partition(b'\n')
        extra = b'Iprobe 0 p title\n* Iextra 0 p comment\n' + body
        extra = extra.replace(b'.ends TANK', b'Iextra 0 p inside_subcircuit\n.ends TANK')
        extra = extra.replace(b'\nquit\n', b'\necho Iextra 0 p\nquit\n')
        self.assertEqual(self.compare_copy(extra), self.check_installed())
