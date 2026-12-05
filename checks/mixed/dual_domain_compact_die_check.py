# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Verify the compact comparator die, PEX handoff and native fault controls."""

import argparse
from collections import Counter
from hashlib import sha256
import importlib
import json
import math
from pathlib import Path
import re
from shutil import copyfile
import subprocess
import sys
from tempfile import mkdtemp

from checks.common import ROOT, write_json
from checks.contract_core import EvidenceError
from checks.mixed import comparator_compact_pex_check as compact_pex
from checks.mixed import dual_domain_die_lvs as native
from checks.pex import netlist_oracle
from examples.analog import comparator_pex as pex
from examples.analog.sim import netlist
from examples.mixed.converter import dual_domain_compact_die as compact_die
from examples.mixed.converter import dual_domain_die as die
from examples.mixed.converter import io_slew_cells
from generators.klayout.manifest import validate_manifest
from generators.klayout.netlist_ref import subcircuits
from tools import zpdk45_drc

DEVICE_COUNTS = native.DEVICE_COUNTS | {name: io_slew_cells.inventory(name) for name in io_slew_cells.NAMES}
DEVICE_COUNT = sum(
    count * sum(DEVICE_COUNTS.get(cell, {}).values())
    for cell, count in (native.MACRO_COUNTS | native.SHIFTER_COUNTS | native.PAD_COUNTS).items()
)
DIE_UM = [720, 600]
PEX_MODULE = 'examples.mixed.converter.dual_domain_pex'


def verify_comparator_digest(output, record):
    gds, cdl = (output/compact_die.HANDOFF_ARGS[flag]
                for flag in ('--comparator-gds', '--comparator-spice'))
    identity = dict(gds=compact_die.digest(gds), cdl=compact_die.digest(cdl))
    if identity != record['masters']['COMPARATOR']:
        raise AssertionError('COMPARATOR master digest mismatch between die and handoff')
    return identity


def verify_handoff(output, record):
    identity = verify_comparator_digest(output, record)
    args = compact_die.HANDOFF_ARGS
    placement = 'die/placement.json'
    if json.loads((output/placement).read_text()) != record:
        raise AssertionError('Placement file differs from the verified die record')
    files = (f'die/{die.GDS}', f'die/{die.CDL}', placement, compact_die.COMPACT_GDS,
             args['--comparator-gds'], args['--comparator-spice'])
    expected = dict(schema_version=1, cwd='..', argv=compact_die.HANDOFF_ARGV,
                    sha256={name: compact_die.digest(output/name) for name in files})
    if json.loads((output/'handoff/handoff.json').read_text()) != expected:
        raise AssertionError('Handoff arguments or pinned files differ from the die and comparator')
    if record['sha256'] != dict(gds=expected['sha256'][f'die/{die.GDS}'],
                                cdl=expected['sha256'][f'die/{die.CDL}']):
        raise AssertionError('Die files differ from the placement receipt')
    if expected['sha256'][compact_die.COMPACT_GDS] != identity['gds']:
        raise AssertionError('Named compact comparator differs from the handoff GDS')
    return identity


def verify_ports(path):
    definitions, _ = subcircuits(path.read_text())
    top, ports, _ = definitions[die.TOP.lower()]
    if top != die.TOP or tuple(ports) != die.PORT_ORDER:
        raise AssertionError(f'Unexpected positional port header in {path.name}')


def flat_shapes(layout, cell):
    """Inventory each exact rectangle and text anchor in a flat master."""
    if not cell.is_leaf():
        raise AssertionError('Expected a flat comparator master')
    shapes = Counter()
    for index in layout.layer_indexes():
        layer = layout.get_info(index)
        for shape in cell.shapes(index).each():
            if not (shape.is_box() or shape.is_text()):
                raise AssertionError('Unexpected shape in the flat comparator master')
            value = shape.box if shape.is_box() else shape.text
            shapes[layer.layer, layer.datatype, str(value)] += 1
    return shapes


def verify_layout_master(output):
    source, master = native.read_layout(output/compact_die.HANDOFF_ARGS['--comparator-gds'])
    layout, _ = native.read_layout(output/'die'/die.GDS)
    child = layout.cell(pex.MASTER)
    if (master.name != pex.MASTER or child is None or layout.dbu != source.dbu
            or flat_shapes(source, master) != flat_shapes(layout, child)):
        raise AssertionError('The die does not contain the exact handoff comparator layout')


