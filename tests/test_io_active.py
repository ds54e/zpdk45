# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check private banked pad bindings and fixed-device interface invariants."""
from collections import Counter
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from checks.io import active_electrical
from checks.io.active import logical_signature, reference_cards
from generators.io.active import CIRCUITS, LIBRARY, LOGIC, LOW_SIGNAL_BINDINGS, PADS, PHYSICAL, SPECS, install, master
from generators.io.catalog import Bank
from generators.io.cells import build
from generators.io.frame import Frame
from generators.io.shifters import render
from generators.klayout import release
from generators.klayout.netlist_ref import subcircuits
from generators.symbols.generate import all_contracts


@unittest.skipUnless(release.includes('devices/thkox/nfet_thkox.json'),
                     'the selected kit has no thick-oxide layout')
class BankedIOTests(unittest.TestCase):
    def test_bidir_high_drive_uses_direct_op_and_rejects_gmin_failure(self):
        name = 'IO_BIDIR_IO'
        drive = {'A': 0.8, 'OE': 1.0}
        warning = ('Warning: Dynamic gmin stepping failed\n'
                   'Note: True gmin stepping completed\n')
        with tempfile.TemporaryDirectory() as folder:
            work = Path(folder)
            (work/'spice').mkdir()
            (work/'spice'/f'{name}.spice').write_text(render(PADS[name], all_contracts()))
            native = SimpleNamespace(work=work, library_dir=work, executables={'ngspice': 'ngspice'})
            with (patch.object(active_electrical, 'PADS', (name,)),
                  patch.object(active_electrical, 'pad_points', return_value=[(drive, {'PAD': True, 'Y': True})]),
                  patch.object(active_electrical.bench, 'execute', return_value=(0, warning)) as execute,
                  patch.object(active_electrical.bench, 'data') as data):
                with self.assertRaisesRegex(AssertionError, f'^{name} .*'):
                    active_electrical.pad_dc(native, work)
                data.assert_not_called()

        _, _, deck = execute.call_args.args
        self.assertIn('\nVA A VSSIO 1.44\nVOE OE VSSIO 1.8\n', deck)
        self.assertIn('\n.nodeset v(xdut.oe_bar)=0 v(xdut.nor_raw)=0.1\n', deck)
        self.assertIn('\n.control\noptran 1 0 0 0 0 0\n', deck)
        self.assertIn('\n.options reltol=1e-7 abstol=1e-18 vntol=1e-9\n', deck)

    def test_low_bindings_preserve_the_legacy_drawings(self):
        for name, base in LOW_SIGNAL_BINDINGS.items():
            with self.subTest(name=name):
                legacy, banked = build(base), master(name)
                self.assertEqual(banked.rectangles, legacy.rectangles)
                self.assertEqual(banked.pins, legacy.pins)
                self.assertEqual(tuple(p.name for p in banked.terminals), SPECS[name].pin_order)
                self.assertEqual(banked.labels, tuple((layer, dtype, {'VSS': 'VSSC', 'VDD': 'VDDC'}.get(net, net), x, y)
                                                     for layer, dtype, net, x, y in legacy.labels))

    def test_high_pads_are_local_with_one_marker_per_mos(self):
        frame = Frame()
        layer = frame.inputs.layers['thkox']['gds_layer']
        for name, circuit in PADS.items():
            with self.subTest(name=name):
                self.assertEqual(set(circuit.domains.values()), {Bank.IO})
                mos = [d for d in circuit.devices if d.model != 'res_poly']
                for device in mos:
                    self.assertTrue(device.model.endswith('_thkox'))
                    self.assertEqual(device.parameters['NF'], 1)
                    local = 'VSSIO' if device.model.startswith('n') else 'VDDIO'
                    self.assertEqual(device.nets[2:], (local, local))
                layout = master(name)
                self.assertEqual(sum(r.layer == layer for r in layout.rectangles), len(mos))
                self.assertEqual((layout.width, layout.height), (frame.pitch, frame.pitch))
        drive = Counter(d.model for d in PADS['IO_BIDIR_IO'].devices if d.nets[0] == 'PAD')
        self.assertEqual(drive, {'nfet_thkox': 2, 'pfet_thkox': 2})

    def test_down_keeps_the_straight_resistor(self):
        frame = Frame()
        marker = frame.inputs.layers['polyres']['gds_layer']
        body, = (r for r in master('IO_DOWN').rectangles if r.layer == marker)
        self.assertEqual(body.x2-body.x1, frame.dbu(200_000))
        self.assertEqual(tuple(CIRCUITS['IO_DOWN'].domains), SPECS['IO_DOWN'].pin_order + ('SENSE',))

    def test_private_install_has_ordered_views_and_only_electrical_symbols(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            cells = install(root)
            lib = root/'libs.ref'/LIBRARY
            self.assertFalse((root/'libs.ref/zpdk45_io').exists())
            self.assertEqual(cells.keys(), SPECS.keys())
            circuits = reference_cards()
            for name, spec in SPECS.items():
                with self.subTest(name=name):
                    for view in ('gds', 'lef'):
                        self.assertTrue((lib/view/f'{name}.{view}').is_file())
                    cdl = (lib/'cdl'/f'{name}.cdl').read_text()
                    one, skipped = subcircuits(cdl)
                    self.assertEqual(skipped, [])
                    _, pins, devices = one[name.lower()]
                    self.assertEqual(tuple(pins), spec.pin_order)
                    art = root/'libs.tech/xschem/zpdk45'/f'{name}.sym'
                    self.assertEqual(art.exists(), spec.kind not in PHYSICAL)
                    self.assertEqual((lib/'verilog'/f'{name}.v').exists(), name in LOGIC)
                    if spec.kind in PHYSICAL:
                        self.assertEqual(devices, [])
                    if name in circuits:
                        self.assertEqual(logical_signature(cdl, name), logical_signature(circuits[name], name))
