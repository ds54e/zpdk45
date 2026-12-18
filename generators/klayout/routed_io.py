# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Opt-in comparison of saved IO routing and its named device terminals."""
from dataclasses import dataclass
import json
from pathlib import Path
from shutil import copyfile
from tempfile import TemporaryDirectory

from generators.klayout import lvs, netlist_ref
from generators.klayout.manifest import executable, validate_manifest


ROOT = Path(__file__).resolve().parents[2]
PASSIVES = frozenset(('res_poly', 'dio_np', 'dio_pn'))


@dataclass(frozen=True)
class Reference:
    specification: dict
    pins: tuple[str, ...]

    @property
    def nets(self):
        return tuple(name for name, in self.specification['expected_nets'])


def read_reference(text, cell, kit):
    """Check the flat format and validate each class with its terminal count."""
    definitions, ignored = netlist_ref.subcircuits(text, kit, kit=kit)
    if len(definitions) != 1 or ignored:
        raise ValueError('Expected a single named IO subcircuit with ordered ports')
    (name, pins, cards), = definitions.values()
    if name != cell or not cards:
        raise ValueError('Expected a single named IO subcircuit with ordered ports')
    spec, ignored = netlist_ref.parse(text, cell, kit, kit=kit)
    devices = lvs.device_specification(lvs.load_tech(kit/'tech'))['devices']
    classes = {name for name, spec in devices.items() if tuple(spec['terminals']) == tuple('DGSB')
               and ('class_by_marker' in spec or 'body_tap' in spec)} | PASSIVES
    spellings = {}

    def validate_net(net):
        if not netlist_ref.IDENT.fullmatch(net) or spellings.setdefault(net.casefold(), net) != net:
            raise ValueError('Invalid or case-colliding IO net name')

    for pin in pins:
        validate_net(pin)
    for row in cards:
        # X cards can target a two-terminal passive or a four-terminal MOS.
        first_parameter = next((i for i, word in enumerate(row) if '=' in word), len(row))
        if first_parameter < 3 or row[0][0].lower() not in 'mx':
            raise ValueError('Expected flat IO device instances')
        for net in row[1:first_parameter-1]:
            validate_net(net)
    if ignored or not spec['devices'] or any(d['device'] not in classes for d in spec['devices']):
        raise ValueError('Expected only MOS, poly resistors and clamp diodes in the IO subcircuit')
    return Reference(spec, tuple(pins))


def compare(layout, source, report, application, cell, *, kit=None, timeout=None):
    """Use the native guarded recognizer and compare every named route."""
    from tools.zpdk45_lvs import (CLIError, ROUTED_NORMALIZER, lvs_invoke, routed_layout_policy, run)

    kit = kit or ROOT/'build/pdk'
    layout, source, report = (Path(path).resolve() for path in (layout, source, report))
    if report in (layout, source) or (report.exists() and any(
            path.is_file() and report.samefile(path) for path in (layout, source))):
        raise CLIError('Report must differ from layout and reference')
    if not layout.is_file() or not source.is_file():
        raise CLIError('Routed layout or CDL is missing')
    if not lvs.routed_io_enabled(kit):
        raise CLIError('Select an installed kit with thick-oxide IO devices')
    try:
        with source.open(encoding='utf-8', newline='') as stream:
            raw_text = stream.read()
        reference = read_reference(raw_text, cell, kit)
    except ValueError as error:
        if str(error) in ('IMPLICIT_SUBCKT_GND', 'INVALID_NETLIST_LINE_SEPARATOR'):
            raise CLIError(str(error)) from None
        raise CLIError('Invalid routed IO reference') from None
    except (OSError, KeyError, TypeError):
        raise CLIError('Invalid routed IO reference') from None
    tech = lvs.load_tech(kit/'tech')
    policy = routed_layout_policy(tech, True, prototype=True)
    pins = validate_manifest()['tools']
    identity = json.dumps(dict(python=pins['python']['version'], klayout=pins['klayout']['version']))
    with TemporaryDirectory(prefix='zpdk45-routed-io-') as directory:
        work = Path(directory)
        saved = work/'saved.gds'
        copyfile(layout, saved)
        normalized = work/'layout.gds'
        result = lvs_invoke('Routed IO layout normalization', [executable('python'), '-I', '-c',
                            ROUTED_NORMALIZER, str(saved), str(normalized), identity,
                            '--routed', json.dumps(policy)], timeout)
        if result.stdout.strip() == 'ZPDK45_ROUTED_IO_UNMARKED':
            raise CLIError('Saved IO layout requires a thick-oxide marker')
        if result.stdout.strip() != 'ZPDK45_ROUTED_IO_MARKED':
            raise CLIError('Invalid routed IO layout normalization result')
        names = work/'public.json'
        names.write_text(json.dumps({name: name for name in reference.nets}))
        spec = work/'reference.json'
        spec.write_text(netlist_ref.dumps(reference.specification))
        return run(normalized, spec, report, application, public=names, kit=kit, routed_input=saved, timeout=timeout)
