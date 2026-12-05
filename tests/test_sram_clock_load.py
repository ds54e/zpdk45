# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Protect the clock pilot's units, load arithmetic and waveform measurements."""
from hashlib import sha256
from itertools import product
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from checks.cells.candidates.sram_clock import pulse_metrics
from checks.common import write_json
from checks.liberty.oracle import Oracle, checked_netlist
from checks.liberty.sram_clock_electrical import clock_failures, clock_margins, driven_deck
from checks.liberty.sram_clock_grid import (
    REPLAY_QUANTITIES, candidate_grid, compare_replay, replay_controls, replay_points,
)
from checks.liberty.sram_clock_load import EDGES, MASTER, MODEL_FILES, clock_model, design_load_ff, read_clock_pins
from checks.liberty import sram_clock_qualification as qualification
from checks.liberty.sram_clock_sta import violations
from checks.liberty.sram_clock_views import render_view, truncate_load_column, validate_rating
from generators.digital.liberty import writer
from generators.digital.liberty.config import CORNERS, ROOT, Grid, contracts, corner_cdl
from generators.digital.liberty.characterize.config import GRIDS
from generators.digital.liberty.parse import parse
from generators.digital.stdcells.generate import ALL_NAMES, SRAM_CLOCK_PROTOTYPE, build, cdl, topology
from generators.digital.stdcells.lef import generate as cell_lef
from generators.digital.stdcells.verilog import render

WIRE_FF = 4
NAME = SRAM_CLOCK_PROTOTYPE


def clock_piece(corner, grid):
    spec = contracts(('BUF_X4',))['BUF_X4']
    values = dict.fromkeys(writer.expected_keys({NAME: spec}, grid.slews_ps, grid.loads_ff), .05)
    replay = []
    for i, (slew, load, interior) in enumerate(replay_points(grid)):
        for edge, kind in product(EDGES, REPLAY_QUANTITIES):
            row = dict(edge=edge, slew_ps=slew, load_ff=load, measurement=kind,
                       interpolated=interior, deck=f'replay-{i}-{edge}.cir', observed_ns=.05)
            replay.append(dict(row, **compare_replay(values, row, grid)))
    voltage, temperature, _ = CORNERS[corner]
    return dict(master=NAME, spec=spec, corner=corner, start='DC for both edges',
                voltage_v=voltage, temperature_c=temperature,
                slews_ps=grid.slews_ps, loads_ff=grid.loads_ff, replay=replay,
                replay_controls=replay_controls(values, replay, grid),
                values=[dict(zip(writer.FIELDS, key, strict=True), value=value)
                        for key, value in sorted(values.items())])


