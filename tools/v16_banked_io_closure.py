# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Run the banked IO verifiers and publish their digest-bound closure receipts."""

import argparse
from copy import deepcopy
from dataclasses import asdict, dataclass, replace
from itertools import product
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Lock
from types import SimpleNamespace
from unittest.mock import patch

from env.python_requirement import require_python
require_python()

from checks.common import ROOT, command
from checks.run_all import CHECKS, SCRIPTS
from checks.io import banked_verilog, verilog
from checks.io import v16_liberty_release_contract as contract
from checks.io import v16_release_bridge as bridge
from checks.io.liberty_v16_check import ABSOLUTE_PS
from checks.io.openroad import banked_active_ring, native
from checks.top import banked_ring_check
from generators.digital.techlef.generate import generate as generate_tech_lef
from generators.io import active, liberty_v16 as lib, segmented, views as legacy_io
from generators.klayout import release
from generators.top import banked_assemble
from generators.symbols import io as io_symbols
from tools import zpdk45_drc
from tools.shard_plan import atomic_file, canonical, output_lock, parse_json, sha256


ACTIVE = Path('libs.ref') / active.LIBRARY
TECH_LEF = Path('libs.tech/lef/zpdk45.tech.lef')
SYMBOLS = Path('libs.tech/xschem/zpdk45')
LOCK_FILE = ROOT / 'env/tools.lock.json'
LEGACY_MODEL = Path('libs.ref') / legacy_io.LIBRARY / 'verilog/IO_BIDIR.v'
BIDIR = 'IO_BIDIR_IO'
VIEWS = {'gds': 'gds', 'lef': 'lef', 'cdl': 'cdl', 'spice': 'spice', 'verilog': 'v', 'xschem': 'sym'}
VERILOG_VIEWS = tuple(view for view in VIEWS if view != 'xschem')
AUDITED_VIEWS = ['GDS', 'LEF', 'CDL', 'SPICE', 'Verilog']
STAGE_ROWS = {
    'die': 'Banked IO die',
    'placement': 'Banked IO placement',
    'verilog': 'Banked IO functional views',
    'liberty': 'Banked IO Liberty contract',
}
STAGES = tuple(STAGE_ROWS)[:-1]
EARLIER_RELEASE = '1.4'
COMPACT_PROBE = (60, 35)
# Native adapters and the OpenMP environment are scoped to one in-process run.
_RUN_LOCK = Lock()


def require(condition, diagnostic):
    if not condition:
        raise ValueError(diagnostic)


def safe_path(path):
    """Inspect both lexical paths before allowing filesystem resolution."""
    path = Path(path).absolute()
    normalized = Path(os.path.normpath(path))
    for candidate in (path, normalized):
        for component in (*reversed(candidate.parents), candidate):
            require(not component.is_symlink(), f"symlink path component {component.name!r}")
    resolved = path.resolve()
    require(resolved == normalized, 'path changed during resolution')
    return resolved


def input_file(path):
    path = safe_path(path)
    require(path.is_file(), f'expected a regular input file: {path.name}')
    return path


def ready_output(path):
    if path.exists():
        require(path.is_dir() and not any(path.iterdir()), '--out must be absent or an empty directory')
    return path


def read_object(path):
    return json_object(path.read_bytes(), path.name)


def json_object(payload, label):
    value = parse_json(payload)
    require(type(value) is dict, f'{label}: expected a JSON object')
    return value


def write_json(path, value):
    with atomic_file(path) as pending:
        pending.write(canonical(value) + b'\n')


def digest(path):
    return sha256(path.read_bytes())


def view_file(library, cell, view):
    directory = library.parents[1] / SYMBOLS if view == 'xschem' else library / view
    return directory / f'{cell}.{VIEWS[view]}'


def master_digests(library, views=VIEWS):
    return {cell: {view: digest(view_file(library, cell, view)) for view in views} for cell in lib.ROLES}


def file_digests(directory):
    require(not directory.is_symlink(), f'symlink in retained files: {directory.name}')
    observed = {}
    for path in sorted(directory.rglob('*')):
        relative = path.relative_to(directory).as_posix()
        require(not path.is_symlink(), f'symlink in retained files: {relative}')
        if path.is_file():
            observed[relative] = digest(path)
    return observed


def require_files(directory, expected, label):
    observed = file_digests(directory)
    changed = sorted(path for path in expected.keys() | observed.keys() if expected.get(path) != observed.get(path))
    require(not changed, f'{label}: file digest drift: {changed}')


