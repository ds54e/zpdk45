# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Fast IO PEX parser, measurement and publication controls."""
from contextlib import redirect_stderr
from fractions import Fraction
import io
import json
from pathlib import Path
import shutil
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import patch

from checks.pex.io import oracle, simulation
from generators.klayout import release
from generators.pex import generate, thkox
from tools import zpdk45_pex


ROOT = Path(__file__).resolve().parents[1]
REF = """.subckt TOP DN GN SN BN VSS
XN DN GN SN BN nfet_thkox_x w=1000n l=180n nf=1 m=1
.ends TOP
"""
DECK = oracle.expected_header('typ') + """
.subckt TOP DN GN SN BN VSS
XN drain GN SN BN nfet_thkox_x w=1000n l=180n nf=1 m=1
Rlead DN a 4
Rvia a b 8
Rpad b drain 1
Cwire DN VSS 1e-15
.ends TOP
"""


class ExtractedIO(unittest.TestCase):
    def setUp(self):
        self.schematic = thkox.read_reference(REF, 'TOP', ROOT)

    def read(self, text):
        return oracle.parse_deck(text, self.schematic, 'typ', ROOT)

    def test_open_and_exchanged_source_body(self):
        self.assertEqual(self.read(DECK).terminals['XN'], ('drain', 'GN', 'SN', 'BN'))
        for text in (DECK.replace('Rvia a b 8\n', ''), DECK.replace('GN SN BN nfet', 'GN BN SN nfet')):
            with self.assertRaisesRegex(ValueError, 'IO_PEX_TOPOLOGY'):
                self.read(text)

    def test_inventory_wrapper_units_and_grammar(self):
        for old, new, reason in (
            ('DN GN SN BN VSS', 'DN GN BN SN VSS', 'ordered pins'),
            ('temperature=27C', 'temperature=28C', 'units'),
            ('nfet_thkox_x', 'pfet_thkox_x', 'class'),
            ('XN drain GN SN BN nfet_thkox_x w=1000n l=180n nf=1 m=1\n', '', 'TOPOLOGY'),
            ('Rpad b drain 1', 'Rvia b drain 1', 'duplicate element'),
            ('Rpad b drain 1', 'Rpad b drain 1e900', 'finite and positive'),
            ('Rpad b drain 1', 'D2 b drain 1', 'unknown element'),
            ('Cwire DN VSS', 'Cwire DN missing', 'unresolved'),
        ):
            with self.subTest(reason=reason):
                with self.assertRaisesRegex(ValueError, reason):
                    self.read(DECK.replace(old, new))
        lower_ref = thkox.read_reference(REF.replace('XN', 'xN'), 'TOP', ROOT)
        lower = oracle.parse_deck(DECK.replace('XN', 'xN'), lower_ref, 'typ', ROOT)
        self.assertIn('xN', lower.terminals)

    def test_branch_bands_need_real_resistance_and_capacitance(self):
        corner = SimpleNamespace(metal_sheet_r_multiplier=1, via_r_per_cut_multiplier=1)
        short = self.read(DECK)
        long = self.read(DECK.replace('Rlead DN a 4', 'Rlead DN a 9')
                         .replace('Cwire DN VSS 1e-15', 'Cwire DN VSS 3e-15'))

        def compare(a, b, wire_before=1e-15, wire_after=3e-15):
            return oracle.compare_extensions(a, b, wire_before, wire_after, .1, 8, corner, 65)

        result = compare(short, long)
        self.assertEqual(result['length_nm'], [1300, 4550])
        self.assertAlmostEqual(result['observed_delta_ohm'], 5)
        self.assertEqual(result['via1'][0]['element'], 'Rvia')
        for a, b, w1, w2, reason in (
            (short, self.read(long.text.replace('3e-15', '30e-15')), 1e-15, 3e-15, 'WIRE_C'),
            (self.read(DECK.replace('Cwire DN VSS 1e-15\n', '')),
             self.read(DECK.replace('Cwire DN VSS 1e-15\n', '')), 0, 0, 'WIRE_C'),
            (short, short, 1e-15, 3e-15, 'WIRE_C'),
            (short, self.read(long.text.replace('Rlead DN a 9', 'Rlead DN a 8')), 1e-15, 3e-15, 'WIRE_R'),
        ):
            with self.assertRaisesRegex(ValueError, 'IO_PEX_' + reason):
                compare(a, b, w1, w2)

    def test_via_must_be_a_bridge_on_the_expected_branch(self):
        bridge = self.read(DECK)
        self.assertEqual(oracle.single_series_via(bridge, 'DN', 'drain', 8)['nodes'], ['a', 'b'])
        bypass = self.read(DECK.replace('Cwire ', 'Rbypass a b 2\nCwire '))
        with self.assertRaisesRegex(ValueError, 'IO_PEX_VIA'):
            oracle.single_series_via(bypass, 'DN', 'drain', 8)
        for endpoints in (('GN', 'drain'), ('DN', 'GN')):
            with self.assertRaisesRegex(ValueError, 'IO_PEX_VIA'):
                oracle.single_series_via(bridge, *endpoints, 8)

        evidence = dict(net='DN', cut_dbu=[0, 0, 130, 130], element='Rvia', metal_nodes=['b', 'a'])
        report = dict(series_via1=[evidence])
        self.assertEqual(oracle.verify_via_ports(bridge, report, evidence['cut_dbu']), 'Rvia')
        for fault in (dict(metal_nodes=['a', 'b']), dict(cut_dbu=[0, 0, 135, 135]), dict(net='GN')):
            with self.assertRaisesRegex(ValueError, 'IO_PEX_VIA'):
                oracle.verify_via_ports(bridge, dict(series_via1=[evidence | fault]), evidence['cut_dbu'])

    def test_report_rejects_stale_identity_duplicate_keys_and_nonfinite_numbers(self):
        deck = self.read(DECK)
        evidence = dict(cell='TOP', gds_sha256='abc')
        verdict = dict(matches=True)
        record = dict(io_lvs=evidence | verdict, connected_poly_components=1,
                      net_totals_F={'DN': 1e-15}, components=[{'farads': 1e-15}])
        raw = json.dumps(record)
        for text, reason in (
            (raw.replace('"abc"', '"changed"'), 'STALE_LVS'),
            (raw.replace('true', '1'), 'STALE_LVS'),
            (raw.replace('"TOP"', '"TOP", "cell": "TOP"'), 'duplicate JSON key'),
            (raw.replace('1e-15', '1e900'), 'nonfinite'),
        ):
            with self.assertRaisesRegex(ValueError, reason):
                oracle.report_for(text, deck, 'typ', self.schematic, .5, evidence, verdict)

    def test_single_operating_point_guards_readback(self):
        bias = {'XN': [0, 1.8, 0, 0]}
        fields = dict(w=1e-6, l=180e-9, nf=1, m=1, ad=1.65e-13, pd=2.33e-6,
                      ps=2.33e-6, **{'as': 1.65e-13})
        values = [1.8, 27, *bias['XN'], *(fields[k] for k in simulation.bench.GEOMETRY)]
        result = simulation.verify_point(values, bias, {'XN': fields})
        self.assertEqual(result['units']['XN']['terminal_V']['D'], 0)
        bad = values.copy()
        bad[2] = 1e-6
        with self.assertRaisesRegex(ValueError, 'outside the measured point'):
            simulation.verify_point(bad, bias, {'XN': fields})
        bad = values.copy()
        area = 6 + simulation.bench.GEOMETRY.index('ad')
        perimeter = 6 + simulation.bench.GEOMETRY.index('pd')
        bad[area], bad[perimeter] = bad[perimeter], bad[area]
        with self.assertRaisesRegex(ValueError, 'IO_PEX_DC_GEOMETRY'):
            simulation.verify_point(bad, bias, {'XN': fields})

    def test_wrapper_refuses_changed_drawn_junction(self):
        exact = SimpleNamespace(area=lambda: 660000, width=lambda: 330, height=lambda: 2000)
        changed = SimpleNamespace(area=lambda: 670000, width=lambda: 335, height=lambda: 2000)
        args = (2000, Fraction(1, 2), Fraction(165, 10**9), Fraction(115, 10**9))
        thkox.require_junction_geometry(exact, exact, *args)
        with self.assertRaisesRegex(ValueError, 'IO_PEX_JUNCTION_GEOMETRY'):
            thkox.require_junction_geometry(exact, changed, *args)


