# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Fail-closed flat MOS/passive SPICE subset, translated to schema 2.

Every net must have a schema-compatible label. External include/library cards
are recorded, never opened. No electrical model file is read.
"""
import json
from decimal import Decimal, localcontext
from fractions import Fraction
import os
from pathlib import Path
import re
import tempfile
from generators.klayout import lvs
from generators.klayout import release

ROOT = Path(__file__).resolve().parents[2]
SELECTOR_INVENTORY_PATH = Path('libs.tech/klayout/lvs/library_selectors.json')
SELECTOR_INVENTORY = ROOT/'build/pdk'/SELECTOR_INVENTORY_PATH
TOP_LEVEL_HINT = 'EXPECTED_TOP_SUBCKT: set Xschem option top_is_subckt to true'
IDENT = re.compile(r'[A-Za-z][A-Za-z0-9_]*\Z')
NUMBER = re.compile(r'([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)(meg|[tgkmunpf])?\Z', re.I)
SCALES = dict(t=12, g=9, meg=6, k=3, m=-3, u=-6, n=-9, p=-12, f=-15)


def reference_kit_version(root=ROOT, *, kit=None):
    """Use the CLI-selected kit for callers using checkout device contracts."""
    if kit is None and Path(root) == ROOT:
        parent, name = os.environ.get('PDK_ROOT'), os.environ.get('PDK')
        if parent is not None and name is not None:
            kit = Path(parent)/name
        elif parent is None and name is None and (ROOT/'build/pdk/tech/kit.json').is_file():
            kit = ROOT/'build/pdk'
    return release.kit_version(Path(kit or root)/'tech')


def contracts(root=ROOT):
    """MOS interfaces come directly from device contracts."""
    directory = Path(root)/'devices'
    tech = Path(root)/'tech'
    selected = release.kit_version(tech)
    owners = release.ownership(tech)
    core = {p.stem: c for p in sorted(directory.glob('*.json'))
            if (c := json.loads(p.read_text())).get('spice_model')
            and owners.includes('devices/'+p.name, selected, c)}
    result = list(core.values())
    if (directory/'hvt').is_dir():
        installed = (Path(root)/'libs.tech').is_dir()
        reader, _ = release.mos_reader(not installed or release.uses_oxide(tech, selected))
        for variant in reader.load_contracts(root).values():
            if variant['threshold'] != 'hvt':
                continue
            name = f"devices/hvt/{variant['name']}.json"
            if owners.includes(name, selected, json.loads((Path(root)/name).read_bytes())):
                result.append(core[variant['core']] | {
                    key: variant[key] for key in ('name', 'spice_model', 'spice_wrapper', 'layers')})
    result.extend(lvs.io_contracts(directory, owners, selected).values())
    return result


def guarded_contracts(root=ROOT, *, devices=None):
    """Use the contract-derived alias convention of the library/symbol generators.

    Reading a reference must never load the electrical model libraries.
    """
    return {c.get('spice_wrapper', c['spice_model']+'_x').lower(): c
            for c in (contracts(root) if devices is None else devices)}


def instance_name(word):
    name = word[1:]
    if not name:
        raise ValueError('MISSING_INSTANCE_NAME')
    return name if IDENT.fullmatch(name) else word


def reject_library_definition(words, guarded):
    """Selectors may be ignored; library contents cannot become user hierarchy."""
    tag = words[0].lower()
    if (tag in ('.model', '.endl') or
            tag == '.lib' and len(words) == 2 or
            tag == '.subckt' and len(words) > 1 and words[1].lower() in guarded):
        raise ValueError('LIBRARY_DEFINITION_NOT_SUPPORTED')


class LibrarySelectorInventoryError(ValueError):
    """The kit's list of allowed library names and sections could not be read."""


