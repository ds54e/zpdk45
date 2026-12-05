# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Qualify and combine routed comparator characterization receipts."""
import argparse
from collections import defaultdict
from dataclasses import asdict, replace
from decimal import Decimal, InvalidOperation
from functools import partial
import json
import math
from pathlib import Path
import subprocess
import sys
import tempfile

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from env.python_requirement import require_python
if __name__ == '__main__':
    require_python()

from checks.common import ROOT, write_json
from checks.contract_core import (EvidenceError, SemanticError, is_sha256, is_strict_int,
                                  load_json_bounded, run_two_stage)
from examples.analog import comparator_pex as pex
from examples.analog.sim import benches
from generators.pex.layout_ports import parse_schematic

SCHEMA = 1
CONTROL_STATUS = dict(stripped_parasitics=2, swapped_inputs=1, excessive_capacitance=1,
                      disconnected_ibias=1, missing_shard=2)
METRICS = {'t_eq_ps', 't_trip_ps', 'delay_ps', 'offset_mV', 'rise_ps', 'fall_ps', 'vol_v', 'voh_v',
           't_eq_fall_ps', 't_trip_fall_ps', 'fall_delay_ps', 'fall_offset_mV', 'vin_kickback_mV',
           'vramp_kickback_mV'}
TRIP_FAILURES = {'reversed_trip_polarity', 'missing_or_nonmonotonic_trip'}
OFFSET_LIMIT_MV = float(benches.COMPARATOR_OFFSET_LIMIT_V * 1000)
RAIL_FRACTION = float(benches.COMPARATOR_RAIL_FRACTION)
DELAY_BUDGET_PS = float(benches.COMPARATOR_OFFSET_LIMIT_V / benches.comparator_slope_v_per_ns() * 1000)
MAX_RECEIPT_BYTES = 32 * 1024 * 1024
CORE_LIBRARIES = {name for corner in ('tt', 'ss') for name, _ in pex.selectors(corner)}


def rc_corners(smoke):
    return pex.RC_CORNERS[1:] if smoke else pex.RC_CORNERS


def partition(points, index, count):
    if not is_strict_int(index) or not is_strict_int(count) or not 0 <= index < count <= len(points):
        raise EvidenceError('Require 0 <= shard index < shard count <= campaign point count')
    return range(index, len(points), count)


def finite(value):
    return type(value) in (int, float, Decimal) and math.isfinite(value)


def object_fields(value, keys):
    if not isinstance(value, dict) or value.keys() != keys:
        raise EvidenceError(f'Expected JSON fields {", ".join(sorted(keys))}')


def validate_metrics(row):
    if isinstance(row, dict) and row.keys() == {'failure'} and row['failure'] in TRIP_FAILURES:
        return
    object_fields(row, METRICS)
    if any(not finite(value) and not (key in ('rise_ps', 'fall_ps') and value is None)
           for key, value in row.items()):
        raise EvidenceError('Incomplete or nonfinite waveform measurements')
    if (float(row['t_trip_ps']) - float(row['t_eq_ps']) != float(row['delay_ps'])
            or float(row['t_trip_fall_ps']) - float(row['t_eq_fall_ps']) != float(row['fall_delay_ps'])
            or any(row[key] < 0 for key in ('vin_kickback_mV', 'vramp_kickback_mV'))):
        raise EvidenceError('Inconsistent comparator waveform measurements')


