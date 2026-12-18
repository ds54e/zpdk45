# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Fail-closed flat MOS/passive SPICE subset, translated to schema 2.

Every net must have a schema-compatible label. External include/library cards
are recorded, never opened. No electrical model file is read.
"""
from collections import Counter
import json
from decimal import Decimal, localcontext
from fractions import Fraction
import os
from pathlib import Path
import re
import tempfile
from generators.klayout import release

ROOT = Path(__file__).resolve().parents[2]
SELECTOR_INVENTORY_PATH = Path('libs.tech/klayout/lvs/library_selectors.json')
SELECTOR_INVENTORY = ROOT/'build/pdk'/SELECTOR_INVENTORY_PATH
TOP_LEVEL_HINT = 'EXPECTED_TOP_SUBCKT: set Xschem option top_is_subckt to true'
IDENT = re.compile(r'[A-Za-z][A-Za-z0-9_]*\Z')
SCOPED_NAME = re.compile(r'H(?:[0-9a-f]{2})+(?:_(?:[0-9a-f]{2})+)*', re.I)
NUMBER = re.compile(r'([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)(meg|[tgkmunpf])?\Z', re.I)
SCALES = dict(t=12, g=9, meg=6, k=3, m=-3, u=-6, n=-9, p=-12, f=-15)
INLINE_COMMENT = re.compile(r"""("[^"]*"|'[^']*')|(?://|;|(?<!\S)\$).*""")


# Generated helper stays beside the deck. JSON is parsed by pinned Python's
# standard library; the embedded Ruby needs no optional JSON extension.
_REFERENCE_TEMPLATE = r'''# zpdk45 project code (Apache-2.0), run by KLayout.
# KLayout is a separate GPL program used by the PDK, not distributed with it.
"""Read expected-partition JSON and emit KLayout's own netlist serialization."""
import json
from pathlib import Path
import re
import sys
from decimal import Decimal
from fractions import Fraction
from importlib.metadata import version

EXPECTED_TOOLS = __EXPECTED_TOOLS__


def check_identity(actual_python=None, distribution_version=None):
    actual_python = actual_python or ".".join(map(str, sys.version_info[:3]))
    actual_version = distribution_version if distribution_version is not None else version("klayout")
    expected_python = EXPECTED_TOOLS["python"]
    policy = expected_python.get("version_match", "exact")
    observed = actual_python if policy == "exact" else ".".join(actual_python.split(".")[:2])
    if policy not in ("exact", "major.minor") or observed != expected_python["version"]:
        raise ValueError("Reference helper Python version mismatch")
    if actual_version != EXPECTED_TOOLS["klayout_version"]:
        raise ValueError("Reference helper KLayout distribution version mismatch")
    return dict(python_version=actual_python, distribution_version=actual_version,
                admitted_wheel=EXPECTED_TOOLS["wheel"], archive_rehashed=False)


def reject_duplicate_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('Duplicate reference key: ' + key)
        result[key] = value
    return result


def load_reference(path):
    spec = json.loads(Path(path).read_text(), object_pairs_hook=reject_duplicate_keys,
                      parse_float=Decimal, parse_constant=lambda value: (_ for _ in ()).throw(ValueError('NON_NUMERIC: '+value)))
    if not isinstance(spec, dict) or type(spec.get('schema_version')) is not int or spec['schema_version'] not in (1, 2):
        raise ValueError('Invalid reference schema')
    fields = {'schema_version', 'circuit', 'expected_nets'}
    if spec['schema_version'] == 2:
        fields.add('devices')
    if set(spec) != fields:
        raise ValueError('Invalid reference fields')
    identifier = re.compile(r'[A-Za-z][A-Za-z0-9_]*')
__BUS_BIT_PATTERN__    if not isinstance(spec['circuit'], str) or not identifier.fullmatch(spec['circuit']):
        raise ValueError('Invalid reference circuit')
    groups = spec['expected_nets']
    if not isinstance(groups, list) or not groups:
        raise ValueError('Expected a nonempty net partition')
    seen = set()
    for group in groups:
        if not isinstance(group, list) or not group:
            raise ValueError('Empty or invalid reference net')
        for label in group:
            if __INVALID_LABEL__:
                raise ValueError('Invalid or duplicate reference label')
            seen.add(label)
    if spec["schema_version"] == 2:
        validate_devices(spec, seen, identifier)
    return spec


def build_reference(spec, db, public=None):
    reference = db.Netlist()
    circuit = db.Circuit()
    circuit.name = spec['circuit']
    reference.add(circuit)
    by_label = {}
    for labels in spec['expected_nets']:
        name = ','.join(sorted(labels))
        if public is not None:
            label, = labels  # Flattened CDL has one label per net.
            name = public.get(label, '@'+label)
        net = circuit.create_net(name)
        for label in sorted(labels):
            by_label[label] = net
            if public is None or label in public:
                pin_name = label if public is None else public[label]
                circuit.connect_pin(circuit.create_pin(pin_name), net)
    add_reference_devices(spec, reference, circuit, db, by_label)
    return reference


def main():
    if len(sys.argv) not in (2, 3):
        raise ValueError('Supply a partition file and optionally a mixed CDL label map')
    spec = load_reference(sys.argv[1])
    identity = check_identity()
    sys.stderr.write('ZPDK45_REFERENCE_IDENTITY ' + json.dumps(identity, sort_keys=True) + '\n')
    import klayout.db as db  # Native geometry only; existing pinned package.
    public = None
    if len(sys.argv) == 3:
        public = {flat: name for name, flat in json.loads(Path(sys.argv[2]).read_text()).items()}
    sys.stdout.write(build_reference(spec, db, public).to_s())


if __name__ == '__main__':
    main()
'''


