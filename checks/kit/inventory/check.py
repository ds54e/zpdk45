#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""List the built kit and check its release-owned files and public declarations."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from env.python_requirement import require_python
require_python()

import json
import gzip
from collections.abc import Mapping
from hashlib import sha256
import struct
import subprocess
import re
import shutil
import tempfile
import zlib

from checks.common import ROOT, main, write_json
from checks.pex import complete_record
from generators.digital.flow.kit_select import EULER_FIRST
from generators.klayout import release

MARKER = 'tech/kit.json'
BODY_MODES = 'thkox_body_modes'


def records(value):
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from records(child)
    elif isinstance(value, list):
        for child in value:
            yield from records(child)


def layout_layers(data):
    """Read GDS layer numbers from a framed library."""
    offset = 0
    framing = [(6, 0, 2), (28, 1, 2)]
    while offset < len(data):
        if len(data)-offset < 4:
            raise ValueError('Incomplete GDS record header')
        size, record, kind = struct.unpack_from('>HBB', data, offset)
        if size < 4 or size % 2 or offset + size > len(data):
            raise ValueError('Invalid GDS record length')
        # Report a forbidden layer even when this record is out of frame.
        if record == 13:
            if (size, kind) != (6, 2):
                raise ValueError('Invalid GDS layer record')
            yield struct.unpack_from('>H', data, offset+4)[0]
        if framing:
            if (size, record, kind) != framing.pop(0):
                raise ValueError('Expected GDS HEADER followed by BGNLIB')
        elif record in (0, 1):
            raise ValueError('Unexpected GDS HEADER or BGNLIB')
        elif record == 4:
            if (size, kind) != (4, 0) or any(data[offset + size:]):
                raise ValueError('Invalid GDS ENDLIB or trailing data')
            return
        offset += size
    raise ValueError('Missing GDS HEADER, BGNLIB or ENDLIB')


def declaration_errors(name, document, projection):
    """Validate the same inherited owners that the installer resolves."""
    owners = projection.ownership
    selected = projection.version
    physical = set()
    rows = []
    parent = None
    if name == 'tech/layers.json':
        for kind in ('layers', 'derived'):
            rows.extend((kind, row) for row in document[kind])
    elif name == 'tech/rules.json':
        rows.extend(('rules', row) for row in document['rules'])
    elif (name.startswith('tech/') and name in owners.files
          and (name in ('tech/hvt.json', 'tech/thkox.json') or 'rules' in document)):
        parent = release.checked_release(document.get('release'), name)
        if release.version(parent) != release.version(owners.files[name]):
            yield f'{name}: release {parent} differs from declared owner {owners.files[name]}'
            return
        rows.extend(('rules', row) for row in document['rules'])
    for kind, row in rows:
        physical.add(id(row))
        try:
            tag = owners.row_release(kind, row, parent)
            if not release.reached(tag, selected):
                label = row.get('id', row.get('name'))
                yield f'{name}: {label} ({tag})'
        except ValueError as exc:
            yield f'{name}: {exc}'

    if name.startswith('devices/'):
        if not owners.includes(name, selected, document):
            label = release.device_name(name, document) or (
                'layout declaration' if name == release.LAYOUT_OPTION else 'range declaration')
            yield f'{name}: {label} belongs to a later release'
    for row in records(document):
        for key in ('applies_from', 'release'):
            if key not in row:
                continue
            tag = row[key]
            if id(row) in physical:
                continue  # The physical declaration was checked above.
            if not release.reached(tag, selected):
                yield f"{name}: {row.get('id', row.get('name', key))} ({tag})"


def body_mode_errors(marker, projection):
    label = f'{MARKER}: {BODY_MODES}'
    if projection.oxide:
        if BODY_MODES not in marker:
            yield f'{label}: missing required field'
        else:
            expected = projection.body_modes
            if marker[BODY_MODES] != expected:
                yield f'{label}: expected {expected!r}, got {marker[BODY_MODES]!r}'
    elif BODY_MODES in marker:
        yield f'{label}: field must be absent'


