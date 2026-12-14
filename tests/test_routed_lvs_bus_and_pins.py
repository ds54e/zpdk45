# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check routed LVS bus identity and extraction port naming."""
from importlib.metadata import version
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from tools import zpdk45_lvs as cli


BUS = 'B' + 'in[0]'.encode('utf-8').hex()


def inverter(ports, first_gate='IN[0]', second_gate='in[0]'):
    return (f'.subckt TOP OUT VDD VSS {ports}\n'
            f'MN OUT {first_gate} VSS VSS nfet_core W=1u L=1u\n'
            f'MP OUT {second_gate} VDD VDD pfet_core W=1u L=1u\n'
            '.ends TOP\n')


def mos_nodes(spice):
    return [line.split()[1:5] for line in spice.splitlines() if line.startswith('M')]


class RoutedReferenceBusTests(unittest.TestCase):
    def test_bus_case_variants_share_the_port_and_gate_net(self):
        for port in ('IN[0]', 'in[0]', 'In[0]'):
            with self.subTest(port=port):
                spice, ports = cli.netgen_reference_spice(inverter(port), 'TOP')
                self.assertEqual(ports, ['OUT', 'VDD', 'VSS', BUS])
                self.assertEqual([nodes[1] for nodes in mos_nodes(spice)], [BUS, BUS])

    def test_other_bits_and_scalar_net_stay_distinct(self):
        for other in ('IN[1]', 'IN'):
            with self.subTest(other=other):
                spice, ports = cli.netgen_reference_spice(
                    inverter(f'IN[0] {other}', second_gate=other), 'TOP')
                self.assertNotEqual(ports[-2].lower(), ports[-1].lower())
                self.assertEqual([nodes[1] for nodes in mos_nodes(spice)], ports[-2:])

    def test_continuation_spellings_produce_the_same_spice(self):
        expected = cli.netgen_reference_spice(inverter('IN[0]'), 'TOP')
        for continuation in ('+IN[0]', '  + IN[0]'):
            with self.subTest(continuation=continuation):
                text = inverter('\n* Top input\n\n' + continuation)
                self.assertEqual(cli.netgen_reference_spice(text, 'TOP'), expected)

    def test_comments_are_preserved_during_bus_encoding(self):
        comment = f'  * IN[0] and {BUS} in a comment\n'
        text = f'.subckt TOP OUT\n{comment}+in[0]\n.ends TOP\n'
        self.assertEqual(cli.scalar_cdl(text),
                         f'.subckt TOP OUT {BUS}\n{comment}.ends TOP\n')

    def test_continued_parameter_does_not_create_a_bus(self):
        gate = 'B' + 'a[0]'.encode('utf-8').hex()
        text = (f'.subckt TOP OUT {gate} VSS\n'
                f"MN OUT {gate} VSS VSS nfet_core W='2 *\n"
                "+A[0] ' L=50n\n.ends TOP\n")
        self.assertEqual(cli.scalar_cdl(text), text.replace('\n+A[0]', ' A[0]'))
        with self.assertRaisesRegex(ValueError, '^MALFORMED_NUMBER$'):
            cli.netgen_reference_spice(text, 'TOP')

    def test_spaced_parameters_do_not_participate_in_bus_encoding(self):
        for value in ("'2 * A[0] + 1'", '{ 2 * A[0] }', f"'2 * {BUS} '"):
            with self.subTest(value=value):
                text = inverter('IN[0]').replace('W=1u', f'W={value}', 1)
                self.assertEqual(cli.scalar_cdl(text), text.replace('IN[0]', BUS).replace('in[0]', BUS))
                with self.assertRaisesRegex(ValueError, '^MALFORMED_NUMBER$'):
                    cli.netgen_reference_spice(text, 'TOP')

    def test_quoted_numeric_product_still_parses(self):
        text = inverter('IN[0]').replace('W=1u', "W='500n *\n+ 2'", 1)
        self.assertEqual(cli.netgen_reference_spice(text, 'TOP'),
                         cli.netgen_reference_spice(inverter('IN[0]'), 'TOP'))

    def test_actual_scalar_terminal_still_collides_with_a_bus(self):
        with self.assertRaisesRegex(ValueError, '^SCALAR_PORT_COLLISION$'):
            cli.netgen_reference_spice(inverter('IN[0]', second_gate=BUS.lower()), 'TOP')

    def test_invalid_reference_labels_still_fail(self):
        for ports, error in (('IN[0] in[0]', 'DUPLICATE_PORT'),
                             (f'IN[0] {BUS.lower()}', 'SCALAR_PORT_COLLISION'),
                             ('IN[0] BAD!', 'Invalid or duplicate reference label')):
            with self.subTest(ports=ports), self.assertRaisesRegex(ValueError, f'^{error}$'):
                cli.netgen_reference_spice(inverter(ports), 'TOP')

    def test_routed_layout_uses_the_same_bus_encoding(self):
        import klayout.db as db

        with TemporaryDirectory() as directory:
            source, target = (Path(directory) / name for name in ('input.gds', 'output.gds'))
            layout = db.Layout()
            top = layout.create_cell('TOP')
            layer = layout.layer(1, 0)
            for index, name in enumerate(('IN[0]', 'in[1]', 'IN')):
                top.shapes(layer).insert(db.Text(name, db.Trans(index * 10, 0)))
            layout.write(str(source))
            identity = json.dumps(dict(python=f'{sys.version_info.major}.{sys.version_info.minor}',
                                       klayout=version('klayout')))
            subprocess.run([sys.executable, '-I', '-c', cli.ROUTED_NORMALIZER, str(source),
                            str(target), identity, '--casefold-buses'], check=True)
            normalized = db.Layout()
            normalized.read(str(target))
            labels = {shape.text.string for shape in normalized.top_cell().shapes(layer).each()}
        _, ports = cli.netgen_reference_spice(inverter('In[0] IN[1] IN'), 'TOP')
        self.assertEqual(labels, set(ports[-3:]))


