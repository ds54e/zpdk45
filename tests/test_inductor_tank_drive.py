# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Compare the tank example's printed drive with its installed nominal deck."""

from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
import re
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
README = ROOT / 'examples/inductor/tank/README.md'
TITLE = 'Current-driven LC tank'
LEAD = 'The metal10 spiral and'
ATX = re.compile(r' {0,3}#{1,6}(?:[ \t]+([^\n]*)|$)')
SETEXT = re.compile(r' {0,3}(?:=+|-+)[ \t]*')
INDENTED = re.compile(r' {4}| {0,3}\t')
FENCE_OPEN = re.compile(r' {0,3}(?:(`{3,})[^`]*|(~{3,}).*)')
COMMENT_OPEN = re.compile(r' {0,3}<!--')
INLINE = re.compile(
    r'<!--.*?-->|(?P<code>(?<!`)(?P<quote>`+)(?!`).*?(?<!`)(?P=quote)(?!`))',
    re.S,
)
PIN = r'[A-Z][A-Z0-9_]*'
PIN_SPAN = re.compile(rf'`{PIN}`')
AMOUNT = r'[0-9]+(?:\.[0-9]+)?'
AMP_SCALE = {'A': 0, 'mA': -3, 'µA': -6, 'nA': -9, 'pA': -12}
PRINTED_CURRENT = rf'({AMOUNT}) ({"|".join(AMP_SCALE)})'
CLAUSES = (
    ('ground', r'\bcoil pin\b',
     rf'In the bench, `({PIN})` and coil pin `({PIN})` are at ground\.'),
    ('AC injection', r'\bAC current\b',
     rf'A {PRINTED_CURRENT} AC current enters `({PIN})`\.'),
    ('pulse height', r'\bpulse\b',
     rf'A separate transient analysis uses a single {PRINTED_CURRENT} pulse\b'),
)
NUMBER = rf'{AMOUNT}(?:e[+-]?[0-9]+)?'
NODE = r'(?:0|(?!gnd\b)[a-z][a-z0-9_]*)'
PROBE = re.compile(
    rf'Iprobe (?P<from_node>{NODE}) (?P<to_node>{NODE}) DC 0 AC (?P<ac>{NUMBER}) '
    rf'PULSE\(0 (?P<pulse>{NUMBER})(?: -?{NUMBER}){{5}}\)'
)


@dataclass(frozen=True)
class Drive:
    grounded_port: str
    grounded_pin: str
    driven_port: str
    ac: Decimal
    pulse: Decimal


def only(items, label):
    if len(items) != 1:
        raise ValueError(f'expected one {label}, found {len(items)}')
    return items[0]


def readme_blocks(page):
    """Yield headings and paragraphs before reading inline markup."""
    paragraph = []
    fence_close = None
    in_comment = False
    for line in page.splitlines():
        if fence_close is not None:
            if fence_close.fullmatch(line):
                fence_close = None
            continue
        if in_comment:
            in_comment = '-->' not in line
            continue
        if not paragraph and INDENTED.match(line):
            continue
        comment_open = COMMENT_OPEN.match(line)
        if comment_open:
            in_comment = '-->' not in line[comment_open.end():]
            if paragraph:
                yield False, paragraph
                paragraph = []
            continue

        heading = ATX.fullmatch(line)
        fence_open = FENCE_OPEN.fullmatch(line)
        if paragraph and SETEXT.fullmatch(line):
            title = ' '.join(paragraph)
            yield True, ' '.join(title.split())
            paragraph = []
        elif heading or fence_open or not line.strip():
            if paragraph:
                yield False, paragraph
                paragraph = []
            if heading:
                title = re.sub(r'(?:^|[ \t]+)#+[ \t]*$', '', heading[1] or '')
                yield True, ' '.join(title.split())
            if fence_open:
                marker = fence_open[1] or fence_open[2]
                fence_close = re.compile(rf' {{0,3}}{marker[0]}{{{len(marker)},}}[ \t]*')
        else:
            paragraph.append(line)
    if paragraph:
        yield False, paragraph