class SramClockLoad(unittest.TestCase):
    directory = ROOT/'sram/liberty'

    def test_paired_liberty_load_and_clock_limits(self):
        pins = read_clock_pins(self.directory)
        self.assertEqual(set(pins), {'tt', 'ss', 'ff'})
        self.assertAlmostEqual(design_load_ff(pins, 0), 22.01640532966317)
        self.assertAlmostEqual(design_load_ff(pins, 4), 26.01640532966317)
        for corner, pin in pins.items():
            with self.subTest(corner=corner):
                self.assertGreater(pin.fall_ff, 16)
                self.assertEqual(pin.capacitance_ff, max(pin.rise_ff, pin.fall_ff))
                self.assertEqual(pin.slew_limits_ps, (2, 160))
                self.assertLess(pin.high_ps + pin.low_ps, 1200)
                self.assertLess(pin.period_ps, 1200)
        for invalid in (-1, float('inf'), float('nan')):
            with self.assertRaisesRegex(ValueError, 'Wire capacitance'):
                design_load_ff(pins, invalid)

    def test_receiver_capacitance_and_units_mutations(self):
        original = Path.read_bytes

        for before, after, diagnostic in (
            (b'capacitive_load_unit (1, pf);', b'capacitive_load_unit (1, ff);', 'unexpected units'),
            (b'rise_capacitance : 0.02178893908755814;',
             b'rise_capacitance : 0.02078893908755814;', 'CLK rise: capacitance differs'),
        ):
            def read(path):
                raw = original(path)
                if path.name.endswith('27C__max.lib'):
                    self.assertIn(before, raw)
                    return raw.replace(before, after, 1)
                return raw

            with self.subTest(diagnostic=diagnostic), patch.object(Path, 'read_bytes', read):
                with self.assertRaisesRegex(ValueError, diagnostic):
                    read_clock_pins(self.directory)

    def test_pulse_metrics_require_noninverting_edges(self):
        # A 20 ps rise and a 20 ps fall, with distinct 50% propagation delays.
        rows = (
            (500, 0, 0, 0), (890, 0, 0, 0), (900, .5, 0, -1e-4),
            (910, 1, 0, 0), (920, 1, 0, 0), (940, 1, 1, 0),
            (1490, 1, 1, 0), (1500, .5, 1, 1e-4), (1510, 0, 1, 0),
            (1530, 0, 1, 0), (1550, 0, 0, 0), (2090, 0, 0, 0),
            (2100, .5, 0, 0), (2110, 1, 0, 0), (2120, 1, 0, 0),
            (2140, 1, 1, 0), (2500, 1, 1, 0),
        )
        wave = [(t*1e-12, a, y, current, 0) for t, a, y, current in rows]
        result = pulse_metrics(wave, 1)
        self.assertAlmostEqual(result['edges']['rise']['delay_ps'], 30)
        self.assertAlmostEqual(result['edges']['fall']['delay_ps'], 40)
        self.assertAlmostEqual(result['edges']['fall']['transition_ps'], 12)
        self.assertAlmostEqual(result['edges']['rise']['input_ff'], 1)
        self.assertAlmostEqual(result['high_width_distortion_ps'], 10)
        inverted = [(t, a, 1-y, current, supply) for t, a, y, current, supply in wave]
        with self.assertRaises(ValueError):
            pulse_metrics(inverted, 1)

    def test_capacitance_and_slew_failures_are_independent_and_report_edges(self):
        limits = read_clock_pins(self.directory)['ff'].slew_limits_ps
        self.assertEqual(violations('ff', 'buffer', {'rise': 32.5, 'fall': 31},
                                    32, {'rise': [20, 22], 'fall': [21, 23]}, limits),
                         ['ff driver/Y (buffer) rise capacitance 32.5 fF exceeds 32 fF'])
        self.assertEqual(violations('ss', 'buffer', {'rise': 26, 'fall': 25},
                                    32, {'rise': [20, 161], 'fall': [1, 23]}, limits),
                         ['ss mem/CLK rise max slew 161 ps violates 160 ps limit',
                          'ss mem/CLK fall min slew 1 ps violates 2 ps limit'])

    def test_prototype_geometry_matches_the_pilot_and_is_opt_in(self):
        name = SRAM_CLOCK_PROTOTYPE
        self.assertNotIn(name, ALL_NAMES)
        self.assertEqual(topology(name), topology('BUF_X4'))
        cell = build(name)
        self.assertEqual(cdl(cell), cdl(build('BUF_X4')).replace('BUF_X4', name))
        self.assertIn(f'MACRO {name}', cell_lef((cell,)))
        self.assertIn("assign Y = A | 1'b0;", render((name,)))

    def test_candidate_axis_retains_shipped_points_and_holds_out_interior(self):
        design = 26.01640532966317
        grid = candidate_grid(design)
        self.assertEqual(grid.slews_ps, (2, 5, 10, 20, 40, 80, 160))
        self.assertEqual(grid.loads_ff, (*GRIDS['final'].loads_ff, 24, design, 32))
        self.assertEqual(replay_points(candidate_grid(24))[0], (2, 16, False))
        close_to_sample = clock_piece('tt', candidate_grid(28.000001))
        self.assertEqual(close_to_sample['replay_controls']['interior']['table_entry'][6], 28.000001)
        for unbracketed in (16, 32, float('nan')):
            with self.assertRaisesRegex(ValueError, 'Pilot points'):
                candidate_grid(unbracketed)

    def test_truncated_candidate_axis_cannot_keep_its_rating(self):
        name = SRAM_CLOCK_PROTOTYPE
        design = 26.01640532966317
        grid = candidate_grid(design)
        text = render_view(clock_piece('tt', grid), 'max')
        self.assertEqual(validate_rating(text), 32)
        self.assertIn(design, {key[6] for key in writer.read_values(text)})
        self.assertEqual(parse(text).children('cell')[0].args, (name,))
        with self.assertRaisesRegex(ValueError, r'32 fF rating differs from 26\.0164 fF measured endpoint'):
            validate_rating(truncate_load_column(text))

    def test_view_requires_complete_passing_replay(self):
        data = clock_piece('tt', candidate_grid(26))
        rows = data['replay']
        bad_replays = ([], rows[:-1], [*rows[:-1], rows[0]],
                       [*rows[:-1], dict(rows[-1], passed=False)])
        for replay in bad_replays:
            with self.subTest(replay_count=len(replay)), self.assertRaisesRegex(
                    ValueError, 'complete successful independent replay'):
                render_view(dict(data, replay=replay), 'max')
        stale = [*rows[:-1], dict(rows[-1], observed_ns=.1)]
        with self.assertRaisesRegex(ValueError, 'replay differs from the measured table'):
            render_view(dict(data, replay=stale), 'max')

    def test_upstream_must_cover_candidate_load_and_slew(self):
        upstream = (ROOT/'liberty/zpdk45_std__tt_1p00V_27C__max.lib').read_text()
        grid = candidate_grid(26)
        legal = dict(rise=.3, fall=.3)
        limit, slews = qualification.check_upstream('tt', upstream, legal, 20, grid)
        self.assertEqual(limit, 16)
        self.assertEqual(slews.keys(), legal.keys())
        for load in (.1, 16.1):
            with self.subTest(load=load), self.assertRaisesRegex(
                    ValueError, 'tt CLKBUF_X2/Y: candidate A outside the measured load range'):
                qualification.check_upstream('tt', upstream, dict(legal, rise=load), 20, grid)
        for slews_ps in ((10, 160), (2, 3)):
            with self.subTest(slews=slews_ps), self.assertRaisesRegex(
                    ValueError, 'tt CLKBUF_X2/Y rise: .* outside candidate A slew range'):
                qualification.check_upstream('tt', upstream, legal, 20, Grid(slews_ps, grid.loads_ff))


