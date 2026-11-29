# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Compare the guarded IO captions, electrical contacts and placed net labels."""
from collections import Counter, defaultdict
from decimal import Decimal
from pathlib import Path
import re
import tempfile
import unittest

from generators.klayout.release import kit_version


DEVICES = ('nfet_thkox', 'pfet_thkox')
# The zero alternative stands alone to exclude negative zero.
NUMBER = r'(?:0|-?(?:[1-9][0-9]*(?:\.[0-9]*[1-9])?|0\.[0-9]*[1-9]))'
POINT = rf'({NUMBER}) ({NUMBER})'
OUTLINE = rf'B 4 {POINT} {POINT} \{{\}}'
LEAD = rf'L 4 {POINT} {POINT} \{{\}}'
PIN_BOX = rf'B 5 {POINT} {POINT} \{{name=(\w+) dir=inout\}}'
TEXT = rf'T \{{([^{{}}]+)\}} {POINT} 0 0 {NUMBER} {NUMBER} \{{\}}'
COMPONENT = rf'C \{{[^{{}}]+\}} {POINT} 0 0 \{{([^{{}}]+)\}}'


def emitted_lines(text, prefix):
    return [line for line in text.splitlines(keepends=True) if line.startswith(prefix)]


def records(text, prefix, pattern):
    for line in emitted_lines(text, prefix):
        match = re.fullmatch(pattern, line.removesuffix('\n'))
        if match is None:
            raise ValueError(f'unrecognized Xschem record {line.rstrip()}')
        yield match.groups()


def pin_boxes(symbol):
    for x1, y1, x2, y2, name in records(symbol, 'B 5 ', PIN_BOX):
        yield name, tuple(map(Decimal, (x1, y1, x2, y2)))


def centre(box):
    x1, y1, x2, y2 = box
    return (x1 + x2) / 2, (y1 + y2) / 2


def point_text(point):
    x, y = (format(value.normalize(), 'f') for value in point)
    return f'({x}, {y})'


def component_origin(drawing, symbol):
    instances = list(records(drawing, f'C {{{symbol}}} ', COMPONENT))
    if len(instances) != 1:
        raise ValueError(f'expected one {symbol} instance, found {len(instances)}')
    x, y, _ = instances[0]
    return Decimal(x), Decimal(y)


def wiring_problems(symbol, drawing, contract, request):
    """Read only the unrotated symbol and component records emitted by the kit."""
    outlines = list(records(symbol, 'B 4 ', OUTLINE))
    if len(outlines) != 1:
        return [f'expected one body outline, found {len(outlines)}']
    ox, oy = component_origin(drawing, request['symbol'])

    def placed(x, y):
        return Decimal(x) + ox, Decimal(y) + oy

    x1, y1, x2, y2 = outlines[0]
    left, top = placed(x1, y1)
    right, bottom = placed(x2, y2)
    left, right = sorted((left, right))
    top, bottom = sorted((top, bottom))
    problems, leads = [], []
    for x1, y1, x2, y2 in records(symbol, 'L 4 ', LEAD):
        x1, y1 = placed(x1, y1)
        x2, y2 = placed(x2, y2)
        low_x, high_x = sorted((x1, x2))
        if y1 == y2 and top < y1 < bottom:
            if low_x < left == high_x:
                leads.append((low_x, y1))
                continue
            if low_x == right < high_x:
                leads.append((high_x, y1))
                continue
        problems.append(f'lead from {point_text((x1, y1))} to {point_text((x2, y2))} '
                        'does not run horizontally from the body to an exterior endpoint')

    expected = Counter(terminal['name'] for terminal in contract['terminals'])
    if len(leads) != expected.total():
        problems.append(f'expected {expected.total()} terminal leads, found {len(leads)}')

    captions, pins, labels = defaultdict(list), defaultdict(list), defaultdict(list)
    caption_names = Counter()
    for name, x, y in records(symbol, 'T ', TEXT):
        if name in ('@name', contract['name']):
            continue
        caption_names[name] += 1
        x, y = placed(x, y)
        if not (left < x < right and top < y < bottom):
            problems.append(f'caption {name} at {point_text((x, y))} is outside the body')
            continue
        distance = min((abs(y - row) for _, row in leads), default=None)
        nearest = [point for point in leads if abs(y - point[1]) == distance]
        if len(nearest) != 1:
            problems.append(f'caption {name} at {point_text((x, y))} has '
                            f'{len(nearest)} nearest leads')
            continue
        captions[nearest[0]].append(name)

    pin_names = Counter()
    for name, box in pin_boxes(symbol):
        pin_names[name] += 1
        pins[placed(*centre(box))].append(name)
    for x, y, attributes in records(drawing, 'C {net_label.sym} ', COMPONENT):
        fields = dict(token.split('=', 1) for token in attributes.split())
        labels[(Decimal(x), Decimal(y))].append(fields['lab'])

    for kind, actual in (('captions', caption_names), ('electrical names', pin_names)):
        if actual != expected:
            problems.append(f'{kind} differ from the contract: '
                            f'missing {sorted((expected - actual).elements())}, '
                            f'unexpected {sorted((actual - expected).elements())}')
    lead_counts = Counter(leads)
    for where in sorted(lead_counts.keys() | pins.keys() | labels.keys()):
        lead_count = lead_counts[where]
        printed, electrical, nets = (index.get(where, []) for index in (captions, pins, labels))
        caption = f' for caption {printed[0]}' if len(printed) == 1 else ''
        location = f'wiring point {point_text(where)}{caption}'
        if (lead_count, len(printed), len(electrical), len(nets)) != (1, 1, 1, 1):
            problems.append(f'{location}: {lead_count} leads, {len(printed)} captions '
                            f'{sorted(printed)}, {len(electrical)} electrical boxes '
                            f'{sorted(electrical)}, {len(nets)} net labels {sorted(nets)}')
            continue
        pin, net = electrical[0], nets[0]
        if printed[0] != pin:
            problems.append(f'wiring point {point_text(where)}: printed {printed[0]}, '
                            f'electrical {pin}, placed net {net}')
        if pin in request['nets'] and net != request['nets'][pin]:
            problems.append(f'{location}: electrical {pin} has placed net {net}, '
                            f'requested {request["nets"][pin]}')
    return problems


