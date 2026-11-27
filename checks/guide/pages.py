# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Read the shell blocks and measurement tables printed in the guide."""
import re

OWN_DESIGN = 'own-digital-design.md'
OWN_LAYOUT = 'own-layout.md'
PAD_RING = 'io-ring.md'
DIGITAL_FLOW = 'digital-flow.md'
DIGITAL_TIMING = 'digital-timing'
CONVERTER = 'converter.md'
INVERTER_VARIATION = 'corners-and-monte-carlo.md'
HVT_INVERTER = 'hvt-inverter.md'
PAGES = {
    'install.md': ('install',),
    'first-exercise.md': ('id-vg',),
    'analog-flow.md': ('netlist', 'schematic-ac', 'gds', 'drc', 'lvs', 'extraction', 'extracted-ac'),
    DIGITAL_FLOW: (DIGITAL_TIMING, 'digital-route', 'digital-simulation'),
    OWN_DESIGN: ('shift-register-rtl', 'shift-register-sdc', 'shift-register-route',
                 'shift-register-drc', 'shift-register-lvs', 'shift-register-refusal'),
    PAD_RING: ('pad-ring-lef', 'pad-ring-build', 'pad-ring-drc', 'pad-ring-lvs'),
    CONVERTER: ('converter',),
    OWN_LAYOUT: ('own-layout-draw', 'own-layout-schematic', 'own-layout-drc', 'own-layout-lvs',
                 'own-layout-fill', 'own-layout-check-fill', 'own-layout-extraction',
                 'own-layout-corners'),
    INVERTER_VARIATION: ('inverter-corners', 'inverter-mismatch'),
    HVT_INVERTER: ('hvt-inverter-netlist', 'hvt-inverter-simulate', 'hvt-inverter-layout'),
}
BLOCK = re.compile(r'^<!-- guide: ([a-z-]+) -->\n```sh\n(.*?)^```$', re.M | re.S)
SHELL = re.compile(r'^```(?:sh|bash|shell|console)\n(.*?)^```$', re.M | re.S)
NUMBER = r'[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?'
ID_COLUMNS = ('Gate voltage (V)', 'Drain current (µA)', 'Absolute allowance (µA)')
ID_LABELS = {column.partition('(')[0].strip() for column in ID_COLUMNS}
ID_SEPARATOR = r'\|(?:[ \t]*:?-+:?[ \t]*\|){3}[ \t]*'
ID_HEADER = re.compile(rf'^\|([^|\n]*)\|([^|\n]*)\|([^|\n]*)\|[ \t]*\n{ID_SEPARATOR}$', re.M)
ID_ROW = re.compile(
    r'^\|[ \t]*' + r'[ \t]*\|[ \t]*'.join(map(re.escape, ID_COLUMNS))
    + rf'[ \t]*\|[ \t]*\n{ID_SEPARATOR}\n'
    rf'\| (?P<gate>{NUMBER}) \| (?P<current>{NUMBER}) \| (?P<allowance>{NUMBER}) \|$', re.M
)
CONVERTER_CODE = re.compile(r'^Code: (?P<code>[0-9]+)$', re.M)
CONVERTER_DONE_EDGE = re.compile(r'^Done edge: (?P<done_edge>[0-9]+)$', re.M)
INVERTER_MISMATCH_ROW = re.compile(
    rf'^\| ([0-9]+) \| (?P<value>{NUMBER}) \| ({NUMBER}) \| ({NUMBER}) \| ({NUMBER}) \|$', re.M
)
AC_MEASUREMENTS = {
    'Gain at 1 Hz (dB)': ('low_frequency_gain_db', 1),
    'Unity-gain frequency (MHz)': ('unity_gain_hz', 1e-6),
    'Phase margin (degrees)': ('phase_margin_deg', 1),
}