def validate_extraction(evidence, corners):
    digest_fields = {'layout_sha256', 'lvs_layout_sha256', 'lvs_report_sha256',
                     'schematic_sha256', 'cdl_sha256', 'placement_sha256'}
    object_fields(evidence, digest_fields | {'model_sha256', 'lvs', 'extraction'})
    for key in sorted(digest_fields):
        if not is_sha256(evidence[key]):
            raise EvidenceError(f'Invalid native input digest {key}')
    models = evidence['model_sha256']
    object_fields(models, CORE_LIBRARIES)
    if not all(map(is_sha256, models.values())):
        raise EvidenceError('Invalid core model digests')
    lvs = evidence['lvs']
    object_fields(lvs, {'matches', 'layout_mos', 'reference_mos', 'pins'})
    if (lvs['matches'] is not True or not is_strict_int(lvs['layout_mos'])
            or not is_strict_int(lvs['reference_mos']) or not 0 < lvs['layout_mos'] == lvs['reference_mos']
            or lvs['pins'] != list(pex.PINS)):
        raise EvidenceError('Missing matching Netgen device counts')
    extractions = evidence['extraction']
    object_fields(extractions, set(corners))
    hashes = set()
    for row in extractions.values():
        object_fields(row, {'layout_sha256', 'spice_sha256', 'core_mos', 'thick_oxide_mos',
                            'resistors', 'capacitors', 'wire_r_ohm', 'wire_c_f'})
        if (row['layout_sha256'] != evidence['layout_sha256'] or not is_sha256(row['spice_sha256'])
                or row['spice_sha256'] == evidence['schematic_sha256'] or row['spice_sha256'] in hashes
                or not is_strict_int(row['core_mos']) or row['core_mos'] != lvs['layout_mos']
                or not is_strict_int(row['thick_oxide_mos']) or row['thick_oxide_mos'] != 0
                or any(not is_strict_int(row[key]) or row[key] <= 0 for key in ('resistors', 'capacitors'))
                or any(not finite(row[key]) or row[key] <= 0 for key in ('wire_r_ohm', 'wire_c_f'))):
            raise EvidenceError('Invalid geometry-derived wire RC provenance')
        hashes.add(row['spice_sha256'])


def validate_rows(rows, points, indices, corners):
    if not isinstance(rows, list) or len(rows) != len(indices):
        raise EvidenceError('Shard measurement coverage differs from its plan')
    for row, index in zip(rows, indices, strict=True):
        object_fields(row, {'index', 'point', 'schematic', 'pex'})
        point = points[index]
        if row['index'] != index or not is_strict_int(row['index']) or row['point'] != point.record():
            raise EvidenceError('Shard row does not match the canonical point')
        schematic = row['schematic']
        validate_metrics(schematic)
        object_fields(row['pex'], set(corners))
        for measured in row['pex'].values():
            object_fields(measured, {'metrics', 'delta'})
            validate_metrics(measured['metrics'])
            expected = pex.compare(schematic, measured['metrics'])
            actual = measured['delta']
            object_fields(actual, expected.keys())
            if any(actual[key] is not None if value is None
                   else not finite(actual[key]) or float(actual[key]) != value
                   for key, value in expected.items()):
                raise EvidenceError('Schematic-to-extracted delta disagrees with measurements')


def measurement_failures(row, point):
    if 'failure' in row:
        yield row['failure']
        return
    if abs(row['offset_mV']) > OFFSET_LIMIT_MV:
        yield 'offset_limit'
    supply = float(point.vdd_v)
    if (row['vol_v'] > RAIL_FRACTION * supply or row['voh_v'] < (1 - RAIL_FRACTION) * supply
            or any(row[key] is None or row[key] <= 0 for key in ('rise_ps', 'fall_ps'))):
        yield 'rail_or_edge_limit'


def qualify_rows(rows, points, corners):
    group = defaultdict(list)
    failures = []
    for row in rows:
        index = row['index']
        point = points[index]
        for corner in corners:
            leg = row['pex'][corner]
            metrics = leg['metrics']
            failures.extend(dict(index=index, rc_corner=corner, failure=failure)
                            for failure in measurement_failures(metrics, point))
            if 'failure' not in metrics:
                key = point.corner, point.temperature_c, point.vdd_v, point.ibias_ua, corner
                group[key].append((index, metrics))
            if 'failure' in row['schematic']:
                failures.append(dict(index=index, rc_corner=corner, failure='missing_schematic_trip'))
            elif (leg['delta']['delta_delay_ps'] is not None
                  and abs(leg['delta']['delta_delay_ps']) <= pex.TIME_READBACK_PS):
                failures.append(dict(index=index, rc_corner=corner, failure='no_wire_delay_shift'))
    for key, members in group.items():
        for (_, first), (index, second) in zip(members, members[1:]):
            if (first['t_trip_ps'] >= second['t_trip_ps'] or first['t_trip_fall_ps'] <= second['t_trip_fall_ps']):
                failures.append(dict(index=index, rc_corner=key[-1], failure='nonmonotonic_trip_order'))
    return failures