def reorder(text, prefix, ordered):
    replacements = iter(ordered)
    return ''.join(next(replacements) if line.startswith(prefix) else line
                   for line in text.splitlines(keepends=True))


@unittest.skipUnless(kit_version() >= (1, 2), 'requires the 1.2 thick-oxide devices')
class ThickOxidePinLabelPositions(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from generators.symbols import generate as symbols, schematic

        cls.symbols = symbols
        cls.schematic = schematic
        cls.contracts = symbols.all_contracts()

    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def inputs(self, device):
        contract = self.contracts[device]
        specs = self.symbols.specifications(contract)
        values = {key: spec['values'][0] if 'values' in spec else spec['min']
                  for key, spec in specs.items()}
        request = dict(contract=device, symbol=f'{device}.sym', name='Xdut', values=values,
                       nets={term['name']: f'net_{term["name"]}' for term in contract['terminals']})
        return contract, request, self.symbols.symbol(contract)

    def draw(self, symbol, request):
        path = self.directory / request['symbol']
        path.write_bytes(symbol.encode())
        case = dict(library='zpdk45_thkox.lib', section='tt', instances=[request])
        drawing = self.schematic.schematic(case, self.directory)
        path.with_suffix('.sch').write_bytes(drawing.encode())
        return drawing

    def assert_wiring(self, symbol, drawing, contract, request):
        problems = wiring_problems(symbol, drawing, contract, request)
        if problems:
            self.fail('\n'.join(problems))

    def test_clean_symbols(self):
        for device in DEVICES:
            with self.subTest(device=device):
                contract, request, symbol = self.inputs(device)
                self.assertEqual(len(set(request['nets'].values())), 4)
                self.assert_wiring(symbol, self.draw(symbol, request), contract, request)

    def test_noncanonical_numbers(self):
        contract, request, symbol = self.inputs(DEVICES[0])
        drawing = self.draw(symbol, request)
        terminal = contract['terminals'][0]['name']
        fields = (
            ('L 4 ', 0),
            ('B 4 ', 0),
            ('B 5 ', 0),
            (f'T {{{terminal}}} ', 4),  # First text scale after x, y, rotation and flip.
            (f'C {{{request["symbol"]}}} ', 0),
            ('C {net_label.sym} ', 0),
        )
        for prefix, index in fields:
            is_component = prefix.startswith('C ')
            text = drawing if is_component else symbol
            line = emitted_lines(text, prefix)[0]
            for value in ('5_5', '2E+1', '+5', '40.'):
                with self.subTest(record=prefix.strip(), value=value):
                    tokens = line[len(prefix):].split(' ')
                    tokens[index] = value
                    malformed = prefix + ' '.join(tokens)
                    changed = text.replace(line, malformed, 1)
                    inputs = (symbol, changed) if is_component else (changed, drawing)
                    with self.assertRaises(ValueError) as refusal:
                        self.assert_wiring(*inputs, contract, request)
                    self.assertEqual(str(refusal.exception),
                                     f'unrecognized Xschem record {malformed.rstrip()}')

        self.assert_wiring(symbol, self.draw(symbol, request), contract, request)

    def test_reordered_records_and_shared_source_body_net(self):
        for device in DEVICES:
            with self.subTest(device=device):
                contract, request, symbol = self.inputs(device)
                request['nets']['B'] = request['nets']['S']
                leads = emitted_lines(symbol, 'L 4 ')
                symbol = reorder(symbol, 'L 4 ', leads[1:] + leads[:1])
                symbol = reorder(symbol, 'T ', reversed(emitted_lines(symbol, 'T ')))
                drawing = self.draw(symbol, request)
                drawing = reorder(drawing, 'C {net_label.sym} ',
                                  reversed(emitted_lines(drawing, 'C {net_label.sym} ')))
                self.assert_wiring(symbol, drawing, contract, request)

    def test_swapped_visible_captions(self):
        for device in DEVICES:
            with self.subTest(device=device):
                contract, request, symbol = self.inputs(device)
                baseline = self.draw(symbol, request)
                swapped, count = re.subn(r'(?m)^T \{([SB])\}(?= )',
                                         lambda match: 'T {' + {'S': 'B', 'B': 'S'}[match[1]] + '}',
                                         symbol)
                self.assertEqual(count, 2)
                drawing = self.draw(swapped, request)
                self.assertEqual(''.join(emitted_lines(swapped, 'B 5 ')).encode(),
                                 ''.join(emitted_lines(symbol, 'B 5 ')).encode())
                self.assertEqual(drawing.encode(), baseline.encode())
                ox, oy = component_origin(baseline, request['symbol'])
                points = {}
                for name, box in pin_boxes(symbol):
                    x, y = centre(box)
                    points[name] = point_text((x + ox, y + oy))
                self.assertCountEqual(wiring_problems(swapped, drawing, contract, request), [
                    f'wiring point {points[pin]}: printed {printed}, '
                    f'electrical {pin}, placed net {request["nets"][pin]}'
                    for printed, pin in (('B', 'S'), ('S', 'B'))
                ])
                self.assertEqual(self.draw(symbol, request).encode(), baseline.encode())

    def test_colliding_electrical_boxes(self):
        for device in DEVICES:
            with self.subTest(device=device):
                contract, request, symbol = self.inputs(device)
                baseline = self.draw(symbol, request)
                boxes = dict(pin_boxes(symbol))
                sx, sy = centre(boxes['S'])
                bx, by = centre(boxes['B'])
                x1, y1, x2, y2 = boxes['S']
                half_width, half_height = abs(x2 - x1) / 2 + 1, abs(y2 - y1) / 2
                replacement = (f'B 5 {sx - half_width} {sy - half_height} '
                               f'{sx + half_width} {sy + half_height} {{name=B dir=inout}}')
                collided, count = re.subn(r'(?m)^B 5 [^\n]+ \{name=B dir=inout\}$',
                                          replacement, symbol)
                self.assertEqual(count, 1)
                drawing = self.draw(collided, request)
                ox, oy = component_origin(baseline, request['symbol'])
                source = point_text((sx + ox, sy + oy))
                body = point_text((bx + ox, by + oy))
                source_nets = sorted((request['nets']['B'], request['nets']['S']))
                self.assertCountEqual(wiring_problems(collided, drawing, contract, request), [
                    f'wiring point {source} for caption S: 1 leads, 1 captions [\'S\'], '
                    f'2 electrical boxes [\'B\', \'S\'], 2 net labels {source_nets}',
                    f'wiring point {body} for caption B: 1 leads, 1 captions [\'B\'], '
                    '0 electrical boxes [], 0 net labels []',
                ])
                restored = self.draw(symbol, request)
                self.assertEqual(restored.encode(), baseline.encode())
                self.assert_wiring(symbol, restored, contract, request)
