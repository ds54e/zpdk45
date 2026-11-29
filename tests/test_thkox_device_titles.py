# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check the visible device title nearest each placed guarded IO transistor."""
from collections import Counter
from decimal import Decimal
from pathlib import Path
import tempfile
import unittest

from generators.klayout.release import kit_version


def distance_squared(anchor, body):
    x, y = anchor
    left, top, right, bottom = body
    return max(left - x, 0, x - right)**2 + max(top - y, 0, y - bottom)**2


@unittest.skipUnless(kit_version() >= (1, 2), 'requires the 1.2 thick-oxide devices')
class ThickOxideDeviceTitles(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from generators.symbols import generate as symbols, schematic
        from tests import test_thkox_pin_label_positions as xschem
        from tests.test_symbols import template_values

        cls.xschem = xschem
        cls.schematic = schematic
        cls.contracts = symbols.all_contracts()
        cls.requests = []
        cls.clean = {}
        for name, device in zip(('Xn', 'Xp'), xschem.DEVICES, strict=True):
            contract = cls.contracts[device]
            filename = f'{device}.sym'
            text = symbols.symbol(contract)
            cls.clean[filename] = text
            cls.requests.append(dict(name=name, contract=device, symbol=filename,
                                     values=template_values(text, contract),
                                     nets={t['name']: f'net_{name}_{t["name"]}'
                                           for t in contract['terminals']}))

    def setUp(self):
        build = Path(__file__).resolve().parents[1] / 'build'
        build.mkdir(exist_ok=True)
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory(dir=build)))

    def draw(self, label, texts, requests):
        directory = self.work / label
        directory.mkdir(exist_ok=True)
        for filename, text in texts.items():
            (directory / filename).write_text(text)
        case = dict(library='zpdk45_thkox.lib', section='tt', instances=requests)
        drawing = self.schematic.schematic(case, directory)
        (directory / 'pair.sch').write_text(drawing)
        return drawing

    def title_candidates(self, symbol, contract):
        captions = {'@name', *(terminal['name'] for terminal in contract['terminals'])}
        return [(title, x, y) for title, x, y in self.xschem.records(symbol, 'T ', self.xschem.TEXT)
                if title not in captions]

    def identify_titles(self, drawing, texts, requests):
        xschem = self.xschem
        bodies, candidates = {}, []
        for request in requests:
            name, filename = request['name'], request['symbol']
            contract = self.contracts[request['contract']]
            components = list(xschem.records(drawing, f'C {{{filename}}} ', xschem.COMPONENT))
            if len(components) != 1:
                raise ValueError(f'{name}: expected one {filename} component, found {len(components)}')
            x, y, attributes = components[0]
            fields = dict(field.split('=', 1) for field in attributes.split())
            if fields.get('name') != name:
                raise ValueError(f'{filename}: expected instance {name}, observed {fields.get("name")}')
            ox, oy = Decimal(x), Decimal(y)

            symbol = texts[filename]
            outlines = list(xschem.records(symbol, 'B 4 ', xschem.OUTLINE))
            if len(outlines) != 1:
                raise ValueError(f'{name}: expected one body outline, found {len(outlines)}')
            x1, y1, x2, y2 = map(Decimal, outlines[0])
            left, right = sorted((x1 + ox, x2 + ox))
            top, bottom = sorted((y1 + oy, y2 + oy))
            bodies[name] = (left, top, right, bottom)
            candidates.extend((title, (Decimal(x) + ox, Decimal(y) + oy))
                              for title, x, y in self.title_candidates(symbol, contract))

        problems = []
        if len(candidates) != len(bodies):
            problems.append(f'expected {len(bodies)} device-title candidates, found {len(candidates)}')
        assignments = {name: [] for name in bodies}
        for title, anchor in candidates:
            distances = {name: distance_squared(anchor, body) for name, body in bodies.items()}
            nearest = min(distances.values())
            owners = [name for name, distance in distances.items() if distance == nearest]
            if len(owners) != 1:
                problems.append(f'{title} at {xschem.point_text(anchor)} has ambiguous nearest bodies '
                                f'{", ".join(owners)}')
                continue
            assignments[owners[0]].append((title, anchor))

        for request in requests:
            name = request['name']
            expected = self.contracts[request['contract']]['name']
            observed = assignments[name]
            if not observed:
                problems.append(f'{name}: missing title, expected {expected}')
            elif len(observed) > 1:
                titles = ', '.join(f'{title} at {xschem.point_text(anchor)}' for title, anchor in observed)
                problems.append(f'{name}: expected one title {expected}, observed {titles}')
            elif observed[0][0] != expected:
                title, anchor = observed[0]
                problems.append(f'{name}: expected {expected}, observed {title} at {xschem.point_text(anchor)}')
        return assignments, problems

    def title_line(self, symbol, title):
        line, = self.xschem.emitted_lines(symbol, f'T {{{title}}} ')
        return line

    def move_title(self, symbol, title, new_y):
        line = self.title_line(symbol, title)
        x, y, tail = line.removeprefix(f'T {{{title}}} ').split(' ', 2)
        self.assertEqual(y, '110')
        return symbol.replace(line, f'T {{{title}}} {x} {new_y} {tail}', 1)

    def assert_clean(self, drawing, requests):
        _, problems = self.identify_titles(drawing, self.clean, requests)
        self.assertEqual(problems, [], '\n'.join(problems))

    def test_clean_and_reversed_placements(self):
        clean = self.draw('clean', self.clean, self.requests)
        self.assert_clean(clean, self.requests)
        reversed_requests = self.requests[::-1]
        reversed_drawing = self.draw('reversed', self.clean, reversed_requests)
        self.assert_clean(reversed_drawing, reversed_requests)
        names = [request['symbol'] for request in self.requests]
        origin = self.xschem.component_origin
        self.assertEqual([origin(reversed_drawing, name) for name in names],
                         [origin(clean, name) for name in reversed(names)])

    def test_exchanged_title_anchors(self):
        from tests.test_symbols import parse

        xschem = self.xschem
        clean = self.draw('clean', self.clean, self.requests)
        self.assert_clean(clean, self.requests)
        exchanged = {}
        clean_names, exchanged_names = Counter(), Counter()
        component_records = []
        for request, y in zip(self.requests, (310, -90), strict=True):
            filename = request['symbol']
            contract = self.contracts[request['contract']]
            original = self.clean[filename]
            changed = self.move_title(original, contract['name'], y)
            exchanged[filename] = changed
            clean_names.update(title for title, _, _ in self.title_candidates(original, contract))
            exchanged_names.update(title for title, _, _ in self.title_candidates(changed, contract))
            self.assertEqual(parse(changed), parse(original))
            self.assertEqual(list(xschem.pin_boxes(changed)), list(xschem.pin_boxes(original)))
            component_records.extend(xschem.emitted_lines(clean, f'C {{{filename}}} '))
        expected_names = Counter(self.contracts[r['contract']]['name'] for r in self.requests)
        self.assertEqual(clean_names, expected_names)
        self.assertEqual(exchanged_names, expected_names)
        damaged = self.draw('exchanged', exchanged, self.requests)
        self.assertEqual(len(component_records), 2)
        self.assertEqual(damaged, clean)  # Component and net-label records, including pin positions.
        _, problems = self.identify_titles(damaged, exchanged, self.requests)
        self.assertEqual(problems, [
            'Xn: expected nfet_thkox, observed pfet_thkox at (210, 110)',
            'Xp: expected pfet_thkox, observed nfet_thkox at (210, 310)',
        ])

    def test_missing_title_and_restore(self):
        request = self.requests[0]
        title = self.contracts[request['contract']]['name']
        filename = request['symbol']
        missing = self.clean.copy()
        missing[filename] = missing[filename].replace(self.title_line(missing[filename], title), '', 1)
        drawing = self.draw('missing', missing, self.requests)
        _, problems = self.identify_titles(drawing, missing, self.requests)
        self.assertEqual(problems, ['expected 2 device-title candidates, found 1',
                                    f'{request["name"]}: missing title, expected {title}'])
        restored = self.draw('missing', self.clean, self.requests)
        self.assertEqual(restored, drawing)
        self.assert_clean(restored, self.requests)

    def test_duplicate_and_ambiguous_titles(self):
        request = self.requests[0]
        title = self.contracts[request['contract']]['name']
        filename = request['symbol']
        original = self.clean[filename]
        for label, text, diagnostic in (
            ('duplicate', original + self.title_line(original, title),
             'Xn: expected one title nfet_thkox, observed nfet_thkox at (210, 110), nfet_thkox at (210, 110)'),
            ('ambiguous', self.move_title(original, title, 150),
             'nfet_thkox at (210, 150) has ambiguous nearest bodies Xn, Xp'),
        ):
            with self.subTest(label=label):
                texts = dict(self.clean, **{filename: text})
                drawing = self.draw(label, texts, self.requests)
                _, problems = self.identify_titles(drawing, texts, self.requests)
                self.assertIn(diagnostic, problems)
