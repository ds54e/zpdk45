# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exercise the accepted HVT records with perturbed inputs and the real readers."""
import ast
from collections import Counter
from fnmatch import fnmatchcase
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest
from unittest.mock import patch

from generators.pcells.tapvia import Inputs
from models.fit import config
from models.fit.hvt import inputs
from models.fit.log.hvt.p.guard import plan_fields, result_fields, verification_inputs
from models.fit.spice import Simulator


ENTRY_POINT = 'models/fit/hvt/__main__.py'
INPUTS_MODULE = 'models/fit/hvt/inputs.py'
TOOL_LOCK = 'env/tools.lock.json'
REVIEW_FIELDS = ('The reviewer of the table change must check every further field '
                 'when an existing FIELD_PINS key is reused.')

# Reads outside the field selectors. The manifests define the pins and the
# directory scans discover names, neither of which reads a JSON field.
OUTSIDE_FIELD_PINS = {
    'frozen HVT target bytes',
    'source and runtime bytes',
    'replay manifests',
    'directory entries',
    'Landlock descriptor',
    'run data',
    'layout only',
    'SVT only',
    'deferred temperature check',
}
INVENTORY_FIELDS = ('layers, base rules, stack header, threshold rules, device contracts, tool lock, '
                    'oxide source, frozen HVT target bytes, source and runtime bytes')

