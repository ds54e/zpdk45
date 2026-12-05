# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Capture or verify the frozen SRAM geometry, netlist and contract identities.

Exit codes are 0 for a match, 1 for a regression and 2 for refused inputs or
tool errors. Verification checks the published views, installed kit files
and recorded diagnostics against the frozen baseline.
"""
import sys

sys.dont_write_bytecode = True
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from env.python_requirement import require_python
require_python()

import argparse
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from functools import lru_cache
import grp
from hashlib import sha256
import json
import os
import re
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
from xml.etree.ElementTree import ParseError

ROOT = Path(__file__).resolve().parents[1]

from generators.digital.stdcells import generate as stdcells
from generators.digital.stdcells.rail import profile_rail_width
from generators.klayout import generate as klayout
from generators.klayout.manifest import check_version, executable, validate_manifest
from generators.pcells.tapvia import Inputs
from generators.sram import lef
from generators.sram.contract import CATALOG_CONTRACT_SHA256, member_names, resolve_member
from generators.sram.core import layout
from generators.sram.core.schematic import render
from tools import zpdk45_drc as drc
from tools._receipt_io import (
    RECEIPT, RECEIPT_LIMIT, canonical, pinned_directory, private_entry, private_group,
    read_file, receipt_bytes, receipt_directory, stage_output, trusted_parent,
    unchanged, write_private_file,
)
from tools.shard_plan import parse_json
from tools.v15_release_closure import open_directory, safe_path

BASE_COMMIT = '450dff9700adc40b09eb19d5900333be93129e25'
SCHEMA = 2
FROZEN_PROFILE = 'full_140nm'
MIRRORED_PROFILE = 'mirrored_70nm'
COUPON = 'mirrored_coupon'
DECK = Path('libs.tech/klayout/drc/zpdk45.drc')
RAIL_PROTRUSION = 'SRAM.M1_RAIL_PROTRUSION'
ARTIFACTS = ('core.gds', 'core.cdl', 'macro.lef')
FROZEN_FIELDS = (*ARTIFACTS, 'contract.sha256')
ARTIFACT_LIMIT = 16 * 1024 * 1024
DIGEST = re.compile(r'[0-9a-f]{64}')

# Each row binds the emitted artifacts, contract and sorted map of peripheral hashes.
FROZEN_MEMBERS = {
    'ZPDK45_SRAM_4X2': (
        '4649730efa7865b08b41fd7d279e94e50f05801001a75ebbee2be61fb246fc83',
        'f0230082c48d058289256be1b709721e845b9d56c08d18f235bf22deeb43da7b',
        '30ddcf665f954b4318a10425cc9694cd295f098b45ab4ac527c376cd0f7c848c',
        '1f8de942626d3e4b60bd39c14c20fc5e1b4beec0984757058383031e798521de',
        'b482b68507e03d462f26f6a62b038295e8057054a152e573291b0be1184499e6',
    ),
    'ZPDK45_SRAM_8X2': (
        '96ef729e069f0276b32c981d7600f294a31600cd1ce138792fd77656ff75e0cc',
        '8bb95f26498f6280611010558efdbc7f61c37c7ca8f32651108c989db0d82f4f',
        '5f51ee72b098041f8ebebd99f1a7e812f2bfd46401331a92ad9ca56f5b5f56c5',
        'ac3f2376bc060e7826e5ca0eaa4d351eb1ea9415b35925943d952f2095123fd5',
        '60621cdd418ebb126676bfbd5e1e512c4b8e846718dd2a0daec459d1d17e06b8',
    ),
    'ZPDK45_SRAM_8X4': (
        '30efda6db42adfa36b51a0b44a94d47c19da6f2627a1445a4687baecccebaff8',
        '0d3db597c6434ccc2e8000321289c2eb06d050403dc98167e7834c9aea7b020c',
        '9ad0bec1f5ea72267c3fdd089150eacd5132c09c851eb800b84f713ab056a1f5',
        'ed5a05d614f87aefab2c8d6e77c4591ba46cd540979a13e0c01133257f95551f',
        '3fd4d1c90ed4697dc66e53b0e5ac131adb9ac9a0715ee5f968a38d077db7318b',
    ),
}

FROZEN_PDK = {
    **{Path(f'libs.ref/zpdk45_sram/{suffix}/ZPDK45_SRAM_4X2.{suffix}'): checksum
       for suffix, checksum in zip(('gds', 'cdl', 'lef'), FROZEN_MEMBERS['ZPDK45_SRAM_4X2'][:3], strict=True)},
    Path('libs.ref/zpdk45_std/gds/INV_X1.gds'): '271b41be758cc8c738e4b98f089911a33a85d37c39353ff3d849ad867c1918ec',
    DECK: '4bfe6bc06e1f1df5437e69a39f24302b7720b314089ca2f207ab9b3c7bba33f3',
}

HARDENING = (
    'symlink', 'duplicate_key', 'boolean_integer', 'existing_output', 'shared_group', 'world_writable',
)


class Regression(Exception):
    """The measured records differ from the expected physical result."""


def digest(raw):
    return sha256(raw).hexdigest()


def write_receipt(stage, record):
    write_private_file(stage/RECEIPT, canonical({**record, 'receipt_sha256': digest(canonical(record))}))


def match_artifact(raw, recorded, frozen, path):
    actual = digest(raw)
    if actual != recorded or actual != frozen:
        raise ValueError(f'Artifact SHA-256 mismatch: {path}')
    return actual


def expected_pdk(tech):
    """Keep the frozen deck rules and bind the selected release's report title."""
    deck = klayout.render(tech)['drc/zpdk45.drc'].encode('utf-8')
    version = '.'.join(map(str, tech.get('kit_version', klayout.KIT_RELEASE)))
    title = f'\nreport("zpdk45 v{version} DRC", $report)\n'.encode()
    baseline_title = b'\nreport("zpdk45 v1.4 DRC", $report)\n'
    if deck.count(title) != 1 or digest(deck.replace(title, baseline_title, 1)) != FROZEN_PDK[DECK]:
        raise ValueError('Selected DRC deck differs from the frozen baseline beyond its report title')
    return {**FROZEN_PDK, DECK: digest(deck)}, deck


