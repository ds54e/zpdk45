# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Bind the candidate Liberty views and read back both wire models."""

from dataclasses import dataclass
from decimal import Decimal

from checks.digital.paths import physical
from checks.digital.routed_spef.reader import read_spef
from checks.digital.sram_ctrl.score import DIGEST, File, decode, shape
from checks.digital.sram_ctrl.sta import Rejected, require
from generators.digital.library import LIBERTY_PATH, read
from generators.digital.liberty.parse import parse
from generators.digital.rcx import routed, spef

TOP = 'counter4'
CELL_WIRE = {'tt': 'typ', 'ss': 'high', 'ff': 'low'}
WIRE_CORNERS = ('low', 'typ', 'high')
VIEWS = ('min', 'max')
POWER_GROUPS = {'power_lut_template', 'leakage_power', 'internal_power'}
# Digest of the verified production power record. The installed timing record
# supplies the parent timing digests, but has no authority for power bytes.
POWER_RECORD_SHA256 = '0bd4ae77cc3e0249c4eabcb166a84d4ee933dcf399932b0f3ecd26b1ce65cb1b'


def file(path, label=None):
    return File(label or path.name, path.read_bytes())


def nonempty(path, category, diagnostic):
    require(path is not None and path.is_file() and path.stat().st_size > 0, category, diagnostic)
    return file(path)


def verify_power_record(source, expected_sha256):
    require(isinstance(expected_sha256, str) and DIGEST.fullmatch(expected_sha256), 'liberty',
            f'Expected a 64-character lowercase hexadecimal SHA-256 for {source.path}')
    require(source.sha == expected_sha256, 'liberty', f'{source.path} digest differs from the expected SHA-256')


def timing_only(group):
    """Remove power data from a parsed Liberty group in place."""
    group.attrs.pop('cell_leakage_power', None)
    group.groups = [child for child in group.groups if child.name not in POWER_GROUPS]
    for child in group.groups:
        timing_only(child)
    return group


def load_candidates(pdk, directory, *, power_record_sha256=POWER_RECORD_SHA256):
    source = nonempty(directory / 'power-record.json', 'liberty', 'Missing candidate power record')
    verify_power_record(source, power_record_sha256)
    record = decode(source.text)
    timing_dir = pdk / LIBERTY_PATH
    timing = read(timing_dir)
    timing_record = file(timing_dir / 'record.json', 'timing-record.json')
    shape(record, 'schema scope cells timing_record_sha256 files pieces', 'candidate power record')
    require(type(record['schema']) is int and record['schema'] == 1 and record['scope'] == 'production'
            and record['cells'] == timing.record['cell_set']['cells'] and len(record['cells']) == 53,
            'liberty', 'Candidate Liberty scope or 53-cell inventory differs from installed timing')
    require(record['timing_record_sha256'] == timing_record.sha, 'liberty',
            'Candidate timing_record_sha256 differs from installed timing record')
    expected = {(corner, view) for corner in CELL_WIRE for view in VIEWS}
    require(timing.files.keys() == expected and isinstance(record['files'], dict)
            and record['files'].keys() == set(timing.files.values())
            and {path.name for path in directory.glob('*.lib')} == record['files'].keys(),
            'liberty', 'Expected exactly six matching candidate Liberty views')
    views = {}
    for key, name in timing.files.items():
        row = record['files'][name]
        shape(row, 'timing_sha256 candidate_sha256', f'candidate Liberty record for {name}')
        parent_lib = file(timing_dir / name)
        require(row['timing_sha256'] == timing.record['files'][name]['sha256']
                == parent_lib.sha, 'liberty', f'Parent timing Liberty digest differs: {name}')
        source_lib = file(directory / name)
        require(row['candidate_sha256'] == source_lib.sha, 'liberty',
                f'Candidate Liberty digest differs: {name}')
        try:
            candidate_timing = timing_only(parse(source_lib.text))
            parent_timing = timing_only(parse(parent_lib.text))
        except ValueError as error:
            raise Rejected('liberty', f'Invalid Liberty for {name}: {error}') from error
        require(candidate_timing == parent_timing, 'liberty',
                f'Power candidate timing differs from the parent for {name}')
        views[key] = source_lib
    return timing_record, source, views