# Each row gives the scope, the data consumed, and the call expressions for
# one read. Keep both the open and the parser visible, including split reads.
# Names in FIELD_PINS refer to fields checked against the production selectors.
READ_SITES = {
    'checks/models/hvt/criteria.py': [
        ('load_fit_target', 'frozen HVT target bytes', '(root / expected).read_bytes()', 'json.loads(data)'),
    ],
    'generators/pcells/contracts.py': [
        ('load_contracts', 'layers, base rules, stack header', 'Inputs(root)'),
        ('load_contracts', 'layers, base rules, threshold rules', 'threshold_rules(inputs)'),
        ('load_contracts', 'directory entries', "folder.glob('*.json')"),
        ('load_contracts', 'device contracts', 'path.read_text()', 'json.loads(path.read_text())'),
    ],
    'generators/pcells/hvt_rules.py': [
        ('load_rules', 'layers, base rules, stack header', 'Inputs(root)'),
        ('load_rules', 'layout only', 'effective_rules(Inputs(root))'),
        ('effective_rules', 'layout only',
         "threshold_rules(inputs, extensions['hvt.json'] if extensions is not None else None)",
         "(inputs.root / 'tech/thkox.json').read_text()", "json.loads((inputs.root / 'tech/thkox.json').read_text())"),
        ('threshold_rules', 'threshold rules', "(inputs.root / 'tech/hvt.json').read_text()",
         "json.loads((inputs.root / 'tech/hvt.json').read_text())"),
    ],
    'generators/pcells/mos.py': [
        ('mos', 'layout only', 'Inputs(root)'),
        ('mos', 'layout only', 'load_contracts(root)'),
        ('mos', 'layout only', 'threshold_rules(inputs)'),
        ('mos', 'layout only', 'inputs.parameters(device, supplied)'),
    ],
    'generators/pcells/passive.py': [
        ('res_poly', 'layout only', 'Inputs(root)'),
        ('res_poly', 'layout only', "inputs.parameters('res_poly', dict(W=W, L=L))"),
        ('var_nmos', 'layout only', 'Inputs(root)'),
        ('var_nmos', 'layout only',
         "(inputs.root / 'devices/var_nmos.json').read_text()",
         "json.loads((inputs.root / 'devices/var_nmos.json').read_text())"),
        ('_diode', 'layout only', 'DiodeInputs(root)'),
        ('_diode', 'layout only', 'inputs.parameters(device, dict(W=W, L=L))'),
        ('PassiveInputs.__init__', 'layout only',
         "(self.root / 'devices/cap_mom.json').read_text()",
         "json.loads((self.root / 'devices/cap_mom.json').read_text())"),
        ('cap_mom', 'layout only', 'PassiveInputs(root, bottom, top)'),
        ('cap_mom', 'layout only',
         "inputs.parameters('cap_mom', dict(bottom=bottom, top=top, fingers=fingers, L=L))"),
    ],
    'generators/pcells/tapvia.py': [
        ('Inputs.__init__', 'layers', "(root / 'tech/layers.json').read_text()",
         "json.loads((root / 'tech/layers.json').read_text())"),
        ('Inputs.__init__', 'base rules', "(root / 'tech/rules.json').read_text()",
         "json.loads((root / 'tech/rules.json').read_text())"),
        ('Inputs.__init__', 'stack header', "(root / 'tech/stack.json').read_text()",
         "json.loads((root / 'tech/stack.json').read_text())"),
        ('Inputs.parameters', 'layout only',
         "(self.root / f'devices/{name}.json').read_text()", "json.loads((self.root / f'devices/{name}.json').read_text())"),
        ('tap', 'layout only', 'Inputs(root)',
         "inputs.parameters('tap', {'kind': kind, 'W': W, 'L': L})"),
        ('via_stack', 'layout only', 'Inputs(root)',
         "inputs.parameters('via_stack', dict(bottom=bottom, top=top, rows=rows, columns=columns))"),
        ('guard_ring', 'layout only', 'Inputs(root)',
         "inputs.parameters('guard_ring', dict(kind=kind, inner_W=inner_W, inner_L=inner_L, ring_width=ring_width))"),
    ],
    'models/fit/config.py': [
        ('device_range', 'core ranges', "(ROOT / 'devices' / name).read_text()",
         "json.loads((ROOT / 'devices' / name).read_text())"),
        ('<module>', 'core ranges', 'device_range()'),
        ('target_rows', 'SVT only',
         "(ROOT / 'models/targets' / ('nmos.json' if polarity == 'n' else 'pmos.json')).read_text()",
         "json.loads((ROOT / 'models/targets' / ('nmos.json' if polarity == 'n' else 'pmos.json')).read_text())"),
        ('fixed_inputs', 'SVT only', 'target_rows(polarity)'),
        ('input_audit', 'SVT only', 'target_rows(polarity)'),
        ('_hvt_contracts', 'device contracts', 'load_contracts(root)'),
        ('model_spec', 'device contracts', '_hvt_contracts(ROOT)'),
        ('_width_option', 'SVT only',
         "(ROOT / 'devices').glob('*.json')", 'path.read_text()', 'json.loads(path.read_text())'),
    ],
    ENTRY_POINT: [
        ('main', INVENTORY_FIELDS, 'inputs.inventory(paths, p)'),
        ('main', 'Python version', "(inputs.ROOT / 'env/tools.lock.json').read_text()",
         "json.loads((inputs.ROOT / 'env/tools.lock.json').read_text())",
         "python_version = next(item['version'] for item in lock['inputs'] if item['name'] == 'python')"),
        ('main', 'frozen HVT target bytes', 'target(p)'),
        ('main', 'source and runtime bytes', 'executable.read_bytes()'),
    ],
    INPUTS_MODULE: [
        ('check_versions', 'tool lock', "(root / 'env/tools.lock.json').read_bytes()",
         "json.loads((root / 'env/tools.lock.json').read_bytes())",
         "python = lock['python']['version']", "version = lock['ngspice']['version']"),
        ('start_simulator', 'tool lock', 'check_versions(banner, root=root)'),
        ('inventory', 'directory entries', "folder.glob('*.json')"),
        ('inventory', INVENTORY_FIELDS, '(root / name).read_bytes()', 'json.loads(raw)'),
        ('verify_inventory', INVENTORY_FIELDS, 'inventory(declared(polarity), polarity, root=root)'),
    ],
    'models/fit/hvt/nominal.py': [
        ('target', 'frozen HVT target bytes', "criteria.load_fit_target(name, criteria.TARGETS / 'hvt' / (name + '.json'), root=root)"),
        ('measure', 'frozen HVT target bytes', 'target(polarity)'),
        ('score', 'frozen HVT target bytes', 'target(polarity)'),
    ],
    'models/fit/log/hvt/n/replay.py': [
        ('restrict.grant', 'Landlock descriptor', 'os.open(path, os.O_PATH | os.O_CLOEXEC)'),
        ('main.digest', 'source and runtime bytes', "open(path, 'rb')", "hashlib.file_digest(handle, 'sha256')"),
        ('main', 'replay manifests', "open(path.join(here, 'inputs.toml'), 'rb')", 'tomllib.load(handle)'),
        ('main', 'source and runtime bytes', 'digest(launcher)', 'digest(shim)', 'digest(source)'),
        ('main', INVENTORY_FIELDS, "inputs.verify_inventory({k: v for k, v in manifest['repo'].items() if k not in local}, 'n')"),
        ('main', 'tool lock', 'inputs.start_simulator(executable, output)'),
    ],
    'models/fit/log/hvt/n/solve.py': [
        ('prepare', 'frozen HVT target bytes', "nominal.target('n')"),
        ('fit.measure', 'run data', "tracefile.open('a')"),
    ],
    'models/fit/log/hvt/p/fit.py': [
        ('solve', 'run data', 'trace.read_text()', 'json.loads(line)'),
        ('solve', 'run data', 'trace.read_bytes()'),
        ('log_sample', 'run data', "trace.open('a')"),
        ('write_rows', 'run data', "path.open('w', newline='')"),
        ('fit', 'frozen HVT target bytes', "nominal.target('p')"),
        ('fit', 'run data', "(folder / 'default.cir').read_bytes()"),
        ('verify', 'frozen HVT target bytes', "nominal.target('p')"),
    ],
    'models/fit/log/hvt/p/guard.py': [
        ('restrict.allow', 'Landlock descriptor', 'os.open(path, os.O_PATH | os.O_CLOEXEC)'),
        ('restrict', 'directory entries', 'os.listdir(private_tmp)'),
        ('verification_inputs.checked', 'verification checkpoints', '(location / filename).read_bytes()',
         'json.loads((location / filename).read_bytes())'),
        ('verification_inputs', 'verification checkpoints', "checked('results.json', result_fields)",
         "checked('starts.json', plan_fields, results)"),
        ('main', 'replay manifests', "open(path.join(here, 'verify-inputs.json'), 'rb')", 'json.load(handle)'),
        ('main', 'source and runtime bytes', "open(source, 'rb')", "hashlib.file_digest(handle, 'sha256')"),
        ('main', INVENTORY_FIELDS,
         "declared.verify_inventory({k: v for k, v in inventory['sha256'].items() if not k.startswith('$') and k not in local_inputs}, 'p')"),
        ('main', 'verification checkpoints', 'verification_inputs(location, extra)'),
        ('main', 'tool lock', 'declared.start_simulator(exe, output)'),
        ('main', 'source and runtime bytes', "runpy.run_path(str(location / 'fit.py'))"),
    ],
    'models/fit/scoring.py': [
        ('targets', 'SVT only', 'path.read_text()', 'json.loads(path.read_text())'),
        ('target_blob', 'SVT only',
         "(ROOT / 'models/targets' / ('nmos.json' if polarity == 'n' else 'pmos.json')).read_bytes()"),
        ('assess_all', 'SVT only', 'targets(polarity)'),
        ('residual_audit', 'SVT only', 'targets(polarity)', 'targets(polarity)'),
        ('physical_residual', 'deferred temperature check', 'targets(polarity)'),
    ],
    'models/fit/spice.py': [
        ('Simulator._record_execution', 'run data', "self.execution_log.open('a')"),
        ('Simulator.execute', 'run data', 'np.loadtxt(file, skiprows=1, ndmin=2)'),
    ],
}