class ExtractedPinNameTests(unittest.TestCase):
    def extract(self, pins, nets='net(1) net(2) net(3) net(4)'):
        pin_rows = ' '.join(f'pin({net_id} name({name}))' for net_id, name in pins)
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'layout.lvsdb'
            path.write_text(
                f'#%lvsdb-klayout\nlayout(top(TOP) unit(0.0005) circuit(TOP {nets} {pin_rows} '
                'device(1 nfet_core param(W 400) param(L 100) param(NF 1) param(M 1) '
                'terminal(D 1) terminal(G 4) terminal(S 2) terminal(B 3))))\n')
            return cli.extracted_spice(path, 'TOP')

    def test_internal_net_avoids_case_insensitive_pin_collision(self):
        for pin in ('N4', 'n4'):
            with self.subTest(pin=pin):
                spice = self.extract([(1, pin)])
                self.assertIn(f'.subckt TOP {pin}', spice.splitlines())
                self.assertEqual(mos_nodes(spice), [[pin, 'N4_0', 'N2', 'N3']])

    def test_internal_net_avoids_reserved_suffixes(self):
        spice = self.extract([(1, 'N4'), (2, 'n4_0')])
        self.assertIn('.subckt TOP N4 n4_0', spice.splitlines())
        self.assertEqual(mos_nodes(spice), [['N4', 'N4_1', 'n4_0', 'N3']])

    def test_invalid_ports_still_fail(self):
        for pins, error in (
                ([(1, 'N4'), (2, 'n4')], 'EMPTY_OR_COLLIDING_EXTRACTION_PORTS'),
                ([], 'EMPTY_OR_COLLIDING_EXTRACTION_PORTS'),
                ([(1, 'N4'), (1, 'G')], 'ALIASED_EXTRACTION_PORT'),
                ([(1, 'N4'), (2, 'N4')], 'DUPLICATE_OR_INVALID_EXTRACTION_PORT'),
                ([(5, 'N4')], 'DUPLICATE_OR_INVALID_EXTRACTION_PORT')):
            with self.subTest(pins=pins), self.assertRaisesRegex(ValueError, f'^{error}$'):
                self.extract(pins)

    def test_invalid_net_ids_still_fail(self):
        for nets in ('net(1) net(1)', 'net(0)'):
            with self.subTest(nets=nets), self.assertRaisesRegex(
                    ValueError, '^DUPLICATE_OR_INVALID_EXTRACTION_NET$'):
                self.extract([(1, 'D')], nets=nets)
