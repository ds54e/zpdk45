# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Qualify converter wire extraction, its SPICE load and its failure diagnostics."""
import argparse
from pathlib import Path
import re
import shutil
import subprocess
import sys
from tempfile import mkdtemp
import time
import traceback

from checks.common import ROOT, write_json
from examples.mixed.converter import dual_domain_pex as pex


PORT_KEYS = {'vddc', 'vssc', 'vddio', 'vssio', 'vin', 'vramp', 'ibias',
             'pad_clk', 'pad_rst_n', 'pad_start', 'pad_ramp_en', 'pad_done',
             *(f'pad_data{i}' for i in range(4))}
PROBE_KEYS = {'cmp', *(f'{domain}_{pin}' for domain in ('core', 'io')
                      for pin in ('clk', 'rst_n', 'start', 'ramp_en', 'done', *(f'data{i}' for i in range(4))))}


def expect_error(exception, diagnostic, operation):
    try:
        operation()
    except exception as exc:
        if diagnostic not in str(exc):
            raise pex.PhysicalError(f'Wrong control diagnostic: {exc}') from exc
        return dict(status=1 if isinstance(exc, pex.PhysicalError) else 2, diagnostic=str(exc))
    raise pex.PhysicalError(f'Control was accepted: {diagnostic}')


def cap_controls(measurement):
    flat, partition = (measurement[mode]['caps'] for mode in ('flat', 'partitioned'))
    coupling, = [words for words in partition if '0' not in words[1:3]]
    other = [words for words in partition if words != coupling]
    _, caps = pex.elements([coupling])
    number_fF = f'{caps[0].value / 1e-15:.17g}'
    pex.compare_caps(flat, [*other, [*coupling[:3], number_fF + 'fF']])
    duplicate = ['Cduplicate', *coupling[1:]]
    return {
        'dropped_parallel_cap': expect_error(
            pex.PhysicalError, 'parallel-wire capacitor pair', lambda: pex.compare_caps(flat, other)),
        'duplicate_boundary_cap': expect_error(
            pex.PhysicalError, 'Duplicate capacitor pair', lambda: pex.compare_caps(flat, [*partition, duplicate])),
        'cap_unit_mismatch': expect_error(
            pex.PhysicalError, 'units differ',
            lambda: pex.compare_caps(flat, [*other, [*coupling[:3], number_fF + 'pF']])),
    }


def provenance_controls(path, manifest, other_route, *, gds, cdl=None):
    stale = dict(manifest, gds_sha256='0'*64)

    def rejected(deck, receipt):
        return expect_error(ValueError, 'RC provenance mismatch', lambda: pex.verified_op(
            deck, receipt, manifest, gds=gds, cdl=cdl, tool=None, models=None, work=None))

    return {
        'stale_gds_sha256': rejected(path, stale),
        'wrong_route_rc': rejected(other_route, manifest),
    }


def terminals(words):
    kind = words[0][0].lower()
    if kind == 'x':
        end = next((i for i, word in enumerate(words) if '=' in word or word.lower() == 'params:'), len(words))
        return words[1:end-1]
    return words[1:{'m': 5, 'd': 3, 'r': 3, 'c': 3}.get(kind, 1)]


def manifest_contract(path, manifest_path, selector):
    manifest = pex.strict_json(manifest_path)
    if not isinstance(manifest, dict):
        raise ValueError('Expected a converter PEX manifest object')
    circuit = pex.reconcile_top(path.read_text())[pex.die.TOP.lower()]
    ports, probes = manifest['ports'], manifest['probes']
    digest = pex.digest(path)
    if (manifest['top'] != pex.die.TOP or not isinstance(ports, dict) or ports.keys() != PORT_KEYS
            or not isinstance(probes, dict) or probes.keys() != PROBE_KEYS
            or any(not isinstance(node, str) or not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', node)
                   for node in (*ports.values(), *probes.values()))
            or len({node.lower() for node in probes.values()}) != len(probes)
            or set(ports.values()) != set(circuit[1])
            or not set(probes.values()) <= {node for words in circuit[2] for node in terminals(words)}
            or manifest['die_pex_sha256'] != digest or manifest['spice_sha256'] != digest
            or manifest['rc_corner'] != selector or manifest['temperature_C'] != 25):
        raise ValueError('Invalid converter PEX manifest interface')
    return manifest