def blocks(text, filename):
    found = BLOCK.findall(text)
    if tuple(label for label, _ in found) != PAGES[filename]:
        raise AssertionError(f'{filename}: missing, reordered or unexpected command blocks')
    shell_blocks = SHELL.findall(text)
    # Opening a container is covered by the tool environment, before the build.
    if filename == 'install.md' and shell_blocks and shell_blocks[0].startswith('podman run '):
        shell_blocks = shell_blocks[1:]
    if shell_blocks != [script for _, script in found]:
        raise AssertionError(f'{filename}: a shell block is not marked for the guide check')
    return found


def digital_timing_substitutions(text):
    examples = [match for match in BLOCK.finditer(text) if match[1] == DIGITAL_TIMING]
    if len(examples) != 1:
        raise AssertionError(f'{DIGITAL_FLOW}: expected one standard-cell timing example')
    example, = examples
    # The first paragraph after the closing fence contains only the substitutions.
    paragraph = re.compile(r'\s*(\S.*?)(?=\n[ \t]*\n|\Z)', re.S).match(text, example.end())
    unreadable = f'{DIGITAL_FLOW}: cannot read the slow and fast Liberty pair substitutions'
    if not paragraph:
        raise AssertionError(unreadable)

    token = r'[^`\s]+'
    corner = rf'`(?P<corner>{token})`'
    conditions = rf'`(?P<conditions>{token})`'
    pair = rf'`(?P<pair>{token})` pair\.'
    sentences = {
        'slow': (f'For the slow corner, change `corner` to {corner} and `conditions` to '
                 f'{conditions} to select the {pair}'),
        'fast': f'For the fast corner, use {corner} and {conditions} for the {pair}',
    }
    patterns = {kind: re.compile(r'\s+'.join(sentence.split()) + r'(?:\s+|\Z)')
                for kind, sentence in sentences.items()}
    start, end = paragraph.span(1)
    substitutions = {}
    while start < end:
        for kind, pattern in patterns.items():
            match = pattern.match(text, start, end)
            if match:
                break
        else:
            raise AssertionError(unreadable)
        if kind in substitutions:
            raise AssertionError(f'{DIGITAL_FLOW}: duplicate {kind} Liberty pair substitution')
        substitutions[kind] = match
        start = match.end()
    if substitutions.keys() != patterns.keys():
        raise AssertionError(unreadable)
    return substitutions


def one(pattern, text):
    values = re.findall(pattern, text, flags=re.M) if isinstance(pattern, str) else pattern.findall(text)
    if len(values) != 1:
        raise AssertionError(f'Guide page must state exactly one match for {pattern!r}')
    return values[0]


def id_claim(text):
    matches = list(ID_ROW.finditer(text))
    if len(matches) > 1 or (matches and text.startswith('\n|', matches[0].end())):
        raise AssertionError('first-exercise.md: expected one measurement row')
    if matches:
        return tuple(map(float, matches[0].groups()))

    for header in ID_HEADER.finditer(text):
        columns = tuple(cell.strip() for cell in header.groups())
        if {column.partition('(')[0].strip() for column in columns} != ID_LABELS:
            continue
        for index, (expected, actual) in enumerate(zip(ID_COLUMNS, columns), 1):
            if actual != expected:
                raise AssertionError('first-exercise.md: measurement table column mismatch '
                                     f'in column {index}, expected {expected!r}, found {actual!r}')
        break
    raise AssertionError('first-exercise.md: missing measurement row')


def ac_row(label):
    return re.compile(
        rf'^\| {re.escape(label)} \| ({NUMBER}) \| (?P<extracted>{NUMBER}) \| ({NUMBER}) \|$', re.M
    )


def ac_claim(text, label):
    return tuple(map(float, one(ac_row(label), text)))


def inverter_corner_row(corner):
    return re.compile(
        rf'^\| `{re.escape(corner)}` \| (?P<value>{NUMBER}) \| ({NUMBER}) \| ({NUMBER}) \|$', re.M
    )