def verify_die(work, output, record, reference):
    die_dir = output/'die'
    gds, cdl = die_dir/die.GDS, die_dir/die.CDL
    native.inventory(die_dir, record)
    if record['die_um'] != DIE_UM:
        raise AssertionError(f"Unexpected die dimensions {record['die_um']}")
    for source in (cdl, reference):
        verify_ports(source)
    verify_layout_master(output)
    drc = native.run_drc(work, 'die-drc', gds, *zpdk45_drc.deck(work))
    if drc['non_density']:
        raise AssertionError(f"Non-density DRC violations: {drc['violations_by_rule']}")

    evidence = dict(drc=drc)
    for key, source in (('self_lvs', cdl), ('reference_lvs', reference)):
        lvs, database = native.run_lvs(work, key, gds, source)
        if lvs['devices'] != DEVICE_COUNT:
            raise AssertionError(f"{key}: expected {DEVICE_COUNT} devices, saw {lvs['devices']}")
        evidence[key] = lvs
        rail_access = native.rail_continuity(database, record)
        if key == 'self_lvs':
            evidence['devices_by_instance'] = native.device_inventory(database, record, DEVICE_COUNTS)
            evidence['rail_access_points'] = rail_access
        evidence['comparator_pins'] = verify_landings(database, record)
    if evidence['self_lvs']['devices_by_class'] != evidence['reference_lvs']['devices_by_class']:
        raise AssertionError('The LVS runs extracted different device inventories')
    return evidence


def verify_landings(database, record):
    import klayout.db as db

    comparator, = [entry for entry in record['placements'] if entry['instance'] == 'comparator']
    clusters = native.port_clusters(database)
    if clusters.keys() != record['anchors'].keys():
        raise AssertionError('Mixed LVS labels must match the declared top routing anchors')
    expected = dict(VDD='VDDC', VSS='VSSC', CMP='cmp', **{pin: net for net, pin in die.ANALOG.items()})
    if set(comparator['pins']) != set(expected):
        raise AssertionError('Comparator must expose exactly six pin landings')
    for pin, net in expected.items():
        (metal, x, y), = comparator['pins'][pin]
        anchor = database.probe_net(database.layer_by_name(metal), db.Point(x, y))
        if metal != 'metal1' or anchor is None or anchor.cluster_id != clusters[net]:
            raise AssertionError(f'Comparator {pin} fails to land on {net}')
    return expected


def verify_extractions(work, pdk, output, placements):
    gds, cdl = (output/compact_die.HANDOFF_ARGS[flag]
                for flag in ('--comparator-gds', '--comparator-spice'))
    if cdl.read_text() != netlist.render(netlist.load('comparator'), pdk):
        raise AssertionError('Handoff CDL differs from the comparator design')
    rows = {}
    for corner in pex.RC_CORNERS:
        _, rows[corner] = compact_pex.extract(work, pdk, cdl, gds, placements, corner)
    low, typ, high = (row['wire_C_sum_F'] for row in rows.values())
    if not 0 < low < typ < high <= compact_pex.TOTAL_LIMIT_F:
        raise AssertionError(f'Invalid compact capacitance order or bound: {low}, {typ}, {high} F')
    return rows


def verify_pex_handoff(work, pdk, output, record, typ):
    """Run the full-die extractor with the exact emitted handoff paths."""
    identity = verify_handoff(output, record)
    if (typ['layout_sha256'] != identity['gds']
            or typ['spice_sha256'] != compact_die.digest(work/'typ.spice')):
        raise AssertionError('Typical extraction is stale or used another comparator')
    try:
        consumer = importlib.import_module(PEX_MODULE)
    except ModuleNotFoundError as error:
        if error.name != PEX_MODULE:
            raise
        raise RuntimeError(f'Required PEX consumer module is missing: {PEX_MODULE}') from error
    extract_die = getattr(consumer, 'extract_die', None)
    if not callable(extract_die):
        raise RuntimeError('PEX consumer is missing extract_die')
    live = work/'pex-handoff'
    live.mkdir()
    args = {flag[2:].replace('-', '_'): output/path for flag, path in compact_die.HANDOFF_ARGS.items()}
    result = extract_die(live, pdk, **args, selectors=('typ',))
    verify_consumer_extraction(live, record, identity, result)
    verify_handoff(output, record)
    return 'pass'