def scan_contents(kit, selected, *, expected_projection=None, expected_digests=None):
    """Scan installed contents, comparing body modes when given their source projection."""
    projection = expected_projection or release.Projection(selected=selected)
    groups = projection.omitted
    tokens = set(projection.excluded_names)
    for group in groups:
        owner = group.get('technology')
        if owner and owner.endswith('.json'):
            policy = json.loads((ROOT/'tech'/owner).read_bytes())
            tokens.add(policy['marker'])
            tokens.update(row['id'] for row in policy['rules'])
        elif owner:
            tokens.add(owner)
        for name in group['files']:
            path = ROOT/name
            if name.startswith('devices/'):
                for source in (path.glob('*.json') if path.is_dir() else [path]):
                    device = release.read(source)
                    if release.device_name(source.relative_to(ROOT).as_posix(), device) is not None:
                        tokens.update(device[key] for key in ('name', 'spice_wrapper', 'spice_model') if key in device)
    # A standalone circuit may use an ideal inductor. The installed layer
    # and device names in code, tables and decks are identifiers.
    identifier = re.compile(r'(?<![a-z0-9])(?:'+'|'.join(map(re.escape, sorted(tokens)))+
                            r')(?![a-z0-9])', re.I) if tokens else None
    files, errors = [], []
    marker, non_mos = {}, set()
    for path in sorted(kit.rglob('*')):
        name = path.relative_to(kit).as_posix()
        if path.is_symlink():
            files.append(name)
            errors.append(f'{name}: invalid installed link')
            continue
        if not path.is_file():
            if not path.is_dir():
                files.append(name)
                errors.append(f'{name}: invalid installed file')
            continue
        files.append(name)
        if release.later_file(name, groups):
            errors.append(name)
        try:
            data = path.read_bytes()
            if expected_digests is not None and name in expected_digests:
                if sha256(data).hexdigest() != expected_digests[name]:
                    errors.append(f'{name}: installed SHA-256 differs from reference build')
            if path.suffix == '.pyc':
                continue
            if name == f'libs.tech/pex/{complete_record.RECORD.name}':
                if selected < (6, 0):
                    complete_record.load_frozen_record(data)
                else:
                    complete_record.load_record(path)
                continue
            suffix = path.suffix.lower()
            if suffix == '.gz':
                data = gzip.decompress(data)
                suffix = Path(path.stem).suffix.lower()
            if name == 'generators/pcells/hvt_rules.py':
                _, reader = release.mos_reader(projection.oxide)
                if data != reader.read_bytes():
                    errors.append(f'{name}: reader differs from kit version')
            if suffix in ('.gds', '.gds2', '.gdsii'):
                layers = set()
                try:
                    layers.update(layout_layers(data))
                finally:
                    for layer in sorted(layers & projection.excluded_gds.keys()):
                        errors.append(f'{name}: {projection.excluded_gds[layer]} (GDS layer {layer})')
                continue
            if suffix == '.json':
                document = json.loads(data)
                if path.suffix == '.gz':
                    # The large measurement archives need a syntax check, but
                    # only archives with declaration tokens need a semantic walk.
                    folded = data.lower()
                    markers = (b'"release"', b'"applies_from"', b'\\u')
                    if not any(key in folded for key in markers) and not any(
                            token.lower().encode() in folded for token in tokens):
                        continue
                if (name.startswith(('tech/', 'devices/')) and not isinstance(document, dict)):
                    raise ValueError('Expected a declaration object')
                if name == MARKER:
                    marker = document
                    if expected_projection is not None:
                        errors.extend(body_mode_errors(marker, projection))
                    if release.version(marker['version']) != selected:
                        errors.append(f'{name}: installed version differs from selected kit')
                    if ('extended_reader_from' in marker and marker['extended_reader_from']
                            != projection.ownership.files['tech/thkox.json']):
                        errors.append(f'{name}: wrong MOS reader boundary')
                errors.extend(declaration_errors(name.removesuffix('.gz'), document, projection))
                if name.startswith('devices/'):
                    device = release.device_name(name.removesuffix('.gz'), document)
                    if device is not None and not document.get('spice_model'):
                        non_mos.add(device)
                content = json.dumps(document, ensure_ascii=False) if identifier else ''
            else:
                content = data.decode('utf-8', errors='replace') if identifier else ''
            if identifier:
                if path.suffix == '.md':
                    content = re.sub(r'ideal [0-9.]+ GH inductor', '', content)
                for token in sorted(set(identifier.findall(content))):
                    errors.append(f'{name}: {token}')
        except (OSError, ValueError, KeyError, TypeError, EOFError, zlib.error) as exc:
            errors.append(f'{name}: {exc}')
    if 'non_mos_devices' in marker and marker['non_mos_devices'] != sorted(non_mos):
        errors.append(f'{MARKER}: non-MOS device list differs from installed declarations')
    return files, errors