def require_digests(stage, expected, observed):
    for cell, views in observed.items():
        for view, actual in views.items():
            require(actual == expected[cell][view], f'{stage} {cell} {view}: master digest drift')


def stage_selection(kit, version, pdk=None):
    """Install the IO views for one harness release selection."""
    require(version in (EARLIER_RELEASE, contract.RELEASE), f'unsupported closure release: {version}')
    legacy_io.install(kit)
    (kit / TECH_LEF).parent.mkdir(parents=True, exist_ok=True)
    technology = generate_tech_lef().encode('utf-8')
    if pdk is not None:
        supplied = input_file(pdk / TECH_LEF).read_bytes()
        require(supplied == technology, '--pdk technology LEF differs from the generated technology')
        technology = supplied
    (kit / TECH_LEF).write_bytes(technology)
    if version == EARLIER_RELEASE:
        return
    active.install(kit)
    segmented.emit(kit / 'libs.ref' / segmented.LIBRARY)
    # active.install emits the analog symbol. The physical specimen needs a terminal witness.
    filler = 'IO_FILL_1_IO'
    witness = io_symbols._symbol(active.SPECS[filler], filler, io_symbols.PINS)
    (kit / SYMBOLS / f'{filler}.sym').write_text(witness, encoding='utf-8')


def stage_kit(kit, pdk):
    stage_selection(kit, contract.RELEASE, pdk)
    return master_digests(kit / ACTIVE)


def native_command(argv, log, **kwargs):
    """Preserve native command output and report logs outside the checkout."""
    if Path(log).is_relative_to(ROOT):
        return command(argv, log, **kwargs)
    result = subprocess.run([str(arg) for arg in argv], capture_output=True, text=True,
                            env={**os.environ, 'QT_QPA_PLATFORM': 'offscreen'}, **kwargs)
    Path(log).write_text(result.stdout + '\n' + result.stderr)
    if result.returncode:
        raise RuntimeError(f'Native command failed; see {log}')
    return result


def die_stage(work, kit, expected):
    work.mkdir()
    result = banked_ring_check.run(work)
    controls = result['controls']
    required = {'missing_breaker', 'unshifted', 'crossed_pad_landing', 'short', 'spacing', 'open'}
    require(result['status'] == 'pass' and result['drc_violations'] == 0 and result['lvs_match'] is True
            and controls.keys() == required and all(controls.values()), 'die: native die check failed')
    reference = read_object(work / 'chip/placement.json')
    reference_masters = {cell: views for cell, views in reference['masters'].items() if cell in lib.ROLES}
    require(reference_masters.keys() == lib.ROLES.keys() - {BIDIR}, 'die: unexpected reference die masters')
    require_digests('die reference', expected, reference_masters)
    require_digests('die reference library', expected, master_digests(work / 'kit' / ACTIVE))

    description = read_object(work / 'chip.json')
    pad, = (pad for pad in description['pads'] if pad['instance'] == 's2')
    pad.update(instance='bidir', cell=BIDIR, port='BIDIR_PAD')
    # This additional pad is a physical witness. Its local signal pins are deliberately open.
    for pin in ('A', 'OE', 'Y'):
        description['open_pins'][f'bidir.{pin}'] = 'Unconnected signal on the bidirectional placement witness.'
    source, output = work / 'five-master.json', work / 'five-master'
    write_json(source, description)
    banked_assemble.assemble(source, output, kit)
    deck, rules = zpdk45_drc.deck(work)
    drc = banked_ring_check.run_drc(output / 'top.gds', work / 'five-master.lyrdb', deck, rules)
    require(not drc, f'die: five-master die DRC found {drc}')
    manifest = read_object(output / 'placement.json')
    bridge.check_ring_integration_receipts({'die': manifest}, expected)
    require(manifest['sha256'] == {view: digest(output / f'top.{view}') for view in ('gds', 'cdl')},
            'die: assembled top digest differs from the placement manifest')
    metrics = dict(drc_violations=result['drc_violations'], lvs_match=result['lvs_match'],
                   five_master_drc_violations=sum(drc.values()), controls=len(controls))
    return manifest, metrics, file_digests(work)


