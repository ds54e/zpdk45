# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exercise the pin reader against real GDS text, metal and rotations."""
import unittest

from generators.io.cells import SPECS
from generators.io.frame import Frame, PAD_METAL
from generators.klayout.netlist_ref import subcircuits
from generators.top.assemble import Assembly
from generators.top.description import ROTATIONS


def expected_pad_centre(die, side, slot, pitch, local_centre):
    """Find the plate centre from the die format's slot directions."""
    width, height = die
    x, y = local_centre
    offset = (slot + 1) * pitch
    return {
        'north': (offset + x, height - pitch + y),
        'west': (pitch - y, offset + x),
        'south': (width - offset - x, pitch - y),
        'east': (width - pitch + y, height - offset - x),
    }[side]


def check_pad_ports(top, cdl, record, description):
    import klayout.db as db

    frame = Frame()
    left, bottom, right, upper = frame.plate_box
    local_centre = (left + right)//2, (bottom + upper)//2
    center = db.Point(*local_centre)
    metal = frame.inputs.layers[PAD_METAL]
    layer = top.layout().layer(metal['gds_layer'], metal['purposes']['label'])
    labels = [shape.text for shape in top.shapes(layer).each() if shape.is_text()]
    placements = {p['instance']: p for p in record['placements']}
    definitions, _ = subcircuits(cdl.read_text())
    top_ports = definitions[top.name.lower()][1]
    pads = []
    for pad in description['pads']:
        placement = placements[pad['instance']]
        transform = db.Trans(ROTATIONS.index(placement['orientation']), False, *placement['origin'])
        point = transform * center
        side, slot = pad['side'], pad['slot']
        expected_centre = expected_pad_centre(description['die_dbu'], side, slot, frame.pitch, local_centre)
        observed_centre = point.x, point.y
        assert observed_centre == expected_centre, (
            f"{pad['instance']}: {side} slot {slot}: expected plate centre {expected_centre} DBU, "
            f"observed {observed_centre} DBU")
        expected = pad.get('port', SPECS[pad['cell']][2])
        actual = [text.string for text in labels if text.trans.disp == point]
        assert actual == [expected], f"{pad['instance']}: expected plate label {expected}, got {actual}"
        assert top_ports.count(expected) == 1, f"{pad['instance']}: expected one CDL top port {expected}"
        pads.append(dict(port=expected, cell=pad['cell'], side=side, slot=slot,
                         plate_center_dbu=list(observed_centre)))
    assert record['pads'] == pads, 'Pad list differs from the described slots and plate centres'


def check_pins(work, pdk):
    import klayout.db as db

    class BlockPins(unittest.TestCase):
        def setUp(self):
            self.frame = Frame()
            self.layout = db.Layout()
            self.layout.read(str(work/'ota.gds'))
            spec = self.frame.inputs.layers['metal2']
            layer = self.layout.layer(spec['gds_layer'], spec['purposes']['label'])
            self.labels = self.layout.top_cell().shapes(layer)
            self.inp, = (s for s in self.labels.each() if s.is_text() and s.text.string == 'INP')
            self.pitch = self.frame.pitch

        def place(self, rotation=0):
            gds = work/'pin-test.gds'
            self.layout.write(str(gds))
            origin = 4 * self.pitch
            block = dict(instance='dut', cell='OTA5T', gds=gds.name, netlist='ota.cdl',
                         orientation=ROTATIONS[rotation], origin=[origin, origin])
            description = dict(name='PINTEST', die_dbu=[8*self.pitch]*2, pads=[], blocks=[block],
                               nets=[], open_pins={'dut.'+p: 'Pin reading only'
                                                   for p in ('INP', 'INN', 'VDD', 'VSS', 'OUT', 'IBIAS')})
            return Assembly(description, work, pdk).access['dut.INP']

        def test_missing_label(self):
            self.inp.delete()
            with self.assertRaisesRegex(ValueError, 'OTA5T: no metal label for pin INP'):
                self.place()

        def test_off_metal(self):
            self.inp.text = db.Text('INP', -self.pitch, -self.pitch)
            with self.assertRaisesRegex(ValueError, 'OTA5T: label for pin INP is off metal2'):
                self.place()

        def test_duplicate_labels_and_rotations(self):
            pos = self.inp.text.trans.disp
            grid = int(self.frame.inputs.grid)
            self.labels.insert(self.inp.text)
            self.labels.insert(db.Text('INP', pos.x + grid, pos.y))
            transforms = (lambda x, y: (x, y), lambda x, y: (-y, x),
                          lambda x, y: (-x, -y), lambda x, y: (y, -x))
            for rotation, transform in enumerate(transforms):
                origin = 4 * self.pitch
                points = [transform(x, pos.y) for x in (pos.x, pos.x + grid)]
                expected = [('metal2', origin + x, origin + y) for x, y in points]
                with self.subTest(rotation=rotation):
                    self.assertCountEqual(self.place(rotation), expected)

    suite = unittest.defaultTestLoader.loadTestsFromTestCase(BlockPins)
    with (work/'pin-tests.log').open('w') as log:
        result = unittest.TextTestRunner(stream=log, verbosity=2).run(suite)
    assert result.wasSuccessful(), 'Block pin unit tests failed. See pin-tests.log'