def pdk_artifacts(pdk, tech, *, recorded=None):
    """Check the selected installed files and keep the exact deck bytes for DRC."""
    pdk = safe_path(pdk)
    expected, expected_deck = expected_pdk(tech)
    hashes = {}
    with open_directory(pdk) as root:
        before = os.fstat(root)
        for path, frozen in expected.items():
            with ExitStack() as stack:
                parent = root
                for part in path.parent.parts:
                    parent = stack.enter_context(pinned_directory(parent, part))
                raw = read_file(parent, path.name, limit=ARTIFACT_LIMIT)
            name = path.as_posix()
            hashes[name] = match_artifact(raw, frozen if recorded is None else recorded[name], frozen, path)
            if path == DECK:
                if raw != expected_deck:
                    raise ValueError('Installed PDK deck differs from the selected technology')
                deck = raw
        if not unchanged(before, pdk.lstat()):
            raise ValueError('Installed PDK changed during read')
    return hashes, deck


def dimensions(rect):
    return rect.x1, rect.y1, rect.x2, rect.y2


def layers(inputs, name, purpose='drawing'):
    data = inputs.layers[name]
    return data['gds_layer'], data['purposes'][purpose]


def rail_boxes(cell, width):
    return ((0, 0, cell.width, width), (0, cell.height-width, cell.width, cell.height))


def drawn_metal1(cell, inputs):
    drawing = layers(inputs, 'metal1')
    return tuple(dimensions(r) for r in cell.rectangles if (r.layer, r.datatype) == drawing)


