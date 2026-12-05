# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Content identities and refusal rules for individual SRAM pilot transients."""
from dataclasses import asdict, dataclass
import hashlib
import json

from generators.digital.liberty.config import corner_conditions, corner_key
from generators.sram.timing.stimulus import readback_windows, validate_evidence


def _hash(data):
    return hashlib.sha256(data).hexdigest()


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode('ascii')


@dataclass(frozen=True)
class Inputs:
    """Exact identities of the loaded circuit and all non-stimulus inputs.

    Include transitive file digests in the supplied bytes when an input has
    includes. The layout and load inputs are bound independently.
    """

    circuit: bytes
    layout: bytes
    loads: bytes
    model: bytes
    grid: bytes
    tool: bytes

    def __post_init__(self):
        for name, value in vars(self).items():
            if not isinstance(value, bytes) or not value:
                raise ValueError(f'Missing {name} identity')


@dataclass(frozen=True)
class MemberInputs(Inputs):
    numbering: bytes


def qualified_inputs(directory, contract, measurements, *, model, grid, tool,
                     required_corners=('tt',), numbering=None):
    """Consume the exact files from a successful routed-core qualification."""
    manifest_bytes = (directory / 'loads.json').read_bytes()
    manifest = json.loads(manifest_bytes)
    if any(record['contract_sha256'] != contract.sha256 for record in (manifest, measurements)):
        raise ValueError('Stale contract digest in routed-core handoff')
    if (not manifest['qualification'] or not manifest['lumped_wire_checks']
            or manifest['qualification'] != measurements['route_comparison']
            or manifest['lumped_wire_checks'] != measurements['lumped_wire_checks']):
        raise ValueError('Load qualification differs from the routed-core check')
    corners = measurements['corner_traces']
    for corner in required_corners:
        trace = corners.get(corner, {})
        if not trace.get('reads') or trace.get('failed_cycles') != 0:
            raise ValueError(f'Missing passing {corner.upper()} readbacks in routed-core handoff')
    names = ('core.cdl', 'core.gds', 'loaded.spice', 'port-nodes.json')
    if manifest['files'].keys() != set(names):
        raise ValueError('Incomplete routed-core load manifest')
    files = {name: (directory / name).read_bytes() for name in names}
    for name, content in files.items():
        if _hash(content) != manifest['files'][name]:
            raise ValueError(f'Stale routed-core load digest for {name}')
    args = (files['loaded.spice'], files['core.gds'], manifest_bytes, model, grid, tool)
    if contract.data['version'] == 1:
        return Inputs(*args)
    declaration = ['.subckt', contract.data['master'], *contract.terminals]
    if not any(line.split() == declaration for line in files['loaded.spice'].decode('ascii').splitlines()):
        raise ValueError('Loaded circuit does not declare the selected SRAM master and terminals')
    return MemberInputs(*args, numbering=numbering)


def piece_key(contract, stimulus, inputs, deck):
    """Return the component identities for one exact deck and expected history."""
    identities = {name: _hash(value) for name, value in vars(inputs).items()}
    return piece_key_from_hashes(contract, stimulus, identities, deck)


def piece_key_from_hashes(contract, stimulus, identities, deck):
    deck_bytes = deck.encode('ascii')
    point = stimulus.point
    if contract.data['version'] != 1:
        if 'numbering' not in identities:
            raise ValueError('Missing RC numbering identity')
        identities = dict(identities, master=_hash(contract.data['master'].encode('ascii')),
                          model_section=_hash(corner_key(point.corner).encode('ascii')),
                          deck=_hash(deck_bytes))
    return dict(
        contract=contract.sha256,
        **identities,
        history=_hash(_canonical(stimulus.cycles())),
        stimulus=_hash(_canonical([asdict(stimulus), readback_windows(stimulus)]) + deck_bytes),
        corner=_hash(_canonical(corner_conditions(point.corner))),
    )


def make_piece(contract, stimulus, inputs, deck, evidence):
    """Record one read or write trial, including valid failing bracket trials."""
    key = piece_key(contract, stimulus, inputs, deck)
    passed = validate_evidence(contract, stimulus, evidence)
    return dict(schema=1, id=_hash(_canonical(key)), key=key, passed=passed,
                evidence=evidence, evidence_sha256=_hash(_canonical(evidence)))


def verify_piece(contract, stimulus, inputs, deck, piece):
    """Recompute freshness and the verdict before reusing a saved trial."""
    if (not isinstance(piece, dict)
            or piece.keys() != {'schema', 'id', 'key', 'passed', 'evidence', 'evidence_sha256'}
            or type(piece['schema']) is not int or piece['schema'] != 1):
        raise ValueError('Invalid SRAM timing piece schema')
    expected = piece_key(contract, stimulus, inputs, deck)
    key = piece['key']
    if not isinstance(key, dict) or key.keys() != expected.keys():
        raise ValueError('Missing or unknown SRAM timing piece identities')
    for name, digest in expected.items():
        if key[name] != digest:
            raise ValueError(f'Stale {name} digest')
    if piece['id'] != _hash(_canonical(key)):
        raise ValueError('Invalid SRAM timing piece ID')
    passed = validate_evidence(contract, stimulus, piece['evidence'])
    if piece['passed'] is not passed:
        raise ValueError('Timing piece verdict differs from legal readback')
    if piece['evidence_sha256'] != _hash(_canonical(piece['evidence'])):
        raise ValueError('Timing piece evidence digest mismatch')
    return passed
