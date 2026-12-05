# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exercise the public routed IO verdict with independently pinned synthetic runs."""

from copy import deepcopy
from dataclasses import replace
from decimal import localcontext
from hashlib import sha256
import json
import math
from pathlib import Path
import sys
from time import perf_counter
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from checks.io.v16_routed_lvs_pex_contract import RoutedIoBundle, verify


PASS = 'routed IO contract satisfied'
DROP = object()
REPORTS = ('drc', 'lvs', 'pex', 'deck', 'schematic_sim', 'extracted_sim')

# Synthetic fixture values used to exercise the comparisons, without design targets.
METRICS = {
    'low_v': (0.1, 0.12, [-0.1, 0.2], [-0.1, 0.1]),
    'high_v': (1.7, 1.65, [1.6, 1.85], [-0.1, 0.1]),
    'exposure_v': (1.7, 1.75, [0, 1.8], [-0.1, 0.1]),
    'rise_s': (1e-10, 1.2e-10, [0, 2e-10], [-5e-11, 5e-11]),
    'fall_s': (1.1e-10, 1.3e-10, [0, 2e-10], [-5e-11, 5e-11]),
    'dc_low_v': (0.08, 0.1, [-0.1, 0.2], [-0.1, 0.1]),
    'dc_high_v': (1.7, 1.65, [1.6, 1.85], [-0.1, 0.1]),
}
CORE_METRICS = {
    **METRICS,
    'high_v': (0.95, 0.94, [0.9, 1.05], [-0.1, 0.1]),
    'dc_high_v': (0.96, 0.95, [0.9, 1.05], [-0.1, 0.1]),
}
RELEASE_METRICS = {
    'off_current_a': (1e-9, 2e-9, [0, 5e-9], [-2e-9, 2e-9]),
    'release_to_low_s': (3e-10, 3.5e-10, [0, 4e-10], [-1e-10, 1e-10]),
    'release_to_high_s': (2.8e-10, 3e-10, [0, 4e-10], [-1e-10, 1e-10]),
}
BLOCKS = {
    'shifter_up': {**METRICS, **RELEASE_METRICS},
    'shifter_down': {**CORE_METRICS, **RELEASE_METRICS},
    'active_pad': {**METRICS, **RELEASE_METRICS},
    'high_bank_data': METRICS,
    'high_bank_oe': METRICS,
    'pad_readback': CORE_METRICS,
    'ring': {
        'feed_vddio_v': (1.8, 1.79, [1.7, 1.9], [-0.02, 0.02]),
        'feed_vssio_v': (0, 0.005, [-0.01, 0.01], [-0.01, 0.01]),
        'feed_vddc_v': (1.0, 0.99, [0.95, 1.05], [-0.02, 0.02]),
        'feed_vssc_v': (0, 0.002, [-0.01, 0.01], [-0.01, 0.01]),
        'breaker_a_leakage_a': (0, 0, [0, 1e-9], [-1e-10, 1e-10]),
        'breaker_b_leakage_a': (0, 0, [0, 1e-9], [-1e-10, 1e-10]),
    },
}
LOGIC = {
    'shifter_up': [0, 1, 0], 'shifter_down': [1, 0, 1], 'active_pad': [0, 1, 0],
    'high_bank_data': [0, 1, 1, 0], 'high_bank_oe': [1, 1, 0, 0], 'pad_readback': [1, 0, 1],
}
RAILS = ('VSSC', 'VSSIO', 'VDDC', 'VDDIO')
BREAKERS = ('breaker_a', 'breaker_b')
SIGNAL_NETS = {
    'shifter_up': ('UP_IN', 'SHIFT_OUT'), 'shifter_down': ('DOWN_IN', 'DOWN_OUT'),
    'high_bank_data': ('CORE_DATA', 'IO_DATA'), 'high_bank_oe': ('CORE_OE', 'IO_OE'),
    'pad_readback': ('PAD', 'CORE_READ'),
}


def raw(document):
    return json.dumps(document, separators=(',', ':'), sort_keys=True).encode('utf-8')


def digest(data):
    return sha256(data).hexdigest()


def marker(name):
    return digest(name.encode('ascii'))


def envelope(kind, run_id, data):
    return dict(schema_version=1, kind=kind, run_id=run_id, cell='IO_ROUTED_RING', exit_code=0, data=data)


def route(gds, vertices, resistance, capacitance):
    return dict(gds_sha256=gds, net='SHIFT_OUT', layer='metal2', vertices_nm=vertices,
                resistance_ohm=resistance, capacitance_f=capacitance)