def paragraph_text(lines):
    """Return visible text and the text used to read the drive claims."""
    visible = []
    claims = []
    text = '\n'.join(lines)
    start = 0
    for span in INLINE.finditer(text):
        prose = text[start:span.start()]
        visible.append(prose)
        claims.append(prose)
        if span['code']:
            visible.append(span[0])
            # Only the pin operands need to be read from code spans.
            claims.append(span[0] if PIN_SPAN.fullmatch(span[0]) else '\0')
        start = span.end()
    visible.append(text[start:])
    claims.append(text[start:])
    return ' '.join(''.join(visible).split()), ' '.join(''.join(claims).split())


def drive_paragraph(page):
    sections = []
    in_section = False
    for heading, block in readme_blocks(page):
        if heading:
            in_section = block == TITLE
            if in_section:
                sections.append([])
        elif in_section:
            sections[-1].append(block)

    section = only(sections, f'{TITLE} section')
    paragraphs = []
    for block in section:
        visible, claims = paragraph_text(block)
        if re.match(rf'{LEAD}\b', claims):
            paragraphs.append((visible, claims))
    return only(paragraphs, 'spiral drive paragraph')


def printed_drive(page):
    _, paragraph = drive_paragraph(page)
    # Check the presence of claims independently of their operands.
    for label, lead, _ in CLAUSES:
        only(re.findall(lead, paragraph), f'{label} claim')

    readings = {}
    for label, _, form in CLAUSES:
        match = re.search(rf'(?:^|(?<=\. )){form}', paragraph)
        if not match:
            raise ValueError(f'invalid {label} claim in spiral drive paragraph')
        readings[label] = match.groups()

    ground, pin = readings['ground']
    ac, ac_unit, driven = readings['AC injection']
    pulse, pulse_unit = readings['pulse height']
    return Drive(ground, pin, driven, Decimal(f'{ac}e{AMP_SCALE[ac_unit]}'),
                 Decimal(f'{pulse}e{AMP_SCALE[pulse_unit]}'))


def circuit_cards(deck):
    """Collect top-level and subcircuit cards through the circuit's .end."""
    top = []
    blocks = []
    block = None
    control = False
    for line in deck.splitlines()[1:]:  # The first physical line is the SPICE title.
        card = line.strip()
        if not card or card.startswith('*'):
            continue
        if control:
            if card == '.endc':
                control = False
            continue
        directive = card.split()[0]
        if directive == '.subckt' and block is None:
            block = [card]
        elif directive == '.ends' and block is not None:
            blocks.append([*block, card])
            block = None
        elif block is not None:
            block.append(card)
        elif card == '.control':
            control = True
        elif card == '.end':
            return top, blocks
        else:
            top.append(card)
    raise ValueError('expected .end outside the subcircuit and control block')


def installed_drive(deck, coil_contract):
    top, blocks = circuit_cards(deck)
    header, *body, end = only(blocks, 'embedded subcircuit')
    dut = only([card for card in top if card[0].upper() == 'X'], 'top-level DUT call')
    probe = only([card for card in top if card[0].upper() == 'I'], 'top-level current source')
    coil = only([card for card in body
                 if card.split()[0].lower() == 'xcoil' or 'ind_spiral' in card.lower().split()],
                'spiral call inside TANK')

    for card in top:
        if card not in (dut, probe) and card.split()[0] not in ('.temp', '.options', '.lib'):
            raise ValueError(f'unsupported top-level card {card!r}')
    if any(card.split()[0] != 'Xcap' for card in body if card != coil):
        raise ValueError('unsupported circuit card inside TANK')

    formal = re.fullmatch(rf'\.subckt TANK ({PIN}) ({PIN})', header)
    if not formal or end != '.ends TANK' or formal[1] == formal[2]:
        raise ValueError(f'invalid TANK definition {header!r} to {end!r}')
    actual = re.fullmatch(rf'Xdut ({NODE}) ({NODE}) TANK', dut)
    if not actual or actual.groups().count('0') != 1:
        raise ValueError(f'invalid top-level DUT call {dut!r}')

    ports = dict(zip(formal.groups(), actual.groups(), strict=True))
    pin_names = [terminal['name'] for terminal in coil_contract['terminals']]
    parameters = ''.join(rf' {name}={NUMBER}' for name in coil_contract['parameters'])
    winding = re.fullmatch(rf'Xcoil ({PIN}) ({PIN}) ind_spiral{parameters}', coil)
    if not winding or set(winding.groups()) != ports.keys():
        raise ValueError(f'invalid spiral connections inside TANK {coil!r}')
    terminals = dict(zip(pin_names, (ports[port] for port in winding.groups()), strict=True))

    source = PROBE.fullmatch(probe)
    if not source or {source['from_node'], source['to_node']} != set(ports.values()):
        raise ValueError(f'invalid top-level probe source {probe!r}')
    node_ports = {node: port for port, node in ports.items()}
    grounded_pin, = [pin for pin, node in terminals.items() if node == '0']
    # Positive SPICE current enters the circuit at the second source node.
    return Drive(node_ports['0'], grounded_pin, node_ports[source['to_node']],
                 Decimal(source['ac']), Decimal(source['pulse']))