class CommandIO(unittest.TestCase):
    def test_release_14_reader_requires_the_selected_ac_library(self):
        from generators.symbols.schematic import thkox_library_source

        with tempfile.TemporaryDirectory() as directory:
            kit = Path(directory)
            for name in (thkox.MODULE, *(f'devices/thkox/{kind}.json' for kind in thkox.DEVICES)):
                (kit/name).parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(ROOT/name, kit/name)
            library = kit/thkox.LIBRARY
            library.parent.mkdir(parents=True)
            with patch.object(thkox.layout_rc, 'selected_corner') as selected:
                shutil.copyfile(thkox_library_source(ROOT), library)
                self.assertIs(thkox.selected_inputs(kit, 'typ'), selected.return_value)
                shutil.copyfile(ROOT/'models/lib'/library.name, library)
                with self.assertRaisesRegex(ValueError, 'stale installed thick-oxide library'):
                    thkox.selected_inputs(kit, 'typ')

    def test_new_files_are_installed_only_at_1_4(self):
        owners = release.checkout_ownership()
        expected = owners.required_installed((1, 4), source=thkox.MODULE)
        self.assertEqual(expected, {thkox.MODULE, 'checks/pex/io/check.py', 'checks/pex/io/fixtures.py',
                                    'checks/pex/io/oracle.py', 'checks/pex/io/simulation.py',
                                    'tests/test_io_pex.py'})
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            generate.install_thkox(output, selected=(1, 4))
            for path in expected:
                self.assertEqual((output/path).read_bytes(), (ROOT/path).read_bytes())
            generate.install_thkox(output, selected=(1, 3))
            self.assertFalse(any(path.is_file() for path in output.rglob('*')))

    def test_stale_evidence_cannot_publish_public_output(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            layout, reference, output = (folder/name for name in ('new.gds', 'ref.spice', 'out.spice'))
            layout.write_bytes(b'new saved masks')
            reference.write_text(REF)
            corner = SimpleNamespace(selector='typ', metal_sheet_r_multiplier=1, via_r_per_cut_multiplier=1)

            def stale(gds, source, report, cell, kit, app, *, timeout):
                self.assertEqual(timeout, 2.5)
                report.write_text('previous report')
                return thkox.LvsEvidence(cell, 'old layout digest', thkox.digest(source), thkox.digest(report))

            args = ['--layout', str(layout), '--cell', 'TOP', '--netlist', str(reference),
                    '--output', str(output), '--klayout', str(layout), '--timeout', '2.5']
            with (patch.object(thkox, 'selected_inputs', return_value=corner),
                  patch.object(thkox, 'read_reference', return_value=thkox.read_reference(REF, 'TOP', ROOT)),
                  patch.object(thkox, 'Inputs', return_value=object()),
                  patch('tools.zpdk45_lvs.selected_kit', return_value=ROOT),
                  patch.object(thkox, 'compare_lvs', side_effect=stale)):
                for prior in (None, b'published'):
                    if prior:
                        output.write_bytes(prior)
                    with redirect_stderr(io.StringIO()) as log:
                        self.assertEqual(zpdk45_pex.main(args), 2)
                    self.assertIn('IO_PEX_STALE_LVS', log.getvalue())
                    self.assertEqual(output.read_bytes() if output.exists() else None, prior)