def assert_rails(cell, width, inputs):
    expected = rail_boxes(cell, width)
    metal = drawn_metal1(cell, inputs)
    rails = tuple(box for box in metal if (box[0], box[2]) == (0, cell.width))
    if rails:
        continuous = rails == expected
    else:
        # An abutted cell retains the separate rail rectangles on both sides of each seam.
        bottom, top = (sorted((x1, x2) for x1, y1, x2, y2 in metal if (y1, y2) == (lo, hi))
                       for _, lo, _, hi in expected)
        continuous = (bool(bottom) and bottom == top
                      and [start for start, _ in bottom] == [0, *(end for _, end in bottom[:-1])]
                      and bottom[-1][1] == cell.width)
    supply_pins = cell.pins[:2]
    if (not continuous or len(supply_pins) != 2 or any(
            pin.y1 != rail[1] or pin.y2 != rail[3] for pin, rail in zip(supply_pins, expected))):
        raise Regression(f'{cell.name}: wrong follow-pin rail geometry')


def abut_with_profile(cell, *, rail_profile=None, root=ROOT):
    """Append a tap cell with the same drawn follow-pin rails."""
    if rail_profile is not None:
        profile_rail_width(rail_profile, root=root)
    rails = tuple(sorted(box for box in drawn_metal1(cell, Inputs(root)) if (box[0], box[2]) == (0, cell.width)))
    matches = [profile for profile in (FROZEN_PROFILE, MIRRORED_PROFILE)
               if rails == rail_boxes(cell, profile_rail_width(profile, root=root))]
    if len(matches) != 1 or (rail_profile is not None and rail_profile != matches[0]):
        raise ValueError(f'{cell.name}: drawn rails do not match one requested or supported profile')
    tap = stdcells.build('TAPCELL_X1', root=root, rail_profile=matches[0])
    if cell.height != tap.height:
        raise ValueError(f'{cell.name}: row height does not match {tap.name}')
    x = cell.width

    def move(rect):
        return replace(rect, x1=rect.x1+x, x2=rect.x2+x)

    return replace(cell, width=x+tap.width,
                   rectangles=cell.rectangles+tuple(move(rect) for rect in tap.rectangles),
                   labels=cell.labels+tuple((layer, datatype, text, px+x, py)
                                            for layer, datatype, text, px, py in tap.labels),
                   pins=cell.pins+tuple(move(pin) for pin in tap.pins))


@contextmanager
def clean_standard_cache():
    layout.standard.cache_clear()
    layout.signal_pins.cache_clear()
    try:
        yield
    finally:
        layout.standard.cache_clear()
        layout.signal_pins.cache_clear()


def peripheral_hashes(core, *, rail=None):
    names = sorted({name for name, _, _ in core.instances})
    cells = {name: layout.standard(name) for name in names}
    if rail is not None:
        for cell in cells.values():
            assert_rails(cell, rail, core.tech)
    return {name: digest(cell.canonical_bytes()) for name, cell in cells.items()}


def make_private_directory(path):
    path.mkdir(mode=0o700)
    path.chmod(0o700)


def sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def build_members(work):
    if set(member_names()) != FROZEN_MEMBERS.keys() or CATALOG_CONTRACT_SHA256.keys() != FROZEN_MEMBERS.keys():
        raise Regression('SRAM catalog membership changed')
    width = profile_rail_width(FROZEN_PROFILE)
    records, cores = {}, {}
    with clean_standard_cache():
        for master in member_names():
            contract = resolve_member(master)
            if contract.sha256 != CATALOG_CONTRACT_SHA256[master]:
                raise Regression(f'{master}: contract changed')
            core = layout.Core(contract)
            directory = work/master
            make_private_directory(directory)
            gds = directory/'core.gds'
            core.write_gds(gds)
            gds.chmod(0o600)
            with gds.open('rb') as stream:
                raw_gds = stream.read()
                os.fsync(stream.fileno())
            cdl = render(contract).encode('utf-8')
            macro = lef.generate(gds, outline_layer=layout.OUTLINE_LAYER, contract=contract).encode('utf-8')
            write_private_file(directory/'core.cdl', cdl)
            write_private_file(directory/'macro.lef', macro)
            sync_directory(directory)
            records[master] = {
                'contract.sha256': contract.sha256,
                'peripherals': peripheral_hashes(core, rail=width),
                'core.gds': digest(raw_gds),
                'core.cdl': digest(cdl),
                'macro.lef': digest(macro),
            }
            cores[master] = core
    validate_members(records)
    return records, cores