def disagreements(printed, installed):
    errors = []
    ground = (printed.grounded_port, printed.grounded_pin)
    actual_ground = (installed.grounded_port, installed.grounded_pin)
    if ground != actual_ground:
        errors.append(f'ground: README names {ground[0]} and coil pin {ground[1]}, '
                      f'deck grounds {actual_ground[0]} and coil pin {actual_ground[1]}')
    if printed.driven_port != installed.driven_port:
        errors.append(f'AC injection: README names {printed.driven_port}, deck drives {installed.driven_port}')
    for label, expected, actual in (('AC amplitude', printed.ac, installed.ac),
                                    ('pulse height', printed.pulse, installed.pulse)):
        if expected != actual:
            errors.append(f'{label}: README gives {expected:g} A, deck supplies {actual:g} A')
    return errors


class TankDriveReadmeTest(unittest.TestCase):
    def setUp(self):
        self.page = README.read_text(encoding='utf-8')
        self.paragraph, _ = drive_paragraph(self.page)
        self.claims = printed_drive(self.page)

    def with_paragraph(self, text):
        return f'# {TITLE}\n\n{text}\n\n## Reading the measurements\n'

    def test_paragraph_in_measurement_section_is_refused(self):
        page = self.with_paragraph('')
        for heading in ('## Reading the measurements', 'Reading the measurements\n------------------------'):
            with self.subTest(heading=heading):
                moved = page.replace('## Reading the measurements', f'{heading}\n\n{self.paragraph}')
                with self.assertRaisesRegex(ValueError, 'expected one spiral drive paragraph, found 0'):
                    printed_drive(moved)

    def test_duplicate_sections_and_paragraphs_are_counted(self):
        duplicate = self.paragraph.replace('AC current', 'AC voltage')
        with self.assertRaisesRegex(ValueError, f'expected one {TITLE} section, found 2'):
            printed_drive(f'{self.page}\n{TITLE}\n======================\n\n{duplicate}\n')
        with self.assertRaisesRegex(ValueError, 'expected one spiral drive paragraph, found 2'):
            printed_drive(self.with_paragraph(f'{self.paragraph}\n\n{duplicate}'))

    def test_malformed_duplicates_are_counted(self):
        for label, duplicate in (
            ('ground', 'In the bench, ??? and coil pin ??? are at ground.'),
            ('AC injection', 'A broken Hz AC current enters `???`.'),
            ('pulse height', 'A separate transient analysis uses a single broken Hz pulse.'),
        ):
            with self.subTest(label=label):
                with self.assertRaisesRegex(ValueError, f'expected one {label} claim, found 2'):
                    printed_drive(self.with_paragraph(f'{self.paragraph} {duplicate}'))

    def test_clause_beyond_blank_line_is_refused(self):
        separated = self.paragraph.replace(' A separate transient', '\n\nA separate transient')
        with self.assertRaisesRegex(ValueError, 'expected one pulse height claim, found 0'):
            printed_drive(self.with_paragraph(separated))

    def test_comments_and_fences_do_not_add_candidates(self):
        duplicate = 'A broken Hz AC current enters `???`.'
        prose = self.paragraph.replace('AC current', f'AC <!-- {duplicate} -->\ncurrent')
        hidden = f'<!--\n\n# {TITLE}\n\n{self.paragraph}\n-->'
        fence = f'~~~text\n# {TITLE}\n\n{self.paragraph}\n~~~~'
        page = self.with_paragraph(f'{prose}\n\n{hidden}\n\n{fence}')
        self.assertEqual(printed_drive(page), self.claims)

    def test_comment_block_splits_ac_claim(self):
        duplicate = 'A broken Hz AC current enters `???`.'
        hidden = f'<!-- {duplicate}\n\n# {TITLE}\n\n{self.paragraph} -->'
        fence = f'\n\n~~~text\n# {TITLE}\n\n{self.paragraph}\n~~~~'
        page = self.with_paragraph(self.paragraph.replace('AC current', f'AC\n{hidden}\ncurrent') + fence)
        with self.assertRaisesRegex(ValueError, 'expected one AC injection claim, found 0'):
            printed_drive(page)

    def test_indented_duplicate_does_not_add_candidate(self):
        page = self.with_paragraph(f'{self.paragraph}\n\n    {self.paragraph}')
        self.assertEqual(printed_drive(page), self.claims)

    def test_indented_paragraph_is_refused(self):
        for indent in ('    ', '\t'):
            for gap in ('\n', '\n\n'):
                with self.subTest(indent=indent, gap=gap):
                    page = f'# {TITLE}{gap}{indent}{self.paragraph}\n'
                    with self.assertRaisesRegex(ValueError, 'expected one spiral drive paragraph, found 0'):
                        printed_drive(page)

    def test_unmatched_backtick_cannot_expose_fenced_paragraph(self):
        page = self.with_paragraph(f'An unmatched `\n~~~\n`\n\n{self.paragraph}\n~~~')
        with self.assertRaisesRegex(ValueError, 'expected one spiral drive paragraph, found 0'):
            printed_drive(page)

    def test_comment_opener_in_indented_code_keeps_duplicate_visible(self):
        page = self.with_paragraph(f'{self.paragraph}\n\n    <!--\n\n{self.paragraph}\n\n<!-- draft -->')
        with self.assertRaisesRegex(ValueError, 'expected one spiral drive paragraph, found 2'):
            printed_drive(page)

    def test_unmatched_backtick_cannot_expose_commented_paragraph(self):
        page = self.with_paragraph(f'An unmatched `\n<!--\n`\n\n{self.paragraph}\n-->')
        with self.assertRaisesRegex(ValueError, 'expected one spiral drive paragraph, found 0'):
            printed_drive(page)

    def test_comment_block_ends_paragraph_before_indented_code(self):
        duplicate = re.sub(rf'{PRINTED_CURRENT} AC current', '2 µA AC current', self.paragraph)
        page = self.with_paragraph(f'{self.paragraph}\n\nNotes.\n<!-- draft -->\n    example\n{duplicate}')
        with self.assertRaisesRegex(ValueError, 'expected one spiral drive paragraph, found 2'):
            printed_drive(page)

    def test_comment_opener_in_inline_code_keeps_duplicate_visible(self):
        duplicate = 'A broken Hz AC current enters `???`.'
        page = self.with_paragraph(f'{self.paragraph} A literal `<!--`. {duplicate} <!-- draft -->')
        with self.assertRaisesRegex(ValueError, 'expected one AC injection claim, found 2'):
            printed_drive(page)

    def test_rewrapped_claims_match_in_amperes(self):
        rewrapped = self.paragraph.replace('coil pin', 'coil\npin').replace('µA', 'µA\n')
        self.assertNotEqual(rewrapped, self.paragraph)
        self.assertEqual(printed_drive(self.with_paragraph(rewrapped)), self.claims)
        rescaled = rewrapped.replace('1 µA', '0.001 mA')
        self.assertEqual(printed_drive(self.with_paragraph(rescaled)), self.claims)


class TankInstalledDriveTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from examples.inductor.tank.generate import install
        from generators.symbols.generate import all_contracts, generate

        scratch = ROOT / 'build/tmp'
        scratch.mkdir(parents=True, exist_ok=True)
        kit = Path(cls.enterClassContext(tempfile.TemporaryDirectory(dir=scratch)))
        generate(kit)
        installed = install(kit)
        cls.deck = (installed / 'sim/nominal.cir').read_bytes().decode()
        cls.circuit = (installed / 'netlist/tank.spice').read_bytes().decode()
        cls.coil = all_contracts()['ind_spiral']
        cls.claims = printed_drive(README.read_text(encoding='utf-8'))

    def compare(self, deck):
        return disagreements(self.claims, installed_drive(deck, self.coil))

    def test_installed_nominal_drive_matches_readme(self):
        errors = self.compare(self.deck)
        self.assertFalse(errors, '\n'.join(errors))

    def check_fault(self, deck, expected):
        from checks.examples.check import check_installed_deck

        check_installed_deck(deck, self.circuit)
        self.assertEqual(self.compare(deck), expected)
        self.assertEqual(self.compare(self.deck), [])

    def replace_card(self, deck, old, new):
        self.assertEqual(deck.count(f'\n{old}\n'), 1)
        return deck.replace(f'\n{old}\n', f'\n{new}\n')

    def test_exchanged_dut_nodes_change_ground_and_injection(self):
        dut = only([line for line in self.deck.splitlines() if line.startswith('Xdut ')], 'DUT card')
        instance, first, second, callee = dut.split()
        changed = self.replace_card(self.deck, dut, f'{instance} {second} {first} {callee}')
        ground, pin, driven = self.claims.grounded_port, self.claims.grounded_pin, self.claims.driven_port
        other_pin, = [terminal['name'] for terminal in self.coil['terminals'] if terminal['name'] != pin]
        self.check_fault(changed, [
            f'ground: README names {ground} and coil pin {pin}, deck grounds {driven} and coil pin {other_pin}',
            f'AC injection: README names {driven}, deck drives {ground}',
        ])

    def test_doubled_amplitudes_disagree_independently(self):
        source = only([line for line in self.deck.splitlines() if line.startswith('Iprobe ')], 'probe card')
        probe = PROBE.fullmatch(source)
        self.assertIsNotNone(probe)
        divisor = only([line for line in self.deck.splitlines() if line.startswith('let z = ')],
                       'impedance calculation')
        expression, denominator = divisor.rsplit('/', maxsplit=1)
        for operand, label in (('ac', 'AC amplitude'), ('pulse', 'pulse height')):
            with self.subTest(operand=operand):
                original = Decimal(probe[operand])
                start, stop = probe.span(operand)
                changed = self.replace_card(self.deck, source, f'{source[:start]}{2*original}{source[stop:]}')
                if operand == 'ac':
                    changed = self.replace_card(changed, divisor, f'{expression}/{2*Decimal(denominator)}')
                self.check_fault(changed, [f'{label}: README gives {original:g} A, deck supplies {2*original:g} A'])

    def test_cards_after_endc_count_as_top_level(self):
        top, _ = circuit_cards(self.deck)
        for initial, label in (('X', 'DUT call'), ('I', 'current source')):
            card = only([line for line in top if line.startswith(initial)], label)
            # A malformed second card still counts before operands are validated.
            for duplicate in (card, card.split()[0] + ' malformed'):
                with self.subTest(card=duplicate):
                    changed = self.replace_card(self.deck, '.endc', f'.endc\n{duplicate}')
                    with self.assertRaisesRegex(ValueError, f'expected one top-level {label}, found 2'):
                        self.compare(changed)

    def test_probe_direction_and_dialect(self):
        source = only([line for line in self.deck.splitlines() if line.startswith('Iprobe ')], 'probe card')
        name, first, second, operands = source.split(maxsplit=3)
        reversed_source = self.replace_card(self.deck, source, f'{name} {second} {first} {operands}')
        self.check_fault(reversed_source, [
            f'AC injection: README names {self.claims.driven_port}, deck drives {self.claims.grounded_port}',
        ])
        suffixed = re.sub(r' AC \S+', ' AC 1u', source)
        for invalid in (source.replace('PULSE(0 ', 'PULSE(1e-9 '), suffixed):
            with self.subTest(source=invalid):
                changed = self.replace_card(self.deck, source, invalid)
                with self.assertRaisesRegex(ValueError, 'invalid top-level probe source'):
                    self.compare(changed)

    def test_title_comments_and_control_commands_stay_outside_circuit(self):
        top, _ = circuit_cards(self.deck)
        dut = only([line for line in top if line.startswith('X')], 'DUT card')
        title, _, circuit = self.deck.partition('\n')
        self.assertTrue(title)
        changed = self.replace_card(f'{dut}\n* {dut}\n{circuit}', '.control', f'.control\n{dut}')
        self.assertEqual(self.compare(changed + dut + '\n'), [])
