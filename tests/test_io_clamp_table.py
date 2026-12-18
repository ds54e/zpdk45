# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check IO clamp output, Liberty reports, and LEF geometry."""
from copy import deepcopy
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from checks.contract_core import EvidenceError
from checks.io import liberty_v16_check as readback, v16_liberty_release_contract as release, views
from checks.io.check import ClampVectorError, read_clamp_table
from generators.io import liberty_v16 as lib, views as io_views
from generators.io.cells import build


CLAMP_LOG = (
    '--------------------------------------------------------------------------------\n'
    'Index   i-sweep         v(ana)          \n'
    '--------------------------------------------------------------------------------\n'
    '0\t-1.00000e-06\t-5.77634e-01\t\n'
    '1\t0.000000e+00\t5.000000e-01\t\n'
    '2\t1.000000e-06\t1.577633e+00\t\n'
    '\n\n'
)

VDD_TABLE = (
    '--------------------------------------------------------------------------------\n'
    'Index   i-sweep         v(vdd)          \n'
    '--------------------------------------------------------------------------------\n'
    '0\t-1.00000e-06\t1.000000e+00\t\n'
    '1\t0.000000e+00\t1.000000e+00\t\n'
    '2\t1.000000e-06\t1.000000e+00\t\n'
    '\n\n'
)


class IOClampTable(unittest.TestCase):
    def test_pinned_table(self):
        self.assertEqual(read_clamp_table(CLAMP_LOG), {
            'current_a': [-1e-6, 0.0, 1e-6],
            'pad_voltage_v': [-0.577634, 0.5, 1.577633],
        })

    def test_wrong_voltage_vector(self):
        log = CLAMP_LOG.replace('v(ana)', 'v(other)', 1)
        with self.assertRaisesRegex(ClampVectorError, r'Wrong clamp table vectors: .*v\(other\)'):
            read_clamp_table(log)

    def test_second_table_after_ana(self):
        with self.assertRaisesRegex(AssertionError, r'Second clamp table header: .*v\(vdd\)'):
            read_clamp_table(CLAMP_LOG + VDD_TABLE)

    def test_second_table_before_ana(self):
        with self.assertRaisesRegex(AssertionError, r'Second clamp table header: .*v\(ana\).*first header: .*v\(vdd\)'):
            read_clamp_table(VDD_TABLE + CLAMP_LOG)

    def test_repeated_header_after_form_feed(self):
        log = CLAMP_LOG + '\fIndex   i-sweep         v(ana)          \n'
        with self.assertRaisesRegex(AssertionError, r'Second clamp table header: .*v\(ana\)'):
            read_clamp_table(log)

    def test_duplicate_table_names_second_header(self):
        with self.assertRaisesRegex(AssertionError, r'Second clamp table header: .*Index.*v\(ana\)'):
            read_clamp_table(CLAMP_LOG + CLAMP_LOG)

    def test_underscores_in_numeric_fields(self):
        for original, changed, index in (
            ('-1.00000e-06', '-1.000_00e-06', 0),
            ('5.000000e-01', '5.000_000e-01', 1),
        ):
            with self.subTest(token=changed):
                log = CLAMP_LOG.replace(original, changed, 1)
                with self.assertRaisesRegex(
                        AssertionError, rf'Invalid numeric value in clamp table row {index}: underscores'):
                    read_clamp_table(log)

    def test_trailing_text_is_named(self):
        for log, diagnostic in (
            (CLAMP_LOG.replace('1.577633e+00', '1.577633e+00extra', 1),
             'Invalid numeric value in clamp table row 2'),
            (CLAMP_LOG.replace('1.577633e+00', '1.577633e+00 extra', 1),
             'Clamp table row 2 must have three columns'),
            (CLAMP_LOG.replace('\n\n', '\nextra\n\n', 1),
             'Extra clamp table row after index 2'),
        ):
            with self.subTest(diagnostic=diagnostic):
                with self.assertRaisesRegex(AssertionError, rf'{diagnostic}: .*extra'):
                    read_clamp_table(log)

    def test_duplicate_row_index(self):
        log = CLAMP_LOG.replace('\n1\t', '\n0\t', 1)
        with self.assertRaisesRegex(AssertionError, "row index: expected 1, got '0'"):
            read_clamp_table(log)

    def test_rows_outside_table_do_not_fill_missing_row(self):
        last_row = '2\t1.000000e-06\t1.577633e+00\t\n'
        incomplete = CLAMP_LOG.replace(last_row, '', 1)
        for position, log in (('before', last_row + '\n' + incomplete),
                              ('after', incomplete + last_row)):
            with self.subTest(position=position):
                with self.assertRaisesRegex(AssertionError, 'Missing clamp table row: expected index 2'):
                    read_clamp_table(log)

    def test_extra_table_row(self):
        log = CLAMP_LOG.replace('\n\n', '\n3\t1.000000e-06\t1.577633e+00\t\n\n', 1)
        with self.assertRaisesRegex(AssertionError, 'Extra clamp table row after index 2'):
            read_clamp_table(log)