# Slash paths describe the selected JSON, with lists addressed by row ID,
# name or index. Containers such as stack.rows can be pinned for presence
# alone. The runtime reader test below covers discovery and validation over
# rows that may be added or changed without changing their selected values.
FIELD_PINS = {
    'layers': {
        'tech/layers.json': (
            'database_unit_nm/value', 'derived/gate/name',
            *(f'derived/{name}/{field}' for name in ('well', 'implant', 'ptap', 'ntap')
              for field in ('name', 'expression')),
            *(f'layers/{name}/{field}' for name in ('active', 'pwell', 'nwell', 'nimplant', 'pimplant',
                                                   'vtg', 'vth', 'thkox', 'poly', 'contact', 'metal1')
              for field in ('name', 'gds_layer', 'purposes/drawing')),
        ),
    },
    'base rules': {'tech/rules.json': ('rules', 'rules/GRID.1/id', 'rules/GRID.1/value', 'rules/GRID.1/unit',
                                    'rules/PRJ.VTG.1/id')},
    'stack header': {'tech/stack.json': ('rows',)},
    'threshold rules': {
        'tech/hvt.json': (
            'schema_version', 'markers/svt', 'markers/hvt',
            *(f'rules/{rule}/{field}' for rule in ('PRJ.VTH.1', 'PRJ.VTH.2', 'PRJ.VTH.3', 'PRJ.VT.1')
              for field in ('id', 'kind', 'layers', 'value', 'unit', 'provenance/class', 'provenance/justification')),
            *(f'rules/{rule}/relative_to' for rule in ('PRJ.VTH.2', 'PRJ.VTH.3', 'PRJ.VT.1')),
            'rules/PRJ.VT.1/supersedes', 'rules/PRJ.VT.1/device_markers/var_nmos',
            'rules/PRJ.VT.1/excluded_layers', 'rules/PRJ.VT.1/other_marker_overlap_allowed',
        ),
    },
    'device contracts': {
        'devices/*.json': ('name',),
        'devices/?fet_core.json': (
            'spice_model', 'range_policy', 'width_semantics', 'layers',
            *(f'terminals/{name}/{field}' for name in 'DGSB' for field in ('name', 'layer')),
            *(f'parameters/{axis}/{field}' for axis in ('W', 'L', 'NF', 'M')
              for field in ('type', 'unit', 'min', 'max', 'grid')),
            'parameters/W/grid/rule', 'parameters/L/grid/rule',
        ),
        'devices/hvt/?fet_hvt.json': ('schema_version', 'interface_from', 'threshold', 'spice_model', 'spice_wrapper'),
    },
    'core ranges': {'devices/?fet_core.json': tuple(f'parameters/{axis}/{bound}'
                                                   for axis in 'WL' for bound in ('min', 'max'))},
    'Python version': {'env/tools.lock.json': ('python/version',)},
    'tool lock': {'env/tools.lock.json': ('python/version', 'ngspice/version',
                                         *(f'{tool}/{field}' for tool in ('numpy', 'scipy')
                                           for field in ('version', 'filename', 'sha256')))},
    'oxide source': {'sources/ngspice-44.2-bsim4-oxide.json': ('provides',)},
    'verification checkpoints': {
        'models/fit/log/hvt/p/starts.json': ('tools', 'starts/*/defaults_sha256'),
        'models/fit/log/hvt/p/results.json': (
            '*/status', '*/loss', '*/start', '*/parameters', '*/measurements', '*/failed_rows',
            '*/row_residuals', '*/objective_row_residuals', '*/physical', '*/physical_residuals', '*/residuals',
        ),
    },
}