def kit_selector(words, *, kit=None):
    """Check names using the kit inventory, never the selected file's contents.

    The reference path is never resolved, stat'ed or opened. Its basename
    identifies a kit library; electrical contents do not participate in LVS.
    """
    if len(words) != 3:
        raise ValueError('UNSUPPORTED_LIBRARY_SELECTOR')
    filename = words[1]
    if filename[:1] in ('"', "'"):
        if len(filename) < 2 or filename[-1:] != filename[:1]:
            raise ValueError('UNSUPPORTED_LIBRARY_SELECTOR')
        filename = filename[1:-1]
    if not filename or filename.endswith('/') or '"' in filename or "'" in filename:
        raise ValueError('UNSUPPORTED_LIBRARY_SELECTOR')
    path = SELECTOR_INVENTORY if kit is None else Path(kit)/SELECTOR_INVENTORY_PATH
    try:
        inventory = json.loads(path.read_text())
        if not isinstance(inventory, dict) or any(
                not isinstance(sections, list) or not all(isinstance(section, str) for section in sections)
                for sections in inventory.values()):
            raise ValueError('Invalid library selector list')
    except (OSError, ValueError):
        raise LibrarySelectorInventoryError(
            'MISSING_LIBRARY_SELECTOR_INVENTORY: run make pdk or select a complete kit. '
            f'Could not read {path}') from None
    if words[2] not in inventory.get(Path(filename).name, ()):
        raise ValueError('UNSUPPORTED_LIBRARY_SELECTOR')


def number(text):
    if len(text) > 200:
        raise ValueError('MALFORMED_NUMBER')
    parts = text[1:-1].split('*') if text.startswith("'") and text.endswith("'") else [text]
    if not 1 <= len(parts) <= 16:
        raise ValueError('MALFORMED_NUMBER')
    with localcontext() as ctx:
        ctx.prec = 10000
        value = Decimal(1)
        for part in parts:
            match = NUMBER.fullmatch(part.strip())
            if not match or abs(Decimal(match[1]).adjusted()) > 200:
                raise ValueError('MALFORMED_NUMBER')
            value *= Decimal(match[1]) * Decimal(10) ** SCALES.get((match[2] or '').lower(), 0)
        return value


def namespace(root=ROOT):
    helper = lvs.REFERENCE_HELPER
    if Path(root) != ROOT and (Path(root)/'tech').is_dir():
        helper = lvs.reference_helper(lvs.load_tech(Path(root)/'tech'))
    ns = {'__name__': 'netlist_reference_validation'}
    exec(compile(helper.replace('__EXPECTED_TOOLS__', '{}'), 'zpdk45_reference.py', 'exec'), ns)
    return ns


def passive(words, contracts):
    """Read flat passive subcircuit calls with plain-decimal drawn parameters.

    The X prefix denotes a subcircuit call; the remaining name is the device
    identity in the flat reference (for example XRES becomes RES). Keep the
    prefix for numeric names such as X1 to satisfy the schema's identifier rule.
    """
    first_parameter = next((i for i, word in enumerate(words) if '=' in word), len(words))
    kind = words[first_parameter-1].lower()
    if kind not in contracts:
        raise ValueError('NOT_SUPPORTED_ELEMENT_OR_HIERARCHY')
    contract = contracts[kind]
    nodes = words[1:first_parameter-1]
    if len(nodes) != len(contract['terminals']):
        raise ValueError('WRONG_NODE_COUNT: '+kind)
    keys = {key.lower(): key for key in contract['parameters']}
    supplied = {}
    for token in words[first_parameter:]:
        if '=' not in token:
            raise ValueError('UNSUPPORTED_PARAMETER')
        key, value = token.split('=', 1)
        key = keys.get(key.lower())
        if key is None:
            raise ValueError('UNSUPPORTED_PARAMETER')
        if key in supplied:
            raise ValueError('DUPLICATE_PARAMETER: '+key)
        if not re.fullmatch(r'[+-]?(?:\d+(?:\.\d*)?|\.\d+)', value):
            raise ValueError('MALFORMED_PASSIVE_NUMBER: '+key)
        supplied[key] = number(value)
    if supplied.keys() != contract['parameters'].keys():
        raise ValueError('MISSING_PARAMETER')
    if kind == 'cap_mom':
        for key in ('bottom', 'top', 'fingers'):
            if supplied[key] != supplied[key].to_integral_value():
                raise ValueError('NOT_INTEGER: '+key)
        supplied['bottom'] = 'metal'+str(int(supplied['bottom']))
    name = instance_name(words[0])
    return dict(name=name, device=kind, parameters=supplied), nodes, contract['terminals']