class InventoryError(AssertionError):
    def __init__(self, faults):
        self.faults = faults
        super().__init__('Later or invalid item in kit: '+'\n'.join(faults))


def expected_files(selected):
    """Hash a fresh selected kit and check its inventory against the full build.

    A check of an older kit must also catch a shared output accidentally
    omitted by its installer. Materialize the full installation independently
    and subtract paths owned by a later declaration.
    """
    from generators.klayout import pdk

    projection = release.Projection(selected=selected)
    active = release.kit_version()
    releases = [active, selected,
                *(release.version(group['release']) for group in projection.ownership.groups)]
    # The 5.x cell library replaces the legacy one. The development kit has
    # a different timing publication from either sealed 5.x release.
    if selected < EULER_FIRST:
        full = max(value for value in releases if value < EULER_FIRST)
    elif selected < (6, 0):
        full = max(value for value in releases if EULER_FIRST <= value < (6, 0))
    else:
        full = max(releases)
    build = ROOT/'build'
    build.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=build) as folder:
        work = Path(folder)
        source = work / 'source'
        if full != active or selected != active:
            shutil.copytree(ROOT, source, ignore=shutil.ignore_patterns(
                '.*', 'build', 'logs', 'reviews', '__pycache__', '*.pyc'))

        def build_kit(version, target):
            if version == active:
                pdk.build(target)
                return
            marker = source / 'tech/kit.json'
            config = json.loads(marker.read_bytes())
            tag = '.'.join(map(str, version))
            if tag not in config['selectable_versions']:
                active_tag = '.'.join(map(str, active))
                config['selectable_versions'] = sorted([active_tag, tag], key=release.version)
            config['version'] = tag
            marker.write_text(json.dumps(config))
            subprocess.run([sys.executable, '-B', '-m', 'generators.klayout.pdk', '--out', str(target)],
                           cwd=source, check=True, stdout=subprocess.DEVNULL)

        target = work / 'full'
        build_kit(full, target)
        selected_target = target
        if selected != full:
            selected_target = work / 'selected'
            build_kit(selected, selected_target)

        omitted = projection.omitted
        expected = {}
        for path in target.rglob('*'):
            if not path.is_file():
                continue
            name = path.relative_to(target).as_posix()
            if release.later_file(name, omitted):
                continue
            if name.startswith('devices/') and not projection.includes(name, json.loads(path.read_bytes())):
                continue
            payload = selected_target / name
            # Keep full-build paths visible even if the selected install omits one.
            expected[name] = sha256((payload if payload.is_file() else path).read_bytes()).hexdigest()
        return expected


def inspect(kit, selected, *, expected=None):
    projection = release.Projection(selected=selected)
    if expected is None:
        expected = expected_files(selected)
    digests = expected if isinstance(expected, Mapping) else None
    files, faults = scan_contents(kit, selected, expected_projection=projection, expected_digests=digests)
    paths = set(expected) | release.checkout_ownership().required_installed(selected)
    faults.extend(f'{name}: missing installed file' for name in sorted(paths.difference(files)))
    faults.extend(f'{name}: unexpected installed file' for name in sorted(set(files) - paths))
    return files, faults