class SramClockEvidence(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pins = read_clock_pins(ROOT/'sram/liberty')
        cls.design = design_load_ff(cls.pins, WIRE_FF)
        cls.grid = candidate_grid(cls.design)

    def setUp(self):
        output = ROOT/'build'
        output.mkdir(exist_ok=True)
        self.root = Path(self.enterContext(TemporaryDirectory(dir=output)))
        self.work = self.root/'build/clock-driver'
        self.kit = self.root/'build/pdk'
        self.electrical = self.work/'electrical'
        self.measurements = self.work/'grid/tt/measurements.json'
        self.summary = self.work/'grid/summary.json'
        canonical = cdl(build(NAME))
        independent = checked_netlist(canonical)
        physical = self.work/'physical'
        netlist = self.put(physical/f'pdk/libs.ref/zpdk45_std/cdl/{NAME}.cdl', canonical)
        write_json(physical/'result.json', dict(master=NAME, netlist_sha256=netlist))
        self.put(self.electrical/'driver.cdl', independent)
        macro = self.kit/'libs.ref/zpdk45_sram'
        layout = self.put(macro/f'gds/{MASTER}.gds', 'SRAM drawing')
        self.put(self.electrical/'core.gds', 'SRAM drawing')
        circuit = self.put(self.electrical/'sram.cdl', 'SRAM circuit')
        model_digests = {name: self.put(self.kit/'libs.tech/ngspice'/name, name) for name in MODEL_FILES}
        released = {corner: dict(circuit=circuit, layout=layout, model=model_digests[clock_model(corner)])
                    for corner in CORNERS}
        write_json(macro/'liberty/record.json', dict(inputs=released))
        observations, corners = [], {}
        for corner in CORNERS:
            model = clock_model(corner)
            self.put(self.electrical/model, model)
            observations.append(self.observation(corner, WIRE_FF, f'{corner}-driven-sram', model_digests[model]))
            directory = self.work/'grid'/corner
            for filename in MODEL_FILES:
                self.put(directory/filename, filename)
            self.put(directory/'independent'/model, model)
            self.put(directory/(NAME+'.cdl'), corner_cdl(canonical, corner))
            self.put(directory/'independent'/(NAME+'.cdl'), independent)
            piece = clock_piece(corner, self.grid)
            decks = {f"independent/{row['deck']}" for row in piece['replay']}
            deck_digests = {deck: self.put(directory/deck, deck) for deck in decks}
            receipt = directory/'measurements.json'
            write_json(receipt, dict(piece, deck_sha256=deck_digests,
                                     netlist_sha256=netlist, models_sha256=model_digests))
            corners[corner] = dict(worst_transition_ps=dict(rise_transition=50, fall_transition=50),
                                   timing_quantities=len(piece['values']), replay_samples=28, replay_failures=[],
                                   measurements_sha256=qualification.digest(receipt))
        overload = self.observation('ss', 30, 'ss-overloaded-sram', model_digests[clock_model('ss')], rise=196)
        overload['violations'] = list(clock_failures(overload, self.pins['ss']).values())
        write_json(self.electrical/'result.json', dict(master=NAME, wire_ff=WIRE_FF, source_slew_ps=20,
                   netlist_sha256=netlist, circuit_sha256=circuit, observations=observations, overload=overload))
        write_json(self.summary, dict(master=NAME, wire_ff=WIRE_FF, design_load_ff=self.design, corners=corners))

    def observation(self, corner, wire, label, model_digest, rise=50):
        voltage, temperature, _ = CORNERS[corner]
        oracle = Oracle(self.electrical, 'ngspice', voltage, temperature, clock_model(corner), corner)
        deck = self.put(self.electrical/(label+'.cir'), driven_deck(oracle, wire, label))
        row = dict(corner=corner, voltage_v=voltage, temperature_c=temperature,
                   deck_sha256=deck, model_sha256=model_digest, high_ps=600, low_ps=600, period_ps=1200,
                   edges=dict(rise=dict(transition_ps=rise), fall=dict(transition_ps=50)))
        return dict(row, margin_ps=clock_margins(row, self.pins[corner]))

    @staticmethod
    def put(path, content):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
        return sha256(content.encode()).hexdigest()

    def refuse(self, diagnostic):
        with patch.object(qualification, 'ROOT', self.root), \
             patch.object(qualification, 'read_clock_pins', return_value=self.pins), \
             patch.object(qualification, 'render_view') as render_candidate:
            with self.assertRaisesRegex(ValueError, diagnostic):
                qualification.qualify_clock(self.work, WIRE_FF)
            render_candidate.assert_not_called()
        self.assertFalse((self.work/'qualification.json').exists())

    def test_complete_evidence_is_accepted(self):
        receipts, electrical, bindings = qualification.read_evidence(
            self.work, self.kit, self.pins, WIRE_FF, self.design, self.grid)
        self.assertEqual(receipts.keys(), CORNERS.keys())
        self.assertEqual(electrical.keys(), CORNERS.keys())
        self.assertEqual(len(bindings), 3)

    def test_mismatched_evidence_digests_are_refused(self):
        for path, diagnostic in (
            (f'physical/pdk/libs.ref/zpdk45_std/cdl/{NAME}.cdl', 'physical driver netlist digest'),
            ('electrical/driver.cdl', 'electrical driver netlist digest'),
            ('electrical/sram.cdl', 'Electrical SRAM circuit digest'),
            ('electrical/ss-driven-sram.cir', 'ss mem/CLK: electrical deck digest'),
            ('electrical/ss-overloaded-sram.cir', 'ss mem/CLK: electrical deck digest'),
            (f'electrical/{clock_model("tt")}', 'tt mem/CLK: electrical model digest'),
            ('grid/tt/measurements.json', 'tt/CLKBUF_X4: grid measurements digest'),
            (f'grid/tt/independent/{NAME}.cdl', 'tt/CLKBUF_X4: grid driver netlist digest'),
            (f'grid/tt/independent/{clock_model("tt")}', 'tt/CLKBUF_X4: grid model digest'),
            ('grid/tt/independent/replay-0-rise.cir', 'tt/CLKBUF_X4: grid deck digest'),
        ):
            target = self.work/path
            original = target.read_bytes()
            with self.subTest(path=path):
                target.write_bytes(original + b'\n')
                try:
                    self.refuse(diagnostic)
                finally:
                    target.write_bytes(original)
        installed = self.kit/'libs.tech/ngspice'/clock_model('tt')
        installed.write_text('changed installed model')
        self.refuse('tt: installed model digest differs')

    def test_mismatched_recorded_digests_are_refused(self):
        electrical = self.electrical/'result.json'
        records = (
            (self.work/'physical/result.json', ('netlist_sha256',), 'physical driver netlist digest'),
            (electrical, ('netlist_sha256',), 'electrical driver netlist digest'),
            (electrical, ('circuit_sha256',), 'Electrical SRAM circuit digest'),
            (electrical, ('observations', 0, 'deck_sha256'), 'tt mem/CLK: electrical deck digest'),
            (electrical, ('observations', 0, 'model_sha256'), 'tt mem/CLK: electrical model digest'),
            (self.summary, ('corners', 'tt', 'measurements_sha256'), 'tt/CLKBUF_X4: grid measurements digest'),
            (self.measurements, ('models_sha256', clock_model('tt')), 'tt/CLKBUF_X4: grid model digest'),
            (self.measurements, ('deck_sha256', 'independent/replay-0-rise.cir'), 'tt/CLKBUF_X4: grid deck digest'),
        )
        for path, keys, diagnostic in records:
            with self.subTest(path=path.name, keys=keys):
                original, summary = path.read_bytes(), self.summary.read_bytes()
                record = json.loads(original)
                field = record
                for key in keys[:-1]:
                    field = field[key]
                field[keys[-1]] = '0'*64
                write_json(path, record)
                if path == self.measurements:
                    manifest = json.loads(summary)
                    manifest['corners']['tt']['measurements_sha256'] = qualification.digest(path)
                    write_json(self.summary, manifest)
                try:
                    self.refuse(diagnostic)
                finally:
                    path.write_bytes(original)
                    self.summary.write_bytes(summary)

    def test_wrong_envelope_missing_replay_and_negative_electrical_margin_are_refused(self):
        summary = json.loads(self.summary.read_bytes())
        write_json(self.summary, dict(summary, wire_ff=5))
        self.refuse('must match the clock envelope')
        summary['corners']['tt']['replay_samples'] = 0
        write_json(self.summary, summary)
        self.refuse('tt/CLKBUF_X4: replay summary differs')
        summary['corners']['tt']['replay_samples'] = 28
        piece = json.loads(self.measurements.read_bytes())
        for missing in (piece['replay'][:-1], []):
            with self.subTest(remaining=len(missing)):
                write_json(self.measurements, dict(piece, replay=missing))
                summary['corners']['tt']['measurements_sha256'] = qualification.digest(self.measurements)
                write_json(self.summary, summary)
                self.refuse('tt: .* complete successful independent replay')
        path = self.electrical/'result.json'
        electrical = json.loads(path.read_bytes())
        electrical['observations'][0]['margin_ps']['rise'] = -1
        write_json(path, electrical)
        self.refuse('tt mem/CLK: driven electrical waveform violates SRAM limits')