def openroad_stage(work, kit, expected):
    work.mkdir()
    ring = banked_active_ring.Ring(work, kit)
    # OpenROAD loads the aggregate LEF. Bind it as well as each individual
    # LEF and the GDS files used by the pin audit and the streamed ring.
    combined = kit / ACTIVE / 'lef' / ring.active_lef.name
    combined_sha = digest(combined)
    passive = kit / 'libs.ref' / segmented.LIBRARY
    passive_files = file_digests(passive)

    def check_inputs(when):
        label = f'placement {when}'
        observed = master_digests(ring.active, ('gds', 'lef'))
        require_digests(label, expected, observed)
        require(digest(ring.active_lef) == combined_sha, f'{label}: combined active LEF digest drift')
        require_files(ring.passive, passive_files, f'{label} passive library')
        return observed

    before = check_inputs('before')
    result = banked_active_ring.run(ring)
    require_digests('placement after', before, check_inputs('after'))
    required = {'shifted_active_rail', 'swapped_breaker', 'active_pad_in_core_bank', 'overlapping_shifter'}
    controls = result['controls']
    drc = result['drc']
    tech = zpdk45_drc.generate.load_tech(ROOT / 'tech')
    counts, warnings = zpdk45_drc.report_counts(work / 'positive/ring.lyrdb', tech)
    violations = sum(count for rule, count in counts.items() if rule not in warnings)
    warning_count = sum(counts[rule] for rule in warnings)
    require(result['status'] == 'pass' and result['counts']['rail_seams'] == 44
            and drc == dict(non_density=violations, density=warning_count, by_rule=dict(counts))
            and violations == 0 and controls.keys() == required
            and all(controls.values()), 'placement: native OpenROAD ring check failed')
    result['active_digests'] = before
    result['combined_lef_sha256'] = combined_sha
    metrics = dict(rail_seams=result['counts']['rail_seams'], drc_violations=violations,
                   density_warnings=drc['density'], controls=len(controls))
    return result, metrics, file_digests(work)


def verilog_stage(work, kit, expected):
    work.mkdir()
    install_models = banked_verilog.install_models
    canonical_model = kit / ACTIVE / 'verilog' / f'{active.LIBRARY}.v'
    source_sha = digest(canonical_model)
    before = {}
    bench_sha = sha256(banked_verilog.BENCH.encode('utf-8'))

    def check_inputs(library, source, when):
        observed = master_digests(library, VERILOG_VIEWS)
        require_digests(f'verilog {when}', expected, observed)
        require(digest(source) == digest(library / 'verilog' / canonical_model.name) == source_sha,
                f'verilog {when}: combined Verilog digest drift')
        require(digest(work / 'benches.v') == bench_sha, f'verilog {when}: Verilog bench digest drift')
        return observed

    def observed_install(directory):
        library, source = install_models(directory)
        before.update(check_inputs(library, source, 'before'))
        return library, source

    # Observe the native installer at its return, before any audit or simulation.
    with patch.object(banked_verilog, 'install_models', observed_install):
        result = banked_verilog.run(work)
    require(bool(before), 'verilog: no pre-verification master digests')
    require_digests('verilog after', before, check_inputs(work / ACTIVE, work / 'models.v', 'after'))
    counts, controls = result['counts'], result['negative_controls']
    required = {'inverted_io_up', 'missing_tristate', 'swapped_cdl_order', 'wrong_lef_direction'}
    require(result['status'] == 'pass' and counts['cells'] == 5 and counts['controls'] == 4
            and result['views'] == AUDITED_VIEWS and controls.keys() == required
            and all(row['status'] == 'caught' for row in controls.values())
            and all(counts[f'{bench}_cycles'] == banked_verilog.CYCLES for bench in banked_verilog.SIGNALS),
            'verilog: native Verilog or cross-view audit failed')
    result.update(active_digests=before, combined_verilog_sha256=source_sha)
    metrics = {key: counts[key] for key in ('cells', 'controls', 'standalone_cycles', 'chained_cycles',
                                           'floating_cycles', 'high_z_cycles', 'unknown_drive_cycles')}
    return result, dict(metrics, views=len(result['views'])), file_digests(work)


def require_native_inputs(work, rings):
    """Rehash the retained inputs against the pins captured by the native stages."""
    openroad = work / 'placement' / ACTIVE
    require_digests('placement publication rehash', rings['placement']['active_digests'],
                    master_digests(openroad, ('gds', 'lef')))
    require(digest(openroad / 'lef' / f'{active.LIBRARY}.lef') == rings['placement']['combined_lef_sha256'],
            'placement: combined active LEF digest drift at publication')

    verilog_work = work / 'verilog'
    library = verilog_work / ACTIVE
    require_digests('verilog publication rehash', rings['verilog']['active_digests'],
                    master_digests(library, VERILOG_VIEWS))
    for source in (verilog_work / 'models.v', library / 'verilog' / f'{active.LIBRARY}.v'):
        require(digest(source) == rings['verilog']['combined_verilog_sha256'],
                f'verilog: combined Verilog digest drift at publication: {source.relative_to(verilog_work)}')