FILE_READERS = {
    'read', 'readline', 'readlines', 'read_text', 'read_bytes', 'open', 'load', 'loads', 'loadtxt',
    'glob', 'iterdir', 'listdir', 'file_digest', 'run_path',
    # Project readers that callers can use without opening a file themselves.
    'Inputs', 'DiodeInputs', 'PassiveInputs', 'load_contracts', 'threshold_rules', 'effective_rules', 'load_rules',
    'device_range', '_hvt_contracts', 'target', 'load_fit_target', 'target_rows', 'targets', 'target_blob',
    'inventory', 'verify_inventory', 'check_versions', 'start_simulator', 'verification_inputs', 'digest',
}


def json_source(node):
    if not isinstance(node, ast.Call) or ast.unparse(node.func) != 'json.loads' or not node.args:
        return None
    raw = node.args[0]
    if not (isinstance(raw, ast.Call) and isinstance(raw.func, ast.Attribute)
            and raw.func.attr in ('read_text', 'read_bytes')):
        return None
    files = [part.value for part in ast.walk(raw.func.value)
             if isinstance(part, ast.Constant) and isinstance(part.value, str) and part.value.endswith('.json')]
    return files[0] if len(files) == 1 else None


def inline_field(node, parents):
    document = json_source(node)
    if document is None:
        return None
    parts = []
    while isinstance(parent := parents.get(node), ast.Subscript) and parent.value is node:
        if not isinstance(parent.slice, ast.Constant) or type(parent.slice.value) not in (str, int):
            break
        parts.append(str(parent.slice.value))
        node = parent
    return (document, '/'.join(parts)) if parts else None


def read_sites(path, source):
    tree = ast.parse(source, filename=path)
    imports = {alias.asname: alias.name for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)
               for alias in node.names if alias.asname}
    parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
    lock_scope = {ENTRY_POINT: 'main', INPUTS_MODULE: 'check_versions'}.get(path)
    lock_bindings = {'lock'}

    def scan(node, scope, statement):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            scope = node.name if scope == '<module>' else f'{scope}.{node.name}'
        if isinstance(node, ast.stmt):
            statement = node
        if isinstance(node, ast.Call):
            method = node.func.attr if isinstance(node.func, ast.Attribute) else ast.unparse(node.func)
            if (imports.get(method, method) in FILE_READERS
                    or method == 'parameters' and isinstance(node.func, ast.Attribute)
                    or method == 'checked' and path == 'models/fit/log/hvt/p/guard.py'):
                yield scope, ast.unparse(node), node.lineno, inline_field(node, parents)
        if scope == lock_scope:
            # Track uses even if a new read takes the decoded lock out of
            # tool_fields and reuses the same parser call.
            if isinstance(node, (ast.Assign, ast.NamedExpr)) and json_source(node.value) == TOOL_LOCK:
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                lock_bindings.update(target.id for target in targets if isinstance(target, ast.Name))
            if isinstance(node, ast.Name) and node.id in lock_bindings and isinstance(node.ctx, ast.Load):
                yield scope, ast.unparse(statement), node.lineno, None
        for child in ast.iter_child_nodes(node):
            yield from scan(child, scope, statement)

    return list(scan(tree, '<module>', None))


def field_paths(value, prefix=''):
    if isinstance(value, dict):
        children = value.items()
    elif isinstance(value, list):
        children = ((row.get('id', row.get('name', index)) if isinstance(row, dict) else index, row)
                    for index, row in enumerate(value))
    else:
        return
    for key, child in children:
        path = f'{prefix}{key}'
        yield path
        yield from field_paths(child, path + '/')


