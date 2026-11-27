# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Inputs of the HVT default query, fit, measurement and replay.

config.device_range reads the two core W/L ranges on import. model_spec
uses contracts.load_contracts, which follows interface and parameter
references and checks MOS names, terminals, layers, limits and grids.
hvt_rules.threshold_rules builds the marker drawings and replaces the
base coverage rule. tapvia.Inputs loads the grid, database unit and
stack table, and resolves well, implant and tap expressions.

criteria.load_fit_target checks the frozen target bytes. The defaults
entry point and the replay use the tool lock. The pMOS verify-only
checkpoints have a separate selector beside their launcher.
"""
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import sysconfig

ROOT = Path(__file__).resolve().parents[3]
FROZEN = 'models/targets/hvt/'
CRITERIA = 'checks/models/hvt/criteria.py'


def declared(polarity):
    """The fixed declaration shared by the original fit and its replays."""
    if polarity not in ('n', 'p'):
        raise ValueError(f'unknown polarity {polarity}')
    return (
        FROZEN + polarity + 'mos.json', FROZEN + 'SHA256SUMS', CRITERIA,
        'sources/ngspice-44.2-bsim4-oxide.json', 'env/tools.lock.json',
        'env/python_requirement.py', 'models/fit/__init__.py',
        *(f'models/fit/{module}.py' for module in
          ('config', 'spice', 'measure', 'scoring', 'physical_oxide')),
        *(f'models/fit/hvt/{module}.py' for module in
          ('__init__', '__main__', 'inputs', 'nominal')),
        *(f'generators/pcells/{module}.py' for module in
          ('__init__', 'contracts', 'hvt_rules', 'tapvia', 'mos', 'passive')),
        *(f'tech/{name}.json' for name in ('rules', 'layers', 'stack', 'hvt')),
        # The contract resolver checks all public device names for collisions.
        *(f'devices/{name}.json' for name in (
            'cap_mom', 'dio_np', 'dio_pn', 'guard_ring', 'nfet_core', 'pfet_core',
            'res_poly', 'tap', 'var_nmos', 'via_stack', 'hvt/nfet_hvt', 'hvt/pfet_hvt')),
    )


def current_paths(paths):
    # The new public name enters the same MOS name-collision check. It was
    # absent when the original rounds declared their repository inputs.
    return tuple(dict.fromkeys((*paths, 'devices/ind_spiral.json')))


def guard_repository(paths, output, executable):
    """Allow declared inputs, the Python runtime, and this run's new output."""
    permitted = {ROOT / name for name in paths}
    if any(path.resolve() != path for path in permitted):
        raise ValueError('symlink in HVT input list')
    permitted.add(executable)
    stdlib = {Path(sysconfig.get_path(kind)).resolve() for kind in ('stdlib', 'platstdlib')}

    def check(event, args):
        if event != 'open' or not isinstance(args[0], (bytes, str)):
            return
        path = Path(os.fsdecode(args[0])).resolve()
        if path.is_relative_to(output):
            return
        if not args[2] & (os.O_WRONLY | os.O_RDWR | os.O_CREAT):
            if path in permitted:
                return
            if (path.suffix in ('.py', '.pyc', '.so') and 'site-packages' not in path.parts
                    and any(path.is_relative_to(folder) for folder in stdlib)):
                return
        # Import machinery falls back from a refused project bytecode cache to source.
        raise PermissionError(f'unlisted HVT fit input or output: {path.name}')

    sys.addaudithook(check)


def field_digest(fields):
    data = json.dumps(fields, sort_keys=True, separators=(',', ':'), allow_nan=False)
    return hashlib.sha256(data.encode()).hexdigest()


def _pick(record, keys):
    """Preserve the distinction between an absent optional field and JSON null."""
    return {key: record[key] for key in keys if key in record}