def verify_consumer_extraction(live, record, identity, result):
    """Follow the consumer's manifest and native request back to the compact master."""
    typ = result.get('typ') if isinstance(result, dict) else None
    manifest_hash = typ.get('manifest_sha256') if isinstance(typ, dict) else None
    if not isinstance(manifest_hash, str) or not re.fullmatch(r'[0-9a-fA-F]{64}', manifest_hash):
        raise ValueError('PEX consumer returned an invalid typical manifest digest')
    try:
        manifest_bytes = (live/'typ/pex_manifest.json').read_bytes()
        if sha256(manifest_bytes).hexdigest() != manifest_hash:
            raise ValueError('PEX consumer manifest digest mismatch')
        manifest = json.loads(manifest_bytes)
        spice = (live/'typ/die_pex.spice').read_bytes()
        spice_hash = sha256(spice).hexdigest()
        if (manifest['rc_corner'] != 'typ' or manifest.get('stack_corner') != 'typ' or manifest['top'] != die.TOP
                or manifest['gds_sha256'] != record['sha256']['gds']
                or manifest['cdl_sha256'] != record['sha256']['cdl']
                or manifest['die_pex_sha256'] != spice_hash or manifest['spice_sha256'] != spice_hash):
            raise ValueError('PEX consumer manifest has stale die, corner or SPICE evidence')

        # The manifest pins the whole die. The native request records the
        # placement receipt and exact leaf files used by that extraction.
        request = json.loads((live/'request.json').read_bytes())
        sources = request['sources']
        comparator_sources = sources['partitions']['comparator']
        if not isinstance(comparator_sources, list) or len(comparator_sources) != 2:
            raise ValueError('PEX consumer evidence has a malformed comparator partition')
        comparator_gds, comparator_cdl = map(Path, comparator_sources)
        if (request['receipt'] != record or request['selectors'] != ['typ']
                or sources['standard_comparator'] is not False
                or compact_die.digest(comparator_gds) != identity['gds']
                or compact_die.digest(comparator_cdl) != identity['cdl']):
            raise ValueError('PEX consumer request has stale compact comparator evidence')

        circuits, directives = subcircuits(spice.decode())
        _, top_pins, top_body = circuits[die.TOP.lower()]
        _, pins, comparator = circuits[pex.MASTER.lower()]
        calls = [row for row in top_body if row[0].lower().startswith('x') and row[-1].upper() == pex.MASTER]
        if (directives or tuple(top_pins) != die.PORT_ORDER or tuple(pins) != pex.PINS
                or len(calls) != 1 or len(calls[0]) != len(pins) + 2):
            raise ValueError('PEX consumer SPICE has an invalid die or comparator interface')
        comparator_spice = '\n'.join(' '.join(row) for row in comparator)
        capacitors = netlist_oracle.elements(comparator_spice, 'C') + netlist_oracle.elements(comparator_spice, 'c')
        cap = math.fsum(value for _, _, _, value in capacitors)
        if not 0 < cap <= compact_pex.TOTAL_LIMIT_F:
            raise ValueError(f'PEX consumer compact comparator capacitance is out of bounds: {cap} F')
        total = manifest['wire_C_sum_F']
        if isinstance(total, bool) or not math.isfinite(total) or total < cap:
            raise ValueError('PEX consumer manifest has an invalid die capacitance total')
    except (OSError, KeyError, TypeError, OverflowError) as error:
        raise ValueError(f'PEX consumer evidence is missing or malformed: {error}') from error


