# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check the signed terminal identities in the unloaded IO DC probes."""
from collections import Counter
from decimal import Decimal
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import patch

from generators.klayout.release import kit_version


SIZE_NM = (1000, 180)
OUTPUTS = ('transfer.dat', 'output.dat', 'core.dat', 'off.dat', 'geometry.dat')
DIMENSION = re.compile(r'([1-9][0-9]*(?:\.[0-9]+)?)n')
INLINE_COMMENT = re.compile(r'''"[^"]*"|'[^']*'|;|(?<=[\s,])\$''')

# Synthetic nMOS terminal currents in microamperes, by physical meter.
NMOS_CURRENT_UA = {
    'core': {'i(vd)': '300', 'i(vg)': '0.01', 'i(vs)': '-300.03', 'i(vb)': '0.02'},
    'off': {'i(vd)': '3', 'i(vg)': '0.0001', 'i(vs)': '-3.0003', 'i(vb)': '0.0002'},
}
REPORT_FIELDS = {'ID_A': 'i(vd)', 'IG_A': 'i(vg)', 'IS_A': 'i(vs)', 'IB_A': 'i(vb)'}


def terminal_amps(polarity, probe):
    sign = 1 if polarity == 'nmos' else -1
    return {branch: sign * Decimal(microamps).scaleb(-6)
            for branch, microamps in NMOS_CURRENT_UA[probe].items()}


def current_differences(polarity, probe, report):
    expected = terminal_amps(polarity, probe)
    differences = []
    for field, branch in REPORT_FIELDS.items():
        wanted, actual = float(expected[branch]), report.get(field)
        if actual != wanted:
            differences.append(f'{polarity} {probe} {field}: expected {wanted} A, actual {actual} A')
    return differences


def fixture_cards(text):
    """Find the emitted DUT and reachable writes within the fixture boundaries."""
    devices, writes = [], []
    in_control = saw_control = quit_seen = False
    for raw in text.splitlines()[1:]:  # The first physical line is the title.
        if raw.lstrip().startswith('*'):
            continue
        for match in INLINE_COMMENT.finditer(raw):
            if match[0] in (';', '$'):
                raw = raw[:match.start()]
                break
        if not (fields := raw.split()):
            continue
        card, *arguments = fields
        name = card.lower()
        if name == '.end':
            if arguments:
                raise ValueError('expected a bare .end card')
            break
        if name == '.control':
            if saw_control or arguments:
                raise ValueError('expected one bare .control card')
            in_control = saw_control = True
        elif name == '.endc':
            if not in_control or arguments:
                raise ValueError('unexpected .endc card')
            in_control = False
        elif in_control:
            if not quit_seen:
                if name == 'wrdata':
                    writes.append(arguments)
                elif name == 'quit':
                    if arguments:
                        raise ValueError('expected a bare quit command')
                    quit_seen = True
        elif name.startswith(('x', 'm')):
            devices.append(fields)
    else:
        raise ValueError('missing .end card')
    if not saw_control or in_control:
        raise ValueError('missing .control or .endc card')
    if len(devices) != 1:
        raise ValueError(f'expected one DUT card, found {len(devices)}')
    counts = Counter(fields[0] if fields else '<missing filename>' for fields in writes)
    for filename in OUTPUTS:
        if counts[filename] != 1:
            raise ValueError(f'{filename}: expected one reachable wrdata, found {counts[filename]}')
    if extra := counts.keys() - set(OUTPUTS):
        raise ValueError(f'unexpected wrdata output {sorted(extra)}')
    return devices[0], {filename: vectors for filename, *vectors in writes}


def instance_dimensions(device, wrapper):
    if device[:6] != ['Xdut', 'd', 'g', 's', 'b', wrapper]:
        raise ValueError('expected the guarded Xdut card with metered D/G/S/B')
    parameters = [token.partition('=') for token in device[6:]]
    counts = Counter(key for key, _, _ in parameters)
    for key, count in counts.items():
        if count != 1:
            raise ValueError(f'Xdut repeats instance parameter {key}')
    if counts.keys() != {'w', 'l', 'nf', 'm'}:
        raise ValueError('Xdut requires w, l, nf and m instance parameters')
    values = {key: value for key, _, value in parameters}
    dimensions = []
    for key in ('w', 'l'):
        match = DIMENSION.fullmatch(values[key])
        if match is None:
            raise ValueError(f'Xdut invalid {key} dimension {values[key]!r}')
        dimensions.append(Decimal(match[1]))
    for key in ('nf', 'm'):
        if values[key] != '1':
            raise ValueError(f'Xdut invalid {key} value {values[key]!r}')
    return dimensions