def require_coverage(indices, count):
    if (len(indices) != count or any(not is_strict_int(index) for index in indices)
            or set(indices) != set(range(count))):
        raise EvidenceError('Incomplete or duplicate shard coverage')


def capture_control(expected, evidence_checks, semantic_checks):
    verdict = run_two_stage(evidence_checks, semantic_checks)
    return dict(caught=verdict.status == expected, status=verdict.status, diagnostics=list(verdict.diagnostics))


def require_fault(condition, reason):
    if condition:
        raise SemanticError(reason)


def run_controls(work, kit, source, decks, evidence):
    """Plant faults after the nominal extraction, retaining the same native bench."""
    work.mkdir()
    extracted = decks['high']
    corner = evidence['extraction']['high']
    claim = {key: corner[key] for key in ('layout_sha256', 'spice_sha256')}
    layout_sha = evidence['layout_sha256']
    schema = parse_schematic(source.read_text(), kit)
    stripped = capture_control(2, [partial(pex.audit_extraction, source, schema, 'high', layout_sha, claim, kit)], [])
    # Even an updated SPICE hash cannot make a schematic into a wire RC deck.
    rehashed = capture_control(2, [partial(pex.audit_extraction, source, schema, 'high', layout_sha,
                                         {**claim, 'spice_sha256': pex.digest(source)}, kit)], [])
    stripped['caught'] = stripped['caught'] and rehashed['caught']
    stripped['diagnostics'] += rehashed['diagnostics']

    point = pex.Point('ss', 125, benches.COMPARATOR_INPUTS_V['comparator_mid'], benches.SUPPLY_V, 10)
    reference = pex.simulate(work/'reference', kit, source, point)
    normal = pex.simulate(work/'nominal-extracted', kit, extracted, point)
    text = extracted.read_text()

    swapped = work/'swapped.spice'
    original = '.subckt ' + ' '.join((pex.MASTER, *pex.PINS))
    swapped.write_text(text.replace(original, original.replace('VRAMP VIN', 'VIN VRAMP'), 1))
    wrong_polarity = pex.simulate(work/'swapped-inputs', kit, swapped, point)

    loaded = work/'loaded.spice'
    loaded.write_text(text.replace(f'.ends {pex.MASTER}', f'CFAULT CMP VSS 500f\n.ends {pex.MASTER}', 1))
    heavy_load = pex.simulate(work/'excessive-capacitance', kit, loaded, point)
    delta = pex.compare(reference, heavy_load)
    normal_delta = pex.compare(reference, normal)
    incremental_delay = (None if delta['delta_delay_ps'] is None or normal_delta['delta_delay_ps'] is None
                         else delta['delta_delay_ps'] - normal_delta['delta_delay_ps'])

    open_bias = pex.simulate(work/'disconnected-ibias', kit, extracted, replace(point, ibias_ua=0))
    controls = dict(
        stripped_parasitics=stripped,
        swapped_inputs=capture_control(1, [], [
            partial(require_fault, wrong_polarity.get('failure') == 'reversed_trip_polarity',
                    'Native ngspice observed reversed trip polarity')]),
        excessive_capacitance=capture_control(1, [], [
            partial(require_fault, incremental_delay is not None and incremental_delay > DELAY_BUDGET_PS,
                    'Injected CMP capacitance added more delay than the input-offset budget allows')]),
        disconnected_ibias=capture_control(1, [], [
            partial(require_fault, open_bias.get('failure') == 'missing_or_nonmonotonic_trip',
                    'Native ngspice observed a missing or nonmonotonic trip')]),
        missing_shard=capture_control(2, [partial(merge, [result_stub(True, (benches.SUPPLY_V,), 0, 2)])], []),
    )
    controls['excessive_capacitance'].update(delta, added_delay_ps=incremental_delay)
    return controls