def partition_control(work):
    partitions = pex.strict_json(work/'request.json')['sources']['partitions']
    receipts = pex.strict_json(work/'typ/partitions.json')
    trial = work/'substituted-partition'
    (trial/'typ').mkdir(parents=True)
    for name in partitions:
        corner = 'min' if name == 'controller' else 'typ'
        filename = f'{name}.spice'
        shutil.copyfile(work/corner/filename, trial/'typ'/filename)
    unstitched = pex.definitions((work/'die'/pex.die.CDL).read_text())
    return expect_error(ValueError, 'typ/controller: native partition provenance mismatch',
                        lambda: pex.assemble_corner(trial, 'typ', partitions, receipts, unstitched))


def qualify(work, pdk, result):
    store = work.parent/'sections'
    result['coupon'] = pex.coupon(work/'coupon', pdk, store)
    controls = result['negative_controls'] = cap_controls(result['coupon'])
    controls['removed_top_via'] = expect_error(
        pex.PhysicalError, 'Open', lambda: pex.coupon(work/'open-coupon', pdk, store, broken=True))
    corners = result['corners'] = pex.extract_die(work, pdk, store=store)
    lo, typ, hi = (corners[key]['wire_C_sum_F'] for key in pex.CORNERS)
    if not lo < typ < hi:
        raise pex.PhysicalError('Expected C_min < C_typ < C_max')
    cross = result['ibias_controller_coupling_F'] = {}
    pair = ('ctrl_n636f756e745b305d', 'ibias')
    for selector in corners:
        folder = work/selector
        deck = folder/'die_pex.spice'
        manifest_contract(deck, folder/'pex_manifest.json', selector)
        top = pex.definitions(deck.read_text())[pex.die.TOP.lower()]
        _, caps = pex.elements(top[2])
        values = [cap.value for cap in caps if cap.pair == pair]
        if len(values) != 1:
            raise pex.PhysicalError('Expected one ibias-to-controller count[0] capacitor')
        cross[selector], = values
    lo, typ, hi = (cross[key] for key in pex.CORNERS)
    if not lo < typ < hi:
        raise pex.PhysicalError('Expected C_min < C_typ < C_max for ibias-to-controller count[0]')
    folder = work/'typ'
    manifest = pex.strict_json(folder/'pex_manifest.json')
    controls.update(provenance_controls(folder/'die_pex.spice', manifest, folder/'controller.spice',
                                        gds=work/'die'/pex.die.GDS, cdl=work/'die'/pex.die.CDL))
    controls['substituted_native_partition'] = partition_control(work)
    result['manifest_contract'] = 'pass'


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--pdk', type=Path, default=pex.die.DEFAULT_PDK)
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args(argv)
    parent = ROOT/'build/v17-pex'
    parent.mkdir(parents=True, exist_ok=True)
    work = Path(mkdtemp(dir=parent, prefix='run-'))
    result = dict(status='pass', run_directory=str(work.relative_to(ROOT)))
    start = time.monotonic()
    status = 0
    try:
        qualify(work, args.pdk.resolve(), result)
    except (pex.PhysicalError, OSError, ValueError, RuntimeError, AssertionError, KeyError,
            subprocess.SubprocessError) as exc:
        status = 1 if isinstance(exc, pex.PhysicalError) else 2
        result.update(status='fail' if status == 1 else 'could not run', error=str(exc))
        (work/'error.log').write_text(traceback.format_exc())
        print(exc, file=sys.stderr)
    result['wall_seconds'] = round(time.monotonic() - start, 3)
    write_json(args.out, result)
    print('Converter PEX ' + result['status'], flush=True)
    return status