def seed(run_id='receiver', layout='receiver'):
    inputs = {name: marker(f'{layout} {name}') for name in
              ('layout_gds', 'lengthened_gds', 'reference_cdl', 'schematic_deck', 'bench')}
    paths = dict(drc_deck='libs.tech/klayout/drc/zpdk45.drc',
                 mixed_lvs_deck='libs.tech/klayout/lvs/zpdk45.lvs',
                 routed_lvs_setup='libs.tech/klayout/lvs/zpdk45_setup.tcl',
                 pex_rules='libs.tech/pex/stack.json',
                 io_gds='libs.ref/io/gds/ring.gds',
                 io_cdl='libs.ref/io/cdl/ring.cdl',
                 models='libs.tech/ngspice/zpdk45_thkox.lib')
    installed = {role: [dict(path=path, sha256=marker(path))] for role, path in paths.items()}
    scope = dict(schema_version=1, release='1.6', run_id=run_id, cell='IO_ROUTED_RING',
                 tool_lock=marker('tool lock'), inputs=inputs, installed=installed)
    simulation = {}
    for block, channels in BLOCKS.items():
        simulation[block] = dict(metrics={name: dict(absolute=absolute, delta=delta)
                                          for name, (_, _, absolute, delta) in channels.items()})
        if block in LOGIC:
            simulation[block]['logic'] = LOGIC[block]
    policy = dict(drc_rules={'METAL2.WIDTH': 'error', 'METAL2.DENSITY': 'warning'},
                  sensitivity=dict(resistance_ratio=[1.25, 1.75], capacitance_ratio=[1.25, 1.75]),
                  simulation=simulation)

    models = dict(shifter_up_io_nmos='nfet_thkox', shifter_up_io_pmos='pfet_thkox',
                  shifter_down_io_nmos='nfet_thkox', shifter_down_io_pmos='pfet_thkox', core_nmos='nfet_core')
    cdl_nets = [*RAILS, *(net for path in SIGNAL_NETS.values() for net in path)]
    connections = {'io_well_tap': ['VDDIO', 'VDDIO']}
    for part in ('feed', *BREAKERS):
        connections.update({f'{part}_{rail.lower()}': [rail, rail] for rail in RAILS})
    for path, (source, destination) in SIGNAL_NETS.items():
        connections.update({f'{path}_input': [source, source], f'{path}_output': [destination, destination]})
    comparison = dict(matched=True, layout_nets=cdl_nets, connections=connections,
                      devices={name: [model, model] for name, model in models.items()})

    def part(group, nodes, value):
        return dict(group=group, nodes=nodes, value=value)

    wire = dict(resistors=dict(Rshift=part('internal_shifter_up', ['SHIFT_OUT', 'SHIFT_TAP'], 10),
                               Rdown=part('internal_shifter_down', ['DOWN_OUT', 'DOWN_TAP'], 12),
                               Rpad=part('pad_route', ['PAD_TAP', 'PAD'], 30)),
                capacitors=dict(Cshift=part('internal_shifter_up', ['SHIFT_TAP', 'VSSC'], 1e-14),
                                Cdown=part('internal_shifter_down', ['DOWN_TAP', 'VSSIO'], 1.5e-14),
                                Cpad=part('pad_route', ['PAD_TAP', 'VSSIO'], 2e-14)))
    inventory = dict(nets=[*cdl_nets, 'SHIFT_TAP', 'DOWN_TAP', 'PAD_TAP'], rails={rail: rail for rail in RAILS},
                     models=models, wire=wire)
    pex = dict(**deepcopy(inventory), source='gds-only', gds_sha256=inputs['layout_gds'], sensitivity=dict(
        nominal=route(inputs['layout_gds'], [[0, 0], [100, 0]], 10, 1e-14),
        lengthened=route(inputs['lengthened_gds'], [[0, 0], [0, 25], [100, 25], [100, 0]], 15, 1.5e-14)))
    deck = dict(**deepcopy(inventory), model_policy='from-layout', wire_policy='extracted',
                junctions=dict(device_model=True, explicit=False))

    def readings(side):
        blocks = {block: dict(metrics={name: row[side] for name, row in channels.items()})
                  for block, channels in BLOCKS.items()}
        for block, sequence in LOGIC.items():
            blocks[block]['logic'] = sequence.copy()
        blocks['pad_readback']['drive_enabled'] = [False] * len(LOGIC['pad_readback'])
        return blocks

    reports = dict(drc=dict(gds_sha256=inputs['layout_gds'], counts={'METAL2.WIDTH': 0, 'METAL2.DENSITY': 1}),
                   lvs=dict(gds_sha256=inputs['layout_gds'], reference_sha256=inputs['reference_cdl'],
                            cdl_nets=list(cdl_nets), mixed=deepcopy(comparison), routed=deepcopy(comparison)),
                   pex=pex, deck=deck, schematic_sim=dict(blocks=readings(0)), extracted_sim=dict(blocks=readings(1)))
    return dict(scope=scope, policy=deepcopy(policy),
                reports={kind: envelope(kind, run_id, data) for kind, data in reports.items()})


def capture(fixture, overrides=None):
    """Stand in for independent acquisition, including for genuinely defective runs."""
    fixture = deepcopy(fixture)
    scope, reports = fixture['scope'], fixture['reports']
    overrides = overrides or {}
    artifacts = {}
    extracted_deck = marker('SPICE deck for ' + scope['inputs']['layout_gds'])
    for kind, document in reports.items():
        data = document['data']
        if type(data) is dict:
            if kind == 'deck':
                data.setdefault('pex_sha256', digest(artifacts['pex']))
                data.setdefault('spice_sha256', extracted_deck)
            elif kind in ('schematic_sim', 'extracted_sim'):
                data.setdefault('bench_sha256', scope['inputs']['bench'])
                data.setdefault('deck_sha256',
                                scope['inputs']['schematic_deck'] if kind == 'schematic_sim' else extracted_deck)
        if kind in overrides:
            artifacts[kind] = overrides[kind]
        else:
            artifacts[kind] = raw(document)
    scope['reports'] = {name: digest(data) for name, data in artifacts.items()}
    return RoutedIoBundle(anchors=raw(dict(scope, policy=fixture['policy'])), receipt=raw(scope), reports=artifacts)


def change(document, path, value):
    *parents, key = path.split('/')
    node = document
    for part in parents:
        node = node[int(part)] if type(node) is list else node[part]
    key = int(key) if type(node) is list else key
    if value is DROP:
        del node[key]
    else:
        node[key] = deepcopy(value)


def report_change(fixture, kind, path, value):
    change(fixture['reports'][kind]['data'], path, value)


def receipt_change(bundle, path, value):
    receipt = json.loads(bundle.receipt)
    change(receipt, path, value)
    return replace(bundle, receipt=raw(receipt))


def with_physical_failure(fixture, paired):
    if paired:
        report_change(fixture, 'drc', 'counts/METAL2.WIDTH', 1)
    return fixture