def reference_base(*, allow_bus_labels=True):
    """Keep the installed validator byte-identical in earlier kits."""
    pattern = ''
    invalid_label = 'not isinstance(label, str) or not identifier.fullmatch(label) or label in seen'
    if allow_bus_labels:
        pattern = r"    bus_bit = re.compile(r'[A-Za-z_$][A-Za-z0-9_$/]*\[[0-9]+\]')" + '\n'
        invalid_label = """(not isinstance(label, str) or label in seen or
                    not (identifier.fullmatch(label) or
                         spec['schema_version'] == 2 and bus_bit.fullmatch(label)))"""
    return _REFERENCE_TEMPLATE.replace('__BUS_BIT_PATTERN__', pattern).replace('__INVALID_LABEL__', invalid_label)


REFERENCE_BASE = reference_base()


def physical_lines(text):
    """Split SPICE cards on LF or CRLF and reject other line separators."""
    text = text.replace('\r\n', '\n')
    if re.search(r'[\r\f\v\x1c-\x1e\u0085\u2028\u2029]', text):
        raise ValueError('INVALID_NETLIST_LINE_SEPARATOR')
    return text.split('\n')


def logical_lines(text):
    cards = []
    for raw in physical_lines(text):
        line = raw.strip()
        if not line or line.startswith(('*', '//', ';', '$')):
            continue
        if line.startswith('+'):
            if not cards:
                raise ValueError('ORPHAN_CONTINUATION')
            cards[-1].append(line[1:].strip())
        else:
            cards.append([line])
    lines = []
    for parts in cards:
        # A quoted field may span physical lines, but a comment ends at the
        # physical newline. Keep newlines until quotes and comments are read.
        uncommented = INLINE_COMMENT.sub(r'\1', '\n'.join(parts))
        lines.append(' '.join(part for line in uncommented.split('\n') if (part := line.strip())))
    return lines


def card_words(line):
    if re.match(r'[mx]|\.subckt\b', line, re.I):
        return re.findall(r'''"[^"]*"|'[^']*'|[^\s(),=]+=\S+|[^\s(),]+''', line)
    return re.findall(r'''"[^"]*"|'[^']*'|\S+''', line)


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
    from generators.klayout import lvs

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


def subcircuit_call(words):
    """Return the parameter boundary and positional target of an X card."""
    split = next((i for i, word in enumerate(words) if '=' in word), len(words))
    return split, words[split-1].lower() if split >= 2 else None


def reject_library_card(words, guarded):
    """Reject library definitions and selector diagnostics before ignoring cards."""
    tag = words[0].lower()
    if tag == '.include' and len(words) > 1:
        target = words[1].strip('"\'')
        for diagnostic in ('ZPDK45 selector conflict:', 'ZPDK45 unsupported mixed Vt section'):
            if target == diagnostic or target.startswith(diagnostic + ' '):
                raise ValueError(diagnostic)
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
    from generators.klayout import lvs

    helper = lvs.REFERENCE_HELPER
    if Path(root) != ROOT and (Path(root)/'tech').is_dir():
        helper = lvs.reference_helper(lvs.load_tech(Path(root)/'tech'), allow_bus_labels=True)
    ns = {'__name__': 'netlist_reference_validation'}
    exec(compile(helper.replace('__EXPECTED_TOOLS__', '{}'), 'zpdk45_reference.py', 'exec'), ns)
    return ns


