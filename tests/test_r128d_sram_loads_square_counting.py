# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Keep routed SRAM loads on the square-counting network used for timing."""
from hashlib import sha256
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from generators.klayout import release
from generators.klayout.manifest import ROOT, executable
from generators.pex import extract, spice_writer
from generators.sram.core import loads


def transverse_ports():
    """Run in KLayout. Square counting projects both contacts onto the same point."""
    import pya

    tech = extract.technology()
    layer = tech['layers']['metal2']['id']
    geo = {'metal2': pya.Region(pya.Box(0, 0, 4000, 4000))}
    ports = [spice_writer.Port(key, 'BL0', 'metal2', (0, y, 4000, y+70))
             for key, y in (('A', 0), ('B', 3930))]
    results = []
    with patch.object(release, 'kit_version', return_value=(6, 0)):
        for options in (dict(kit_version=(5, 5)), {}, dict(kit_version=(6, 0))):
            with patch.object(extract, 'native_technology', wraps=extract.native_technology) as build:
                _, ids = spice_writer.native_network(geo, ports, tech, **options)
            attempts = ['Tesselation' if layer in call.kwargs['tessellate'] else 'SquareCounting'
                        for call in build.call_args_list]
            results.append(dict(attempts=attempts, shorted=ids['A'] == ids['B']))
    return results


class SramSquareCounting(unittest.TestCase):
    def test_native_loads_pins_both_solves_with_capacitance_ports(self):
        import pya

        points = {'BL0': ('metal2', 0, 0), 'access': ('metal2', 900, 0)}
        request = dict(gds='core.gds', active_layer=(1, 0), points={'BL0': points},
                       coefficients={'metal2': (1., 0.)}, pitch=500,
                       compare={'BL0': [('path', 'BL0', 'access')]})
        with (patch.object(release, 'kit_version', return_value=(6, 0)),
              patch.object(pya, 'LayoutVsSchematic') as lvs,
              patch.object(pya, 'Layout') as layout,
              patch.object(spice_writer, 'native_network') as network,
              patch.object(extract, 'net_resistance', return_value=1.) as resistance):
            layout.return_value.top_cell.return_value.begin_shapes_rec.return_value = []
            database = lvs.return_value
            database.layer_by_name.side_effect = lambda name: name
            wire = pya.Region(pya.Box(0, 0, 1000, 200))
            database.shapes_of_net.side_effect = lambda net, layer: wire if layer == 'metal2' else pya.Region()
            network.side_effect = lambda geo, ports, tech, **kw: ([], {p.key: i for i, p in enumerate(ports)})
            loads.native_loads(request, 'core.lvsdb')
        for solve in (network, resistance):
            solve.assert_called_once()
            self.assertEqual(solve.call_args.kwargs['kit_version'], (5, 5))
        self.assertEqual(sum(p.key.startswith('cap_') for p in network.call_args.args[1]), 2)
        self.assertEqual(len(resistance.call_args.args[1]), 2)

    def test_unpinned_network_retries_with_tessellation(self):
        build = ROOT/'build'
        build.mkdir(exist_ok=True)
        with TemporaryDirectory(dir=build) as folder:
            script, result = Path(folder)/'probe.py', Path(folder)/'result.json'
            script.write_text(
                'import sys, json\nfrom pathlib import Path\n'
                f'sys.path[:0] = {[str(ROOT), str(ROOT/"tests")]!r}\n'
                'from test_r128d_sram_loads_square_counting import transverse_ports\n'
                f'Path({str(result)!r}).write_text(json.dumps(transverse_ports()))\n')
            run = subprocess.run([executable('klayout'), '-b', '-r', script],
                                 capture_output=True, text=True, timeout=60)
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
            pinned, omitted, current = json.loads(result.read_text())
        self.assertEqual(pinned, dict(attempts=['SquareCounting'], shorted=True))
        self.assertEqual(omitted, dict(attempts=['SquareCounting', 'Tesselation'], shorted=False))
        self.assertEqual(current, omitted)

    def test_pex_sources_match_qualification(self):
        from checks.pex import complete_record

        pins = complete_record.load_record(kit_version=(6, 0))['inputs']
        for name in ('generators/pex/extract.py', 'generators/pex/spice_writer.py'):
            with self.subTest(name=name):
                self.assertEqual(sha256((ROOT/name).read_bytes()).hexdigest(), pins[name])