class RoutedIoContractTests(unittest.TestCase):
    def check_verdict(self, bundle, status, diagnostic):
        result = verify(bundle)
        self.assertIs(type(result.status), int)
        self.assertEqual(result.status, status, result.diagnostics)
        self.assertTrue(any(diagnostic in message for message in result.diagnostics), result.diagnostics)
        if status in (0, 2):
            self.assertEqual(result.diagnostics, (diagnostic,))

    def check_findings(self, fixture, paired, *findings):
        result = verify(capture(fixture))
        self.assertIs(type(result.status), int)
        self.assertEqual(result.status, 1, result.diagnostics)
        expected = ('DRC violation: METAL2.WIDTH', *findings) if paired else findings
        self.assertCountEqual(result.diagnostics, expected)

    def test_clean_and_restored_bundles(self):
        fixture = seed()
        original = capture(fixture)
        self.check_verdict(original, 0, PASS)
        report_change(fixture, 'drc', 'counts/METAL2.WIDTH', 1)
        self.check_verdict(capture(fixture), 1, 'DRC violation: METAL2.WIDTH')
        report_change(fixture, 'drc', 'counts/METAL2.WIDTH', 0)
        restored = capture(fixture)
        self.assertEqual(restored, original)
        self.check_verdict(restored, 0, PASS)

    def test_lvs_layout_and_reference_controls(self):
        cases = (
            ('mixed', 'connections/io_well_tap/0', 'VDDC', 'mixed LVS connectivity mismatch: io_well_tap'),
            ('routed', 'connections/shifter_up_output/0', None, 'routed LVS connectivity mismatch: shifter_up_output'),
            ('mixed', 'devices/shifter_up_io_pmos/0', 'pfet_core', 'mixed LVS device mismatch: shifter_up_io_pmos'),
            ('mixed', 'matched', False, 'mixed LVS comparison mismatch'),
        )
        for mode, path, value, diagnostic in cases:
            with self.subTest(path=path):
                fixture = seed()
                report_change(fixture, 'lvs', mode + '/matched', False)
                report_change(fixture, 'lvs', mode + '/' + path, value)
                self.check_verdict(capture(fixture), 1, diagnostic)

        fixture = seed()
        for mode in ('mixed', 'routed'):
            report_change(fixture, 'lvs', f'{mode}/matched', False)
            report_change(fixture, 'lvs', f'{mode}/devices/shifter_up_io_nmos/1', 'nfet_core')
        self.check_verdict(capture(fixture), 1, 'routed LVS device mismatch: shifter_up_io_nmos')

    def test_lvs_reference_observations_agree_across_modes(self):
        cases = (
            ('connections/io_well_tap', ['VDDC', 'VDDC'], 'connectivity', 'io_well_tap'),
            ('connections/shifter_up_output', ['SHIFT_OUT', None], 'connectivity', 'shifter_up_output'),
            ('devices/core_nmos', ['nfet_hvt', 'nfet_hvt'], 'device class', 'core_nmos'),
        )
        for path, value, finding, probe in cases:
            for paired in (False, True):
                with self.subTest(probe=probe, physical_failure=paired):
                    fixture = with_physical_failure(seed(), paired)
                    report_change(fixture, 'lvs', 'mixed/' + path, value)
                    self.check_verdict(capture(fixture), 2, f'LVS reference {finding} differs between modes: {probe}')

    def test_required_shifter_and_ring_connections(self):
        rail_bindings = [(f'{part}_{rail.lower()}', rail) for part in ('feed', *BREAKERS) for rail in RAILS]
        signal_probes = [f'{path}_{end}' for path in SIGNAL_NETS for end in ('input', 'output')]
        required_probes = [probe for probe, _ in rail_bindings] + signal_probes
        for mode in ('mixed', 'routed'):
            for probe in required_probes:
                for paired in (False, True):
                    with self.subTest(mode=mode, probe=probe, paired=paired):
                        fixture = with_physical_failure(seed(), paired)
                        path = f'{mode}/connections/{probe}'
                        report_change(fixture, 'lvs', f'{path}/0', None)
                        self.check_findings(fixture, paired, f'{mode} LVS connectivity mismatch: {probe}')
                        report_change(fixture, 'lvs', path, DROP)
                        self.check_verdict(capture(fixture), 2, f'{mode} LVS connections: missing required probes')

        for probe, rail in rail_bindings:
            for paired in (False, True):
                with self.subTest(probe=probe, wrong_rail_on_both_sides=True, paired=paired):
                    fixture = with_physical_failure(seed(), paired)
                    wrong = 'VDDC' if rail != 'VDDC' else 'VDDIO'
                    for mode in ('mixed', 'routed'):
                        report_change(fixture, 'lvs', f'{mode}/connections/{probe}', [wrong, wrong])
                    self.check_findings(fixture, paired, f'mixed LVS connectivity mismatch: {probe}',
                                        f'routed LVS connectivity mismatch: {probe}')

    def test_signal_path_and_high_bank_translation_shorts(self):
        cases = [(f'{path}_output', source, f'shorted signal path: {path}')
                 for path, (source, _) in SIGNAL_NETS.items()]
        for end, net in zip(('input', 'output'), SIGNAL_NETS['high_bank_data'], strict=True):
            data, oe = f'high_bank_data_{end}', f'high_bank_oe_{end}'
            cases.append((oe, net, f'high-bank data/OE short: {data}, {oe}'))
        for probe, net, diagnostic in cases:
            for paired in (False, True):
                with self.subTest(probe=probe, diagnostic=diagnostic, paired=paired):
                    fixture = with_physical_failure(seed(), paired)
                    for mode in ('mixed', 'routed'):
                        report_change(fixture, 'lvs', f'{mode}/connections/{probe}', [net, net])
                    self.check_findings(fixture, paired, f'mixed LVS {diagnostic}', f'routed LVS {diagnostic}')

    def test_both_shifters_require_the_io_device_classes(self):
        for shifter in ('shifter_up', 'shifter_down'):
            for polarity in 'np':
                probe = f'{shifter}_io_{polarity}mos'
                for paired in (False, True):
                    with self.subTest(probe=probe, paired=paired):
                        fixture = with_physical_failure(seed(), paired)
                        for mode in ('mixed', 'routed'):
                            report_change(fixture, 'lvs', f'{mode}/devices/{probe}/1', f'{polarity}fet_core')
                        self.check_findings(fixture, paired, f'mixed LVS device mismatch: {probe}',
                                            f'routed LVS device mismatch: {probe}')
                        for mode in ('mixed', 'routed'):
                            report_change(fixture, 'lvs', f'{mode}/devices/{probe}/1', f'{polarity}fet_thkox')
                        for report in ('pex', 'deck'):
                            report_change(fixture, report, f'models/{probe}', f'{polarity}fet_core')
                        self.check_findings(fixture, paired, f'PEX device mismatch: {probe}')
                        report_change(fixture, 'pex', f'models/{probe}', DROP)
                        self.check_verdict(capture(fixture), 2, 'PEX models: missing shifter models')

    def test_lvs_requires_thick_oxide_when_device_classes_match(self):
        for shifter in ('shifter_up', 'shifter_down'):
            for polarity in 'np':
                probe = f'{shifter}_io_{polarity}mos'
                core = f'{polarity}fet_core'
                with self.subTest(probe=probe):
                    fixture = seed()
                    for mode in ('mixed', 'routed'):
                        report_change(fixture, 'lvs', f'{mode}/devices/{probe}', [core, core])
                    self.check_findings(fixture, False, f'mixed LVS device mismatch: {probe}',
                                        f'routed LVS device mismatch: {probe}')
                    report_change(fixture, 'deck', 'junctions/device_model', False)
                    self.check_verdict(capture(fixture), 2, 'extracted deck: missing junction capacitance')

    def test_extraction_physical_controls(self):
        for group, kind, part in (
                ('internal_shifter_up', 'resistors', 'Rshift'), ('internal_shifter_up', 'capacitors', 'Cshift'),
                ('internal_shifter_down', 'resistors', 'Rdown'), ('internal_shifter_down', 'capacitors', 'Cdown'),
                ('pad_route', 'resistors', 'Rpad'), ('pad_route', 'capacitors', 'Cpad')):
            with self.subTest(group=group, kind=kind):
                fixture = seed()
                for report in ('pex', 'deck'):
                    report_change(fixture, report, f'wire/{kind}/{part}/value', 0)
                self.check_verdict(capture(fixture), 1, f'PEX: zero {group} wire {kind}')

        cases = (
            ('deck', 'junctions/explicit', True, 'extracted deck: junction-capacitance double counting'),
            ('pex', 'sensitivity/lengthened/vertices_nm', [[0, 0], [125, 0], [100, 0]],
             'wire sensitivity: retraced same-layer metal'),
            ('pex', 'sensitivity/lengthened/vertices_nm', [[0, 0], [100, 0]],
             'wire sensitivity: route did not lengthen'),
            ('pex', 'sensitivity/nominal/resistance_ohm', 0, 'wire sensitivity: resistance_ratio outside band'),
        )
        for kind, path, value, diagnostic in cases:
            with self.subTest(path=path, value=value):
                fixture = seed()
                report_change(fixture, kind, path, value)
                self.check_verdict(capture(fixture), 1, diagnostic)

        fixture = seed()
        for report in ('pex', 'deck'):
            report_change(fixture, report, 'models/shifter_up_io_nmos', 'nfet_core')
        self.check_verdict(capture(fixture), 1, 'PEX device mismatch: shifter_up_io_nmos')

    def test_zero_ohm_bridges_and_shunts_preempt_physical_failure(self):
        cases = (
            (['VSSC', 'VSSIO'], 'PEX: zero-ohm VSSC/VSSIO bridge'),
            (['VSSC', 'MID', 'VSSIO'], 'PEX: zero-ohm VSSC/VSSIO bridge'),
            (['VDDC', 'MID', 'VDDIO'], 'PEX: zero-ohm supply rail bridge'),
            (['SHIFT_OUT', 'SHIFT_TAP'], 'PEX: zero-ohm shunt across extracted wire'),
            (['SHIFT_OUT', 'MID', 'SHIFT_TAP'], 'PEX: zero-ohm shunt across extracted wire'),
        )
        for nodes, diagnostic in cases:
            for paired in (False, True):
                with self.subTest(nodes=nodes, physical_failure=paired):
                    fixture = with_physical_failure(seed(), paired)
                    for kind in ('pex', 'deck'):
                        data = fixture['reports'][kind]['data']
                        if 'MID' in nodes:
                            data['nets'].append('MID')
                        for index, (left, right) in enumerate(zip(nodes, nodes[1:])):
                            data['wire']['resistors'][f'Rshort{index}'] = dict(
                                group='pad_route', nodes=[left, right], value=0)
                    self.check_verdict(capture(fixture), 2, diagnostic)

    def test_zero_ohm_shunt_across_series_wire(self):
        group = 'internal_shifter_up'
        for middle_ohms in (5, 0):
            fixture = seed()
            for kind in ('pex', 'deck'):
                data = fixture['reports'][kind]['data']
                data['nets'].extend(('MID_A', 'MID_B', 'STUB'))
                resistors = data['wire']['resistors']
                resistors['Rshift']['nodes'] = ['SHIFT_OUT', 'MID_A']
                resistors['Rmiddle'] = dict(group=group, nodes=['MID_A', 'MID_B'], value=middle_ohms)
                resistors['Rend'] = dict(group=group, nodes=['MID_B', 'SHIFT_TAP'], value=5)
                resistors['Rstub'] = dict(group=group, nodes=['SHIFT_OUT', 'STUB'], value=0)
            with self.subTest(middle_ohms=middle_ohms):
                self.check_verdict(capture(fixture), 0, PASS)
            for source in ('SHIFT_OUT', 'STUB'):
                for paired in (False, True):
                    with self.subTest(middle_ohms=middle_ohms, source=source, physical_failure=paired):
                        bypass = with_physical_failure(deepcopy(fixture), paired)
                        for kind in ('pex', 'deck'):
                            report_change(bypass, kind, 'wire/resistors/Rshort',
                                          dict(group=group, nodes=[source, 'SHIFT_TAP'], value=0))
                        self.check_verdict(capture(bypass), 2, 'PEX: zero-ohm shunt across extracted wire')

    def test_wire_length_rejects_same_layer_crossings_and_contacts(self):
        cases = (
            ('crossing', [[0, 0], [0, 25], [60, 25], [60, -25], [40, -25], [40, 10], [100, 10], [100, 0]]),
            ('T-junction', [[0, 0], [112, 0], [112, 13], [100, 13], [100, 0]]),
            ('closed loop', [[0, 0], [0, 25], [100, 25], [100, 0], [0, 0]]),
        )
        for contact, vertices in cases:
            with self.subTest(contact=contact):
                fixture = seed()
                report_change(fixture, 'pex', 'sensitivity/lengthened/vertices_nm', vertices)
                self.check_verdict(capture(fixture), 1, 'wire sensitivity: retraced same-layer metal')

        fixture = seed()
        vertices = [[100, 0], [100, 25], [50, 25], [0, 25], [0, 0]]
        report_change(fixture, 'pex', 'sensitivity/lengthened/vertices_nm', vertices)
        self.check_verdict(capture(fixture), 0, PASS)

    def test_sensitivity_inclusive_intervals(self):
        for metric, band in (('resistance_ohm', 'resistance_ratio'), ('capacitance_f', 'capacitance_ratio')):
            low, high = (12.5, 17.5) if metric == 'resistance_ohm' else (1.25e-14, 1.75e-14)
            samples = ((low, 0), (high, 0), (math.nextafter(low, 0), 1), (math.nextafter(high, math.inf), 1))
            for value, status in samples:
                with self.subTest(metric=metric, value=value):
                    fixture = seed()
                    report_change(fixture, 'pex', f'sensitivity/lengthened/{metric}', value)
                    self.check_verdict(capture(fixture), status, PASS if not status else
                                       f'wire sensitivity: {band} outside band')

    def test_simulation_function_and_metric_controls(self):
        for kind in ('schematic_sim', 'extracted_sim'):
            for paired in (False, True):
                for block, sequence in LOGIC.items():
                    with self.subTest(report=kind, block=block, paired=paired):
                        fixture = with_physical_failure(seed(), paired)
                        report_change(fixture, kind, f'blocks/{block}/logic', [0] * len(sequence))
                        self.check_findings(fixture, paired, f'{block} function mismatch')

                for block, metrics in BLOCKS.items():
                    for name, (_, _, bounds, _) in metrics.items():
                        with self.subTest(report=kind, block=block, metric=name, paired=paired):
                            fixture = with_physical_failure(seed(), paired)
                            report_change(fixture, kind, f'blocks/{block}/metrics/{name}',
                                          math.nextafter(bounds[1], math.inf))
                            self.check_findings(fixture, paired, f'{block} {name} outside band')

    def test_readback_requires_driver_release_for_each_sample(self):
        for kind, bench in (('schematic_sim', 'schematic'), ('extracted_sim', 'extracted')):
            for paired in (False, True):
                with self.subTest(report=kind, paired=paired):
                    fixture = with_physical_failure(seed(), paired)
                    path = 'blocks/pad_readback/drive_enabled'
                    report_change(fixture, kind, path, [False, True, False])
                    self.check_findings(fixture, paired, 'pad_readback: pad driver enabled during readback')
                    report_change(fixture, kind, path, [False, 0, False])
                    self.check_verdict(capture(fixture), 2,
                                       f'{bench} simulation pad_readback drive_enabled: expected boolean')
                    report_change(fixture, kind, path, [False, False])
                    self.check_verdict(capture(fixture), 2,
                                       f'{bench} simulation pad_readback drive_enabled: invalid array')
                    report_change(fixture, kind, path, DROP)
                    self.check_verdict(capture(fixture), 2, f'{bench} simulation pad_readback: wrong fields')

    def test_simulation_requires_each_direction_and_ring_observation(self):
        for paired in (False, True):
            for block in BLOCKS:
                with self.subTest(block=block, paired=paired):
                    fixture = with_physical_failure(seed(), paired)
                    report_change(fixture, 'extracted_sim', f'blocks/{block}', DROP)
                    self.check_verdict(capture(fixture), 2, 'extracted simulation blocks: wrong fields')
                    del fixture['policy']['simulation'][block]
                    self.check_verdict(capture(fixture), 2, 'simulation policy: wrong fields')

            for metric in BLOCKS['ring']:
                with self.subTest(metric=metric, paired=paired):
                    fixture = with_physical_failure(seed(), paired)
                    report_change(fixture, 'schematic_sim', f'blocks/ring/metrics/{metric}', DROP)
                    self.check_verdict(capture(fixture), 2, 'schematic simulation ring metrics: wrong fields')

    def test_paired_shifter_and_ring_faults_with_late_evidence_refusal(self):
        fixture = seed()
        report_change(fixture, 'lvs', 'routed/connections/shifter_up_output/0', None)
        report_change(fixture, 'extracted_sim', 'blocks/shifter_down/metrics/rise_s', 1e-9)
        report_change(fixture, 'extracted_sim', 'blocks/high_bank_data/logic', LOGIC['high_bank_oe'])
        report_change(fixture, 'extracted_sim', 'blocks/pad_readback/drive_enabled', [True, False, False])
        self.check_findings(fixture, False, 'routed LVS connectivity mismatch: shifter_up_output',
                            'high_bank_data function mismatch', 'pad_readback: pad driver enabled during readback',
                            'shifter_down rise_s outside band')
        report_change(fixture, 'extracted_sim', 'blocks/ring/metrics/breaker_b_leakage_a', DROP)
        self.check_verdict(capture(fixture), 2, 'extracted simulation ring metrics: wrong fields')

    def test_simulation_absolute_and_delta_boundaries_are_exact(self):
        for block, metrics in BLOCKS.items():
            for name in metrics:
                for band, edges in (
                        ('absolute', (0.1, 0.3, math.nextafter(0.1, 0), math.nextafter(0.3, 1))),
                        ('delta', (0.1, 0.5, math.nextafter(0.1, 0), math.nextafter(0.5, 1)))):
                    for index, value in enumerate(edges):
                        with self.subTest(block=block, metric=name, band=band, value=value):
                            fixture = seed()
                            bands = dict(absolute=[0.1, 0.3] if band == 'absolute' else [0, 1], delta=[-0.2, 0.2])
                            fixture['policy']['simulation'][block]['metrics'][name] = bands
                            path = f'blocks/{block}/metrics/{name}'
                            report_change(fixture, 'schematic_sim', path, 0.1 if band == 'absolute' else 0.3)
                            report_change(fixture, 'extracted_sim', path, value)
                            status = int(index >= 2)
                            with localcontext() as context:
                                context.prec = 2
                                self.check_verdict(capture(fixture), status,
                                                   f'{block} {name} outside band' if status else PASS)

    def test_schematic_absolute_limit_with_extracted_and_delta_inside_bands(self):
        for shifter, extracted, schematic in (('shifter_up', 1.61, 1.59), ('shifter_down', 0.91, 0.89)):
            with self.subTest(shifter=shifter):
                fixture = seed()
                path = f'blocks/{shifter}/metrics/high_v'
                report_change(fixture, 'extracted_sim', path, extracted)
                self.check_verdict(capture(fixture), 0, PASS)
                report_change(fixture, 'schematic_sim', path, schematic)
                self.check_findings(fixture, False, f'{shifter} high_v outside band')

    def test_same_cell_donor_swaps_with_receipt_rehashed(self):
        # Reuse the run ID, cell, DRC counts and LVS observations across the two layouts.
        donor = capture(seed(layout='donor'))
        for kind in REPORTS:
            for paired in (False, True):
                with self.subTest(report=kind, physical_failure=paired):
                    fixture = with_physical_failure(seed(), paired and kind == 'extracted_sim')
                    if paired and kind != 'extracted_sim':
                        report_change(fixture, 'extracted_sim', 'blocks/shifter_up/logic', [0, 0, 0])
                    bundle = capture(fixture)
                    if kind in ('drc', 'lvs'):
                        receiver_data = json.loads(bundle.reports[kind])['data']
                        donor_data = json.loads(donor.reports[kind])['data']
                        for field in receiver_data.keys() & {'gds_sha256', 'reference_sha256'}:
                            self.assertNotEqual(receiver_data.pop(field), donor_data.pop(field))
                        self.assertEqual(receiver_data, donor_data)
                    submitted = {**bundle.reports, kind: donor.reports[kind]}
                    bundle = receipt_change(replace(bundle, reports=submitted), f'reports/{kind}',
                                            digest(submitted[kind]))
                    self.check_verdict(bundle, 2, f'{kind}: report differs from recipient anchor')

    def test_report_source_hashes_match_recipient_inputs(self):
        cases = (
            ('drc', 'gds_sha256', 'DRC report', 'layout GDS'),
            ('lvs', 'gds_sha256', 'LVS report', 'layout GDS'),
            ('lvs', 'reference_sha256', 'LVS report', 'reference CDL'),
            ('pex', 'gds_sha256', 'PEX report', 'layout GDS'),
        )
        for kind, path, report, source in cases:
            for value, diagnostic in (
                    (marker('foreign input'), f'{report}: foreign {source}'),
                    ('invalid digest', f'{kind.upper()} {source}: invalid SHA-256'),
                    (DROP, f'{report}: wrong fields')):
                for paired in (False, True):
                    with self.subTest(report=kind, source=source, diagnostic=diagnostic, physical_failure=paired):
                        fixture = with_physical_failure(seed(), paired)
                        report_change(fixture, kind, path, value)
                        self.check_verdict(capture(fixture), 2, diagnostic)

    def test_reference_cdl_must_differ_from_installed_io_cdl(self):
        for paired in (False, True):
            with self.subTest(physical_failure=paired):
                fixture = with_physical_failure(seed(), paired)
                scope = fixture['scope']
                dependent = marker('second installed IO CDL')
                scope['installed']['io_cdl'].append(dict(path='libs.ref/io/cdl/pad.cdl', sha256=dependent))
                scope['inputs']['reference_cdl'] = dependent
                report_change(fixture, 'lvs', 'reference_sha256', dependent)
                self.check_verdict(capture(fixture), 2,
                                   'recipient anchors: reference CDL duplicates an installed IO CDL')

    def test_receipt_and_installed_view_guards_preempt_physical_failure(self):
        cases = (
            ('schema_version', True, 'receipt: wrong schema version'),
            ('release', '1.2', 'receipt: wrong kit release'),
            ('run_id', 'other_run', 'receipt: recipient run or inputs differ'),
            ('run_id', 'bad run', 'receipt run ID: invalid token'),
            ('cell', 'OTHER_CELL', 'receipt: recipient run or inputs differ'),
            ('inputs/layout_gds', DROP, 'receipt inputs: wrong fields'),
            ('inputs/layout_gds', 'gds', 'receipt layout_gds: invalid SHA-256'),
            ('inputs/layout_gds', marker('foreign layout'), 'receipt: recipient run or inputs differ'),
            ('tool_lock', marker('different tool lock'), 'receipt: wrong tool lock'),
            ('tool_lock', 'lock', 'receipt tool lock: invalid SHA-256'),
            ('installed/models/0/path', 'libs.ref/io/cdl/ring.cdl',
             'receipt installed views: conflicting installed-path digests'),
            ('installed/models/0/path', 'libs.ref/io/cdl/ring.cdl/child',
             'receipt installed views: ancestor/descendant path collision'),
            ('installed/models/0/path', 'libs.ref/io/cdl/RING.cdl',
             'receipt installed views: case-colliding installed paths'),
            ('installed/models/0/path', 'libs.ref/IO/cdl/ring.cdl/child',
             'receipt installed views: case-colliding installed paths'),
            ('installed/models/0/path', 'libs.tech/ngspice/Zpdk45_thkox.lib',
             'receipt: installed views differ from recipient'),
            ('installed/models/0/path', 'libs.ref/io/cdl/ring.cdl/',
             'receipt installed views: invalid relative path'),
            ('installed/models/0/path', 'libs.ref/../stack.json', 'receipt installed views: invalid relative path'),
            ('installed/models/0/path', 'libs.ref//stack.json', 'receipt installed views: invalid relative path'),
            ('installed/models/0/path', '/libs.ref/stack.json', 'receipt installed views: invalid relative path'),
            ('installed/models/0/path', True, 'receipt installed views: invalid relative path'),
            ('installed/models/0/path', '', 'receipt installed views: invalid relative path'),
            ('installed/models/0/path', 'libs.ref/io/cdl/other.cdl', 'receipt: installed views differ from recipient'),
            ('installed/models/0/sha256', marker('wrong model library'),
             'receipt: installed views differ from recipient'),
            ('installed/models/0/sha256', 'model', 'receipt installed views models: invalid SHA-256'),
            ('installed/models', [], 'receipt installed views models: invalid array'),
            ('installed/models', [dict(path='same', sha256=marker('same'))] * 2,
             'receipt installed views: duplicate path within role'),
            ('reports/pex', marker('wrong digest'), 'pex: report digest differs from receipt'),
        )
        for path, value, diagnostic in cases:
            for paired in (False, True):
                with self.subTest(path=path, diagnostic=diagnostic, physical_failure=paired):
                    bundle = capture(with_physical_failure(seed(), paired))
                    self.check_verdict(receipt_change(bundle, path, value), 2, diagnostic)

        for paired in (False, True):
            fixture = with_physical_failure(seed(), paired)
            bundle = capture(fixture)
            bundle = receipt_change(bundle, 'inputs/lengthened_gds', fixture['scope']['inputs']['layout_gds'])
            self.check_verdict(bundle, 2, 'receipt: nominal and lengthened GDS are identical')

    def test_installed_role_overlap_with_same_digest(self):
        fixture = seed()
        installed = fixture['scope']['installed']
        installed['pex_rules'].append(installed['mixed_lvs_deck'][0])
        bundle = capture(fixture)
        receipt = json.loads(bundle.receipt)
        receipt['installed']['pex_rules'].reverse()
        self.check_verdict(replace(bundle, receipt=raw(receipt)), 0, PASS)

    def test_case_only_installed_paths_and_lvs_names_refuse_captured_evidence(self):
        for paired in (False, True):
            with self.subTest(paired=paired):
                fixture = with_physical_failure(seed(), paired)
                installed = fixture['scope']['installed']
                entry = installed['io_cdl'][0]
                installed['io_cdl'].append(dict(entry, path=entry['path'].replace('ring.cdl', 'Ring.cdl')))
                self.check_verdict(capture(fixture), 2,
                                   'recipient anchors installed views: case-colliding installed paths')

            for mode in ('mixed', 'routed'):
                with self.subTest(mode=mode, paired=paired):
                    fixture = with_physical_failure(seed(), paired)
                    nets = fixture['reports']['lvs']['data'][mode]['layout_nets']
                    nets[nets.index('DOWN_OUT')] = 'Down_out'
                    report_change(fixture, 'lvs', f'{mode}/connections/shifter_down_output/0', 'Down_out')
                    self.check_verdict(capture(fixture), 2,
                                       f'{mode} LVS: layout/reference net names differ only in case')

    def test_report_envelope_and_tool_exit_guards(self):
        for kind in REPORTS:
            for path, value, diagnosis in (
                    ('exit_code', 1, f'{kind}: nonzero tool exit code'),
                    ('exit_code', False, f'{kind} exit code: expected integer'),
                    ('run_id', 'another_run', f'{kind}: report belongs to another run or cell'),
                    ('cell', 'OTHER_CELL', f'{kind}: report belongs to another run or cell'),
                    ('kind', 'other', f'{kind}: wrong report kind'),
                    ('schema_version', 2, f'{kind}: wrong schema version')):
                for paired in (False, True):
                    with self.subTest(kind=kind, path=path, physical_failure=paired):
                        fixture = with_physical_failure(seed(), paired)
                        change(fixture['reports'][kind], path, value)
                        self.check_verdict(capture(fixture), 2, diagnosis)

    def test_extraction_provenance_and_namespace_guards(self):
        cases = (
            ('pex', 'source', 'gds-plus-cdl', 'PEX report: extraction must be GDS-only'),
            ('deck', 'pex_sha256', marker('foreign PEX'), 'extracted deck: foreign PEX source'),
            ('deck', 'spice_sha256', True, 'extracted deck SPICE input: invalid SHA-256'),
            ('deck', 'spice_sha256', marker('receiver schematic_deck'),
             'extracted deck: same SPICE input as schematic'),
            ('deck', 'model_policy', 'force-core', 'extracted deck: forced core model or unsupported model policy'),
            ('deck', 'models/shifter_up_io_nmos', 'nfet_core',
             'extracted deck: forced core model or MOS classes differ from PEX'),
            ('deck', 'wire_policy', 'ideal', 'extracted deck: ideal wire or unsupported wire policy'),
            ('deck', 'rails/VSSIO', 'VSSC', 'SPICE rails: global VSSC/VSSIO alias'),
            ('pex', 'rails/VSSIO', 'VSSC', 'PEX rails: global VSSC/VSSIO alias'),
            ('deck', 'rails/VSSIO', ' VSSIO', 'SPICE rails: invalid token'),
            ('deck', 'rails/VSSIO', 'vssio', 'SPICE rails: undeclared rail node'),
            ('deck', 'rails/VSSIO', 'SHIFT_TAP', 'extracted deck: rail nodes differ from PEX'),
            ('pex', 'rails/VDDIO', 'VDDC', 'PEX rails: aliased supply rails'),
            ('deck', 'nets/1', 'VSSIO ', 'SPICE nets: invalid token'),
            ('deck', 'nets/1', 'vssc', 'SPICE nets: case-colliding tokens'),
            ('lvs', 'cdl_nets/1', ' VSSIO', 'CDL nets: invalid token'),
            ('lvs', 'cdl_nets/1', 'vssc', 'CDL nets: case-colliding tokens'),
            ('lvs', 'cdl_nets/1', 'VSS', 'CDL nets: missing supply rails'),
            ('deck', 'wire/resistors/Rshift', DROP, 'extracted deck: removed wire resistors'),
            ('deck', 'wire/capacitors', {}, 'extracted deck: removed wire capacitors'),
            ('deck', 'wire/resistors/Rshift/value', 20, 'extracted deck: wire resistors differ from PEX'),
            ('pex', 'sensitivity/lengthened/gds_sha256', marker('other gds'),
             'lengthened wire: foreign extraction layout'),
            ('pex', 'sensitivity/lengthened/layer', 'metal1', 'wire sensitivity: net, layer or endpoints differ'),
            ('pex', 'sensitivity/lengthened/vertices_nm', [[0, 0], [100, 10]],
             'lengthened wire: expected nonzero Manhattan segment'),
            ('schematic_sim', 'deck_sha256', marker('extracted'), 'schematic simulation: foreign simulation deck'),
            ('extracted_sim', 'deck_sha256', marker('schematic'), 'extracted simulation: foreign simulation deck'),
            ('extracted_sim', 'bench_sha256', marker('other bench'), 'extracted simulation: foreign simulation bench'),
        )
        for kind, path, value, diagnostic in cases:
            for paired in (False, True):
                with self.subTest(kind=kind, path=path, physical_failure=paired):
                    fixture = with_physical_failure(seed(), paired)
                    report_change(fixture, kind, path, value)
                    self.check_verdict(capture(fixture), 2, diagnostic)
        for paired in (False, True):
            fixture = with_physical_failure(seed(), paired)
            for layout in ('nominal', 'lengthened'):
                report_change(fixture, 'pex', f'sensitivity/{layout}/net', 'MISSING_NODE')
            self.check_verdict(capture(fixture), 2, 'wire sensitivity: net absent from PEX')

    def test_removed_wire_preempts_lvs_rc_and_electrical_failures(self):
        for kind, path, value in (
                ('lvs', 'mixed/connections/io_well_tap/0', 'VDDC'),
                ('pex', 'sensitivity/lengthened/resistance_ohm', 30),
                ('extracted_sim', 'blocks/active_pad/metrics/release_to_high_s', 9e-10)):
            with self.subTest(kind=kind, path=path):
                fixture = seed()
                report_change(fixture, kind, path, value)
                self.assertEqual(verify(capture(fixture)).status, 1)
                report_change(fixture, 'deck', 'wire/capacitors/Cpad', DROP)
                self.check_verdict(capture(fixture), 2, 'extracted deck: removed wire capacitors')

    def test_junction_capacitance_requires_exactly_one_representation(self):
        for paired in (False, True):
            with self.subTest(paired=paired):
                fixture = with_physical_failure(seed(), paired)
                report_change(fixture, 'deck', 'junctions/device_model', False)
                self.check_verdict(capture(fixture), 2, 'extracted deck: missing junction capacitance')
                report_change(fixture, 'deck', 'junctions/explicit', True)
                if paired:
                    self.check_findings(fixture, True)
                else:
                    self.check_verdict(capture(fixture), 0, PASS)

    def test_report_payload_schema_guards(self):
        cases = (
            ('drc', 'counts/METAL2.DENSITY', DROP, 'DRC rule counts: wrong fields'),
            ('drc', 'counts/METAL2.DENSITY', True, 'DRC rule count: expected integer'),
            ('drc', 'counts/METAL2.DENSITY', -1, 'DRC rule count: expected integer'),
            ('lvs', 'mixed/matched', 1, 'mixed LVS match: expected boolean'),
            ('lvs', 'mixed/connections/io_well_tap', DROP, 'mixed LVS connections: missing required probes'),
            ('lvs', 'mixed/connections/io_well_tap', [], 'mixed LVS connections io_well_tap: invalid array'),
            ('lvs', 'mixed/connections/io_well_tap', [None, None],
             'mixed LVS connections io_well_tap: unknown or missing on both sides'),
            ('lvs', 'mixed/layout_nets', [*RAILS, *(net for path in SIGNAL_NETS.values() for net in path
                                                  if net != 'UP_IN')],
             'mixed LVS shifter_up_input: net absent from its comparison side'),
            ('lvs', 'routed/devices/shifter_up_io_nmos/1', 'foreign_nfet',
             'routed LVS devices shifter_up_io_nmos: unknown or missing on both sides'),
            ('pex', 'models/shifter_up_io_pmos', DROP, 'PEX models: missing shifter models'),
            ('pex', 'models/shifter_up_io_nmos', 'foreign_model', 'PEX models: unknown MOS class'),
            ('pex', 'wire/resistors', [], 'PEX resistors: expected object'),
            ('pex', 'wire/resistors/Rshift/group', 'other', 'PEX resistors Rshift: unknown wire group'),
            ('pex', 'wire/resistors/Rshift/nodes', ['VSSC', 'VSSC'], 'PEX resistors Rshift: invalid endpoints'),
            ('pex', 'wire/resistors/Rshift/nodes', ['VSSC', 'OTHER'], 'PEX resistors Rshift: invalid endpoints'),
            ('pex', 'wire/resistors/Rshift/value', -1, 'PEX resistors Rshift: expected nonnegative number'),
            ('pex', 'wire/resistors/Rshift/value', True, 'PEX resistors Rshift: expected nonnegative number'),
            ('pex', 'sensitivity/lengthened/vertices_nm/1/0', False, 'lengthened wire vertex: expected integer'),
            ('deck', 'junctions/device_model', 1, 'junction capacitance device model: expected boolean'),
            ('deck', 'junctions/explicit', None, 'explicit junction capacitance: expected boolean'),
            ('extracted_sim', 'blocks/active_pad', DROP, 'extracted simulation blocks: wrong fields'),
            ('extracted_sim', 'blocks/shifter_up/logic', [0, 1],
             'extracted simulation shifter_up logic: invalid array'),
            ('extracted_sim', 'blocks/shifter_up/logic', [False, True, False],
             'extracted simulation shifter_up logic: expected logic bits'),
            ('extracted_sim', 'blocks/active_pad/metrics/off_current_a', DROP,
             'extracted simulation active_pad metrics: wrong fields'),
            ('extracted_sim', 'blocks/active_pad/metrics/off_current_a', True,
             'extracted simulation active_pad off_current_a: expected number'),
        )
        for kind, path, value, diagnostic in cases:
            for paired in (False, True):
                with self.subTest(kind=kind, path=path, physical_failure=paired):
                    fixture = with_physical_failure(seed(), paired)
                    report_change(fixture, kind, path, value)
                    self.check_verdict(capture(fixture), 2, diagnostic)

    def test_trusted_acceptance_policy_requires_complete_valid_limits(self):
        cases = (
            ('drc_rules', {}, 'DRC rule policy: expected nonempty object'),
            ('drc_rules/METAL2.WIDTH', 'notice', 'DRC rule policy: invalid severity'),
            ('drc_rules/METAL2.WIDTH', 'warning', 'DRC rule policy: missing error rules'),
            ('sensitivity/capacitance_ratio', DROP, 'sensitivity policy: wrong fields'),
            ('sensitivity/capacitance_ratio', [2, 1], 'capacitance_ratio sensitivity band: inverted interval'),
            ('simulation/shifter_up/logic', [0, 0, 0], 'shifter_up policy: both logic states required'),
            ('simulation/active_pad/metrics/rise_s/delta', [0], 'active_pad rise_s policy delta: invalid array'),
            ('simulation/active_pad/metrics/rise_s/absolute/0', True,
             'active_pad rise_s policy absolute: expected number'),
        )
        for path, value, diagnostic in cases:
            for paired in (False, True):
                with self.subTest(path=path, physical_failure=paired):
                    fixture = with_physical_failure(seed(), paired)
                    change(fixture['policy'], path, value)
                    self.check_verdict(capture(fixture), 2, diagnostic)

    def test_hostile_bundle_and_json_refuse_without_exceptions(self):
        bad_integer = b'1' + b'0' * 4400
        cases = (
            (b'', 'expected nonempty JSON bytes'),
            (b'{}', 'wrong fields'),
            (b'[]', 'wrong fields'),
            (b'\xff', 'expected UTF-8'),
            (b'x' * ((8 << 20) + 1), 'JSON exceeds byte limit'),
            (b'[' * 12001 + b'0' + b']' * 12001, 'JSON nesting too deep'),
            (b']', 'malformed JSON'),
            (b'{"\\u0061":1,"a":2}', 'duplicate JSON key'),
            (b'{"x":NaN}', 'non-finite JSON number'),
            (b'{"x":Infinity}', 'non-finite JSON number'),
            (b'{"x":-Infinity}', 'non-finite JSON number'),
            (b'{"x":' + bad_integer + b'}', 'oversized JSON integer'),
            (b'{"x":0.' + b'1' * 65 + b'}', 'oversized JSON number'),
            (b'{"x":1e301}', 'JSON number exponent out of range'),
            (b'{"x":1,}', 'malformed JSON'),
            (b'{"x":"' + b'\\"' * 32768, 'malformed JSON'),
        )
        for payload, diagnostic in cases:
            with self.subTest(diagnostic=diagnostic, size=len(payload)):
                bundle = capture(with_physical_failure(seed(), True), {'extracted_sim': payload})
                started = perf_counter()
                self.check_verdict(bundle, 2, f'extracted_sim: {diagnostic}')
                if payload.endswith(b'\\"'):
                    self.assertLess(perf_counter() - started, 1)
        bundle = capture(with_physical_failure(seed(), True))
        partial = object.__new__(RoutedIoBundle)
        object.__setattr__(partial, 'reports', bundle.reports)
        self.check_verdict(partial, 2, 'bundle: uninitialized RoutedIoBundle')
        self.check_verdict(object.__new__(RoutedIoBundle), 2, 'bundle: uninitialized RoutedIoBundle')
        self.check_verdict(object.__new__(object), 2, 'bundle: expected RoutedIoBundle')
        self.check_verdict(replace(bundle, reports={}), 2, 'reports: wrong fields')
        for value in (10**4400, float('nan'), float('inf'), object.__new__(object), True):
            with self.subTest(data_type=type(value)):
                self.check_verdict(replace(bundle, reports={**bundle.reports, 'extracted_sim': value}), 2,
                                   'extracted_sim: expected nonempty JSON bytes')
        nested = []
        for _ in range(12001):
            nested = [nested]
        self.check_verdict(replace(bundle, receipt=nested), 2, 'receipt: expected nonempty JSON bytes')