def supplies_for(smoke, values):
    if smoke:
        if values is not None:
            raise EvidenceError('The smoke campaign uses the frozen 1.00 V supply')
        return (pex.SUPPLIES[-1],)
    supplies = pex.SUPPLIES if values is None else tuple(values)
    if (len(supplies) != 3 or len(set(supplies)) != 3
            or any(not value.is_finite() or not Decimal('0.90') <= value <= Decimal('1.05') for value in supplies)):
        raise EvidenceError('The full campaign requires three distinct supplies from 0.90 to 1.05 V')
    return tuple(sorted(supplies))


def check_controls(controls):
    object_fields(controls, CONTROL_STATUS.keys())
    for name, status in CONTROL_STATUS.items():
        fields = {'caught', 'status', 'diagnostics'}
        if name == 'excessive_capacitance':
            fields |= {'delta_delay_ps', 'delta_offset_mV', 'added_delay_ps'}
        control = controls[name]
        object_fields(control, fields)
        if control['caught'] is not True or not is_strict_int(control['status']) or control['status'] != status:
            raise SemanticError(f'Planted comparator fault escaped its expected check ({name})')


def finish(receipt, points, indices, corners):
    def evidence_checks():
        validate_extraction(receipt['native'], corners)
        validate_rows(receipt['measurements'], points, indices, corners)

    def semantics():
        failures = qualify_rows(receipt['measurements'], points, corners)
        receipt['failures'] = failures
        check_controls(receipt['controls'])
        if failures:
            raise SemanticError(f'{len(failures)} comparator checks failed (first: {failures[0]})')

    receipt.update(asdict(run_two_stage([evidence_checks], [semantics])))
    receipt['diagnostics'] = list(receipt['diagnostics'])
    return receipt


def result_stub(smoke, supplies, index, count):
    return dict(schema_version=SCHEMA, mode='smoke' if smoke else 'full',
                supplies_v=list(map(str, supplies)), shard_index=index, shard_count=count)


def run(work, kit, smoke, supplies, index, count):
    points = pex.campaign(smoke, supplies)
    indices = partition(points, index, count)
    corners = rc_corners(smoke)
    receipt = result_stub(smoke, supplies, index, count)
    try:
        receipt['ngspice_version'] = pex.ngspice_version(work)
        source, decks, evidence = pex.extract(work, kit, corners)
        libraries = kit/pex.package.LIBRARIES
        evidence['model_sha256'] = {name: pex.digest(libraries/name) for name in sorted(CORE_LIBRARIES)}
        receipt.update(native=evidence, measurements=[])
        for position in indices:
            point = points[position]
            folder = work/'simulation'/f'{position:05d}'
            schematic = pex.simulate(folder/'schematic', kit, source, point)
            extracted = {}
            for corner, deck in decks.items():
                measured = pex.simulate(folder/corner, kit, deck, point)
                extracted[corner] = dict(metrics=measured, delta=pex.compare(schematic, measured))
            receipt['measurements'].append(dict(index=position, point=point.record(),
                                                schematic=schematic, pex=extracted))
        receipt['controls'] = run_controls(work/'controls', kit, source, decks, evidence)
        return finish(receipt, points, indices, corners)
    except SemanticError as error:
        return {**receipt, 'status': 1, 'code': 'semantic_failure', 'diagnostics': [str(error)]}
    except (EvidenceError, AssertionError, ImportError, KeyError, OSError, RuntimeError, TypeError, ValueError,
            subprocess.SubprocessError) as error:
        return {**receipt, 'status': 2, 'code': 'invalid_evidence', 'diagnostics': [str(error)]}


