# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check the installed nominal tank deck's time and port voltage output."""

from pathlib import Path
import posixpath
import re
import tempfile
import unittest

from generators.klayout.release import kit_version


ROOT = Path(__file__).resolve().parents[1]
RING = 'ring.dat'
NUMBER = r'[+-]?[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?'
IDENT = r'[A-Za-z][A-Za-z0-9_]*'
NODE = rf'(?:0|{IDENT})'
PROBE = re.compile(rf'Iprobe ({NODE}) ({NODE}) DC {NUMBER} AC {NUMBER} '
                   rf'PULSE\({NUMBER}(?: {NUMBER}){{6}}\)')
TRAN = re.compile(rf'tran(?: {NUMBER}){{4}}')
CONTROL_TERMINATORS = {'quit', 'exit'}
PLOT_CHANGES = {
    'dc', 'op', 'noise', 'tf', 'pz', 'sens', 'disto', 'sp', 'hb', 'pss', 'run', 'resume',
    'setplot', 'destroy', 'load', 'linearize', 'cutout', 'fft', 'psd', 'spec',
    'setcirc', 'remcirc', 'removecirc', 'reset', 'stop', 'step',
}
VECTOR_CHANGES = {
    'save', 'remvec', 'remzerovec', 'compose', 'unlet', 'settype', 'reshape',
    'transpose', 'define', 'undefine', 'cross', 'meas', 'fread',
}
INDIRECT_COMMANDS = {
    'if', 'else', 'end', 'while', 'dowhile', 'repeat', 'foreach', 'goto', 'label', 'break', 'continue',
    'alias', 'unalias', 'source', 'mc_source', 'shell', 'cd', 'chdir', 'aspice', 'circbyline', 'edit',
}
NAMED_OUTPUTS = {'wrdata', 'write', 'hardcopy', 'snsave', 'wrs2p', 'wrnodev'}


def refuse(path, reason, *cards):
    raise ValueError(f'{path.name} ({RING}): {reason}: ' + ' | '.join(cards))


def one_card(path, cards, label):
    if len(cards) != 1:
        refuse(path, f'expected one {label}, found {len(cards)}', *cards)
    return cards[0]


def deck_sections(path):
    """Read the emitted deck, retaining top-level cards after the control block."""
    sections = {name: [] for name in ('top', 'tank', 'control')}
    scope = 'top'
    for line in path.read_text(encoding='utf-8').splitlines()[1:]:  # SPICE title
        card = line.strip()
        if not card or card.startswith('*'):
            continue
        tag = card.split()[0].lower()
        if tag in ('.subckt', '.control'):
            part = 'tank' if tag == '.subckt' else 'control'
            if scope != 'top' or sections[part] or not card.startswith(tag):
                refuse(path, 'unsupported deck structure', card)
            if part == 'control' and card != '.control':
                refuse(path, 'unsupported control block', card)
            scope = part
        sections[scope].append(card)
        if tag in ('.ends', '.endc', '.end'):
            expected = {'tank': '.ends TANK', 'control': '.endc', 'top': '.end'}
            if card != expected[scope]:
                refuse(path, 'unsupported deck structure', card)
            if scope == 'top':
                return sections['top'][:-1], sections['tank'], sections['control'][1:-1]
            scope = 'top'
    refuse(path, 'missing final .end')


