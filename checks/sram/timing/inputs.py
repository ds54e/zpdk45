# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Resolve the public SRAM timing release and authenticate its receipt identities."""
from dataclasses import asdict
from hashlib import sha256
import json

from generators.klayout import release
from generators.sram.liberty_release import (
    SOURCE as SOURCE, _handoff_hash, _read_bytes, _unique_fields, read_release_pairs, release_source,
)

INSTALLED = 'libs.ref/zpdk45_sram/liberty'
_RECORD = 'record.json'


def receipt_identities(record):
    if not isinstance(record, dict):
        raise ValueError('record.json: expected an SRAM Liberty release object')
    names = ('freeze_sha256', 'collection_sha256')
    for name in names:
        _handoff_hash(record.get(name), name)
    return tuple(record[name] for name in names)


def _shipped_source(kit):
    tech = kit / 'tech'
    if not (tech / 'kit.json').is_file():
        raise ValueError('tech/kit.json: missing installed kit version')
    return release_source(release.kit_version(tech))


def installed_record(root, kit):
    """Require the installed and shipped records to name the same exact release."""
    directory = _shipped_source(kit)
    source = _read_bytes(root / directory / _RECORD)
    installed = _read_bytes(kit / INSTALLED / _RECORD)
    if installed != source:
        raise ValueError(f'{INSTALLED}/{_RECORD}: differs from shipped {directory}/{_RECORD}')
    record = json.loads(installed, object_pairs_hook=_unique_fields)
    receipt_identities(record)
    return record


def accepted_handoff(record, freeze, collection):
    """Authenticate explicit inputs for release-time raw shard verification."""
    freeze_bytes = _release_input(freeze, '--freeze')
    collection_bytes = _release_input(collection, '--collection')
    for raw, expected, name in zip((freeze_bytes, collection_bytes), receipt_identities(record),
                                  ('freeze', 'collection'), strict=True):
        if sha256(raw).hexdigest() != expected:
            raise ValueError(f'Installed {name} SHA-256 differs from the handoff')
    return freeze_bytes, collection_bytes


def _release_input(path, option):
    if not path.is_file():
        raise ValueError(f'{path.name}: missing release input. Supply the receipt with {option}.')
    return path.read_bytes()


def verify_frozen_identity(frozen, record):
    from generators.sram.timing.sweep import canonical, digest

    if digest(canonical(frozen) + b'\n') != record['freeze_sha256']:
        raise ValueError(f'{INSTALLED}/{_RECORD}: regenerated freeze SHA-256 differs')


def resolve_release(root, kit, contract):
    """Validate the views and reproduce the frozen public job inventory."""
    from generators.sram.timing.sweep import canonical, digest, inventory

    record = installed_record(root, kit)
    directory = _shipped_source(kit)
    pairs = read_release_pairs(kit / INSTALLED, contract)
    for pair in pairs.values():
        for path in pair:
            source = root / directory / path.name
            if _read_bytes(source) != _read_bytes(path):
                raise ValueError(f'{INSTALLED}/{path.name}: differs from shipped {directory}/{path.name}')
    shards = inventory(contract)
    expected = {name: digest(canonical([asdict(case) for case in cases]))
                for name, cases in shards.items()}
    listed = {shard['name']: shard['inventory_sha256'] for shard in record['shards']}
    if list(listed) != list(expected) or listed != expected:
        raise ValueError(f'{INSTALLED}/{_RECORD}: frozen shard inventory differs')
    frozen_cases = {case for cases in shards.values() for case in cases}
    cases = record['cases']
    labels = {case.label for case in frozen_cases if case.kind == 'replay'}
    if (cases['completed_cases'] != len(frozen_cases) or cases['expected_cases'] != len(frozen_cases)
            or set(cases['verified_replay_bounds']) != labels):
        raise ValueError(f'{INSTALLED}/{_RECORD}: frozen case coverage differs')
    frozen = dict(contract=contract.sha256, inventory=expected, inputs=record['inputs'])
    verify_frozen_identity(frozen, record)
    return record, pairs, shards