def verilog_readback(kit, work):
    work.mkdir()
    models = {cell: view_file(kit / ACTIVE, cell, 'verilog').read_bytes() for cell in lib.ROLES}
    source, bench = work / 'models.v', work / 'benches.v'
    source.write_bytes(b'\n'.join(models.values()))
    bench.write_text(banked_verilog.BENCH, encoding='utf-8')
    standalone = verilog.simulate(work, bench, 'standalone', source, 'standalone',
                                  banked_verilog.SIGNALS['standalone'], permit_two_drivers=True)
    floating = verilog.simulate(work, bench, 'floating', source, 'floating', banked_verilog.SIGNALS['floating'])
    observed = {cell: {} for cell in models}

    def add(cell, inputs, outputs):
        prior = observed[cell].setdefault(tuple(inputs.items()), outputs)
        require(prior == outputs, f'{cell}: inconsistent simulation readback')

    for a, outside, oe, up, down, rx, tx, pad, y in standalone:
        add('IO_UP', {'A': a}, {'Y': up})
        add('IO_DOWN', {'A': a}, {'Y': down})
        add('IO_IN_IO', {'PAD': outside}, {'Y': rx})
        add('IO_OUT_IO', {'A': a}, {'PAD': tx})
        add(BIDIR, dict(A=a, OE=oe, external='z' if oe == '1' else outside), dict(PAD=pad, Y=y))
    for a, oe, pad, y in floating:
        if oe == '0' and a in ('0', '1'):
            add(BIDIR, dict(A=a, OE=oe, external='z'), dict(PAD=pad, Y=y))
    return {cell: dict(sha256=sha256(models[cell]),
                       vectors=[dict(inputs=dict(inputs), outputs=outputs) for inputs, outputs in rows.items()])
            for cell, rows in observed.items()}


def compact_timing(index, metric, slew, load):
    """Analytic project values for the synthetic compact grid, in ps."""
    return 100 + 10 * index + 4 * lib.METRICS.index(metric) + 2 * slew + load


def compact_characterization(work, expected, lock):
    cfg = lib.Conditions()
    provenance = dict(
        frozen_sha=cfg.frozen_sha, thkox_sha256=lib.THKOX_SHA256, rc_corner=cfg.rc_corner,
        core_corner=cfg.core_corner, ngspice_version='synthetic_compact_grid', tool_lock_sha256=lock,
        decks={cell: dict(layout_sha256=expected[cell]['gds']) for cell in lib.ROLES},
    )
    aux = dict(capacitance_ff=2, rise_energy_fj=4, fall_energy_fj=5, peak_thin_voltage_v=1)

    def compact_sweep(_context, _work, grid, shard_index, shard_count):
        return [(*point, aux | {metric: compact_timing(point[0], metric, *point[1:]) for metric in lib.METRICS})
                for point in lib.points(grid)[shard_index::shard_count]]

    # Keep characterize's validation, emitter and publication, and supply its
    # analytic timing inputs without invoking the PEX or ngspice producers.
    with (patch.object(lib, 'prepare', lambda *_args, **_kw: SimpleNamespace(provenance=provenance)),
          patch.object(lib, 'sweep', compact_sweep)):
        path = lib.characterize(cfg, work, grid=lib.SMOKE_GRID)
    record = read_object(work / 'characterization.json')
    record['liberty_mode'] = 'synthetic_compact_grid'
    write_json(work / 'characterization.json', record)
    return path.read_bytes(), record