def parse(text, cell, root=ROOT, *, kit=None):
    if not cell or not IDENT.fullmatch(cell):
        raise ValueError('MISSING_OR_INVALID_CELL')
    mos_contracts = {c['spice_model'].lower(): c for c in contracts(root)}
    guarded = guarded_contracts(devices=mos_contracts.values())
    validator = namespace(root)
    # The helper already embeds the extracted device set from devices/. MOS
    # names come from their model contracts. Geometry-only passives such as
    # ind_spiral need no model library or symbol to declare a reference.
    mos_names = {c['name'] for c in mos_contracts.values()}
    passives = {name: c for name, c in validator['MOS_SPEC']['devices'].items()
                if name not in mos_names}
    lines = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith('*'):
            continue
        if line.startswith('+'):
            if not lines:
                raise ValueError('ORPHAN_CONTINUATION')
            lines[-1] += ' ' + line[1:].strip()
        else:
            lines.append(line)
    active = False
    found = False
    ended = False
    devices, ignored = [], []
    # Keep the first spelling and discovery order with a case-insensitive key.
    nets = {}
    names = set()
    for line in lines:
        words = re.findall(r'''"[^"]*"|'[^']*'|\S+''', line)
        tag = words[0].lower()
        reject_library_definition(words, guarded)
        if tag == '.subckt':
            if found or len(words) < 3 or words[1].lower() != cell.lower():
                raise ValueError('EXPECTED_ONE_SELECTED_SUBCKT')
            cell = words[1]
            ports = words[2:]
            nets = {p.lower(): p for p in ports}
            if len(nets) != len(ports):
                raise ValueError('DUPLICATE_PORT')
            found = active = True
            continue
        if tag == '.ends':
            if not active or len(words) > 2 or (len(words) == 2 and words[1].lower() != cell.lower()):
                raise ValueError('INVALID_ENDS')
            active, ended = False, True
            continue
        if not active:
            if tag in ('.lib', '.include', '.end'):
                ignored.append(line)
                continue
            raise ValueError(TOP_LEVEL_HINT if not found else 'UNSUPPORTED_OUTSIDE_CARD')
        if tag == '.lib':
            kit_selector(words, kit=kit)
            ignored.append(line)
            continue
        if tag.startswith('.'):
            raise ValueError('UNSUPPORTED_DOT_CARD')
        guarded_mos = False
        if tag.startswith('x'):
            split = next((i for i, word in enumerate(words) if '=' in word), len(words))
            contract = guarded.get(words[split-1].lower())
            if contract is not None:
                if split-2 != len(contract['terminals']):
                    raise ValueError('WRONG_NODE_COUNT: '+contract['name'])
                guarded_mos = True
                words = [instance_name(words[0]), *words[1:split-1],
                         contract['spice_model'], *words[split:]]
        if tag.startswith('x') and not guarded_mos:
            instance, nodes, terminals = passive(words, passives)
            if tag in names:
                raise ValueError('DUPLICATE_INSTANCE')
            names.add(tag)
            connections = [nets.setdefault(net.lower(), net) for net in nodes]
            instance['terminals'] = dict(zip(terminals, connections))
            devices.append(instance)
            continue
        if not tag.startswith('m') and not guarded_mos:
            raise ValueError('NOT_SUPPORTED_ELEMENT_OR_HIERARCHY')
        if len(words) < 6:
            raise ValueError('MALFORMED_MOS')
        contract = mos_contracts.get(words[5].lower())
        if contract is None:
            raise ValueError('NO_SPICE_MODEL_IN_CONTRACT')
        if tag in names:
            raise ValueError('DUPLICATE_INSTANCE')
        names.add(tag)
        supplied = {}
        # Spaces around '=' are outside this deliberately small subset.
        for token in re.findall(r"[A-Za-z][A-Za-z0-9_]*=(?:'[^']*'|\S+)", ' '.join(words[6:])):
            key, value = token.split('=', 1)
            key = key.upper()
            if key in supplied:
                raise ValueError('DUPLICATE_PARAMETER')
            supplied[key] = number(value)
        reconstructed = re.sub(r"[A-Za-z][A-Za-z0-9_]*=(?:'[^']*'|\S+)", '', ' '.join(words[6:])).strip()
        # The guarded wrapper uses four exact -1 values for automatic geometry.
        junction_keys = ('AS', 'AD', 'PS', 'PD')
        junction = {key: supplied.pop(key) for key in junction_keys if key in supplied}
        automatic = (guarded_mos and len(junction) == len(junction_keys)
                     and all(value == Decimal(-1) for value in junction.values())
                     and reference_kit_version(root, kit=kit) >= (5, 5))
        for key, value in junction.items():
            if value < 0 and not automatic:
                raise ValueError('NEGATIVE_JUNCTION_PARAMETER: '+key)
        if reconstructed or set(supplied)-set(contract['parameters']):
            raise ValueError('UNSUPPORTED_PARAMETER')
        if guarded_mos and supplied.keys() != contract['parameters'].keys():
            raise ValueError('MISSING_PARAMETER: '+ '/'.join(sorted(set(contract['parameters'])-supplied.keys())))
        if not {'W', 'L'} <= supplied.keys():
            raise ValueError('MISSING_PARAMETER: W/L')
        supplied.setdefault('NF', Decimal(1))
        supplied.setdefault('M', Decimal(1))
        # Validate counts before dividing total width, so a fractional or zero
        # NF is diagnosed as a count error, not an incidental width error.
        device = validator['MOS_SPEC']['devices'].get(contract['name'], {})
        if guarded_mos or 'body_tap' in device:
            bounds = device['parameters']
            for key in ('NF', 'M'):
                validator['parameter_dbu'](supplied[key], key, bounds[key])
        for key in ('W', 'L'):
            specification = contract['parameters'][key]
            if 'reference' in specification:
                ref = specification['reference']
                specification = json.loads((Path(root)/'devices'/(ref['device']+'.json')).read_text())['parameters'][ref['parameter']]
            if specification['unit'] != 'nm':
                raise ValueError('UNSUPPORTED_DEVICE_UNIT')
            factor = Fraction(1, 10**9)
            if key == 'W' and contract.get('width_semantics') == 'per_finger':
                factor *= Fraction(supplied['NF'])
            if not factor:
                raise ValueError('NOT_INTEGER: NF')
            exact = Fraction(supplied[key])/factor
            with localcontext() as ctx:
                ctx.prec = 10000
                supplied[key] = Decimal(exact.numerator)/Decimal(exact.denominator)
            if Fraction(supplied[key]) != exact:
                raise ValueError('NOT_DBU: '+key)
        connections = [nets.setdefault(net.lower(), net) for net in words[1:5]]
        devices.append(dict(name=words[0], device=contract['name'],
                            terminals=dict(zip((t['name'] for t in contract['terminals']), connections)),
                            parameters=supplied))
    if not found or not ended or active:
        raise ValueError('MISSING_SUBCKT_OR_ENDS' if found else TOP_LEVEL_HINT)
    spec = dict(schema_version=2, circuit=cell, expected_nets=[[n] for n in nets.values()], devices=devices)
    # Use the existing strict validator, preserving Decimal JSON numbers.
    with tempfile.TemporaryDirectory(prefix='zpdk45-netlist-') as directory:
        path = Path(directory)/'reference.json'
        path.write_text(dumps(spec))
        spec = validator['load_reference'](path)
    return spec, ignored


