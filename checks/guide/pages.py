# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Read the shell blocks and measurement tables printed in the guide."""
import re

OWN_DESIGN = 'own-digital-design.md'
OWN_LAYOUT = 'own-layout.md'
PAD_RING = 'io-ring.md'
CONVERTER = 'converter.md'
PAGES = {
    'install.md': ('install',),
    'first-exercise.md': ('id-vg',),
    'analog-flow.md': ('netlist', 'schematic-ac', 'gds', 'drc', 'lvs', 'extraction', 'extracted-ac'),
    'digital-flow.md': ('digital-simulation',),
    OWN_DESIGN: ('shift-register-rtl', 'shift-register-sdc', 'shift-register-route',
                 'shift-register-drc', 'shift-register-lvs', 'shift-register-refusal'),
    PAD_RING: ('pad-ring-lef', 'pad-ring-build', 'pad-ring-drc', 'pad-ring-lvs'),
    CONVERTER: ('converter',),
    OWN_LAYOUT: ('own-layout-draw', 'own-layout-schematic', 'own-layout-drc', 'own-layout-lvs',
                 'own-layout-fill', 'own-layout-check-fill', 'own-layout-extraction',
                 'own-layout-corners'),
}
BLOCK = re.compile(r'^<!-- guide: ([a-z-]+) -->\n```sh\n(.*?)^```$', re.M | re.S)
SHELL = re.compile(r'^```(?:sh|bash|shell|console)\n(.*?)^```$', re.M | re.S)
NUMBER = r'[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?'
ID_ROW = re.compile(
    rf'^\| (?P<gate>{NUMBER}) \| (?P<current>{NUMBER}) \| (?P<allowance>{NUMBER}) \|$', re.M
)
CONVERTER_CODE = re.compile(r'^Code: (?P<code>[0-9]+)$', re.M)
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


def one(pattern, text):
    values = re.findall(pattern, text, flags=re.M) if isinstance(pattern, str) else pattern.findall(text)
    if len(values) != 1:
        raise AssertionError(f'Guide page must state exactly one match for {pattern!r}')
    return values[0]


def id_claim(text):
    return tuple(map(float, one(ID_ROW, text)))


def ac_row(label):
    return re.compile(
        rf'^\| {re.escape(label)} \| ({NUMBER}) \| (?P<extracted>{NUMBER}) \| ({NUMBER}) \|$', re.M
    )


def ac_claim(text, label):
    return tuple(map(float, one(ac_row(label), text)))