def geometry_columns(device, contract):
    from checks.models.junction.layout import measure as measure_junctions

    width, length = instance_dimensions(device, contract['spice_wrapper'])
    geometry = dict(w=float(width)*1e-9, l=float(length)*1e-9, nf=1, m=1)
    totals = measure_junctions(contract['polarity'][0] + 'fet_core', float(width), 1,
                               length=float(length))['totals']
    for pin, group in totals.items():
        geometry['a' + pin.lower()] = group['area_um2'] * 1e-12
        geometry['p' + pin.lower()] = (group['gate_um'] + group['isolation_um']) * 1e-6
    return {**{f'@m.xdut.m1[{key}]': value for key, value in geometry.items()}, 'dtox': 0, 'deps': 0}


def write_observations(directory, filename, vectors, scale_name, rows):
    if not vectors or len(vectors) != len(set(vectors)):
        raise ValueError(f'{filename}: expected distinct requested vectors')
    lines = [' '.join([scale_name, *vectors])]
    for scale, columns in rows:
        lines.append(' '.join([str(scale), *(str(columns[vector]) for vector in vectors)]))
    (directory / filename).write_text('\n'.join(lines) + '\n', encoding='ascii')


def simulate(bench, contract, directory, text):
    device, writes = fixture_cards(text)
    geometry = geometry_columns(device, contract)
    bias = contract['bench']
    rail = Decimal(str(bias['source_and_body_V']))
    auxiliary = {f'@m.xdut.m1[{key}]': 0 for key in (
        'qd', 'qg', 'qs', 'qb', 'cdd', 'cdg', 'cds', 'cdb', 'cgd', 'cgg', 'cgs', 'cgb',
        'csd', 'csg', 'css', 'csb', 'cbd', 'cbg', 'cbs', 'cbb', 'capbd', 'capbs')}
    directory.mkdir()
    for probe, _, points in bench.sweeps(contract):
        filename = probe + '.dat'
        terminal = (terminal_amps(contract['polarity'], probe) if probe in NMOS_CURRENT_UA
                    else dict.fromkeys(REPORT_FIELDS.values(), 0))
        # The branch sign is into the positive terminal of the voltage source.
        branch_currents = {vector: -amps for vector, amps in terminal.items()}
        rows = []
        for gate, drain in points:
            voltages = {'v(d)': rail + drain, 'v(g)': rail + gate, 'v(s)': rail, 'v(b)': rail,
                        'v(vddio)': bias['supply_V'], 'v(celsius)': bias['temperature_C']}
            scale = gate if probe == 'transfer' else drain if probe == 'output' else voltages['v(d)']
            rows.append((scale, {**voltages, **branch_currents, **auxiliary}))
        scale_name = 'v-sweep' if probe in ('transfer', 'output') else 'v(d)'
        write_observations(directory, filename, writes[filename], scale_name, rows)
    # The geometry write follows the off operating point and uses its scale.
    write_observations(directory, 'geometry.dat', writes['geometry.dat'], 'v(d)', [(scale, geometry)])
    return 0, ''


def unloaded_fixture(polarity):
    from checks.models.thkox import bench
    from models.fit.thkox import inputs, nominal

    contract = inputs.contract(polarity)
    oxide = nominal.target(polarity)[0]
    devices = bench.circuit(contract, *SIZE_NM, bench.libraries(Path('lib')))
    return bench, contract, oxide, bench.deck(contract, devices, oxide)


def measure_fixture(polarity, directory):
    bench, contract, oxide, text = unloaded_fixture(polarity)

    def execute(_executable, output, deck_text):
        return simulate(bench, contract, output, deck_text)

    with patch.object(bench, 'execute', execute):
        return bench.measure(None, directory, contract, text, *SIZE_NM, oxide)