def dumps(value):
    """Serialize Decimal as JSON numbers, never float or rounded strings."""
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, dict):
        return '{'+','.join(json.dumps(k)+':'+dumps(v) for k,v in value.items())+'}'
    if isinstance(value, list):
        return '['+','.join(dumps(v) for v in value)+']'
    return json.dumps(value)


def load(path, cell):
    return parse(Path(path).read_text(), cell)


def hierarchy_name(path, name):
    """Injective schema label for a case-insensitive CDL path and local name.

    Components are UTF-8 hex, separated by underscores (absent from hex).
    Used only for internal nets and devices; flatten preserves top ports.
    Flat parse/load retain their historical names and serialization.
    """
    return 'H' + '_'.join(part.lower().encode('utf-8').hex() for part in (*path, name))


def subcircuits(text, root=ROOT, *, kit=None):
    """Read definitions without opening external cards or model libraries."""
    guarded = guarded_contracts(root)
    lines = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith('*'):
            continue
        if line.startswith('+'):
            if not lines:
                raise ValueError('ORPHAN_CONTINUATION')
            lines[-1] += ' ' + line[1:].strip()
        else:
            lines.append(line)
    definitions, ignored = {}, []
    active = None
    for line in lines:
        words = re.findall(r'''"[^"]*"|'[^']*'|\S+''', line)
        tag = words[0].lower()
        reject_library_definition(words, guarded)
        if tag == '.subckt':
            if active is not None or len(words) < 3 or not IDENT.fullmatch(words[1]):
                raise ValueError('INVALID_SUBCKT')
            key = words[1].lower()
            if key in definitions:
                raise ValueError('DUPLICATE_SUBCKT')
            if any('=' in p or p.lower() == 'params:' for p in words[2:]):
                raise ValueError('UNSUPPORTED_PARAMETER')
            if len({p.lower() for p in words[2:]}) != len(words[2:]):
                raise ValueError('DUPLICATE_PORT')
            definitions[key] = (words[1], words[2:], [])
            active = key
        elif tag == '.ends':
            if active is None or len(words) > 2 or (len(words) == 2 and words[1].lower() != active):
                raise ValueError('INVALID_ENDS')
            active = None
        elif active is None:
            if tag not in ('.include', '.lib', '.end'):
                raise ValueError('UNSUPPORTED_OUTSIDE_CARD' if definitions else TOP_LEVEL_HINT)
            ignored.append(line)
        elif tag == '.lib':
            kit_selector(words, kit=kit)
            ignored.append(line)
        elif tag.startswith('.'):
            raise ValueError('UNSUPPORTED_DOT_CARD')
        else:
            definitions[active][2].append(words)
    if active is not None or not definitions:
        raise ValueError('MISSING_SUBCKT_OR_ENDS' if definitions else TOP_LEVEL_HINT)
    return definitions, ignored