def driven_node(path, top, tank, contracts):
    """Identify the probe's driven node and common ground from TANK's wiring."""
    dut = one_card(path, [card for card in top if card[0].lower() == 'x'], 'top-level DUT call')
    probe = one_card(path, [card for card in top if card[0].lower() == 'i'], 'top-level probe source')
    for card in top:
        if card not in (dut, probe) and card.split()[0] not in ('.temp', '.options', '.lib'):
            refuse(path, 'unsupported top-level card', card)
    if not tank or not (formal := re.fullmatch(rf'\.subckt TANK ({IDENT}) ({IDENT})', tank[0])):
        refuse(path, 'unsupported TANK definition', *tank)
    ports = {pin.lower() for pin in formal.groups()}
    if len(ports) != 2:
        refuse(path, 'expected two distinct TANK terminals', tank[0])
    actual = re.fullmatch(rf'Xdut ({NODE}) ({NODE}) TANK', dut)
    source = PROBE.fullmatch(probe)
    if not source:
        refuse(path, 'unsupported probe source syntax or number', probe)
    if (not actual or source[1] != '0' or source[2].lower() in ('0', 'gnd')
            or {node.lower() for node in actual.groups()} != {'0', source[2].lower()}):
        refuse(path, 'expected the DUT and probe to share a driven terminal and ground return', dut, probe)

    body = tank[1:-1]
    for instance, model in (('Xcoil', 'ind_spiral'), ('Xcap', 'cap_mom')):
        card = one_card(path, [line for line in body if line.split()[0].lower() == instance.lower()],
                        f'{instance} instance in TANK')
        name, *fields = card.split()
        if (name != instance or len(fields) < 3 or fields[2] != model
                or {pin.lower() for pin in fields[:2]} != ports):
            refuse(path, 'unsupported TANK instance connections', card)
        names = set()
        for assignment in fields[3:]:
            key, _, value = assignment.partition('=')
            if key.lower() in names:
                refuse(path, f'repeated instance parameter {key}', card)
            if key not in contracts[model]['parameters'] or not re.fullmatch(NUMBER, value):
                refuse(path, f'unsupported instance parameter or number {assignment}', card)
            names.add(key.lower())
        if names != {key.lower() for key in contracts[model]['parameters']}:
            refuse(path, 'missing instance parameters', card)
    if len(body) != 2:
        refuse(path, 'unsupported cards in TANK', *body)
    return source[2]


def check_ring_voltage(path, contracts):
    top, tank, control = deck_sections(path)
    writes = []
    for index, card in enumerate(control):
        if card in CONTROL_TERMINATORS:
            control = control[:index]
            break
        command, *args = card.split()
        if command.lower() in NAMED_OUTPUTS and args:
            # Count noncanonical spellings of the destination before checking operands.
            filename = args[0].strip("\"'")
            if posixpath.normpath(filename) == RING or filename == str(path.with_name(RING)):
                writes.append((index, card))
    if len(writes) != 1:
        refuse(path, f'write multiplicity: expected one destination write, found {len(writes)}',
               *(card for _, card in writes))
    write_index, write = writes[0]
    operands = write.split()
    if operands[:2] != ['wrdata', RING]:
        refuse(path, 'unsupported destination write', write)

    driven = driven_node(path, top, tank, contracts)
    selected = None
    transient = None
    for index, card in enumerate(control):
        command, *args = card.split()
        tag = command.lower()
        if (tag in INDIRECT_COMMANDS or tag in CONTROL_TERMINATORS or not re.fullmatch(IDENT, command)
                or re.search(r'[;\\\x60]', card)):
            refuse(path, 'unsupported control command syntax', card)
        if ('>' in card or (tag == 'wrdata' and not args)
                or (tag in NAMED_OUTPUTS and args and not re.fullmatch(r'[A-Za-z0-9_./-]+', args[0]))):
            refuse(path, 'unsupported output destination syntax', card)
        if index >= write_index:
            continue
        if tag == 'tran':
            if transient or not TRAN.fullmatch(card):
                refuse(path, 'unsupported transient analysis', *(item for item in (transient, card, write) if item))
            transient = selected = card
        elif tag == 'ac':
            selected = card
        elif tag in PLOT_CHANGES:
            refuse(path, 'unsupported analysis or plot change before the write', card, write)
        elif tag == 'setscale':
            refuse(path, 'unsupported time scale change', card, write)
        elif tag in VECTOR_CHANGES:
            refuse(path, 'unsupported saved vector change', card, write)
        elif tag == 'let':
            assignment = re.fullmatch(rf'let ({IDENT}) *= *.+', card)
            # A completed analysis leaves its vectors in its own plot.
            if not assignment or (transient is not None and selected == transient
                                  and assignment[1].lower() == driven.lower()):
                refuse(path, 'unsupported saved vector assignment', card, write)
            if assignment[1].lower() == 'time':
                refuse(path, 'unsupported time scale assignment', card, write)
        elif tag in ('set', 'setcs', 'unset'):
            # Only settings that alter the saved columns or append to the file matter here.
            options = re.sub(r'\s*=\s*', '=', ' '.join(args)).lower().split()
            keys = {option.partition('=')[0].strip("\"'") for option in options}
            if any('$' in key for key in keys):
                refuse(path, 'unsupported control setting', card)
            if tag != 'unset' and 'curplot' in keys:
                refuse(path, 'unsupported analysis or plot change before the write', card, write)
            if ((tag != 'unset' and keys & {'appendwrite', 'wr_vecnames'})
                    or (tag == 'unset' and keys & {'wr_singlescale', '*'})):
                refuse(path, 'unsupported output time scale or columns', card, write)
    if transient is None or selected != transient:
        refuse(path, 'expected active transient analysis before the write', *(card for card in (selected, write) if card))
    if len(operands) != 3 or operands[2] != f'v({driven})':
        refuse(path, f'expected one unscaled, signed voltage vector v({driven})', write)