@unittest.skipUnless(kit_version() >= (1, 2), 'thick-oxide IO devices require kit 1.2')
class UnloadedProbeCurrents(unittest.TestCase):
    def measure(self, polarity):
        with tempfile.TemporaryDirectory() as directory:
            return measure_fixture(polarity, Path(directory) / 'unloaded')[2]['probes']

    def test_core_and_off_report_each_signed_terminal(self):
        for polarity in ('n', 'p'):
            probes = self.measure(polarity)
            for probe in ('core', 'off'):
                with self.subTest(polarity=polarity, probe=probe):
                    self.assertEqual(current_differences(polarity + 'mos', probe, probes[probe]), [])

    def test_reports_both_exchanged_fields(self):
        original = self.measure('n')['core']
        changed = original.copy()
        changed['IS_A'], changed['IB_A'] = original['IB_A'], original['IS_A']
        self.assertEqual(current_differences('nmos', 'core', changed), [
            'nmos core IS_A: expected -0.00030003 A, actual 2e-08 A',
            'nmos core IB_A: expected 2e-08 A, actual -0.00030003 A',
        ])
        self.assertEqual(current_differences('nmos', 'core', original), [])

    def test_reports_one_reversed_sign(self):
        original = self.measure('p')['off']
        changed = dict(original, IG_A=-original['IG_A'])
        self.assertEqual(current_differences('pmos', 'off', changed), [
            'pmos off IG_A: expected -1e-10 A, actual 1e-10 A',
        ])
        self.assertEqual(current_differences('pmos', 'off', original), [])

    def test_counts_only_reachable_cards(self):
        _, _, _, text = unloaded_fixture('n')
        title, body = text.split('\n', 1)
        device = next(line for line in body.splitlines() if line.startswith('Xdut '))
        write = next(line for line in body.splitlines() if line.startswith('wrdata core.dat '))
        _, requests = fixture_cards(text)
        decorated = body.replace('.control\n', f'* {device}\n.control\n')
        decorated = decorated.replace(write, f'* {write}\n{write} ; {write}')
        decorated = decorated.replace('.endc\n', f'{write}\n.endc\n')
        self.assertEqual(fixture_cards(f'{device}\n{decorated}{write}\n{device}\n'),
                         (device.split(), requests))
        end = 'quit\n.endc\n.end\n'
        for decoy, suffix in (
            ('comment', f'* {write}\n{end}'),
            ('after quit', f'quit ; comment\n{write}\n.endc\n.end\n'),
            ('outside control', f'quit\n.endc\n{write}\n.end\n'),
            ('after end', end + write + '\n'),
        ):
            moved = body.replace(write + '\n', '').replace(end, suffix, 1)
            with self.subTest(decoy=decoy), self.assertRaisesRegex(ValueError, 'core.dat: .*found 0'):
                fixture_cards(f'{title}\n{moved}')
        for edited, reason in (
            (body.replace(device, device + '\nXdut'), 'expected one DUT card, found 2'),
            (body.replace(write, write + '\nwrdata core.dat'), 'core.dat: .*found 2'),
        ):
            with self.subTest(reason=reason), self.assertRaisesRegex(ValueError, reason):
                fixture_cards(f'{title}\n{edited}')

    def test_refuses_duplicate_parameters_and_nonemitted_numbers(self):
        _, contract, _, text = unloaded_fixture('n')
        device, _ = fixture_cards(text)
        wrapper = contract['spice_wrapper']
        self.assertEqual(tuple(instance_dimensions(device, wrapper)), SIZE_NM)
        with self.assertRaisesRegex(ValueError, 'repeats instance parameter l'):
            instance_dimensions([*device, 'l=180n'], wrapper)
        for replacement in ('w=1_000n', 'w=１０００n', 'w=+1000n', 'w=1e3n', 'w=1000N', 'w=1000'):
            edited = [replacement if token.startswith('w=') else token for token in device]
            with self.subTest(parameter=replacement), self.assertRaisesRegex(ValueError, 'invalid w dimension'):
                instance_dimensions(edited, wrapper)
