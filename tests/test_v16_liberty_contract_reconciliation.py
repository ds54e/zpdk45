# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exercise the composite timing contract against staged banked IO masters."""

from copy import deepcopy
from dataclasses import replace
from hashlib import sha256
from itertools import product
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from checks.run_all import unregistered
from checks.io import v16_liberty_release_contract as contract
from checks.io import v16_release_bridge as bridge
from checks.io.verilog import simulate
from generators.digital.techlef.generate import generate as tech_lef
from generators.io import active, liberty_v16 as lib
from generators.symbols import io as io_symbols
from tests.test_v16_liberty_release_contract import LEGACY, NEW, OLD, RUN, vectors
from tools.shard_plan import canonical, parse_json


BIDIR = 'IO_BIDIR_IO'
ROW = 'IO Liberty publication'
PROBE = (60, 35)
BOUND = dict(absolute=0, relative=0)
LOCK = sha256((lib.ROOT/'env/tools.lock.json').read_bytes()).hexdigest()


def load_tests(loader, tests, pattern):
    # As with the native IO Liberty tests, keep EDA tools out of discovery.
    return loader.loadTestsFromTestCase(RingReceiptTests) if pattern is not None else tests


def digest(payload):
    return sha256(payload).hexdigest()


def receipt_fields(digests, kinds):
    return {name: {kind: digests[name][kind] for kind in kinds} for name in lib.ROLES}


def synthetic_characterization(work, stage):
    cfg = lib.Conditions()
    gds = stage/'libs.ref'/active.LIBRARY/'gds'
    provenance = dict(frozen_sha=cfg.frozen_sha, thkox_sha256=lib.THKOX_SHA256,
                      rc_corner=cfg.rc_corner, core_corner=cfg.core_corner, ngspice_version=lib.NGSPICE_VERSION,
                      tool_lock_sha256=LOCK, decks={
                          cell: dict(layout_sha256=digest((gds/f'{cell}.gds').read_bytes()),
                                     pex_sha256=digest(cell.encode())) for cell in lib.ROLES
                      })
    aux = dict(capacitance_ff=2, rise_energy_fj=4, fall_energy_fj=5, peak_thin_voltage_v=1)

    def timing(index, metric, slew, load):
        return 100 + 10 * index + 4 * lib.METRICS.index(metric) + 2 * slew + load

    rows = [(*point, aux | {metric: timing(point[0], metric, *point[1:]) for metric in lib.METRICS})
            for point in lib.points(lib.SMOKE_GRID)]
    with (patch.object(lib, 'prepare', return_value=SimpleNamespace(provenance=provenance)),
          patch.object(lib, 'sweep', return_value=rows)):
        path = lib.characterize(cfg, work)
    return path.read_bytes(), (work/'characterization.json').read_bytes(), timing