class ReadSiteTests(unittest.TestCase):
    def assert_read_sites(self, path, source, rows=None):
        if rows is None:
            rows = READ_SITES.get(path, ())
        expected = Counter()
        row_keys = {}
        for scope, names, *calls in rows:
            keys = set(names.split(', '))
            unknown = keys - FIELD_PINS.keys() - OUTSIDE_FIELD_PINS
            self.assertFalse(unknown, f'{path} {scope}: unknown read-site keys {sorted(unknown)}. {REVIEW_FIELDS}')
            for call in calls:
                site = (scope, ast.unparse(ast.parse(call)))
                expected[site] += 1
                row_keys.setdefault(site, set()).update(keys & FIELD_PINS.keys())

        sites = read_sites(path, source)
        observed = Counter((scope, call) for scope, call, _, _ in sites)
        added = observed - expected
        missing = expected - observed
        changes = [f'{path}:{line} {scope}: unlisted read: {call}'
                   for scope, call, line, _ in sites if (scope, call) in added]
        changes.extend(f'{path} {scope}: missing read: {call}' for scope, call in missing)
        self.assertFalse(changes, '\n'.join([*changes, REVIEW_FIELDS]))

        # Direct literal lookups must fall within the keys attached to the
        # parser site. Follow-up lookups also require review of the source.
        selected_documents = {pattern for documents in FIELD_PINS.values() for pattern in documents}
        for scope, call, line, lookup in sites:
            if lookup is None:
                continue
            document, field = lookup
            if any(fnmatchcase(document, pattern) for pattern in selected_documents):
                declared = [name for key in row_keys[scope, call] for pattern, names in FIELD_PINS[key].items()
                            if fnmatchcase(document, pattern) for name in names]
                self.assertTrue(any(fnmatchcase(field, name) for name in declared),
                                f'{path}:{line} {document}: unpinned field {field}. {REVIEW_FIELDS}')

    def assert_pinned_fields(self, path, selected, required):
        missing = [field for field in required if not any(fnmatchcase(key, field) for key in selected)]
        self.assertFalse(missing, f'{path}: unpinned fields {missing}. {REVIEW_FIELDS}')

    def test_read_sites_in_both_current_inventories(self):
        here = inputs.ROOT / 'models/fit/log/hvt'
        n = tomllib.loads((here / 'n/inputs.toml').read_text())['repo']
        p = json.loads((here / 'p/inputs.json').read_bytes())['sha256']
        paths = {path for path in n.keys() | p.keys() if path.endswith('.py') and not path.startswith('$')}
        self.assertLessEqual(READ_SITES.keys(), paths)
        for path in sorted(paths):
            with self.subTest(path=path):
                self.assert_read_sites(path, (inputs.ROOT / path).read_text())

    def test_documented_fields_are_in_the_selectors(self):
        def read(path):
            return json.loads((inputs.ROOT / path).read_bytes())

        paths = {path for p in 'np' for path in inputs.current_paths(inputs.declared(p))}
        data = {path: read(path) for path in paths if path.endswith('.json') and not path.startswith(inputs.FROZEN)}
        selected = inputs.selected_fields(data)
        result_path = 'models/fit/log/hvt/p/results.json'
        plan_path = 'models/fit/log/hvt/p/starts.json'
        selected[result_path] = result_fields(read(result_path))
        selected[plan_path] = plan_fields(read(plan_path), selected[result_path])
        fields = {path: set(field_paths(doc)) for path, doc in selected.items()}
        documented = {key for rows in READ_SITES.values() for _, names, *_ in rows for key in names.split(', ')}
        self.assertLessEqual(FIELD_PINS.keys(), documented)
        for name, documents in FIELD_PINS.items():
            for pattern, required in documents.items():
                matching = [path for path in fields if fnmatchcase(path, pattern)]
                self.assertTrue(matching, f'{name}: no selected document for {pattern}')
                for path in matching:
                    with self.subTest(reader=name, path=path):
                        self.assert_pinned_fields(path, fields[path], required)
        for path, unpinned in (('tech/stack.json', 'rows/0/thickness_nm/value'),
                               ('env/tools.lock.json', 'klayout/sha256')):
            with self.subTest(path=path), self.assertRaisesRegex(AssertionError, unpinned):
                self.assert_pinned_fields(path, fields[path], (unpinned,))

    def test_rejects_planted_stack_and_tool_lock_reads(self):
        controls = (
            ('models/fit/hvt/nominal.py', 'def target(polarity, *, root=ROOT):',
             "thickness = json.loads((root / 'tech/stack.json').read_text())['rows'][0]['thickness_nm']['value']",
             'tech/stack.json'),
            (ENTRY_POINT, 'def main():',
             "sha256 = next(tool['sha256'] for tool in json.loads((inputs.ROOT / 'env/tools.lock.json').read_text())"
             "['inputs'] if tool['name'] == 'klayout')", 'env/tools.lock.json'),
            (ENTRY_POINT, "    lock = json.loads((inputs.ROOT / 'env/tools.lock.json').read_text())",
             "sha256 = next(tool['sha256'] for tool in lock['inputs'] if tool['name'] == 'klayout')", 'sha256'),
            (INPUTS_MODULE, "    lock = tool_fields(json.loads((root / 'env/tools.lock.json').read_bytes()))",
             "raw_lock = json.loads((root / 'env/tools.lock.json').read_bytes())\n"
             "    lock = tool_fields(raw_lock)\n"
             "    sha256 = next(tool['sha256'] for tool in raw_lock['inputs'] if tool['name'] == 'klayout')", 'sha256'),
        )
        for path, anchor, extra, diagnostic in controls:
            with self.subTest(path=path, field=diagnostic):
                source = (inputs.ROOT / path).read_text()
                self.assertEqual(source.count(anchor), 1)
                replacement = f'    {extra}' if path == INPUTS_MODULE else f'{anchor}\n    {extra}'
                planted = source.replace(anchor, replacement)
                with self.assertRaisesRegex(AssertionError, f'unlisted read: .*{diagnostic}'):
                    self.assert_read_sites(path, planted)

    def test_read_site_labels_cannot_hide_unpinned_stack_fields(self):
        path = 'models/fit/hvt/nominal.py'
        source = (inputs.ROOT / path).read_text()
        anchor = 'def target(polarity, *, root=ROOT):'
        self.assertEqual(source.count(anchor), 1)
        read = "(root / 'tech/stack.json').read_text()"
        parse = f'json.loads({read})'
        rows = [*READ_SITES[path], ('target', 'stack header', read, parse)]
        self.assert_read_sites(path, source.replace(anchor, f"{anchor}\n    rows = {parse}['rows']"), rows)

        planted = source.replace(anchor, f"{anchor}\n    thickness = {parse}['rows'][0]['thickness_nm']['value']")
        for key, diagnostic in (
            ('stack thickness', 'unknown read-site keys.*stack thickness'),
            ('stack header', 'tech/stack.json: unpinned field rows/0/thickness_nm/value'),
        ):
            with self.subTest(key=key), self.assertRaisesRegex(AssertionError, diagnostic) as error:
                self.assert_read_sites(path, planted, [*READ_SITES[path], ('target', key, read, parse)])
            self.assertIn(REVIEW_FIELDS, str(error.exception))


class FieldIdentityTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.records = {}
        for p in 'np':
            names = inputs.current_paths(inputs.declared(p))
            for name in names:
                dest = self.root / name
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(inputs.ROOT / name, dest)
            here = inputs.ROOT / 'models/fit/log/hvt' / p
            if p == 'n':
                saved = tomllib.loads((here / 'inputs.toml').read_text())['repo']
            else:
                saved = json.loads((here / 'inputs.json').read_bytes())['sha256']
            self.records[p] = {name: saved[name] for name in names}

    def edit(self, name, change):
        path = self.root / name
        data = json.loads(path.read_bytes())
        change(data)
        path.write_text(json.dumps(data, sort_keys=True))

    def verify_both(self):
        for p in 'np':
            inputs.verify_inventory(self.records[p], p, root=self.root)

    def assert_stale(self, name, change, reason=None):
        try:
            self.edit(name, change)
            for p in 'np':
                with self.subTest(polarity=p, file=name), self.assertRaises(ValueError) as error:
                    inputs.verify_inventory(self.records[p], p, root=self.root)
                self.assertIn(name, str(error.exception))
                if reason:
                    self.assertIn(reason, str(error.exception))
        finally:
            shutil.copyfile(inputs.ROOT / name, self.root / name)

    @staticmethod
    def named(rows, key, name):
        return next(r for r in rows if r[key] == name)

    def test_unrelated_inputs_leave_both_accepted_records_valid(self):
        def marker(doc):
            free = max(r['gds_layer'] for r in doc['layers']) + 1
            doc['layers'].append(dict(name='unrelated_marker', gds_layer=free, purposes={'drawing': 0}))

        self.edit('tech/layers.json', marker)
        self.edit('tech/rules.json', lambda d:
                  self.named(d['rules'], 'id', 'PRJ.DENSITY.1').update(severity='different'))
        self.edit('tech/stack.json', lambda d: d['rows'][0]['thickness_nm'].update(value=543))
        self.edit('tech/hvt.json', lambda d: d['rules'][0].update(note='new annotation'))
        self.edit('devices/ind_spiral.json', lambda d: d.update(parameters={}))
        self.edit('devices/nfet_core.json', lambda d: d['terminals'][0].update(role='annotation'))
        self.edit('env/tools.lock.json', lambda d: self.named(d['inputs'], 'name', 'klayout').update(version='other'))
        self.edit('sources/ngspice-44.2-bsim4-oxide.json', lambda d: d.update(retrieved_utc='other'))
        self.verify_both()

    def test_read_values_and_source_bytes_name_the_stale_file(self):
        controls = (
            ('tech/rules.json', lambda d: self.named(d['rules'], 'id', 'GRID.1').update(value=1000)),
            ('tech/rules.json', lambda d: self.named(d['rules'], 'id', 'PRJ.VTG.1').update(id='absent')),
            ('tech/layers.json', lambda d: self.named(d['layers'], 'name', 'vth').update(gds_layer=72)),
            ('tech/layers.json', lambda d: self.named(d['derived'], 'name', 'ptap').update(expression='changed')),
            ('tech/layers.json', lambda d: d['database_unit_nm'].update(value=8)),
            ('tech/stack.json', lambda d: d.pop('rows')),
            ('tech/hvt.json', lambda d: d['rules'][0].update(value=80)),
            ('tech/hvt.json', lambda d: self.named(d['rules'], 'id', 'PRJ.VT.1').update(excluded_layers=[])),
            ('tech/hvt.json', lambda d: d['rules'][0]['provenance'].update(justification='different')),
            ('devices/pfet_core.json', lambda d: d['parameters']['L'].update(min=60)),
            ('devices/nfet_core.json', lambda d: d['terminals'][-1].update(layer='nwell')),
            ('devices/hvt/pfet_hvt.json', lambda d: d.update(interface_from='nfet_core')),
            ('devices/ind_spiral.json', lambda d: d.update(name='other')),
            ('env/tools.lock.json', lambda d: self.named(d['inputs'], 'name', 'ngspice').update(version='43')),
            ('sources/ngspice-44.2-bsim4-oxide.json', lambda d: d['provides'].pop()),
        )
        for name, change in controls:
            with self.subTest(name=name):
                self.assert_stale(name, change)
        name = 'generators/pcells/mos.py'
        with (self.root / name).open('ab') as handle:
            handle.write(b'\n')
        with self.assertRaisesRegex(ValueError, name):
            self.verify_both()

    def test_ambiguous_rule_and_gds_keys_are_refused_even_outside_the_selection(self):
        self.assert_stale('tech/rules.json', lambda d: d['rules'].append(d['rules'][-1]), 'Duplicate rule ID')
        self.assert_stale('tech/hvt.json', lambda d: d['rules'][0].update(id='GRID.1'), 'Duplicate rule ID')

        def collision(doc):
            marker = self.named(doc['layers'], 'name', 'inductor')
            marker['purposes']['unused'] = marker['purposes']['drawing']

        self.assert_stale('tech/layers.json', collision, 'Duplicate GDS layer/datatype pair')
        self.assert_stale('tech/layers.json', lambda d:
                          self.named(d['layers'], 'name', 'inductor')['purposes'].pop('drawing'),
                          'missing drawing datatype')

    def test_contract_discovery_refuses_an_unlisted_read(self):
        name = 'devices/unlisted.json'
        (self.root / name).write_text('{"name":"unlisted"}')
        for p in 'np':
            with self.assertRaisesRegex(ValueError, name):
                inputs.verify_inventory(self.records[p], p, root=self.root)

    def test_both_readers_only_consult_selected_fields_and_discovery_keys(self):
        # Observe the real contract discovery and readers before restricting their inputs.
        opened = set()
        read_text = Path.read_text

        def observe(path, *args, **kwargs):
            opened.add(str(path.relative_to(inputs.ROOT)))
            return read_text(path, *args, **kwargs)

        def decks(root):
            config._hvt_contracts.cache_clear()
            with patch.object(config, 'ROOT', root):
                return (config.device_range(),
                        [(config.model(p, {}, option='hvt'), Simulator(option='hvt').default_deck(p))
                         for p in 'np'])

        self.addCleanup(config._hvt_contracts.cache_clear)
        with patch.object(Path, 'read_text', observe):
            baseline = decks(inputs.ROOT)
        self.assertNotIn('tech/thkox.json', opened)
        data = {name: json.loads((self.root / name).read_bytes()) for name in self.records['n']
                if name.endswith('.json') and not name.startswith(inputs.FROZEN)}
        selected = inputs.selected_fields(data)
        self.assertEqual(opened, {name for name in selected if name.startswith(('tech/', 'devices/'))})
        for name in opened:
            (self.root / name).write_text(json.dumps(selected[name]))
        self.assertEqual(decks(self.root), baseline)
        # Keep every row reachable. Dropping a density rule or an unused stack
        # row would also drop any conditional read of that row from this check.
        # Base rule IDs and drawing pairs are inspected for uniqueness.
        rules = 'tech/rules.json'
        chosen = {row['id']: row for row in selected[rules]['rules']}
        selected[rules]['rules'] = [chosen.get(row['id'], {'id': row['id']}) for row in data[rules]['rules']]
        layers = 'tech/layers.json'
        selected[layers]['layers'] = [
            dict(name=row['name'], gds_layer=row['gds_layer'], purposes={'drawing': row['purposes']['drawing']})
            for row in data[layers]['layers']]
        chosen = {row['name']: row for row in selected[layers]['derived']}
        selected[layers]['derived'] = [chosen.get(row['name'], {'name': row['name']})
                                       for row in data[layers]['derived']]
        stack = 'tech/stack.json'
        selected[stack]['rows'] = [{} for row in data[stack]['rows']]
        for name in opened:
            (self.root / name).write_text(json.dumps(selected[name]))
        # Optional lookups on sparse JSON must also be accounted for. These
        # are the absent keys the real MOS and rule readers explicitly probe.
        optional = {'interface_from': 'spice_model', 'reference': 'type', 'spice_model': 'name',
                    'spice_wrapper': 'spice_model', 'threshold': 'spice_model',
                    'relative_to': 'kind', 'supersedes': 'kind'}

        class SelectedObject(dict):
            def __contains__(self, key):
                present = super().__contains__(key)
                if not present and not super().__contains__(optional.get(key)):
                    raise AssertionError(f'unselected field {key}')
                return present

            def get(self, key, default=None):
                return self[key] if key in self else default

        loads = json.loads
        with patch.object(json, 'loads', side_effect=lambda raw: loads(raw, object_hook=SelectedObject)):
            self.assertEqual(decks(self.root), baseline)

            # An optional read by the real reader would otherwise fall back
            # silently, leaving both generated decks identical.
            original = Inputs.__init__

            def extra_read(instance, root):
                original(instance, root)
                for rule in instance.rules:
                    if rule['id'] == 'PRJ.DENSITY.1':
                        rule.get('severity')

            with patch.object(Inputs, '__init__', extra_read), self.assertRaisesRegex(AssertionError, 'severity'):
                decks(self.root)