def passive(words, contracts):
    """Read flat passive subcircuit calls with plain-decimal drawn parameters.

    The X prefix denotes a subcircuit call; the remaining name is the device
    identity in the flat reference (for example XRES becomes RES). Keep the
    prefix for numeric names such as X1 to satisfy the schema's identifier rule.
    """
    first_parameter, kind = subcircuit_call(words)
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
    active = False
    found = False
    ended = False
    devices, ignored = [], []
    # SPICE spelling of each X-derived device, whose short name may collide.
    wrapped = {}
    # Keep the first spelling and discovery order with a case-insensitive key.
    nets = {}
    names = set()
    for line in logical_lines(text):
        words = card_words(line)
        tag = words[0].lower()
        reject_library_card(words, guarded)
        if tag == '.subckt':
            if found or len(words) < 3 or words[1].lower() != cell.lower():
                raise ValueError('EXPECTED_ONE_SELECTED_SUBCKT')
            cell = words[1]
            ports = words[2:]
            port_keys = {p.lower() for p in ports}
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
        spelling = words[0]
        if tag.startswith('x'):
            split, target = subcircuit_call(words)
            contract = guarded.get(target)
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
            if 'gnd' not in port_keys and any(net.lower() == 'gnd' for net in nodes):
                raise ValueError('IMPLICIT_SUBCKT_GND')
            connections = [nets.setdefault(net.lower(), net) for net in nodes]
            instance['terminals'] = dict(zip(terminals, connections))
            wrapped[len(devices)] = spelling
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
        if 'gnd' not in port_keys and any(net.lower() == 'gnd' for net in words[1:5]):
            raise ValueError('IMPLICIT_SUBCKT_GND')
        connections = [nets.setdefault(net.lower(), net) for net in words[1:5]]
        if guarded_mos:
            wrapped[len(devices)] = spelling
        devices.append(dict(name=words[0], device=contract['name'],
                            terminals=dict(zip((t['name'] for t in contract['terminals']), connections)),
                            parameters=supplied))
    if not found or not ended or active:
        raise ValueError('MISSING_SUBCKT_OR_ENDS' if found else TOP_LEVEL_HINT)
    # An X card drops its prefix (XRES -> RES) unless that name collides, with
    # case folded, with another device (M1 and XM1): then the SPICE spelling stays.
    while True:
        counts = Counter(device['name'].lower() for device in devices)
        clashes = [index for index in wrapped
                   if counts[devices[index]['name'].lower()] > 1 and devices[index]['name'] != wrapped[index]]
        if not clashes:
            break
        for index in clashes:
            devices[index]['name'] = wrapped[index]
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
    with Path(path).open(encoding='utf-8', newline='') as stream:
        return parse(stream.read(), cell)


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
    definitions, ignored = {}, []
    active = None
    for line in logical_lines(text):
        words = card_words(line)
        tag = words[0].lower()
        reject_library_card(words, guarded)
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
    # Each encoded component has at least one full byte. H0 through HF
    # cannot be scoped labels, while names such as H61 remain reserved.
    if any(SCOPED_NAME.fullmatch(p) for p in top_ports):
        raise ValueError('TOP_PORT_SCOPED_NAME_COLLISION')
    # Top-level internal nets keep their first-seen spelling (case-insensitive).
    top_nets = {label: label for label in top_labels}
    def scoped(path, value):
        label = hierarchy_name(path, value)
        if label.lower() in top_nets:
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
            if value.lower() == 'gnd' and 'gnd' not in bindings:
                raise ValueError('IMPLICIT_SUBCKT_GND')
            if value.lower() in bindings:
                return bindings[value.lower()]
            if not path:
                if SCOPED_NAME.fullmatch(value):
                    raise ValueError('TOP_PORT_SCOPED_NAME_COLLISION')
                return top_nets.setdefault(value.lower(), value)
            return scoped(path, value)
        seen = set()
        for words in body:
            tag = words[0].lower()
            if tag in seen:
                raise ValueError('DUPLICATE_INSTANCE')
            seen.add(tag)
            if tag.startswith('x'):
                instance_name(words[0])
                split, target = subcircuit_call(words)
                if target is None:
                    raise ValueError('MALFORMED_INSTANCE')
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
                output.append(' '.join(['X' + hierarchy_name(path, tag),
                                        *map(node, words[1:split-1]), *words[split-1:]]))
            elif tag.startswith('m'):
                if len(words) < 6:
                    raise ValueError('MALFORMED_MOS')
                output.append(' '.join(['M' + hierarchy_name(path, tag),
                                        *map(node, words[1:5]), *words[5:]]))
            else:
                raise ValueError('NOT_SUPPORTED_ELEMENT_OR_HIERARCHY')
    expand(cell.lower(), (), top_ports, ())
    return '\n'.join(['.subckt '+name+' '+' '.join(top_ports), *output, '.ends '+name])+'\n', ignored


def parse_hierarchical(text, cell, root=ROOT, *, kit=None):
    """Add hierarchy while preserving byte-equal results for flat callers."""
    # The legacy route retains every flat error token and ignored-card order.
    cards = [card_words(line) for line in logical_lines(text)]
    headers = [words[1].lower() for words in cards
               if len(words) > 1 and words[0].lower() == '.subckt']
    if len(headers) <= 1 and not any(
            subcircuit_call(words)[1] in headers
            for words in cards if words[0].lower().startswith('x')):
        return parse(text, cell, root, kit=kit)
    flat, ignored = flatten(text, cell, root, kit=kit)
    spec, _ = parse(flat, cell, root, kit=kit)
    return spec, ignored


def load_hierarchical(path, cell):
    with Path(path).open(encoding='utf-8', newline='') as stream:
        return parse_hierarchical(stream.read(), cell)