def _device(doc, name):
    # load_contracts checks the *entire* HVT declaration's key set. Other
    # public devices participate in name collision and MOS model discovery.
    if name.startswith('devices/hvt/'):
        return doc
    if 'spice_model' not in doc:
        return {'name': doc['name']}
    selected = _pick(doc, ('name', 'spice_model', 'interface_from', 'spice_wrapper', 'threshold'))
    if 'interface_from' not in doc:
        selected.update(_pick(doc, ('range_policy', 'width_semantics', 'layers')))
        selected['terminals'] = [_pick(t, ('name', 'layer')) for t in doc['terminals']]
        selected['parameters'] = {
            key: spec if 'reference' in spec else _pick(spec, ('type', 'unit', 'min', 'max', 'grid'))
            for key, spec in doc['parameters'].items()}
    return selected


def _unique(keys, message):
    if len(keys) != len(set(keys)):
        raise ValueError(message)


def _threshold_fields(extension):
    hvt_rules = []
    for rule in extension['rules']:
        fields = _pick(rule, ('id', 'kind', 'layers', 'relative_to', 'value', 'unit', 'supersedes'))
        if rule['kind'] == 'whole_gate_single_marker':
            fields.update(_pick(rule, ('device_markers', 'excluded_layers', 'other_marker_overlap_allowed')))
        fields['provenance'] = _pick(rule['provenance'], ('class', 'justification'))
        hvt_rules.append(fields)

    return dict(schema_version=extension['schema_version'], markers=extension['markers'], rules=hvt_rules)


def _base_fields(doc, extension):
    rules = doc['rules']
    ids = [r['id'] for r in rules]
    _unique(ids, 'tech/rules.json: Duplicate rule ID')
    _unique(ids + [r['id'] for r in extension['rules']], 'tech/rules.json or tech/hvt.json: Duplicate rule ID')
    # Inputs.rule("GRID.1") and the base rule replaced by threshold_rules.
    replaced = {h['supersedes'] for h in extension['rules'] if 'supersedes' in h}
    return {'rules': [_pick(r, ('id', 'unit', 'value')) if r['id'] == 'GRID.1' else {'id': r['id']}
                      for r in rules if r['id'] == 'GRID.1' or r['id'] in replaced]}


def _layer_fields(layers, extension, devices):
    # threshold_rules builds its drawing index for every physical layer.
    # An unrelated entry may change freely, but still needs a drawing.
    if any('drawing' not in row['purposes'] for row in layers['layers']):
        raise ValueError('tech/layers.json: missing drawing datatype')
    _unique([(r['gds_layer'], datatype) for r in layers['layers'] for datatype in r['purposes'].values()],
            'tech/layers.json: Duplicate GDS layer/datatype pair')
    _unique([r['name'] for r in layers['layers']], 'tech/layers.json: Duplicate layer name')
    used = set(extension['markers'].values())
    for doc in devices.values():
        used.update(doc.get('layers', ()))
        used.update(t['layer'] for t in doc.get('terminals', ()))
    for rule in extension['rules']:
        for key in ('layers', 'relative_to', 'excluded_layers'):
            used.update(rule.get(key, ()))
    derived = []
    for row in layers['derived']:
        if row['name'] in ('well', 'implant', 'ptap', 'ntap'):
            derived.append(_pick(row, ('name', 'expression')))
            used.update(row['expression'].split()[::2])
        elif row['name'] in used:
            derived.append({'name': row['name']})
    drawings = [dict(name=r['name'], gds_layer=r['gds_layer'], purposes={'drawing': r['purposes']['drawing']})
                for r in layers['layers'] if r['name'] in used]
    return dict(database_unit_nm={'value': layers['database_unit_nm']['value']}, layers=drawings, derived=derived)


def tool_fields(lock):
    entries = {}
    for tool in lock['inputs']:
        name = tool['name']
        if name in ('ngspice', 'python', 'numpy', 'scipy'):
            if name in entries:
                raise ValueError('env/tools.lock.json: duplicate ' + name)
            keys = ('version', 'filename', 'sha256') if name in ('numpy', 'scipy') else ('version',)
            entries[name] = {key: tool[key] for key in keys}
    return entries


