# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Trace the installed tank's coil captions to its labelled metal routes."""
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
import re
import tempfile
import unittest

from generators.klayout.release import kit_version


if kit_version() >= (1, 2):
    from examples.analog.layout.passive import tank
    from examples.inductor.tank import design
    from examples.inductor.tank.generate import install
    from generators.digital.stdcells.gds import encode
    from generators.pcells.tapvia import Inputs
    from generators.symbols import generate as symbols
    from tests.test_inductor_tank_fault_masks import components, intersection, positive_area
    from tests.test_stdcell_gds import geometry
    from tests.test_thkox_pin_label_positions import (
        COMPONENT, LEAD, OUTLINE, POINT, TEXT, centre, emitted_lines, pin_boxes,
        point_text, records, reorder,
    )

    IDENTIFIER = symbols.IDENT.pattern.removesuffix(r'\Z')
    NET_LABEL = rf'C \{{net_label\.sym\}} {POINT} 0 0 \{{name={IDENTIFIER} lab=({IDENTIFIER})\}}'

# The tank example connects A to P and grounds B through RET.
TANK_NETS = {'A': 'P', 'B': 'RET'}
CAPTION = re.compile(r'(?m)^T \{([AB])\}(?= )')


def swap_captions(symbol):
    return CAPTION.subn(lambda match: 'T {B}' if match[1] == 'A' else 'T {A}', symbol)


def contains(box, x, y):
    x1, y1, x2, y2 = box
    return x1 <= x <= x2 and y1 <= y <= y2