@unittest.skipUnless(kit_version() >= (1, 2), 'spiral inductor is available from kit 1.2')
class TankRingVoltageTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from examples.inductor.tank.generate import install
        from generators.symbols.generate import all_contracts, generate

        scratch = ROOT / 'build/tmp'
        scratch.mkdir(parents=True, exist_ok=True)
        kit = Path(cls.enterClassContext(tempfile.TemporaryDirectory(dir=scratch)))
        generate(kit)
        cls.path = install(kit) / 'sim/nominal.cir'
        cls.clean = cls.path.read_text(encoding='utf-8')
        cls.contracts = all_contracts()
        cls.top, cls.tank, cls.control = deck_sections(cls.path)
        cls.node = driven_node(cls.path, cls.top, cls.tank, cls.contracts)
        cls.write = f'wrdata {RING} v({cls.node})'

    def replace_card(self, deck, old, new):
        self.assertEqual(deck.splitlines().count(old), 1, old)
        return deck.replace(f'\n{old}\n', f'\n{new}\n')

    def write_and_check(self, deck):
        try:
            self.path.write_text(deck, encoding='utf-8')
            check_ring_voltage(self.path, self.contracts)
        finally:
            self.path.write_text(self.clean, encoding='utf-8')
            check_ring_voltage(self.path, self.contracts)

    def write_fault(self, deck, diagnostic, *commands):
        self.assertNotEqual(deck, self.clean)
        try:
            self.path.write_text(deck, encoding='utf-8')
            with self.assertRaisesRegex(ValueError, diagnostic) as error:
                check_ring_voltage(self.path, self.contracts)
            for text in (self.path.name, RING, *commands):
                self.assertIn(text, str(error.exception))
        finally:
            self.path.write_text(self.clean, encoding='utf-8')
            check_ring_voltage(self.path, self.contracts)

    def test_installed_nominal_writes_time_and_driven_port_voltage(self):
        check_ring_voltage(self.path, self.contracts)

    def test_renamed_port_and_unrelated_output_pass(self):
        new_node = 'z'  # The AC plot also has an impedance vector named z.
        renamed = self.clean
        for card in self.top:
            if card.startswith(('Xdut ', 'Iprobe ')):
                renamed = self.replace_card(renamed, card, card.replace(f' {self.node} ', f' {new_node} '))
        renamed = renamed.replace(f'v({self.node})', f'v({new_node})')
        _, _, circuit = renamed.partition('\n')
        renamed = 'wrdata ring.dat bad_title\n* Xdut bad_comment 0 TANK\n' + circuit
        write = f'wrdata ring.dat v({new_node})'
        renamed = self.replace_card(renamed, write, '\n'.join((
            '* wrdata ring.dat bad_comment', 'set noaskquit',
            f'wrdata other.dat v({new_node})', write,
        )))
        self.write_and_check(renamed)

    def test_doubled_vector_fails(self):
        bad = 'wrdata ring.dat doubled'
        changed = self.replace_card(self.clean, self.write, f'let doubled = 2*v({self.node})\n{bad}')
        self.write_fault(changed, 'vector', bad)

    def test_unemitted_vector_spellings_fail(self):
        voltage = f'v({self.node})'
        for operand in ('v(0)', f'-{voltage}', f'mag({voltage})', f'v({self.node},0)', f'{voltage} {voltage}'):
            with self.subTest(operand=operand):
                bad = f'wrdata ring.dat {operand}'
                self.write_fault(self.replace_card(self.clean, self.write, bad), 'vector', bad)

    def test_ac_plot_fails(self):
        ac, = [card for card in self.control if card.startswith('ac ')]
        moved = self.replace_card(self.clean, self.write, '')
        self.write_fault(self.replace_card(moved, ac, f'{ac}\n{self.write}'), 'analysis', ac, self.write)

    def test_second_destination_write_counts_before_vector_validation(self):
        good = self.write
        for extra in ('wrdata ring.dat', good, 'wrdata ./ring.dat doubled'):
            with self.subTest(extra=extra):
                self.write_fault(self.replace_card(self.clean, good, f'{good}\n{extra}'),
                                 'multiplicity.*found 2', good, extra)

    def test_duplicate_write_after_quit_is_unreachable(self):
        self.write_and_check(self.replace_card(self.clean, 'quit', f'quit\n{self.write}'))

    def test_only_write_after_exit_is_missing(self):
        changed = self.replace_card(self.clean, self.write, f'exit\n{self.write}')
        self.write_fault(changed, 'multiplicity.*found 0')

    def test_time_scale_override_fails(self):
        write = self.write
        for card in (f'setscale v({self.node})', 'let time = time*2'):
            with self.subTest(card=card):
                self.write_fault(self.replace_card(self.clean, write, f'{card}\n{write}'),
                                 'time scale', card, write)

    def test_other_plot_and_saved_vector_changes_fail(self):
        write = self.write
        for card, diagnostic in (
            ('setplot ac1', 'plot change'),
            ('set curplot = ac1', 'plot change'),
            (f'let {self.node} = 2*v({self.node})', 'vector assignment'),
            ('save v(0)', 'saved vector'),
        ):
            with self.subTest(card=card):
                self.write_fault(self.replace_card(self.clean, write, f'{card}\n{write}'),
                                 diagnostic, card, write)

    def test_repeated_parameters_and_unsupported_numbers_fail(self):
        coil, = [card for card in self.tank if card.startswith('Xcoil ')]
        for bad, diagnostic in (
            (f'{coil} {coil.split()[-1]}', 'repeated instance parameter'),
            (re.sub(r'DOUT=\S+', 'DOUT=80k', coil), 'unsupported instance parameter or number'),
            (re.sub(r'DOUT=\S+', 'DOUT=\N{ARABIC-INDIC DIGIT EIGHT}', coil),
             'unsupported instance parameter or number'),
        ):
            with self.subTest(card=bad):
                self.write_fault(self.replace_card(self.clean, coil, bad), diagnostic, bad)

    def test_card_after_endc_counts_as_top_level(self):
        dut, = [card for card in self.top if card.startswith('Xdut ')]
        extra = 'Xdut malformed'
        self.write_fault(self.replace_card(self.clean, '.endc', f'.endc\n{extra}'),
                         'top-level DUT call, found 2', dut, extra)