def verilog_observations(stage, work):
    library = stage/'libs.ref'/active.LIBRARY/'verilog'
    payloads = {name: (library/f'{name}.v').read_bytes() for name in lib.ROLES}
    models = work/'models.v'
    models.write_bytes(b'\n'.join(payloads.values()))
    bench = work/'bench.v'
    bench.write_text("""`define IO .VSSIO(1'b0), .VDDIO(1'b1)
`define SHIFT .VSSC(1'b0), .VDDC(1'b1), `IO
module leaf(input clk, output a, outside, oe, up, down, rx, tx, pad, y);
  reg [2:0] step = 0;
  always @(negedge clk) step <= step + 1'b1;
  assign {oe, outside, a} = step;
  assign pad = oe ? 1'bz : outside;
  IO_UP u(`SHIFT, .A(a), .Y(up));
  IO_DOWN d(`SHIFT, .A(a), .Y(down));
  IO_IN_IO i(`IO, .PAD(outside), .Y(rx));
  IO_OUT_IO o(`IO, .PAD(tx), .A(a));
  IO_BIDIR_IO b(`IO, .PAD(pad), .A(a), .OE(oe), .Y(y));
endmodule

module floating(input clk, output reg a = 0, output pad, y);
  always @(negedge clk) a <= !a;
  IO_BIDIR_IO b(`IO, .PAD(pad), .A(a), .OE(1'b0), .Y(y));
endmodule
""", encoding='utf-8')
    samples = simulate(work, bench, 'leaf', models, 'leaf',
                       ('a', 'outside', 'oe', 'up', 'down', 'rx', 'tx', 'pad', 'y'), permit_two_drivers=True)
    floating = simulate(work, bench, 'floating', models, 'floating', ('a', 'pad', 'y'))
    observed = {name: {} for name in lib.ROLES}

    def add(cell, inputs, outputs):
        key = tuple(inputs.items())
        if observed[cell].setdefault(key, outputs) != outputs:
            raise AssertionError(f'{cell}: functional result varies across identical stimuli')

    for a, external, oe, up, down, rx, tx, pad, y in samples:
        add('IO_UP', {'A': a}, {'Y': up})
        add('IO_DOWN', {'A': a}, {'Y': down})
        add('IO_IN_IO', {'PAD': external}, {'Y': rx})
        add('IO_OUT_IO', {'A': a}, {'PAD': tx})
        add(BIDIR, dict(A=a, OE=oe, external='z' if oe == '1' else external), dict(PAD=pad, Y=y))
    for a, pad, y in floating:
        add(BIDIR, dict(A=a, OE='0', external='z'), dict(PAD=pad, Y=y))
    return {name: dict(sha256=digest(payloads[name]),
                       vectors=[dict(inputs=dict(inputs), outputs=outputs) for inputs, outputs in rows.items()])
            for name, rows in observed.items()}