class ReplayInputTests(unittest.TestCase):
    def test_pmos_checkpoints_pin_only_the_verification_inputs(self):
        here = inputs.ROOT / 'models/fit/log/hvt/p'
        expected = json.loads((here / 'verify-inputs.json').read_bytes())['sha256']
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ('starts.json', 'results.json'):
                shutil.copyfile(here / name, root / name)
            plan, results = verification_inputs(root, expected)
            for name, unread, read in [('starts.json', lambda d: d.update(cap=-1),
                                        lambda d: d['starts']['S0'].update(defaults_sha256='changed')),
                                       ('results.json', lambda d: d['results'][0].update(wall_seconds=-1),
                                        lambda d: d['results'][0]['parameters'].update(vth0=0))]:
                path = root / name
                doc = json.loads(path.read_bytes())
                unread(doc)
                path.write_text(json.dumps(doc))
                self.assertEqual(verification_inputs(root, expected), (plan, results))
                read(doc)
                path.write_text(json.dumps(doc))
                with self.assertRaisesRegex(ValueError, name):
                    verification_inputs(root, expected)
                shutil.copyfile(here / name, path)

    def test_replay_starts_a_different_simulator_build_without_spinit(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            lock = root / 'env/tools.lock.json'
            lock.parent.mkdir()
            doc = json.loads((inputs.ROOT / 'env/tools.lock.json').read_bytes())
            python = next(t for t in doc['inputs'] if t['name'] == 'python')
            python['version'] = '%d.%d' % sys.version_info[:2]
            lock.write_text(json.dumps(doc))
            original = root / 'original'
            original.write_text(
                '#!/bin/sh\n'
                'case " $* " in *" -Dno_spinit "*) ;; *) cat "$SPICE_SCRIPTS/spinit" ;; esac\n'
                'case "$*" in\n'
                '  "-n -Dno_spinit --version") echo ngspice-44.2 ;;\n'
                '  "-n -Dno_spinit -b bench.cir"|"-n -b bench.cir") echo "vth0 0.7" ;;\n'
                '  *) exit 2 ;;\n'
                'esac\n')
            exe = root / 'ngspice'
            shutil.copyfile(original, exe)
            with exe.open('a') as stream:
                stream.write('# different build of the same version\n')
            exe.chmod(0o755)
            self.assertNotEqual(hashlib.sha256(original.read_bytes()).digest(),
                                hashlib.sha256(exe.read_bytes()).digest())
            marker = 'HVT_SPINIT_WAS_READ'
            (root / 'spinit').write_text(marker + '\n')
            with patch.dict(os.environ, SPICE_SCRIPTS=str(root)):
                legacy = subprocess.check_output([exe, '-n', '-b', 'bench.cir'], text=True)
                self.assertIn(marker, legacy)
                sim, banner, version = inputs.start_simulator(str(exe), root, root=root)
                self.assertEqual((banner, version), ('ngspice-44.2', '44.2'))
                for p in 'np':
                    _, raw = sim.defaults(p)
                    self.assertNotIn(marker, raw)
                with self.assertRaisesRegex(ValueError, 'pinned ngspice 44.2'):
                    inputs.check_versions('ngspice-44.20', root=root)
                python['version'] = '0.0'
                lock.write_text(json.dumps(doc))
                with self.assertRaisesRegex(ValueError, 'pinned Python 0.0'):
                    inputs.start_simulator(str(exe), root, root=root)