def legacy_substitution(work, output, record, pdk):
    legacy = work/'legacy-substitution'
    legacy.mkdir()
    routed, _, _, placements = pex.build_layout(legacy, pdk)
    mutated = legacy/'substituted'
    gds = mutated/compact_die.HANDOFF_ARGS['--comparator-gds']
    gds.parent.mkdir(parents=True)
    copyfile(routed, gds)
    cdl = Path(compact_die.HANDOFF_ARGS['--comparator-spice'])
    copyfile(output/cdl, mutated/cdl)
    try:
        verify_comparator_digest(mutated, record)
    except AssertionError as error:
        if 'COMPARATOR master digest mismatch' not in str(error):
            raise
    else:
        raise AssertionError('Legacy comparator substitution passed the digest check')
    _, measured = compact_pex.extract(legacy, pdk, mutated/cdl, gds, placements, 'typ')
    cap = measured['wire_C_sum_F']
    if cap <= compact_pex.TOTAL_LIMIT_F:
        raise AssertionError(f'Legacy comparator passed the compact capacitance bound: {cap} F')
    return dict(digest_mismatch=True, capacitance_bound_exceeded=True, **measured)


class SwappedInputAssembly(die.ConverterAssembly):
    """Allow the two crossed analog ties only in the deliberate fault layout."""

    def bind_nets(self, nets, opens):
        for pin in ('comparator.VIN', 'comparator.VRAMP'):
            self.domains.pop(pin)
        return super().bind_nets(nets, opens)


def swapped_inputs(work, library, reference):
    wires = die.connections()
    wires['vin'][-1], wires['vramp'][-1] = wires['vramp'][-1], wires['vin'][-1]
    spec = compact_die.description(work, library, wires=wires)
    altered = work/'swapped-inputs'
    SwappedInputAssembly(spec, work, library).write(altered)
    gds, cdl = altered/'top.gds', altered/'top.cdl'
    verify_ports(cdl)
    own, _ = native.run_lvs(work, 'swapped-self', gds, cdl)
    independent, _ = native.run_lvs(work, 'swapped-reference', gds, reference, match=False)
    if own['devices'] != DEVICE_COUNT or independent['devices'] != DEVICE_COUNT:
        raise AssertionError('Swapped routes changed the device inventory')
    return dict(self_lvs=own['verdict'], reference_lvs=independent['verdict'])


def run(work, pdk, receipt):
    from checks.run_all import unregistered

    library = compact_die.build_leaves(work, pdk)
    output = work/'converter'
    record = compact_die.assemble(work, library, output)
    reference = native.reference_cdl(work, library)
    receipt.update(cell=die.TOP, die_um=record['die_um'], port_order=die.PORT_ORDER,
                   comparator_sha256=verify_handoff(output, record))
    receipt.update(verify_die(work, output, record, reference))
    receipt['extraction'] = verify_extractions(work, pdk, output, work/'comparator_placements.json')
    receipt['pex_handoff_live'] = verify_pex_handoff(work, pdk, output, record, receipt['extraction']['typ'])
    receipt['unregistered_checks'] = unregistered()
    if Path(__file__).relative_to(ROOT).as_posix() in receipt['unregistered_checks']:
        raise AssertionError('The compact comparator check must stay callable by import')
    controls = receipt['controls'] = {}
    controls['legacy_substitution'] = legacy_substitution(work, output, record, pdk)
    controls['cross_rail_bridge'] = native.cross_rail_bridge(work, output/'die', record)
    controls['swapped_inputs'] = swapped_inputs(work, library, reference)
    controls['top_route_spacing'] = native.top_route_spacing(work, output/'die', record)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', required=True, type=Path, help='JSON receipt destination')
    parser.add_argument('--pdk', type=Path, default=die.DEFAULT_PDK)
    args = parser.parse_args(argv)
    build = ROOT/'build'
    build.mkdir(exist_ok=True)
    work = Path(mkdtemp(dir=build, prefix='dual-domain-compact-check-'))
    receipt = dict(schema_version=1, work=work.relative_to(ROOT).as_posix(),
                   klayout=validate_manifest()['tools']['klayout']['application']['version'])
    try:
        run(work, args.pdk.resolve(), receipt)
    except AssertionError as error:
        receipt.update(status='fail', error=str(error))
        status = 1
    except (EvidenceError, ImportError, KeyError, OSError, RuntimeError, ValueError,
            subprocess.SubprocessError) as error:
        receipt.update(status='could not run', error=str(error))
        status = 2
    else:
        receipt['status'] = 'pass'
        status = 0
    write_json(args.out, receipt)
    print(f"Compact comparator die {receipt['status']}. Native evidence in {receipt['work']}",
          file=sys.stderr)
    if status:
        print(receipt['error'], file=sys.stderr)
    return status