def check_versions(banner, *, root=ROOT):
    lock = tool_fields(json.loads((root / 'env/tools.lock.json').read_bytes()))
    python = lock['python']['version']
    if '%d.%d' % sys.version_info[:2] != python:
        raise ValueError(f'pinned Python {python} required')
    version = lock['ngspice']['version']
    match = re.search(r'^\s*(?:\*\*\s*)?ngspice[-\s]+([^\s:]+)', banner, re.M | re.I)
    if not match or match[1] != version:
        raise ValueError(f'pinned ngspice {version} required')
    return version


def start_simulator(executable, output, *, root=ROOT):
    """Check the actual simulator and interpreter before the first HVT deck."""
    from models.fit.spice import Simulator
    sim = Simulator(option='hvt', scratch=output, execution_log=output / 'executions.jsonl')
    sim.executable = executable
    banner = sim.version()
    return sim, banner, check_versions(banner, root=root)


def selected_fields(data):
    def select(name, reader, *args):
        try:
            return reader(data[name], *args)
        except (KeyError, TypeError, AttributeError) as exc:
            raise ValueError(f'invalid HVT input {name}: {exc}') from exc

    devices = {name: select(name, _device, name) for name in data if name.startswith('devices/')}
    extension = select('tech/hvt.json', _threshold_fields)
    # Inputs opens stack.rows, but no MOS contract traverses a stack row.
    # The admitted oxide definitions were read when establishing the method.
    oxide = 'sources/ngspice-44.2-bsim4-oxide.json'
    return {**devices, 'tech/hvt.json': extension,
            'tech/rules.json': select('tech/rules.json', _base_fields, extension),
            'tech/layers.json': select('tech/layers.json', _layer_fields, extension, devices),
            'tech/stack.json': {'rows': []} if 'rows' in data['tech/stack.json'] else {},
            oxide: select(oxide, _pick, ('provides',)),
            'env/tools.lock.json': select('env/tools.lock.json', tool_fields)}


def inventory(paths, polarity, *, root=ROOT):
    target = FROZEN + polarity + 'mos.json'
    sums = FROZEN + 'SHA256SUMS'
    paths = current_paths(paths)
    # Match load_contracts' two directory scans before it can open an
    # undeclared contract. A new public name participates in collision checks.
    devices = root / 'devices'
    discovered = {str(path.relative_to(root)) for folder in (devices, devices / 'hvt')
                  for path in folder.glob('*.json')}
    if extra := discovered.difference(paths):
        raise ValueError('unlisted HVT contract: ' + ', '.join(sorted(extra)))
    hashes, data, frozen = {}, {}, {}
    for name in paths:
        raw = (root / name).read_bytes()
        if name == sums:
            frozen = {path: digest for digest, path in (line.split() for line in raw.decode().splitlines())
                      if path in (target, CRITERIA)}
            hashes[name] = field_digest(frozen)
        elif name.endswith('.json') and name != target:
            try:
                data[name] = json.loads(raw)
            except ValueError as exc:
                raise ValueError(f'invalid HVT input {name}: {exc}') from exc
        else:
            # load_fit_target verifies every byte of its frozen target.
            hashes[name] = hashlib.sha256(raw).hexdigest()
    for name in (target, CRITERIA):
        if hashes[name] != frozen.get(name):
            raise ValueError(f'stale frozen input {name} against {sums}')
    fields = selected_fields(data)
    if fields.keys() != data.keys():
        raise ValueError(f'unclassified HVT data files: {fields.keys() ^ data.keys()}')
    hashes.update({name: field_digest(values) for name, values in fields.items()})
    return hashes


def verify_inventory(expected, polarity, *, root=ROOT):
    actual = inventory(declared(polarity), polarity, root=root)
    for name in sorted(expected.keys() | actual.keys()):
        if actual.get(name) != expected.get(name):
            raise ValueError(f'stale HVT input {name}')