def tap_groups(cells, tap, reach):
    """A same-row tap must be within reach of every point in its group."""
    row = []
    width = 0
    for cell in cells:
        if cell.height != tap.height or (cell.width + tap.width)**2 + tap.height**2 > reach**2:
            raise Regression(f'{cell.name}: coupon cell does not fit rule-derived tap reach')
        if (width + cell.width + tap.width)**2 + tap.height**2 > reach**2:
            row.append(tap)
            width = 0
        row.append(cell)
        width += cell.width
    return (*row, tap)


def make_coupon(target):
    import klayout.db as db

    inputs = Inputs()
    half = profile_rail_width(MIRRORED_PROFILE)
    cells = [stdcells.build(name, rail_profile=MIRRORED_PROFILE)
             for name in ('INV_X1', 'NAND2_X1', 'TAPCELL_X1')]
    for cell in cells:
        assert_rails(cell, half, inputs)
    row = tap_groups(cells[:-1], cells[-1], inputs.rule('PRJ.WELL.TAP.1'))
    gds = db.Layout()
    gds.dbu = float(inputs.dbu_nm / 1000)
    top = gds.create_cell(COUPON)
    metal_layer = gds.layer(*layers(inputs, 'metal1'))
    height = row[0].height
    masters = {}
    for cell in cells:
        child = gds.create_cell(cell.name)
        masters[cell.name] = child.cell_index()
        for rect in cell.rectangles:
            child.shapes(gds.layer(rect.layer, rect.datatype)).insert(db.Box(*dimensions(rect)))
    x = 0
    for cell in row:
        for xf in (db.Trans(db.Trans.R0, x, 0), db.Trans(db.Trans.M0, x, 2*height)):
            top.insert(db.CellInstArray(masters[cell.name], xf))
        x += cell.width
    full = profile_rail_width(FROZEN_PROFILE)
    band = db.Region(db.Box(0, height-half, x, height+half))
    metal = db.Region(top.begin_shapes_rec(metal_layer))
    if full != 2*half or not (band - metal).is_empty():
        raise Regression('Mirrored coupon has a discontinuous shared M1 rail')
    options = db.SaveLayoutOptions()
    options.gds2_write_timestamps = False
    gds.write(str(target), options)