def flatten(text, cell, root=ROOT, *, kit=None):
    """Flatten a positional, parameter-free hierarchy to the strict flat subset.

    MOS/passive parameters still pass through parse's contract validation.
    Local nodes and device names are scoped per instance; ports are substituted
    positionally. No global-net, expression or include-file semantics are guessed.
    """
    if not cell or not IDENT.fullmatch(cell):
        raise ValueError('MISSING_OR_INVALID_CELL')
    definitions, ignored = subcircuits(text, root, kit=kit)
    if cell.lower() not in definitions:
        raise ValueError('MISSING_SUBCKT')
    passive_names = set(namespace(root)['MOS_SPEC']['devices']) - {c['name'] for c in contracts(root)}
    guarded = guarded_contracts(root)
    name, top_ports, _ = definitions[cell.lower()]
    top_labels = {p.lower() for p in top_ports}
    if any(re.fullmatch(r'H[0-9a-f_]+', p, re.I) for p in top_ports):
        raise ValueError('TOP_PORT_SCOPED_NAME_COLLISION')
    def scoped(path, value, prefix=''):
        label = prefix + hierarchy_name(path, value)
        if label.lower() in top_labels:
            raise ValueError('TOP_PORT_SCOPED_NAME_COLLISION')
        return label
    output = []
    def expand(key, path, connections, stack):
        if key in stack or len(stack) >= 100:
            raise ValueError('RECURSIVE_HIERARCHY')
        _, ports, body = definitions[key]
        # SPICE ground is global and cannot be bound or scoped per instance.
        if '0' in ports:
            raise ValueError('UNSUPPORTED_SPICE_GROUND')
        bindings = dict(zip((p.lower() for p in ports), connections))
        def node(value):
            if value == '0':
                raise ValueError('UNSUPPORTED_SPICE_GROUND')
            if value.lower() in bindings:
                return bindings[value.lower()]
            return scoped(path, value)
        seen = set()
        for words in body:
            tag = words[0].lower()
            if tag in seen:
                raise ValueError('DUPLICATE_INSTANCE')
            seen.add(tag)
            if tag.startswith('x'):
                instance_name(words[0])
                split = next((i for i, w in enumerate(words) if '=' in w), len(words))
                if split < 2:
                    raise ValueError('MALFORMED_INSTANCE')
                target = words[split-1].lower()
                if target in definitions:
                    if target in passive_names:
                        raise ValueError('LIBRARY_DEFINITION_NOT_SUPPORTED')
                    if split != len(words):
                        raise ValueError('UNSUPPORTED_PARAMETER')
                    pins = words[1:split-1]
                    if len(pins) != len(definitions[target][1]):
                        raise ValueError('WRONG_NODE_COUNT: HIERARCHY')
                    expand(target, (*path, tag), [node(p) for p in pins], (*stack, key))
                    continue
                if target not in passive_names and target not in guarded and target != 'var_nmos':
                    raise ValueError('NOT_SUPPORTED_ELEMENT_OR_HIERARCHY: MISSING_SUBCKT')
                output.append(' '.join([scoped(path, tag, 'X'),
                                        *map(node, words[1:split-1]), *words[split-1:]]))
            elif tag.startswith('m'):
                if len(words) < 6:
                    raise ValueError('MALFORMED_MOS')
                output.append(' '.join([scoped(path, tag, 'M'),
                                        *map(node, words[1:5]), *words[5:]]))
            else:
                raise ValueError('NOT_SUPPORTED_ELEMENT_OR_HIERARCHY')
    expand(cell.lower(), (), top_ports, ())
    return '\n'.join(['.subckt '+name+' '+' '.join(top_ports), *output, '.ends '+name])+'\n', ignored


def parse_hierarchical(text, cell, root=ROOT, *, kit=None):
    """Add hierarchy while preserving byte-equal results for flat callers."""
    # The legacy route retains every flat error token and ignored-card order.
    headers = re.findall(r'^\s*\.subckt\s+(\S+)', text, re.I | re.M)
    calls = re.findall(r'^\s*[xX]\S*\s+([^\n]+)', text, re.M)
    if len(headers) <= 1 and not any(
            call.split()[-1].lower() in {h.lower() for h in headers} for call in calls):
        return parse(text, cell, root, kit=kit)
    flat, ignored = flatten(text, cell, root, kit=kit)
    spec, _ = parse(flat, cell, root, kit=kit)
    return spec, ignored


def load_hierarchical(path, cell):
    return parse_hierarchical(Path(path).read_text(), cell)