def verify(kit, selected, listing=None, *, expected=None):
    files, faults = inspect(kit, selected, expected=expected)
    if listing is not None:
        write_json(listing, files)
    if faults:
        raise InventoryError(faults)
    return files


def run(out):
    kit = ROOT/'build/pdk'
    assert (kit/MARKER).is_file(), 'Missing installed version marker'
    selected = release.kit_version()
    assert release.kit_version(kit/'tech') == selected, 'Installed and selected kit versions differ'
    projection = release.Projection(selected=selected)
    expected = expected_files(selected)
    files = verify(kit, selected, out/'files.json', expected=expected)
    with tempfile.TemporaryDirectory(dir=out) as work:
        copy = Path(work)/'pdk'
        shutil.copytree(kit, copy)
        diagnostics = {}

        def refuse(key, required):
            try:
                verify(copy, selected, expected=expected)
            except InventoryError as exc:
                assert required in exc.faults, str(exc)
                diagnostics[key] = exc.faults
            else:
                raise AssertionError(f'Accepted kit with fault at {key}')

        removed = 'libs.tech/ngspice/zpdk45_hvt.lib'
        (copy/removed).unlink()
        refuse(removed, f'{removed}: missing installed file')
        shutil.copyfile(kit/removed, copy/removed)

        extra = 'unexpected.txt'
        (copy/extra).write_text('unowned content')
        refuse(extra, f'{extra}: unexpected installed file')
        (copy/extra).unlink()

        if not release.includes('devices/ind_spiral.json', selected):
            planted = 'devices/ind_spiral.json'
            shutil.copyfile(ROOT/planted, copy/planted)
        else:
            planted = 'devices/future_device.json'
            later = f'{selected[0]}.{selected[1]+1}'
            write_json(copy/planted, dict(name=Path(planted).stem, release=later))
        refuse(planted, f'{planted}: {Path(planted).stem} belongs to a later release')
        (copy/planted).unlink()

        for path, label in ((release.LOADED_RANGE, 'range'), (release.LAYOUT_OPTION, 'layout')):
            source = ROOT/path
            if path == release.LAYOUT_OPTION and not source.is_file():
                continue
            if not release.includes(path, selected):
                (copy/path).parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, copy/path)
                refuse(path, f'{path}: {label} declaration belongs to a later release')
                (copy/path).unlink()

        marker = copy/MARKER
        original = marker.read_bytes()
        document = json.loads(original)
        label = f'{MARKER}: {BODY_MODES}'
        try:
            if projection.oxide:
                del document[BODY_MODES]
                write_json(marker, document)
                refuse(f'{MARKER} missing {BODY_MODES}', f'{label}: missing required field')

                modes = projection.body_modes
                wrong = ['tied', 'separate'] if modes == ['tied'] else ['tied']
                document[BODY_MODES] = wrong
                write_json(marker, document)
                refuse(f'{MARKER} wrong {BODY_MODES}', f'{label}: expected {modes!r}, got {wrong!r}')
            else:
                document[BODY_MODES] = ['tied']
                write_json(marker, document)
                refuse(f'{MARKER} unexpected {BODY_MODES}', f'{label}: field must be absent')
        finally:
            marker.write_bytes(original)
        verify(copy, selected, expected=expected)

        excluded = projection.excluded_gds
        if excluded:
            from generators.digital.stdcells.gds import encode
            from generators.digital.stdcells.generate import Cell
            from generators.pcells.tapvia import Rectangle

            number, layer = max(excluded.items())
            compressed = 'future.gds.gz'
            box = Rectangle(number, 0, 0, 0, 10, 10)
            cell = Cell('FUTURE', 10, 10, rectangles=(box,), labels=(), pins=(),
                        devices=(), drain_contacts=())
            (copy/compressed).write_bytes(gzip.compress(encode(cell)))
            refuse(compressed, f'{compressed}: {layer} (GDS layer {number})')
        write_json(out/'negative.json', diagnostics)
    return dict(counts=dict(files=len(files), negative_controls=len(diagnostics)), tool_versions={})


if __name__ == '__main__':
    raise SystemExit(main('kit/inventory', run))