def supply_landings(core):
    tech = core.tech
    size = int(tech.value('cut_size', 'via1'))
    h = int(size // (2*tech.grid) * tech.grid)
    for ident, (net, layer, (x, y)) in sorted(core.contacts.items()):
        if len(ident) != 2 or ident[1] not in ('VSS', 'VDD') or layer != 'metal1':
            continue
        cut = x-h, y-h, x-h+size, y-h+size
        yield net, list(cut), list(map(int, tech.landing('metal1', [('via1', cut)])))


def rail_drc(core):
    """Keep drawn top-cell landings and child-cell rails distinct in native DRC."""
    rule = 'sram_rail_errors = polygon_layer.raw\n'
    if core is not None:
        m1 = ', '.join(map(str, layers(core.tech, 'metal1')))
        via1 = ', '.join(map(str, layers(core.tech, 'via1')))
        rule += f"""
sram_m1 = source.layout.find_layer({m1})
sram_via1 = source.layout.find_layer({via1})
sram_top = source.cell_obj
sram_peripherals = {json.dumps(sorted({name for name, _, _ in core.instances}))}
sram_rails = {{ "VSS" => RBA::Region.new, "VDD" => RBA::Region.new }}
sram_top.each_inst do |inst|
  cell = inst.cell
  next unless sram_peripherals.include?(cell.name)
  bounds = cell.bbox
  cell.shapes(sram_m1).each do |shape|
    next unless shape.is_box?
    box = shape.box
    next unless box.left == bounds.left && box.right == bounds.right
    sram_rails["VSS"].insert(box.transformed(inst.trans)) if box.bottom == bounds.bottom
    sram_rails["VDD"].insert(box.transformed(inst.trans)) if box.top == bounds.top
  end
end
sram_landings = sram_top.shapes(sram_m1).each.select(&:is_box?).map {{ |s| s.box.to_s }}.to_h {{ |b| [b, true] }}
sram_cuts = sram_top.shapes(sram_via1).each.select(&:is_box?).map {{ |s| s.box.to_s }}.to_h {{ |b| [b, true] }}
sram_supplies = {json.dumps(list(supply_landings(core)))}
sram_supplies.each do |net, cut, landing|
  via = RBA::Box.new(*cut)
  box = RBA::Box.new(*landing)
  raise "Missing drawn SRAM supply landing" unless sram_cuts[via.to_s] && sram_landings[box.to_s]
  sram_rail_errors.data.insert(RBA::Region.new(box) - sram_rails.fetch(net))
end
"""
    return rule + f'sram_rail_errors.output("{RAIL_PROTRUSION}", "error: M1 supply landing beyond rail")\n'


def drc_tech(tech):
    rules = tech['rules.json']
    protrusion = dict(id=RAIL_PROTRUSION, kind='sram_rail_protrusion', applies_from='v0.5')
    return {**tech, 'rules.json': {**rules, 'rules': [*rules['rules'], protrusion]}}


def drc_result(path, work, deck, tech, application, *, core=None):
    name = path.parent.name if path.name == 'core.gds' else path.stem
    generated = work/f'{name}.drc'
    generated.write_bytes(deck + rail_drc(core).encode('utf-8'))
    report = work/f'{name}.lyrdb'
    try:
        drc.invoke([application, '-b', '-r', str(generated), '-rd', f'input={path}', '-rd', f'report={report}'])
        markers, warnings = drc.report_counts(report, tech)
        drc.report_complete(report, generated, tech)
    except ParseError as error:
        raise ValueError('Invalid native DRC report') from error
    errors = sum(n for rule, n in markers.items() if rule not in warnings)
    warning_count = sum(markers[rule] for rule in warnings)
    print(f'{name} DRC: {errors} violations, {warning_count} warnings', file=sys.stderr)
    return dict(markers=dict(markers), non_density_errors=errors,
                metal1_protrusions=markers[RAIL_PROTRUSION])


def fields(record, names, label):
    if not isinstance(record, dict) or record.keys() != set(names):
        raise ValueError(f'Invalid {label} fields')


def check_digest(value):
    if not isinstance(value, str) or not DIGEST.fullmatch(value):
        raise ValueError('Invalid SHA-256 field')


def integer(value, *, minimum=0):
    if type(value) is not int or value < minimum:
        raise ValueError('Expected an integer count')
    return value


def validate_members(members):
    fields(members, FROZEN_MEMBERS, 'SRAM members')
    if CATALOG_CONTRACT_SHA256.keys() != FROZEN_MEMBERS.keys():
        raise Regression('SRAM catalog membership changed')
    for master, member in members.items():
        fields(member, (*FROZEN_FIELDS, 'peripherals'), master)
        peripherals = member['peripherals']
        if not isinstance(peripherals, dict) or not peripherals:
            raise ValueError(f'{master}: invalid peripheral inventory')
        hashes = tuple(member[n] for n in FROZEN_FIELDS)
        for value in (*hashes, *peripherals.values()):
            check_digest(value)
        actual = (*hashes, digest(canonical(peripherals)))
        expected = FROZEN_MEMBERS[master]
        for name, found, frozen in zip((*FROZEN_FIELDS, 'peripherals'), actual, expected, strict=True):
            if found != frozen:
                raise Regression(f'{master}: {name} differs from the frozen baseline')
        if member['contract.sha256'] != CATALOG_CONTRACT_SHA256[master]:
            raise Regression(f'{master}: contract differs from the catalog')


def validate_drc(results, rules, *, control=False):
    expected = FROZEN_MEMBERS if control else (*FROZEN_MEMBERS, COUPON)
    fields(results, expected, 'DRC')
    for name, record in results.items():
        fields(record, ('markers', 'non_density_errors', 'metal1_protrusions'), 'DRC result')
        errors = integer(record['non_density_errors'])
        protrusions = integer(record['metal1_protrusions'])
        markers = record['markers']
        if not isinstance(markers, dict) or markers.keys() - rules.keys():
            raise ValueError('Unknown DRC markers')
        for count in markers.values():
            integer(count, minimum=1)
        if errors != sum(n for rule, n in markers.items() if rules[rule] != 'warning'):
            raise ValueError('DRC marker totals disagree')
        if protrusions != markers.get(RAIL_PROTRUSION, 0):
            raise ValueError('DRC rail protrusion totals disagree')
        if control and not (errors and protrusions):
            raise Regression(f'{name}: leaked half rails escaped M1 DRC')
        if not control and errors:
            raise Regression(f'{name}: DRC detected {errors} errors and {protrusions} rail protrusions')


def validate_controls(controls, rules):
    fields(controls, ('rail_leak', 'rail_coordinate', 'invalid_profiles', 'hardening'), 'negative controls')
    leak = controls['rail_leak']
    fields(leak, ('status', 'drc'), 'rail leak control')
    validate_drc(leak['drc'], rules, control=True)
    hardening = controls['hardening']
    fields(hardening, HARDENING, 'hardening control')
    statuses = ((leak['status'], 1), (controls['rail_coordinate'], 1), (controls['invalid_profiles'], 2))
    for value, expected in (*statuses, *((code, 2) for code in hardening.values())):
        if integer(value) != expected:
            raise Regression('Negative control was not detected')


def drc_rules(tech):
    return {rule['id']: klayout.rule_severity(rule) for rule in klayout.output_rules(tech)}


def validate_pdk_root(root):
    if (not isinstance(root, str) or not root or root == '.' or Path(root).is_absolute()
            or '\\' in root or '\x00' in root or '..' in Path(root).parts or root != os.path.normpath(root)):
        raise ValueError('Expected a normalized PDK root strictly inside the repository')


def validate_receipt(raw, tech, *, allow_partial):
    record = parse_json(raw)
    fields(record, ('schema', 'baseline', 'rail_profile', 'members', 'pdk', 'drc', 'controls',
                    'receipt_sha256'), 'receipt')
    if (integer(record['schema']) != SCHEMA or record['baseline'] != BASE_COMMIT
            or record['rail_profile'] != FROZEN_PROFILE):
        raise ValueError('Unsupported receipt schema, baseline or rail profile')
    if raw != canonical(record):
        raise ValueError('Receipt is not canonical JSON')
    check_digest(record['receipt_sha256'])
    validate_members(record['members'])
    pdk = record['pdk']
    fields(pdk, ('root', 'files'), 'installed PDK')
    validate_pdk_root(pdk['root'])
    fields(pdk['files'], (path.as_posix() for path in FROZEN_PDK), 'installed PDK files')
    for value in pdk['files'].values():
        check_digest(value)
    rules = drc_rules(drc_tech(tech))
    for key, validate in (('drc', validate_drc), ('controls', validate_controls)):
        if record[key] is not None:
            validate(record[key], rules)
        elif not allow_partial:
            raise ValueError(f'Missing {key} evidence; partial verification requires --allow-partial')
    checksum = record.pop('receipt_sha256')
    if checksum != digest(canonical(record)):
        raise Regression('Receipt SHA-256 mismatch')
    return record


def verify_member_files(directory, members):
    if set(os.listdir(directory)) != {RECEIPT, 'members'}:
        raise ValueError('Unexpected receipt directory contents')
    with pinned_directory(directory, 'members', private=True) as member_dir:
        if set(os.listdir(member_dir)) != FROZEN_MEMBERS.keys():
            raise ValueError('Unexpected published member inventory')
        for master, frozen in FROZEN_MEMBERS.items():
            with pinned_directory(member_dir, master, private=True) as member:
                if set(os.listdir(member)) != set(ARTIFACTS):
                    raise ValueError(f'{master}: unexpected published view inventory')
                for name, expected in zip(ARTIFACTS, frozen[:len(ARTIFACTS)], strict=True):
                    raw = read_file(member, name, limit=ARTIFACT_LIMIT, private=True)
                    match_artifact(raw, members[master][name], expected, Path('members')/master/name)


def verify(path, pdk=None, *, allow_partial=False):
    tech = klayout.load_tech()
    with receipt_directory(path) as directory:
        raw = read_file(directory, RECEIPT, limit=RECEIPT_LIMIT, private=True)
        record = validate_receipt(raw, tech, allow_partial=allow_partial)
        verify_member_files(directory, record['members'])
    installed = record['pdk']
    pdk_artifacts(ROOT/installed['root'] if pdk is None else pdk, tech, recorded=installed['files'])


def require_refusal(probe, error=ValueError):
    try:
        probe()
    except error:
        return 2
    raise Regression('Negative control was accepted')


def hardening_controls(work, record):
    out = work/'existing'

    def publish(path):
        with stage_output(path) as stage:
            write_receipt(stage, record)

    publish(out)
    original = receipt_bytes(out)
    refused = {'existing_output': require_refusal(lambda: publish(out), FileExistsError)}
    if receipt_bytes(out) != original:
        raise Regression('No-clobber control changed the existing receipt')
    alias = work/'alias'
    alias.symlink_to(out, target_is_directory=True)
    refused['symlink'] = require_refusal(lambda: verify(alias/'..'/out.name))

    malformed = work/'malformed'
    malformed.mkdir(mode=0o700)
    file = malformed/RECEIPT
    for name, raw in (
            ('duplicate_key', b'{"schema":1,"schema":1}\n'),
            ('boolean_integer', canonical({**parse_json(original), 'schema': True}))):
        file.write_bytes(raw)
        file.chmod(0o600)
        refused[name] = require_refusal(lambda: verify(malformed))

    insecure = work/'insecure'
    insecure.mkdir()
    insecure.chmod(0o777)
    refused['world_writable'] = require_refusal(lambda: publish(insecure/'receipt'))
    insecure.chmod(0o775)
    with patch.object(grp, 'getgrgid', return_value=SimpleNamespace(gr_mem=['other_member'])):
        refused['shared_group'] = require_refusal(lambda: publish(insecure/'receipt'))
    return refused


def check_mutation(path, core, *, name=None):
    """Require both the peripheral identity and the streamed layout to change."""
    master = core.contract.data['master']
    core.write_gds(path)
    expected_gds, *_, expected_peripherals = FROZEN_MEMBERS[master]
    actual = peripheral_hashes(core)
    if digest(path.read_bytes()) == expected_gds or digest(canonical(actual)) == expected_peripherals:
        raise Regression(f'{master}: standard cell mutation escaped hash invariance')
    if name is not None and actual[name] == digest(stdcells.build(name, rail_profile=FROZEN_PROFILE).canonical_bytes()):
        raise Regression(f'{name}: modified peripheral cell hash matched its full-rail hash')
    return 1


def run_negative_controls(work, record, deck, tech, application):
    rules = drc_rules(tech)
    bad_drc = {}
    mirrored = lru_cache(None)(lambda name: stdcells.build(name, rail_profile=MIRRORED_PROFILE))
    with patch.object(layout, 'standard', mirrored), clean_standard_cache():
        for master in member_names():
            path = work/f'{master}-leak.gds'
            core = layout.Core(resolve_member(master))
            leak_status = check_mutation(path, core)
            bad_drc[master] = drc_result(path, work, deck, tech, application, core=core)
    validate_drc(bad_drc, rules, control=True)

    def shift_rail(name):
        cell = stdcells.build(name, rail_profile=FROZEN_PROFILE)
        if name == 'INV_X1':
            rail, *other = cell.rectangles
            cell = replace(cell, rectangles=(replace(rail, y2=rail.y2+step), *other))
        return cell

    inputs = Inputs()
    # GRID.1 is 5 DBU (2.5 nm). Also exercise the 5 nm offset.
    for step in (int(inputs.grid), int(2*inputs.grid)):
        with patch.object(layout, 'standard', lru_cache(None)(shift_rail)), clean_standard_cache():
            core = layout.Core(resolve_member('ZPDK45_SRAM_4X2'))
            coordinate_status = check_mutation(work/f'shift-{step}.gds', core, name='INV_X1')
    for keywords in ({'rail_profile': 'half'}, {'rail_profile': 70},
                     {'rail': profile_rail_width(FROZEN_PROFILE), 'rail_profile': MIRRORED_PROFILE}):
        profile_status = require_refusal(lambda: stdcells.build('INV_X1', **keywords))
    return dict(rail_leak=dict(status=leak_status, drc=bad_drc), rail_coordinate=coordinate_status,
                invalid_profiles=profile_status, hardening=hardening_controls(work, record))


def capture(out, pdk, *, run_drc=False, run_controls=False):
    pdk = safe_path(pdk)
    pdk_rel = pdk.resolve().relative_to(ROOT.resolve()).as_posix()
    validate_pdk_root(pdk_rel)

    import klayout.db as db

    pin = validate_manifest()['tools']['klayout']['version']
    check_version(db.__version__, pin)
    tech = klayout.load_tech()
    native_tech = drc_tech(tech)
    rules = drc_rules(native_tech)
    with stage_output(out) as stage:
        installed, deck = pdk_artifacts(pdk, tech)
        record = dict(schema=SCHEMA, baseline=BASE_COMMIT, rail_profile=FROZEN_PROFILE,
                      pdk=dict(root=pdk_rel, files=installed), drc=None, controls=None)
        members = stage/'members'
        make_private_directory(members)
        record['members'], cores = build_members(members)
        sync_directory(members)
        # Resolve our private staging path for native subprocesses, which
        # cannot open this process's descriptor via /proc/self.
        if run_drc or run_controls:
            application = executable('klayout')
            version = drc.invoke([application, '-b', '-v']).stdout.strip()
            check_version(version, f'KLayout {pin}')
            with TemporaryDirectory(prefix='work-', dir=stage.resolve()) as directory:
                work = Path(directory)
                if run_drc:
                    coupon = work/f'{COUPON}.gds'
                    make_coupon(coupon)
                    results = {master: drc_result(members.resolve()/master/'core.gds', work, deck,
                                                  native_tech, application, core=core)
                               for master, core in cores.items()}
                    results[COUPON] = drc_result(coupon, work, deck, native_tech, application)
                    validate_drc(results, rules)
                    record['drc'] = results
                if run_controls:
                    record['controls'] = run_negative_controls(work, record, deck, native_tech, application)
                    validate_controls(record['controls'], rules)
        write_receipt(stage, record)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    actions = parser.add_subparsers(dest='action', required=True)
    live = actions.add_parser('capture', allow_abbrev=False)
    live.add_argument('--out', required=True, type=Path)
    live.add_argument('--pdk', required=True, type=Path)
    live.add_argument('--run-drc', action='store_true')
    live.add_argument('--run-controls', action='store_true')
    offline = actions.add_parser('verify', allow_abbrev=False)
    offline.add_argument('--receipt', required=True, type=Path)
    offline.add_argument('--pdk', type=Path, help='verify files from this kit instead of the recorded kit root')
    offline.add_argument('--allow-partial', action='store_true', help='allow missing DRC or negative-control evidence')
    args = parser.parse_args(argv)
    try:
        if args.action == 'capture':
            capture(args.out, args.pdk, run_drc=args.run_drc, run_controls=args.run_controls)
        else:
            verify(args.receipt, args.pdk, allow_partial=args.allow_partial)
    except Regression as error:
        print(f'SRAM invariance failure: {error}', file=sys.stderr)
        return 1
    except (drc.CLIError, ImportError, OSError, RuntimeError, ValueError) as error:
        print(f'SRAM invariance refused: {error}', file=sys.stderr)
        return 2
    return 0


if __name__ == '__main__':
    sys.exit(main())