def validate_extraction(source, receipt, route_inputs, flow_sha, corner):
    require(receipt['route_inputs'].get('routed.def') == route_inputs['routed.def'], 'provenance',
            'Stale routed DEF digest in SPEF extraction receipt')
    identity = spef.read_identity(source.text, release=True)
    require(receipt['schema_version'] == 1 and receipt['top'] == identity.top == TOP
            and receipt['rc_corner'] == corner and receipt['route_inputs'] == route_inputs
            and receipt['route_receipt_sha256'] == flow_sha and receipt['spef_sha256'] == source.sha
            and identity.provenance == spef.Provenance('extracted', routed.EXTRACTOR, corner, flow_sha),
            'provenance', f'Routed SPEF provenance differs at {corner}')
    decoded = read_spef(source.text)
    nets = {name: sorted(wire.terminals) for name, wire in decoded.wires.items()}
    require(nets == receipt['annotations'] and identity.exclusions == receipt['exclusions']
            and nets.keys() == identity.nets.keys() - identity.exclusions.keys()
            and all(kind in {'signal', 'clock'} for name, kind in identity.nets.items() if name in nets)
            and set(identity.exclusions.values()) <= {'power-ground'},
            'annotation', f'Routed SPEF signal inventory differs at {corner}')
    return decoded


@dataclass(frozen=True)
class Wires:
    source: File
    receipt: File
    pins: dict
    drivers: dict
    ground_f: dict
    coupling_f: dict

    def capacitance(self):
        # The physical total counts each coupling capacitor once, even though
        # it appears on both of its incident nets when OpenSTA reduces it.
        ground = sum(self.ground_f.values(), Decimal(0))
        coupling = sum(self.coupling_f.values(), Decimal(0))
        return dict(ground_f=ground, coupling_f=coupling, total_f=ground + coupling,
                    total_ff=(ground + coupling).scaleb(15), ground_by_net_f=self.ground_f,
                    incident_total_ff=(ground + 2 * coupling).scaleb(15))


def read_routed(folder, route_inputs, flow_sha, corner):
    source = nonempty(folder / 'routed.spef', 'spef', 'Missing routed SPEF file')
    receipt = file(folder / 'extraction.json', f'{corner}/extraction.json')
    decoded = validate_extraction(source, decode(receipt.raw), route_inputs, flow_sha, corner)
    pins, drivers, ground = {}, {}, {}
    for name, wire in decoded.wires.items():
        pins[name] = sorted(wire.terminals)
        driver = [pin for pin, (direction, *master) in wire.terminals.items()
                  if direction == ('O' if master else 'I')]
        require(len(driver) == 1, 'annotation', f'Expected one routed driver on {name}')
        drivers[name] = driver[0]
        ground[name] = sum(wire.ground.values(), Decimal(0))
    source = File(f'{corner}/{source.path}', source.raw)
    return Wires(source, receipt, pins, drivers, ground, decoded.mutual)


def read_placement(flow, placement_stage, route_inputs, reference):
    source = nonempty(flow / 'nominal.spef', 'spef', 'Missing placement SPEF file')
    require(placement_stage['outputs'].get('nominal.spef') == source.sha
            and placement_stage['inputs'].get(str(flow / 'routed.odb')) == route_inputs['routed.odb'],
            'provenance', 'Placement SPEF differs from the estimate made on the bound route')
    decoded = physical.read_spef(source.text)
    pins = {name: sorted(wire.terminals) for name, wire in decoded.wires.items()}
    require(pins == reference.pins, 'annotation', 'Placement SPEF terminal coverage differs from routed SPEF')
    ground = {name: sum((Decimal(str(value)).scaleb(-15) for value in wire.capacitors.values()), Decimal(0))
              for name, wire in decoded.wires.items()}
    receipt = File('placement-stage.json', routed.json_text(placement_stage).encode())
    return Wires(source, receipt, pins, reference.drivers, ground, {})


def check_capacitance(extracted):
    low, typ, high = (extracted[corner] for corner in WIRE_CORNERS)
    require(all(wire.pins == typ.pins and wire.drivers == typ.drivers
                for wire in (low, high)), 'annotation', 'Routed terminal coverage differs across wire corners')
    for label, attr in (('ground', 'ground_f'), ('coupling', 'coupling_f')):
        a, b, c = (getattr(wire, attr) for wire in (low, typ, high))
        require(a.keys() == b.keys() == c.keys() and b
                and all(0 <= a[name] < b[name] < c[name] for name in b),
                'capacitance', f'Routed {label} capacitance must increase from low to typ to high')