def compact_observations(bidir):
    slew, load = lib.SMOKE_GRID
    outside = ((slew[0] // 2, load[0]), (slew[-1] * 2, load[-1]),
               (slew[0], load[0] // 2), (slew[-1], load[-1] * 2))
    extracted = dict(grid=[], held_out=[])
    refused = []
    for index, (cell, source, target, kind, _, _) in enumerate(lib.ARCS):
        for metric in lib.METRICS:
            key = ['tt', cell, source, target, kind, metric]
            extracted['grid'].extend([*key, x, y, compact_timing(index, metric, x, y)]
                                     for x, y in product(slew, load))
            extracted['held_out'].append([*key, *COMPACT_PROBE, compact_timing(index, metric, *COMPACT_PROBE)])
            refused.extend([*key, *point, True] for point in outside)
    sta = dict(extracted, outside=refused, bidir={'tt': {BIDIR: bidir}})
    return {'extracted': extracted, 'sta': sta}


@dataclass(frozen=True)
class PexInputs:
    liberty: bytes
    characterization: dict
    run_id: str
    probes: list
    reports: dict


def pex_inputs(liberty, characterization, extracted, sta):
    """Read trusted receipt descriptors and the separately produced report bytes."""
    characterization_bytes = input_file(characterization).read_bytes()
    record = json_object(characterization_bytes, 'characterization')
    provenance = record.get('provenance')
    require(type(provenance) is dict, 'characterization provenance: expected an object')
    require(record.get('liberty_mode', 'real_pex') == 'real_pex'
            and provenance.get('ngspice_version') == lib.NGSPICE_VERSION
            and provenance.get('thkox_sha256') == lib.THKOX_SHA256,
            'real PEX mode requires the pinned ngspice characterization')
    decks = provenance.get('decks')
    require(type(decks) is dict, 'characterization decks: expected an object')
    require(decks.keys() == lib.ROLES.keys(), 'real PEX mode requires all active extraction decks')
    merged = 'shard_pex_sha256' in record
    for cell, deck in decks.items():
        require(type(deck) is dict, f'{cell} extraction deck: expected an object')
        contract._digest(deck.get('layout_sha256'), f'{cell} layout digest')
        if merged:
            require('pex_sha256' not in deck, f'{cell} extraction deck: mixed single-run and shard hashes')
        else:
            contract._digest(deck.get('pex_sha256'), f'{cell} PEX digest')
    if merged:
        shards = record['shard_pex_sha256']
        require(type(shards) is list and len(shards) >= 2, 'expected at least two PEX shard inventories')
        for index, shard in enumerate(shards):
            require(type(shard) is dict and shard.keys() == lib.ROLES.keys(),
                    f'PEX shard {index}: expected all active extraction decks')
            for cell, pin in shard.items():
                contract._digest(pin, f'PEX shard {index} {cell} digest')

    reports = {}
    for kind, path in (('extracted', extracted), ('sta', sta)):
        path = input_file(path)
        fields = {'report', 'sha256', 'exit_code'}
        if kind == 'extracted':
            fields.update(('run_id', 'held_out', 'characterization_sha256'))
        descriptor = contract._fields(read_object(path), f'{kind} descriptor', fields)
        if kind == 'extracted':
            run_id = contract._name(descriptor['run_id'], 'recipient run')
            probes = descriptor['held_out']
            char_pin = contract._digest(descriptor['characterization_sha256'], 'characterization recipient anchor')
            require(sha256(characterization_bytes) == char_pin,
                    'characterization does not match extraction recipient anchor')
        report_name = descriptor['report']
        require(type(report_name) is str and bool(report_name), f'{kind}: expected a report path')
        payload = input_file(path.parent / report_name).read_bytes()
        report = json_object(payload, kind)
        pin = contract._digest(descriptor['sha256'], f'{kind} recipient anchor')
        require(sha256(payload) == pin, f'{kind}: report does not match recipient anchor')
        require(type(descriptor['exit_code']) is int and descriptor['exit_code'] == 0,
                f'{kind}: nonzero tool exit code')
        reports[kind] = contract.IoLibertyReportReceipt(payload, pin, report['tool_lock_sha256'], 0)
    return PexInputs(input_file(liberty).read_bytes(), record, run_id, probes, reports)


def receipt(anchors, kind, data):
    payload = bridge.report_payload(anchors, kind, data)
    return contract.IoLibertyReportReceipt(payload, sha256(payload), anchors.tool_lock_sha256, 0)


def composite_plan(record, views, rings, kit, pex):
    require(rings.keys() == set(STAGES), 'liberty: incomplete ring receipt inventory')
    exact = dict(absolute=0, relative=0)
    # Whole-ps emitter rounding allows half a ps on the real grid. The
    # absolute-only interior bound is no larger than the off-grid bound.
    grid = dict(absolute=0.5, relative=0) if pex else exact
    interpolation = dict(absolute=ABSOLUTE_PS, relative=0) if pex else exact
    return bridge.build_composite_plan(
        record, views, ring_receipts=rings, held_out=pex.probes if pex else [COMPACT_PROBE],
        earlier_release=EARLIER_RELEASE, new_rows=list(STAGE_ROWS.values()),
        legacy_views=[[str(path), digest(kit / path)] for path in (TECH_LEF, LEGACY_MODEL)],
        additional_views=[str(view_file(ACTIVE, cell, 'spice')) for cell in lib.ROLES],
        threshold_bound_v=0, sta_bound_ps=grid, grid_bound_ps=grid, interpolation_bound_ps=interpolation,
    )


def status_row(directory, stage):
    write_json(directory / f'{stage}.json', {'rows': [STAGE_ROWS[stage]]})


def selection_views(kit):
    return [[path, pin] for path, pin in sorted(file_digests(kit).items())]


def status_rows(status):
    rows = []
    stage_order = {stage: index for index, stage in enumerate(STAGE_ROWS)}
    for path in sorted(status.glob('*.json'), key=lambda path: (stage_order.get(path.stem, len(stage_order)), path.name)):
        observed = read_object(path)['rows']
        require(type(observed) is list, f'{path.name}: expected a status row array')
        rows.extend(observed)
    return rows


def observe_selection(kit, status):
    return dict(views=selection_views(kit), rows=status_rows(status))


def release_stage(work, kit, expected, rings, readback, pex):
    work.mkdir()
    lock = digest(LOCK_FILE)
    views = bridge.collect_active_views(kit, scratch=work, tech_lef=kit / TECH_LEF, verilog_readback=readback)
    require_digests('liberty readback', expected, {cell: views.digests[cell] for cell in lib.ROLES})
    liberty, record = (pex.liberty, pex.characterization) if pex else compact_characterization(
        work / 'compact-grid', expected, lock)
    plan = composite_plan(record, views, rings, kit, pex)
    lib_path, = plan['liberty_files'].values()
    installed_lib = kit / lib_path
    installed_lib.parent.mkdir(parents=True)
    installed_lib.write_bytes(liberty)
    earlier_kit, earlier_status = work / 'earlier-kit', work / 'earlier-status'
    stage_selection(earlier_kit, EARLIER_RELEASE)
    earlier_status.mkdir()
    selected = release.version(EARLIER_RELEASE)
    legacy_rows = [title for name, title in CHECKS.items() if release.includes(SCRIPTS[name], selected)]
    write_json(earlier_status / 'registered.json', {'rows': legacy_rows})
    current_status = work.parent / 'status'
    status_row(current_status, 'liberty')
    installed = {contract.RELEASE: selection_views(kit), EARLIER_RELEASE: selection_views(earlier_kit)}
    selection = {contract.RELEASE: observe_selection(kit, current_status),
                 EARLIER_RELEASE: observe_selection(earlier_kit, earlier_status)}
    run_id = pex.run_id if pex else 'banked-io-compact-grid'
    anchors = contract.IoLibertyReleaseAnchors(run_id, lock, canonical(plan), canonical(installed), {})
    observations = dict(release_selection=selection)
    if not pex:
        observations.update(compact_observations(readback[BIDIR]['vectors']))
    external = {kind: receipt(anchors, kind, data) for kind, data in observations.items()}
    if pex:
        external.update(pex.reports)
    bundle = bridge.build_bundle(anchors, record, views, liberty, external)
    anchors = replace(anchors, report_sha256={kind: report.sha256 for kind, report in bundle.reports.items()})
    bundle = replace(bundle, anchors=anchors)
    verdict = contract.verify(bundle)
    require(verdict.status == 0, f'liberty: contract status {verdict.status}: {verdict.diagnostic}')
    require_digests('canonical kit final rehash', expected, master_digests(kit / ACTIVE))
    write_json(work / 'plan.json', plan)
    write_json(work / 'installed.json', installed)
    write_json(work / 'release-selection.json', selection)
    return bundle, verdict, lib_path


def refused(probe, diagnostic):
    try:
        probe()
    except ValueError as error:
        if diagnostic not in str(error):
            raise
        return str(error)
    raise ValueError(f'negative control escaped: {diagnostic}')


def ring_controls(rings, expected):
    def one(stage, field, cell, view, diagnostic):
        changed = deepcopy(rings)
        master = changed[stage][field][cell]
        original = master[view]
        master[view] = ('1' if original[0] == '0' else '0') + original[1:]
        return refused(lambda: bridge.check_ring_integration_receipts(changed, expected), diagnostic)

    failed = deepcopy(rings)
    failed['verilog']['status'] = 'fail'
    incomplete = deepcopy(rings)
    del incomplete['die']['masters'][BIDIR]
    return {
        'die_bidir_gds': one('die', 'masters', BIDIR, 'gds', f'die {BIDIR} gds: view digest mismatch'),
        'placement_output_lef': one('placement', 'active_digests', 'IO_OUT_IO', 'lef',
                                    'placement IO_OUT_IO lef: view digest mismatch'),
        'verilog_view_and_status': {
            'verilog': one('verilog', 'active_digests', 'IO_UP', 'verilog',
                           'verilog IO_UP verilog: view digest mismatch'),
            'status': refused(lambda: bridge.check_ring_integration_receipts(failed, expected),
                              'verilog: ring receipt did not pass'),
        },
        'die_four_masters': refused(lambda: bridge.check_ring_integration_receipts(incomplete, expected),
                                    f'die {BIDIR} master digests: expected an object'),
    }


def composite_controls(bundle):
    altered = json_object(bundle.reports['liberty'].payload, 'Liberty report')['data']
    corner, = altered.values()
    corner['cells'][BIDIR]['pins']['PAD']['thresholds']['input_rise'][1] = 1.0
    report = receipt(bundle.anchors, 'liberty', altered)
    anchors = replace(bundle.anchors, report_sha256=bundle.anchors.report_sha256 | {'liberty': report.sha256})
    broken = replace(bundle, anchors=anchors, reports=bundle.reports | {'liberty': report})
    result = contract.verify(broken)
    require(result.status == 1 and f'{BIDIR} PAD: input_rise threshold differs' in result.diagnostic,
            f'Liberty threshold control returned status {result.status}: {result.diagnostic}')
    threshold = asdict(result)

    plan = json_object(bundle.anchors.plan, 'plan')
    plan['cells'][BIDIR]['components'].remove('IO_DOWN')
    broken = replace(bundle, anchors=replace(bundle.anchors, plan=canonical(plan)))
    result = contract.verify(broken)
    require(result.status == 2 and result.diagnostic == f'{BIDIR}: incorrect composite shifter roles',
            f'Liberty component control returned status {result.status}: {result.diagnostic}')
    return dict(composite_threshold=threshold, composite_components=asdict(result))


def path_controls(work, out, kit, expected):
    work.mkdir()
    target = work / 'actual-parent'
    target.mkdir()
    link = work / 'linked-parent'
    link.symlink_to(target.name, target_is_directory=True)
    symlink = refused(lambda: validate_output(link / 'out'), "symlink path component 'linked-parent'")
    link.unlink()
    install_ring = banked_active_ring.Ring

    def altered_ring(directory, pdk):
        ring = install_ring(directory, pdk)
        master = view_file(ring.active, BIDIR, 'gds')
        with master.open('ab') as stream:
            stream.write(b'\0')
        return ring

    with patch.object(banked_active_ring, 'Ring', altered_ring):
        drift = refused(lambda: openroad_stage(work / 'drift', kit, expected),
                        f'placement before {BIDIR} gds: master digest drift')
    partial = subprocess.run(
        [sys.executable, '-m', 'tools.v16_banked_io_closure', '--out', str(out), '--liberty', 'partial.lib'],
        cwd=ROOT, capture_output=True, text=True, timeout=30,
    )
    reason = ''.join(partial.stderr.splitlines()[-1:])
    require(partial.returncode == 2 and 'real PEX mode requires all four Liberty input flags' in reason,
            'partial Liberty flags were not rejected at CLI validation')
    return dict(symlink=symlink, drift=drift, partial_liberty=dict(exit_code=partial.returncode, diagnostic=reason))


def validate_output(out):
    return ready_output(safe_path(out))


def run(out, *, pdk=None, pex=None, run_controls=False):
    """Run all native stages and publish one complete output directory on pass."""
    require(__debug__, 'run with Python assertions enabled for the native verifiers')
    out = validate_output(out)
    if pdk is not None:
        pdk = safe_path(pdk)
        input_file(pdk / TECH_LEF)
    out.parent.mkdir(parents=True, exist_ok=True)
    with (_RUN_LOCK, patch.dict(os.environ),
          patch.object(banked_verilog, 'command', native_command),
          patch.object(banked_active_ring, 'command', native_command),
          patch.object(native, 'command', native_command),
          patch.object(verilog, 'command', native_command),
          TemporaryDirectory(prefix=f'.{out.name}-', dir=out.parent) as directory):
        for key in ('OMP_THREAD_LIMIT', 'OMP_NUM_THREADS'):
            os.environ.pop(key, None)
        work = Path(directory)
        kit = work / 'kit'
        expected = stage_kit(kit, pdk)
        staged_files = file_digests(kit)
        status = work / 'status'
        status.mkdir()
        rings, metrics = {}, {}
        # Native logs may include absolute paths, so keep their publication digests in memory.
        retained = {}
        stages = (die_stage, openroad_stage, verilog_stage)
        for stage, verify in zip(STAGES, stages, strict=True):
            rings[stage], metrics[stage], retained[stage] = verify(work / stage, kit, expected)
            status_row(status, stage)
        readback = verilog_readback(kit, work / 'verilog-readback')
        retained['verilog-readback'] = file_digests(work / 'verilog-readback')
        rings['verilog']['verilog_readback'] = readback
        bundle, verdict, liberty_file = release_stage(work / 'liberty', kit, expected, rings, readback, pex)
        retained['liberty'] = file_digests(work / 'liberty')
        retained['status'] = file_digests(status)
        summary = dict(status='pass', liberty_mode='real_pex' if pex else 'synthetic_compact_grid',
                       canonical_digests=expected, canonical_kit_sha256=sha256(canonical(staged_files)),
                       tool_lock_sha256=bundle.anchors.tool_lock_sha256, stages=metrics)
        metrics['liberty'] = dict(verify_status=verdict.status, diagnostic=verdict.diagnostic)
        if run_controls:
            summary['negative_controls'] = (
                ring_controls(rings, expected) | composite_controls(bundle)
                | {'cli_and_master_paths': path_controls(work / 'controls', work / 'partial-out', kit, expected)}
            )
        installed = dict(parse_json(bundle.anchors.installed)[contract.RELEASE])
        retained['kit'] = staged_files | {liberty_file: installed[liberty_file]}
        retained['liberty/earlier-kit'] = dict(parse_json(bundle.anchors.installed)[EARLIER_RELEASE])
        for stage, result in rings.items():
            write_json(work / f'{stage}-receipt.json', result)
        write_json(work / 'liberty-verdict.json', asdict(verdict))
        write_json(work / 'closure-summary.json', summary)
        with output_lock(out.parent):
            validate_output(out)
            for stage, files in retained.items():
                require_files(work / stage, files, f'{stage} publication rehash')
            require_native_inputs(work, rings)
            selection = json_object(bundle.reports['release_selection'].payload, 'release selection report')['data']
            require(status_rows(status) == selection[contract.RELEASE]['rows'],
                    'liberty publication rehash: 1.6 status rows differ from certified selection')
            require(read_object(work / 'liberty/release-selection.json') == selection,
                    'liberty publication rehash: release selection differs from certified selection')
            work.rename(out)
    return summary


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, prog='python -m tools.v16_banked_io_closure')
    parser.add_argument('--out', type=Path, required=True, help='absent or empty destination directory')
    parser.add_argument('--pdk', type=Path, help='optional kit supplying the canonical technology LEF')
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--synthetic-compact-grid', action='store_true', help='use analytic timing inputs (default)')
    mode.add_argument('--liberty', type=Path, help='real PEX Liberty from the pinned characterizer')
    parser.add_argument('--characterization', type=Path, help='real PEX characterization.json')
    parser.add_argument('--extracted', type=Path,
                        help='trusted extraction descriptor JSON: report, sha256, exit_code, run_id, held_out, '
                             'characterization_sha256')
    parser.add_argument('--sta', type=Path, help='trusted STA descriptor JSON: report, sha256, exit_code')
    parser.add_argument('--run-controls', action='store_true', help='exercise six closure-level fault groups')
    args = parser.parse_args(argv)
    paths = (args.liberty, args.characterization, args.extracted, args.sta)
    if any(paths) and not all(paths):
        parser.error('real PEX mode requires all four Liberty input flags')
    try:
        out = validate_output(args.out)
        pdk = safe_path(args.pdk) if args.pdk is not None else None
        if pdk is not None:
            input_file(pdk / TECH_LEF)
        pex = pex_inputs(*paths) if args.liberty is not None else None
    except (OSError, ValueError, KeyError, TypeError) as error:
        print(f'Banked IO closure input refused: {error}', file=sys.stderr)
        return 2
    try:
        run(out, pdk=pdk, pex=pex, run_controls=args.run_controls)
    except (OSError, ValueError, KeyError, TypeError, AssertionError, RuntimeError,
            subprocess.SubprocessError, zpdk45_drc.CLIError) as error:
        print(f'Banked IO closure failed: {error}', file=sys.stderr)
        return 1
    timing_mode = 'real (extracted/STA)' if pex is not None else 'synthetic (analytic)'
    print(f'Banked IO closure passed with {timing_mode} timing. Receipts in {out}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