def merge(shards):
    """Require every configured shard exactly once before checking cross-shard ordering."""
    if not shards or any(not isinstance(shard, dict) for shard in shards):
        raise EvidenceError('No comparator shard receipts supplied')
    first = shards[0]
    mode = first['mode']
    if mode not in ('smoke', 'full'):
        raise EvidenceError('Invalid comparator campaign mode')
    smoke = mode == 'smoke'
    raw_supplies = tuple(map(Decimal, first['supplies_v']))
    supplies = supplies_for(smoke, None if smoke else raw_supplies)
    points = pex.campaign(smoke, supplies)
    count = first['shard_count']
    partition(points, 0, count)
    require_coverage([shard['shard_index'] for shard in shards], count)
    corners = rc_corners(smoke)
    rows = []
    controls = first['controls']
    for shard in sorted(shards, key=lambda row: row['shard_index']):
        index = shard['shard_index']
        expected = result_stub(smoke, supplies, index, count)
        if (any(shard[key] != value or type(shard[key]) is not type(value) for key, value in expected.items())
                or shard['ngspice_version'] != pex.NGSPICE or shard['native'] != first['native']
                or shard['controls'] != controls or not is_strict_int(shard['status'])
                or shard['status'] not in (0, 1)):
            raise EvidenceError('Shard inputs, controls or status differ from the campaign')
        validate_rows(shard['measurements'], points, partition(points, index, count), corners)
        rows.extend(shard['measurements'])
    combined = result_stub(smoke, supplies, 0, 1)
    combined.update(ngspice_version=pex.NGSPICE, native=first['native'], controls=controls,
                    measurements=sorted(rows, key=lambda row: row['index']))
    return finish(combined, points, range(len(points)), corners)


def read_receipt(path):
    with path.open('rb') as stream:
        raw = stream.read(MAX_RECEIPT_BYTES + 1)
    load_json_bounded(raw, max_bytes=MAX_RECEIPT_BYTES)

    def as_float(token):
        value = float(token)
        if not math.isfinite(value):
            raise EvidenceError('Receipt number exceeds the finite measurement range')
        return value

    return json.loads(raw, parse_float=as_float)


def supply_arg(text):
    try:
        return Decimal(text)
    except InvalidOperation as error:
        raise argparse.ArgumentTypeError('expected a decimal supply voltage') from error


def main(argv=None):
    require_python()
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--smoke', action='store_true')
    mode.add_argument('--full', action='store_true')
    mode.add_argument('--merge', type=Path, nargs='+', metavar='RECEIPT')
    parser.add_argument('--kit', type=Path, default=ROOT/'build/pdk')
    parser.add_argument('--out', type=Path, help='Fresh work directory (default: a new directory under build)')
    parser.add_argument('--supplies', type=supply_arg, nargs=3, metavar='V')
    parser.add_argument('--shard-index', type=int, default=0)
    parser.add_argument('--shard-count', type=int, default=1)
    args = parser.parse_args(argv)
    try:
        if args.merge:
            if args.supplies is not None or args.shard_index != 0 or args.shard_count != 1:
                raise EvidenceError('Merge reads supply and shard settings from the receipts')
        else:
            supplies = supplies_for(args.smoke, args.supplies)
            partition(pex.campaign(args.smoke, supplies), args.shard_index, args.shard_count)
        if args.out is None:
            build = ROOT/'build'
            build.mkdir(exist_ok=True)
            work = Path(tempfile.mkdtemp(prefix='comparator-pex-', dir=build))
        else:
            work = args.out.resolve()
            work.mkdir(parents=True, exist_ok=True)
            if any(work.iterdir()):
                raise EvidenceError('--out must be a fresh work directory')
    except (EvidenceError, OSError, InvalidOperation) as error:
        parser.error(str(error))

    try:
        if args.merge:
            receipt = merge([read_receipt(path) for path in args.merge])
        else:
            receipt = run(work, args.kit.resolve(), args.smoke, supplies, args.shard_index, args.shard_count)
    except (EvidenceError, OSError, KeyError, TypeError, ValueError, InvalidOperation) as error:
        receipt = dict(schema_version=SCHEMA, status=2, code='invalid_evidence', diagnostics=[str(error)])
    candidate = work/'result.tmp'
    write_json(candidate, receipt)
    result = work/'result.json'
    candidate.replace(result)
    print(f'Comparator PEX {receipt["code"]}. Receipt in {result}')
    for diagnostic in receipt['diagnostics']:
        print(diagnostic)
    return receipt['status']


if __name__ == '__main__':
    raise SystemExit(main())