class LibertyReportTests(unittest.TestCase):
    def setUp(self):
        self.cfg = lib.Conditions(v_core=1.0)
        self.grid = lib.SMOKE_GRID
        self.provenance = dict(frozen_sha=self.cfg.frozen_sha, thkox_sha256=lib.THKOX_SHA256,
                               rc_corner=self.cfg.rc_corner, core_corner=self.cfg.core_corner,
                               ngspice_version=lib.NGSPICE_VERSION, tool_lock_sha256='a' * 64, decks={})
        metrics = dict.fromkeys((*lib.METRICS, *lib.AUX_METRICS), 0.5)
        self.record = dict(provenance=self.provenance, grid=[list(axis) for axis in self.grid],
                           points=[(index, x, y, metrics) for index, x, y in lib.points(self.grid)])
        self.binding = dict(rc_corner=self.cfg.rc_corner, characterization_sha256='b' * 64,
                            liberty_sha256='c' * 64)
        corner = self.cfg.core_corner
        outside = release._outside(*self.grid)
        self.support = dict(
            kind='sta', run_id='io-check', tool_lock_sha256=self.provenance['tool_lock_sha256'],
            plan_sha256='d' * 64, kit_sha256='e' * 64, **self.binding,
            data=dict(
                outside=[[corner, *arc[:4], metric, Decimal(x.numerator) / x.denominator,
                          Decimal(y.numerator) / y.denominator, True]
                         for arc in lib.ARCS for metric in lib.METRICS for x, y in outside],
                bidir={corner: {'IO_BIDIR_IO': [
                    dict(inputs=dict(inputs), outputs=outputs)
                    for inputs, outputs in release._expected_vectors('bidir').items()
                ]}},
            ),
        )

    def test_numeric_liberty_conditions(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        path = root / 'io.lib'
        text = lib.emit(self.cfg, self.grid, self.provenance, self.record['points'], kit_version=(5, 5))
        path.write_text(text.replace('nom_process : 1.0;', 'nom_process : 1;')
                        .replace('temperature : 25.0;', 'temperature : 2.5e1;'))
        self.assertEqual(readback.read_library(path, lib.Conditions(v_core=1), self.provenance).grid, self.grid)
        for field in ('nom_voltage', 'voltage', 'nom_process', 'process', 'nom_temperature', 'temperature'):
            for value in ('invalid', 'nan', 'inf', '0'):
                with self.subTest(field=field, value=value):
                    source = '25.0' if field.endswith('temperature') else '1.0'
                    path.write_text(text.replace(f' {field} : {source};', f' {field} : {value};', 1))
                    with self.assertRaisesRegex(EvidenceError, 'conditions differ'):
                        readback.read_library(path, self.cfg, self.provenance)

    def test_sta_support_requires_complete_unique_outside_observations(self):
        readback.validate_sta_support(self.support, self.binding, self.record)
        outside = self.support['data']['outside']
        wrong_corner = ['ss', *outside[0][1:]]
        for invalid, match in (([], 'outside coverage'), (outside[1:], 'outside coverage'),
                               ([wrong_corner, *outside[1:]], 'outside coverage'),
                               ([*outside, outside[0]], 'duplicate observation')):
            with self.subTest(match=match, count=len(invalid)):
                support = self.support | {'data': self.support['data'] | {'outside': invalid}}
                with self.assertRaisesRegex(EvidenceError, match):
                    readback.validate_sta_support(support, self.binding, self.record)

    def test_sta_support_requires_checked_bidir_corner_and_vectors(self):
        vectors = self.support['data']['bidir'][self.cfg.core_corner]['IO_BIDIR_IO']
        wrong_vector = deepcopy(vectors[0])
        wrong_vector['outputs']['PAD'] = 'x'
        for corner, rows, match in (('ss', vectors, 'BIDIR vectors'), ('tt', vectors[1:], 'BIDIR vectors'),
                                    ('tt', [wrong_vector, *vectors[1:]], 'BIDIR vectors'),
                                    ('tt', [*vectors, vectors[0]], 'duplicate stimulus')):
            with self.subTest(corner=corner, match=match, count=len(rows)):
                data = self.support['data'] | {'bidir': {corner: {'IO_BIDIR_IO': rows}}}
                with self.assertRaisesRegex(EvidenceError, match):
                    readback.validate_sta_support(self.support | {'data': data}, self.binding, self.record)

    def test_empty_sta_support_stops_before_native_replay(self):
        work = Path(self.enterContext(TemporaryDirectory()))
        source = work / 'io.lib'
        source.write_text('fixture')
        characterization = work / 'characterization.json'
        characterization.write_bytes(b'{}')
        supplemental = work / 'sta-support.json'
        for group, empty in (('outside', []), ('bidir', {})):
            with self.subTest(group=group):
                data = self.support['data'] | {group: empty}
                supplemental.write_bytes(readback.report_json(self.support | {'data': data}))
                with (patch.object(lib, 'prepare', return_value=SimpleNamespace(provenance=self.provenance)),
                      patch.object(readback, 'read_library', return_value=readback.Readback(self.grid, {}, {})),
                      patch.object(readback, 'characterization_binding', return_value=(self.record, self.binding)),
                      patch.object(readback, 'opensta') as opensta, patch.object(readback, 'replay') as replay):
                    result = readback.verify(source, self.cfg, work, characterization=characterization,
                                             sta_support=supplemental)
                self.assertEqual((result.status, result.code), (2, 'invalid_evidence'))
                self.assertIn('outside coverage' if group == 'outside' else 'BIDIR vectors', result.diagnostics[0])
                opensta.assert_not_called()
                replay.assert_not_called()

    def test_release_reports_pass_the_release_reader(self):
        timings = {(lib.ARCS[index], x, y): metrics for index, x, y, metrics in self.record['points']}
        rows = [dict(arc=lib.ARCS[0], metric='cell_rise', slew_ps=60, load_ff=35,
                     simulated_ps=0.5, interpolated_ps=0.5)]
        payloads = readback.release_reports(self.record, timings, rows, self.support)
        self.assertEqual(payloads.keys(), {'extracted', 'sta'})
        fields = {'kind', 'run_id', 'tool_lock_sha256', 'plan_sha256', 'kit_sha256', 'data'}
        for kind, payload in payloads.items():
            self.assertEqual(release._decode(payload, kind).keys(), fields)
        broken = self.support.copy()
        del broken['kit_sha256']
        with self.assertRaisesRegex(ValueError, 'wrong fields'):
            readback.release_reports(self.record, timings, rows, broken)

        corner = self.cfg.core_corner
        companion = dict(
            liberty={corner: dict(pvt=dict(process=1, temperature_c=25, rails_v=self.cfg.rails()),
                                  units=dict(time='ps', capacitance='ff', voltage='V', temperature='C'), cells={})},
            cross_view={'PAD': dict(xschem=[], lef=dict(pins=[], geometry={}),
                                    gds=dict(pins=[], nets=[], shapes={}), cdl=dict(pins=[], instances={}),
                                    verilog=None)},
            release_selection={'1.6': dict(views=[], rows=[])},
        )
        identity = {key: self.support[key] for key in fields - {'kind', 'data'}}
        payloads.update({kind: readback.report_json(identity | dict(kind=kind, data=data))
                         for kind, data in companion.items()})
        receipts = {kind: release.IoLibertyReportReceipt(payload, sha256(payload).hexdigest(),
                                                         identity['tool_lock_sha256'], 0)
                    for kind, payload in payloads.items()}
        pins = {kind: receipt.sha256 for kind, receipt in receipts.items()}
        observed = release._read_reports(receipts, pins, identity['run_id'], identity['tool_lock_sha256'],
                                         identity['plan_sha256'], identity['kit_sha256'])
        self.assertEqual(len(observed['extracted']['grid']), len(timings) * len(lib.METRICS))
        self.assertEqual(len(observed['sta']['outside']), len(self.support['data']['outside']))
        self.assertEqual(observed['sta']['bidir'][corner]['IO_BIDIR_IO'], release._expected_vectors('bidir'))


class LefGeometryTests(unittest.TestCase):
    shapes = {'POLYGON': '0 0 1 0 1 1 0 1', 'PATH': '0 0 1 1', 'VIA': '0 0 VIA12'}

    def lef(self, port='RECT 0 0 1 1 ;', obstruction='RECT 0 0 1 1 ;'):
        return f'''MACRO PAD
    PIN PAD
        DIRECTION INOUT ;
        PORT
            LAYER metal1 ;
            {port}
        END
    END PAD
    DENSITY
        LAYER metal1 ;
        RECT 0 0 1 1 10 ;
    END
    OBS
        LAYER metal1 ;
        {obstruction}
    END
END PAD
'''

    def test_rectangles_with_matching_pin_and_macro_names(self):
        text = self.lef(port='# POLYGON comment\nRECT 0 0 1 1 ;')
        site = 'SITE PROPERTYDEFINITIONS\nCLASS PAD ;\nSIZE 2 BY 2 ;\nEND PROPERTYDEFINITIONS\n'
        views.reject_polygon_obstructions(site + text)

    def test_refuses_non_rectangles_in_ports_and_obstructions(self):
        for block, diag in (('port', 'port geometry'), ('obstruction', 'obstruction')):
            for keyword, args in self.shapes.items():
                with self.subTest(block=block, keyword=keyword):
                    text = self.lef(**{block: f'{keyword} {args} ;'})
                    with self.assertRaisesRegex(AssertionError, f'PAD metal1: unsupported LEF {keyword} {diag}'):
                        views.reject_polygon_obstructions(text)

    def test_declarations_before_first_geometry_block(self):
        properties = r'''PROPERTYDEFINITIONS
    MACRO TAG STRING ;
    # END PROPERTYDEFINITIONS
    MACRO DETAIL STRING "quote \" ; END PROPERTYDEFINITIONS # MACRO FAKE" ;
end propertydefinitions
'''
        layer = 'LAYER MACRO\nTYPE CUT ;\nEND MACRO\n'
        via = ('VIA MACRO\nLAYER metal1 ;\nRECT 0 0 1 1 ;\nLAYER via1 ;\nRECT 0 0 1 1 ;\n'
               'LAYER metal2 ;\nRECT 0 0 1 1 ;\nEND MACRO\n')
        units = 'UNITS\nEND UNITS\n'
        via_rule = '''VIARULE vr GENERATE
    LAYER metal1 ;
        ENCLOSURE 0.01 0.01 ;
    LAYER metal2 ;
        ENCLOSURE 0.01 0.01 ;
    LAYER via1 ;
        RECT -0.035 -0.035 0.035 0.035 ;
        SPACING 0.14 BY 0.14 ;
END vr
'''
        nondefault = '''NONDEFAULTRULE nr1
    LAYER metal1
        WIDTH 0.2 ;
    END metal1
END nr1
'''
        nested = r'''NonDefaultRule metal1
    Layer metal1
        WIDTH 0.2 ;
    End METAL1
    Via VSS12
        LAYER metal1 ;
        RECT 0 0 1 1 ;
        LAYER via1 ;
        RECT 0 0 1 1 ;
        LAYER metal2 ;
        RECT 0 0 1 1 ;
    End vss12
    SPACING
        SAMENET metal1 metal1 0.2 ;
    END SPACING
    USEVIA VIA12 ;
    PROPERTY note "END metal1 ; MACRO FAKE" ;
eNd metal1
'''
        extension = '''BEGINEXT "vendor"
    NOTE "ENDEXT ; MACRO FAKE" ;
    # ENDEXT
    TAG "payload"
endext
'''
        for declaration, preamble in (
            ('PROPERTYDEFINITIONS', properties), ('LAYER', layer), ('VIA', via),
            ('UNITS', units), ('VIARULE', via_rule), ('SPACING', 'SPACING\nend spacing\n'),
            ('BEGINEXT', extension), ('empty rule', 'NONDEFAULTRULE nx\nEND nx\n'),
            ('populated rule', nondefault), ('rule with via and property', nested),
        ):
            for geometry, diagnostic, macro_class in (
                ('OBS\nLAYER metal1 ;\n{} ;\nEND\n', 'obstruction', 'BLOCK'),
                ('PIN PAD\nPORT\nLAYER metal1 ;\n{} ;\nEND\nEND PAD\n', 'port geometry', 'PAD INPUT'),
            ):
                fields = f'CLASS {macro_class} ;\nSIZE 2 BY 2 ;\n'
                for body in (geometry + fields, fields + geometry):
                    lef = 'VERSION 5.8 ;\n' + preamble + 'MACRO PAD\n' + body + 'END PAD\nEND LIBRARY\n'
                    with self.subTest(declaration=declaration, block=diagnostic, fields_first=body.startswith('CLASS')):
                        views.reject_polygon_obstructions(lef.format('RECT 0 0 1 1'))
                        for keyword, args in self.shapes.items():
                            with self.subTest(shape=keyword):
                                with self.assertRaisesRegex(
                                    AssertionError, f'^PAD metal1: unsupported LEF {keyword} {diagnostic}$'
                                ):
                                    views.reject_polygon_obstructions(lef.format(f'{keyword} {args}'))

    def test_preamble_requires_the_matching_end(self):
        for preamble, diagnostic in (
            ('NONDEFAULTRULE nr1\nLAYER metal1\nWIDTH 0.2 ;\nEND nr1\n', 'END metal1'),
            ('NONDEFAULTRULE metal1\nLAYER metal1\nWIDTH 0.2 ;\nEND metal1\n', 'END metal1'),
            ('SPACING\nEND UNITS\n', 'END SPACING'),
            ('PROPERTYDEFINITIONS\nEND SPACING\n', 'END PROPERTYDEFINITIONS'),
            ('BEGINEXT "vendor"\nNOTE "ENDEXT" ;\n', 'ENDEXT'),
        ):
            with self.subTest(preamble=preamble):
                with self.assertRaisesRegex(AssertionError, f'^Missing {diagnostic} in LEF$'):
                    views.reject_polygon_obstructions(preamble)

    def test_nondefault_rule_before_generated_filler(self):
        name = 'IO_FILL_1'
        macro = f'MACRO {name}\n'
        site = f'  SITE {io_views.cell_site(name)} ;\n'
        rule = 'NONDEFAULTRULE nx\nEND nx\n'
        lef = io_views.lef((build(name),))
        self.assertIn(site, lef)
        self.assertIn(macro, lef)
        lef = lef.replace(site, '', 1).replace(macro, rule + macro + site, 1)
        views.reject_polygon_obstructions(lef)

        before, pin, vss = lef.partition('  PIN VSS\n')
        port, rect, rest = vss.partition('      RECT ')
        bounds, newline, after = rest.partition('\n')
        self.assertTrue(pin and rect and newline)
        self.assertIn('    PORT\n      LAYER metal3 ;\n', port)
        x1, y1, x2, y2, end = bounds.split()
        polygon = f'      POLYGON {x1} {y1} {x2} {y1} {x2} {y2} {x1} {y2} {end}\n'
        with self.assertRaisesRegex(AssertionError, '^IO_FILL_1 metal3: unsupported LEF POLYGON port geometry$'):
            views.reject_polygon_obstructions(before + pin + port + polygon + after)