def timing_observations(timing):
    # The fixture has an analytic timing function, so these values do not
    # depend on normalized Liberty or on the verifier's interpolation.
    slew, load = lib.SMOKE_GRID
    rows = dict(grid=[], held_out=[], outside=[])
    for index, (cell, source, target, kind, _, _) in enumerate(lib.ARCS):
        for metric in lib.METRICS:
            key = ['tt', cell, source, target, kind, metric]
            rows['grid'].extend([*key, x, y, timing(index, metric, x, y)] for x, y in product(slew, load))
            rows['held_out'].append([*key, *PROBE, timing(index, metric, *PROBE)])
            outside = ((slew[0] // 2, load[0]), (slew[-1] * 2, load[-1]),
                       (slew[0], load[0] // 2), (slew[-1], load[-1] * 2))
            rows['outside'].extend([*key, *point, True] for point in outside)
    extracted = {key: rows[key] for key in ('grid', 'held_out')}
    sta = dict(rows, bidir={'tt': {BIDIR: vectors('bidir')}})
    return extracted, sta


def producer_receipt(anchors, kind, data):
    payload = bridge.report_payload(anchors, kind, data)
    return contract.IoLibertyReportReceipt(payload, digest(payload), LOCK, 0)


class CompositeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        build = lib.ROOT/'build'
        build.mkdir(exist_ok=True)
        work = Path(cls.enterClassContext(TemporaryDirectory(prefix='io-release-bridge-', dir=build)))
        stage = work/'kit'
        active.install(stage)
        filler = 'IO_FILL_1_IO'
        # The physical-only installer emits no symbol, but the release contract
        # still requires an ordered Xschem witness for the terminal interface.
        symbol = stage/'libs.tech/xschem/zpdk45'/f'{filler}.sym'
        symbol.write_text(io_symbols._symbol(active.SPECS[filler], filler, io_symbols.PINS), encoding='utf-8')
        tech = work/'tech.lef'
        tech.write_text(tech_lef(), encoding='utf-8')
        cls.stage, cls.work, cls.tech = stage, work, tech
        cls.active_views = bridge.collect_active_views(
            stage, scratch=work, tech_lef=tech, verilog_readback=verilog_observations(stage, work),
        )
        cls.liberty, cls.characterization, timing = synthetic_characterization(work/'characterization', stage)
        legacy = [[LEGACY, digest(b'legacy abstract')]]
        staged = cls.active_views.digests
        ring = {
            'die': canonical({'masters': receipt_fields(staged, ('gds', 'cdl'))}),
            'placement': canonical({'status': 'pass', 'active_digests': receipt_fields(staged, ('gds', 'lef'))}),
            'verilog': canonical({'status': 'pass', 'active_digests': receipt_fields(staged, staged[BIDIR])}),
        }
        cls.plan = bridge.build_composite_plan(
            cls.characterization, cls.active_views, held_out=[PROBE], earlier_release=OLD, legacy_views=legacy,
            new_rows=[ROW], threshold_bound_v=0, sta_bound_ps=BOUND, grid_bound_ps=BOUND,
            interpolation_bound_ps=BOUND, ring_receipts=ring,
        )
        liberty_file = cls.plan['liberty_files']['tt']
        paths = [[path, cls.active_views.digests[name][kind]]
                 for name, cell in cls.plan['cells'].items() for kind, path in cell['views'].items()]
        lib_path = stage/liberty_file
        lib_path.parent.mkdir(parents=True)
        lib_path.write_bytes(cls.liberty)
        installed = {NEW: legacy + paths + [[liberty_file, digest(lib_path.read_bytes())]], OLD: legacy}
        selection = {version: dict(views=entries, rows=[ROW] if version == NEW else [])
                     for version, entries in installed.items()}
        extracted, sta = timing_observations(timing)
        cls.observations = dict(extracted=extracted, sta=sta, release_selection=selection,
                                liberty=bridge.normalize_liberty(cls.liberty, cls.characterization),
                                cross_view=cls.active_views.cross_view)
        cls.anchors = contract.IoLibertyReleaseAnchors(RUN, LOCK, canonical(cls.plan), canonical(installed), {})
        cls.anchors = replace(cls.anchors, report_sha256={
            kind: producer_receipt(cls.anchors, kind, data).sha256 for kind, data in cls.observations.items()
        })

    def make_bundle(self, *, plan=None, liberty=None, cross_view=None):
        anchors = replace(self.anchors, plan=canonical(self.plan if plan is None else plan))
        data = self.observations.copy()
        if liberty is not None:
            data['liberty'] = liberty
        if cross_view is not None:
            data['cross_view'] = cross_view
        reports = {kind: producer_receipt(anchors, kind, observations) for kind, observations in data.items()}
        return contract.IoLibertyReleaseBundle(
            replace(anchors, report_sha256={kind: receipt.sha256 for kind, receipt in reports.items()}), reports,
        )

    def assert_verdict(self, bundle, status, diagnostic):
        verdict = contract.verify(bundle)
        self.assertEqual(verdict.status, status, verdict.diagnostic)
        self.assertIn(diagnostic, verdict.diagnostic)

    def test_real_install_and_emit_round_trip(self):
        receipts = {kind: producer_receipt(self.anchors, kind, self.observations[kind])
                    for kind in ('extracted', 'sta', 'release_selection')}
        bundle = bridge.build_bundle(self.anchors, self.characterization, self.active_views, self.liberty, receipts)
        self.assert_verdict(bundle, 0, 'passed')
        cells = parse_json(bundle.anchors.plan)['cells']
        self.assertEqual(cells['IO_IN_IO']['pins'], ['VSSIO', 'VDDIO', 'PAD', 'Y'])
        self.assertEqual(cells[BIDIR]['components'], [BIDIR, 'IO_UP', 'IO_DOWN'])
        self.assertNotIn('domain_mode', cells['IO_UP'])
        pad = self.observations['liberty']['tt']['cells'][BIDIR]
        self.assertEqual(pad['pg_pins'], lib.PG_PINS)
        self.assertEqual(pad['pins']['PAD']['thresholds']['input_rise'], [50, 0.9])
        self.assertEqual(pad['pins']['OE']['thresholds']['input_rise'], [50, 0.5])
        arc, = (arc for arc in pad['arcs'] if (arc['source'], arc['target']) == ('A', 'PAD'))
        self.assertEqual(arc['tables']['cell_rise']['values'][0][0], 250)

    def test_inverted_input_pad_swing(self):
        plan = deepcopy(self.plan)
        # Exchange the rail pairs between physical port roles so the inverted
        # plan reaches the per-corner swing check with a consistent leaf.
        spec = plan['cells']['IO_IN_IO']
        spec['pin_domains'] = {'PAD': 'core', 'Y': 'io'}
        for old, new in (('VDDIO', 'VDDC'), ('VSSIO', 'VSSC')):
            spec['pins'][spec['pins'].index(old)] = new
            spec['lef'][new] = spec['lef'].pop(old)
            spec['gds']['shapes'][new] = spec['gds']['shapes'].pop(old)
            spec['gds']['nets'][spec['gds']['nets'].index([old])] = [new]
        self.assert_verdict(self.make_bundle(plan=plan), 2, 'incorrect composite pad rail swing')

    def test_bidir_core_pins_must_share_a_domain(self):
        plan = deepcopy(self.plan)
        plan['cells'][BIDIR]['pin_domains']['OE'] = 'io'
        self.assert_verdict(self.make_bundle(plan=plan), 2, 'composite core pins must share one domain')

    def test_composite_mode_refused_on_shifter_and_non_timing_cells(self):
        for cell in ('IO_UP', 'IO_ANA_IO', 'IO_FILL_1_IO'):
            with self.subTest(cell=cell):
                plan = deepcopy(self.plan)
                plan['cells'][cell].update(domain_mode='composite', components=[cell])
                self.assert_verdict(self.make_bundle(plan=plan), 2, 'composite mode requires a signal pad')

    def test_unknown_or_non_string_domain_mode(self):
        for mode in ('hybrid', None, False, []):
            with self.subTest(mode=mode):
                plan = deepcopy(self.plan)
                plan['cells'][BIDIR]['domain_mode'] = mode
                self.assert_verdict(self.make_bundle(plan=plan), 2, 'invalid domain_mode')

    def test_default_local_output_requires_one_domain(self):
        plan = deepcopy(self.plan)
        out = plan['cells']['IO_OUT_IO']
        del out['domain_mode'], out['components']
        # Give the local plan all of its declared rails so the domain count
        # still supplies the diagnostic.
        for rail, use in (('VDDC', 'power'), ('VSSC', 'ground')):
            shapes = [['metal1', 0, 0, 1, 1]]
            out['pins'].append(rail)
            out['lef'][rail] = dict(direction='inout', use=use, shapes=shapes)
            out['gds']['shapes'][rail] = shapes
            out['gds']['nets'].append([rail])
        self.assert_verdict(self.make_bundle(plan=plan), 2, 'local pad requires a single rail domain')

    def test_bidir_pad_threshold_rejects_core_swing(self):
        liberty = deepcopy(self.observations['liberty'])
        liberty['tt']['cells'][BIDIR]['pins']['PAD']['thresholds']['input_rise'][1] = 0.5
        self.assert_verdict(self.make_bundle(liberty=liberty), 1, 'PAD: input_rise threshold differs')

    def test_bidir_requires_down_shifter(self):
        plan = deepcopy(self.plan)
        plan['cells'][BIDIR]['components'].remove('IO_DOWN')
        self.assert_verdict(self.make_bundle(plan=plan), 2, 'incorrect composite shifter roles')

    def test_input_requires_down_shifter_and_itself(self):
        for components, expected in ((['IO_IN_IO', 'IO_UP'], 'incorrect composite shifter roles'),
                                     (['IO_DOWN'], 'missing itself from components')):
            with self.subTest(components=components):
                plan = deepcopy(self.plan)
                plan['cells']['IO_IN_IO']['components'] = components
                self.assert_verdict(self.make_bundle(plan=plan), 2, expected)

    def test_phantom_rail_and_misaligned_shifter_domains(self):
        plan = deepcopy(self.plan)
        plan['corners']['tt']['rails_v']['PHANTOM'] = 1
        plan['cells'][BIDIR]['domains']['core']['power'] = 'PHANTOM'
        self.assert_verdict(self.make_bundle(plan=plan), 2, 'Liberty rails differ from component rail union')
        plan = deepcopy(self.plan)
        domains = plan['cells']['IO_DOWN']['domains']
        domains['core']['ground'], domains['io']['ground'] = domains['io']['ground'], domains['core']['ground']
        self.assert_verdict(self.make_bundle(plan=plan), 2, 'IO_DOWN rail domains do not align')

    def test_component_presence_and_uniqueness(self):
        for cell, components, expected in (
            ('IO_UP', [], 'local cell cannot declare components'),
            (BIDIR, None, 'expected an array'),
            (BIDIR, [], 'empty composite components'),
            (BIDIR, [BIDIR, 'IO_UP', 'IO_UP'], 'duplicate item'),
            (BIDIR, [BIDIR, 'IO_UP', 'UNKNOWN'], 'unknown composite component'),
        ):
            with self.subTest(cell=cell, components=components):
                plan = deepcopy(self.plan)
                if components is None:
                    del plan['cells'][cell]['components']
                else:
                    plan['cells'][cell]['components'] = components
                self.assert_verdict(self.make_bundle(plan=plan), 2, expected)

    def test_composite_rails_share_case_namespace_with_leaf_cdl(self):
        views = deepcopy(self.observations['cross_view'])
        instances = views[BIDIR]['cdl']['instances']
        instances[next(iter(instances))]['nets'][0] = 'vddc'
        self.assert_verdict(self.make_bundle(cross_view=views), 2, f'{BIDIR} SPICE/CDL nets: case-colliding')

    def test_leaf_verilog_cannot_advertise_composite_supplies(self):
        views = deepcopy(self.observations['cross_view'])
        views[BIDIR]['verilog']['directions']['VDDC'] = 'inout'
        self.assert_verdict(self.make_bundle(cross_view=views), 1, 'Verilog pin directions differ')

    def test_verilog_comments_cannot_mask_port_direction(self):
        for cell in ('IO_IN_IO', 'IO_UP'):
            with self.subTest(cell=cell):
                path = self.stage/self.plan['cells'][cell]['views']['verilog']
                original = path.read_bytes()
                self.assertEqual(original.count(b'inout VDDIO;'), 1)
                mutated = original.replace(b'inout VDDIO;', b'/*\ninout VDDIO;\n*/ input VDDIO;')
                path.write_bytes(mutated)
                try:
                    observed = verilog_observations(self.stage, self.work)
                    self.assertEqual(observed[cell]['sha256'], digest(mutated))
                    with self.assertRaisesRegex(ValueError, f'{cell}: Verilog pin directions differ'):
                        bridge.collect_active_views(
                            self.stage, scratch=self.work, tech_lef=self.tech, verilog_readback=observed,
                        )
                finally:
                    path.write_bytes(original)

    def test_bundle_rejects_swapped_shifter_gds_paths(self):
        plan = deepcopy(self.plan)
        up, down = (plan['cells'][cell]['views'] for cell in ('IO_UP', 'IO_DOWN'))
        up['gds'], down['gds'] = down['gds'], up['gds']
        anchors = replace(self.anchors, plan=canonical(plan))
        receipts = {kind: producer_receipt(anchors, kind, self.observations[kind])
                    for kind in ('extracted', 'sta', 'release_selection')}
        with self.assertRaisesRegex(ValueError, r'IO_(?:UP|DOWN) gds: plan view path differs'):
            bridge.build_bundle(anchors, self.characterization, self.active_views, self.liberty, receipts)

    def test_liberty_header_must_match_characterization_receipt(self):
        for field, value in (('core_corner', 'ss'), ('rc_corner', 'max'), ('IO_UP layout_sha256', '0' * 64)):
            with self.subTest(field=field):
                receipt = parse_json(self.characterization)
                provenance = receipt['provenance']
                if field == 'IO_UP layout_sha256':
                    provenance['decks']['IO_UP']['layout_sha256'] = value
                else:
                    provenance[field] = value
                with self.assertRaisesRegex(ValueError, f'Liberty provenance differs: {field}'):
                    bridge.normalize_liberty(self.liberty, receipt)

    def test_liberty_raw_syntax_and_required_fields(self):
        controls = (
            (b'input_threshold_rise_pct : 50;', b'input_threshold_rise_pct : 5 0;',
             'input_threshold_rise_pct: expected one value token'),
            (b'pg_pin (VDDC)', b'pg_pin (VDDC,)', 'pg_pin: expected comma-separated single-token arguments'),
            (b'  input_threshold_rise_pct : 50;\n', b'', 'Liberty library: missing input_threshold_rise_pct'),
            (b'      pg_type : primary_power;\n', b'', r'Liberty IO_UP\.VDDC: missing pg_type'),
        )
        for source, replacement, diagnostic in controls:
            with self.subTest(diagnostic=diagnostic):
                self.assertIn(source, self.liberty)
                payload = self.liberty.replace(source, replacement, 1)
                receipt = parse_json(self.characterization)
                receipt['liberty_sha256'] = digest(payload)
                with self.assertRaisesRegex(ValueError, diagnostic):
                    bridge.normalize_liberty(payload, receipt)

    def test_bridge_has_no_unregistered_entry_point(self):
        self.assertNotIn('checks/io/v16_release_bridge.py', unregistered())

    def test_bundle_rejects_uncorrelated_characterization_and_installation(self):
        receipt = parse_json(self.characterization)
        receipts = {kind: producer_receipt(self.anchors, kind, self.observations[kind])
                    for kind in ('extracted', 'sta', 'release_selection')}
        wrong_lock = deepcopy(receipt)
        wrong_lock['provenance']['tool_lock_sha256'] = '0' * 64
        with self.assertRaisesRegex(ValueError, 'characterization tool lock differs'):
            bridge.build_bundle(self.anchors, wrong_lock, self.active_views, self.liberty, receipts)
        receipt['provenance']['decks']['IO_UP']['layout_sha256'] = '0' * 64
        with self.assertRaisesRegex(ValueError, 'characterized GDS digest differs'):
            bridge.build_bundle(self.anchors, receipt, self.active_views, self.liberty, receipts)
        installed = parse_json(self.anchors.installed)
        for entry in installed[NEW]:
            if entry[0] == self.plan['cells']['IO_UP']['views']['lef']:
                entry[1] = '0' * 64
        anchors = replace(self.anchors, installed=canonical(installed))
        with self.assertRaisesRegex(ValueError, 'installed view digest differs'):
            bridge.build_bundle(anchors, self.characterization, self.active_views, self.liberty, receipts)
        with self.assertRaisesRegex(ValueError, 'Liberty digest differs'):
            bridge.normalize_liberty(self.liberty + b'\n', self.characterization)


class RingReceiptTests(unittest.TestCase):
    def setUp(self):
        self.digests = {name: {kind: digest(f'{name} {kind}'.encode())
                               for kind in ('gds', 'lef', 'cdl', 'spice', 'verilog')} for name in lib.ROLES}
        self.receipts = {
            'die': {'masters': receipt_fields(self.digests, ('gds', 'cdl'))},
            'placement': {'status': 'pass', 'active_digests': receipt_fields(self.digests, ('gds', 'lef'))},
            'verilog': {'status': 'pass', 'active_digests': receipt_fields(self.digests, self.digests[BIDIR])},
        }

    def test_supplied_receipts_match_every_master(self):
        bridge.check_ring_integration_receipts({source: canonical(data) for source, data in self.receipts.items()},
                                               self.digests)
        bridge.check_ring_integration_receipts(None, self.digests)

    def test_one_character_tampering_refused(self):
        masters = self.receipts['verilog']['active_digests']
        before = masters[BIDIR]['verilog']
        masters[BIDIR]['verilog'] = ('1' if before[0] == '0' else '0') + before[1:]
        with self.assertRaisesRegex(ValueError, 'verilog IO_BIDIR_IO verilog: view digest mismatch'):
            bridge.check_ring_integration_receipts(self.receipts, self.digests)

    def test_missing_master_view_or_source_digest_refused(self):
        mutations = (
            ('die', {'masters': {name: hashes for name, hashes in self.digests.items() if name != BIDIR}}),
            ('placement', {'status': 'pass', 'sha256': {'gds': digest(b'whole ring')}}),
            ('verilog', {'status': 'pass', 'active_digests': receipt_fields(self.digests, ('gds', 'lef', 'cdl'))}),
        )
        for source, record in mutations:
            with self.subTest(source=source), self.assertRaisesRegex(ValueError, 'digest'):
                bridge.check_ring_integration_receipts({source: record}, self.digests)

    def test_receipts_require_utf8_and_finite_json(self):
        for payload in (b'{"extra":"\xff"}', b'{"extra":NaN}', b'{"extra":Infinity}', b'{"extra":1e400}',
                        b'{"extra":0,"extra":1}'):
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                bridge.check_ring_integration_receipts({'die': payload}, self.digests)