@unittest.skipUnless(kit_version() >= (1, 2), 'spiral inductor requires kit 1.2')
class CoilPinCaptions(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        build = Path(__file__).resolve().parents[1] / 'build'
        build.mkdir(exist_ok=True)
        cls.work = Path(cls.enterClassContext(tempfile.TemporaryDirectory(dir=build)))
        kit = cls.work / 'kit'
        symbol_dir = symbols.generate(kit)
        installed = install(kit)
        cls.symbol = (symbol_dir / 'ind_spiral.sym').read_text(encoding='ascii')
        cls.schematic = (installed / 'schematic/TANK.sch').read_text(encoding='ascii')
        cls.layout = (installed / 'layout/TANK.gds').read_bytes()
        cls.contract = symbols.all_contracts()['ind_spiral']
        cls.layers = Inputs().layers

    def only(self, candidates, description):
        self.assertEqual(len(candidates), 1, f'expected one {description}, found {len(candidates)}')
        return candidates[0]

    def contacts(self, symbol):
        """Associate the printed caption, electrical terminal and net by position."""
        x, y, _ = self.only(
            [row for row in records(self.schematic, 'C {ind_spiral.sym} ', COMPONENT)
             if row[2].split()[0:1] == ['name=Xcoil']],
            'unrotated Xcoil placement',
        )
        ox, oy = Decimal(x), Decimal(y)
        x1, y1, x2, y2 = map(Decimal, self.only(
            list(records(symbol, 'B 4 ', OUTLINE)), 'symbol outline'))
        left, right = sorted((x1, x2))
        top, bottom = sorted((y1, y2))

        leads = []
        for row in records(symbol, 'L 4 ', LEAD):
            x1, y1, x2, y2 = map(Decimal, row)
            low, high = sorted((x1, x2))
            self.assertTrue(y1 == y2 and top < y1 < bottom
                            and (low < left == high or low == right < high),
                            f'lead {row} must join the body to an exterior endpoint')
            leads.append((low if high == left else high, y1))
        self.assertEqual(len(leads), len(TANK_NETS), 'terminal lead count')

        captions = []
        for name, x, y in records(symbol, 'T ', TEXT):
            if name in ('@name', self.contract['name']):
                continue
            self.assertRegex(name, symbols.IDENT)
            x, y = Decimal(x), Decimal(y)
            self.assertTrue(left < x < right and top < y < bottom,
                            f'caption {name} at {point_text((x, y))} must be inside the body')
            distance = min(abs(y - row) for _, row in leads)
            endpoint = self.only([point for point in leads if abs(y - point[1]) == distance],
                                 f'nearest lead for caption {name} at {point_text((x, y))}')
            captions.append((endpoint, name))

        pins = [(centre(box), name) for name, box in pin_boxes(symbol)]
        self.assertEqual(len(pins), len(leads), 'electrical pin-box count')
        labels = [((Decimal(x), Decimal(y)), net)
                  for x, y, net in records(self.schematic, 'C {net_label.sym} ', NET_LABEL)]
        contacts = []
        for endpoint in leads:
            x, y = endpoint
            placed = x + ox, y + oy
            where = f'Xcoil at {point_text(placed)}'
            caption = self.only([name for point, name in captions if point == endpoint],
                                f'caption for {where}')
            pin = self.only([name for point, name in pins if point == endpoint],
                            f'electrical pin box for {where}')
            net = self.only([name for point, name in labels if point == placed],
                            f'schematic net label for {where}')
            contacts.append((placed, caption, pin, net))
        self.assertCountEqual([pin for _, _, pin, _ in contacts], TANK_NETS.keys())
        return contacts

    def layer(self, name, purpose):
        row = self.layers[name]
        return row['gds_layer'], row['purposes'][purpose]

    def routed_port(self, metal, boxes, labels):
        pin = self.only([box[2:] for box in boxes.elements() if box[:2] == self.layer(metal, 'pin')],
                        f'{metal} pin square')
        x1, y1, x2, y2 = pin
        self.assertEqual(x2 - x1, y2 - y1, f'{metal} pin must be square')
        net, x, y = self.only([label[2:] for label in labels.elements()
                               if label[:2] == self.layer(metal, 'label')], f'{metal} port label')
        self.assertFalse(contains(pin, x, y), f'{metal} label {net} must lie outside the pin square')
        drawing = [box[2:] for box in boxes if box[:2] == self.layer(metal, 'drawing')]
        self.only([part for part in components(drawing)
                   if any(contains(box, x, y) for box in part)
                   and any(positive_area(intersection(box, pin)) for box in part)],
                  f'{metal} connected drawing at label {net} ({x}, {y}) reaching pin {pin}')
        return net

    def disagreements(self, symbol, layout):
        terminals = self.contract['terminals']
        self.assertCountEqual([terminal['name'] for terminal in terminals], TANK_NETS.keys())
        self.assertEqual(len({terminal['layer'] for terminal in terminals}), len(terminals))
        metals = {terminal['name']: terminal['layer'] for terminal in terminals}
        boxes, labels = geometry(layout)
        problems = []
        for placed, caption, pin, net in self.contacts(symbol):
            metal = metals[pin]
            routed = self.routed_port(metal, boxes, labels)
            contact = f'Xcoil at {point_text(placed)}: printed {caption}, electrical {pin}, placed net {net}'
            if caption != pin:
                problems.append(f'{contact}, routed net {routed} on {metal}: expected caption {pin}')
            if net != TANK_NETS[pin]:
                problems.append(f'{contact}, routed net {routed} on {metal}: expected placed net {TANK_NETS[pin]}')
            if routed != TANK_NETS[pin]:
                problems.append(f'{contact}, routed net {routed} on {metal}: expected routed net {TANK_NETS[pin]}')
        return problems

    def assert_agreement(self, symbol, layout):
        problems = self.disagreements(symbol, layout)
        if problems:
            self.fail('\n'.join(problems))

    def test_nominal_connections(self):
        self.assert_agreement(self.symbol, self.layout)

    def test_swapped_captions(self):
        swapped, count = swap_captions(self.symbol)
        self.assertEqual(count, 2)
        points = {pin: point_text(where) for where, _, pin, _ in self.contacts(self.symbol)}
        self.assertCountEqual(self.disagreements(swapped, self.layout), [
            f'Xcoil at {points["A"]}: printed B, electrical A, placed net P, routed net P on metal10: expected caption A',
            f'Xcoil at {points["B"]}: printed A, electrical B, placed net RET, routed net RET on metal9: expected caption B',
        ])
        self.assert_agreement(self.symbol, self.layout)

    def test_swapped_layout_labels(self):
        nominal = tank(design.COIL, design.MOM, design.PORTS)
        self.assertEqual(encode(nominal), self.layout)
        ports = {self.layer(terminal['layer'], 'label') for terminal in self.contract['terminals']}
        exchanged = {'P': 'RET', 'RET': 'P'}
        labels = tuple((layer, purpose, exchanged[net], x, y) if (layer, purpose) in ports
                       else (layer, purpose, net, x, y)
                       for layer, purpose, net, x, y in nominal.labels)
        swapped = encode(replace(nominal, labels=labels))
        points = {pin: point_text(where) for where, _, pin, _ in self.contacts(self.symbol)}
        self.assertCountEqual(self.disagreements(self.symbol, swapped), [
            f'Xcoil at {points["A"]}: printed A, electrical A, placed net P, routed net RET on metal10: expected routed net P',
            f'Xcoil at {points["B"]}: printed B, electrical B, placed net RET, routed net P on metal9: expected routed net RET',
        ])
        self.assert_agreement(self.symbol, self.layout)

    def test_reordered_captions(self):
        texts = emitted_lines(self.symbol, 'T ')
        captions = [line for line in texts if CAPTION.match(line)]
        self.assertEqual(len(captions), 2)
        reversed_captions = iter(reversed(captions))
        reordered = reorder(self.symbol, 'T ',
                            [next(reversed_captions) if CAPTION.match(line) else line for line in texts])
        self.assert_agreement(reordered, self.layout)
