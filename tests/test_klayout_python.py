# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Compile the Python loaded by the pinned KLayout application with Python 3.9."""
import ast
from collections import Counter
from importlib.util import resolve_name
import itertools
import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET

from tests.hvt_fit_fixture import guarded_run

from generators.klayout.manifest import executable

# The source and installed view compile took 0.376 s under Python 3.9
# and 2.949 s through the pinned KLayout application's Python.
COMPILE_SECONDS = 10

ROOT = Path(__file__).resolve().parents[1]

# Each -r argument found in checks and their user commands. For generated
# Python runners, list the write_text receivers that supply their source.
# Literal Python paths are checked directly. The remaining entries use Ruby
# or copy a runner that is already covered.
LAUNCHES = {
    'checks/digital/platform/physical.py': {'deck': ()},
    'checks/digital/routed_rc/check.py': {'checks/digital/routed_rc/application.py': ()},
    'checks/drc/runtime.py': {'deck': ()},
    'checks/drc/wide_space.py': {'deck': ()},
    'checks/fill/check.py': {'api': ()},
    'checks/lvs/check.py': {'deck': ()},
    'checks/lvs/gate_diagnostics.py': {'runner': ()},
    'checks/mixed/comparator_route.py': {'deck': ()},
    'checks/mixed/dual_domain_die_lvs.py': {'script': ()},
    'checks/models/inductor/check.py': {'checks/models/inductor/layout.py': ()},
    'checks/pcells/technology/check.py': {'checks/pcells/application.py': ()},
    'checks/pex/check.py': {'runner': ('runner',)},
    'checks/pex/complete_controls.py': {'macro': ('macro',)},
    # The second writer copies the first runner. Both use the measurement
    # wrapper, which also wraps complete_proof's runner when measuring resources.
    'checks/pex/complete_cost.py': {'runner': ('runner', 'observed'), 'macro': ()},
    'checks/pex/complete_proof.py': {'runner': ('runner',)},
    'checks/pex/field.py': {'runner': ('runner',)},
    'checks/pex/kelvin.py': {'macro': ('macro',)},
    'checks/pex/layout_rc/check.py': {'script_path': ('script_path',)},
    'checks/pex/qualification.py': {'runner': ('runner',)},
    'checks/sram/core/check.py': {'script': ('script',)},
    'tools/analog_pex_ext.py': {'deck': (), 'macro': ('macro',)},
    'tools/integrated_closure.py': {'work / mirrored.LVS_SCRIPT.name': ()},
    'tools/mirrored_block_closure.py': {'work / LVS_SCRIPT.name': ()},
    'tools/openrcx_rules.py': {'driver': ('driver',)},
    'tools/sram_tile_invariance.py': {'generated': ()},
    'tools/sram_tiled_compiler.py': {'script': ()},
    'tools/zpdk45_drc.py': {'selector': (), 'generated': ()},
    'tools/zpdk45_lvs.py': {'script': ()},
    'tools/zpdk45_pex.py': {'generators/pex/command.py': ()},
}

APPLICATION_SCRIPTS = {arg for targets in LAUNCHES.values() for arg in targets
                       if arg.endswith('.py')}

PROBE = '''
import json
from pathlib import Path
import sys

if sys.version_info[:2] != (3, 9):
    raise RuntimeError("Expected Python 3.9, found " + sys.version)
here = Path(__file__).resolve().parent
for name, source in json.loads((here / "sources.json").read_text()).items():
    compile(source, name, "exec")
try:
    compile('f"{item["key"]}"', "Python 3.12 syntax control", "exec")
except SyntaxError:
    pass
else:
    raise RuntimeError("Python 3.12 syntax control compiled")
sys.path.insert(0, str(Path.cwd()))
from generators.pcells.zpdk45_pcells import register
from generators.pex import spice_writer
print("KLayout Python 3.9 compatibility passed")
'''


def launch_argument(node):
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
        if node.func.attr == 'resolve':
            return launch_argument(node.func.value)
    if isinstance(node, ast.Call) and ast.unparse(node.func) == 'str':
        return launch_argument(node.args[0])
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        if isinstance(node.right, ast.Constant):
            return node.right.value
    if isinstance(node, ast.Constant):
        return node.value
    return ast.unparse(node)


def discovered_launches(root):
    """Find batch launches regardless of the subprocess wrapper or flag order."""
    result = Counter()
    for folder in ('checks', 'tools'):
        for path in sorted((root/folder).rglob('*.py')):
            for node in ast.walk(ast.parse(path.read_bytes())):
                if not isinstance(node, (ast.List, ast.Tuple)):
                    continue
                flags = [item.value if isinstance(item, ast.Constant) else None
                         for item in node.elts]
                if '-b' in flags and '-r' in flags:
                    target = launch_argument(node.elts[flags.index('-r') + 1])
                    result[path.relative_to(root).as_posix(), target] += 1
    return result


def template_variants(node, definitions):
    """Keep literal macro source and supply inert values for runtime data."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return (node.value,)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return tuple(a + b for a, b in itertools.product(
            template_variants(node.left, definitions), template_variants(node.right, definitions)))
    if isinstance(node, ast.JoinedStr):
        parts = []
        for item in node.values:
            if isinstance(item, ast.Constant):
                parts.append(item.value)
            elif item.conversion in (ord('a'), ord('r')):
                parts.append(repr('fixture'))
            else:
                parts.append('fixture')
        return (''.join(parts),)
    if isinstance(node, ast.Call) and ast.unparse(node.func) == 'repr':
        return (repr('fixture'),)
    if isinstance(node, ast.Name) and node.id in definitions:
        return definitions[node.id]
    raise ValueError('Unrecognized KLayout macro template: ' + ast.unparse(node))


def binding_counts(tree):
    """Count potential bindings conservatively, including those in nested scopes."""
    counts = Counter()
    for node in ast.walk(tree):
        match node:
            case ast.Name(id=name, ctx=ast.Store() | ast.Del()) | ast.arg(arg=name):
                counts[name] += 1
            case ast.FunctionDef(name=name) | ast.AsyncFunctionDef(name=name) | ast.ClassDef(name=name):
                counts[name] += 1
            case ast.alias(name=name, asname=alias):
                counts[alias or name.split('.')[0]] += 1
            case ast.ExceptHandler(name=name) | ast.MatchAs(name=name) | ast.MatchStar(name=name):
                if name is not None:
                    counts[name] += 1
            case ast.MatchMapping(rest=name) if name is not None:
                counts[name] += 1
    return counts


def generated_runners(root):
    for owner, targets in LAUNCHES.items():
        receivers = {name for writers in targets.values() for name in writers}
        if not receivers:
            continue
        tree = ast.parse((root/owner).read_bytes())
        counts = binding_counts(tree)
        constants = {target.id: (node.value.value,) for node in tree.body
                     if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant)
                     and isinstance(node.value.value, str)
                     for target in node.targets if isinstance(target, ast.Name) and counts[target.id] == 1}
        if counts['*'] or any(ast.unparse(call.func) in {'globals', 'vars'}
                              for call in ast.walk(tree) if isinstance(call, ast.Call)):
            constants = {}
        found = set()
        for call in ast.walk(tree):
            if (isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)
                    and call.func.attr == 'write_text' and isinstance(call.func.value, ast.Name)
                    and call.func.value.id in receivers):
                name = call.func.value.id
                found.add(name)
                definitions = constants
                if owner == 'checks/pex/complete_cost.py' and name == 'runner':
                    # The cost check writes a different macro in each branch.
                    branches = [node.value for node in ast.walk(tree) if isinstance(node, ast.Assign)
                                and any(isinstance(t, ast.Name) and t.id == 'code' for t in node.targets)]
                    if len(branches) != 2 or counts['code'] != len(branches):
                        raise ValueError(f'{owner}: unrecognized KLayout macro branches')
                    definitions = {**constants, 'code': tuple(
                        text for branch in branches for text in template_variants(branch, constants))}
                for number, text in enumerate(template_variants(call.args[0], definitions), 1):
                    yield f'{owner}:{call.lineno} ({name} macro {number})', text
        if missing := receivers - found:
            raise ValueError(f'Missing KLayout runner source in {owner}: {sorted(missing)}')


def local_imports(root, path, source):
    """Include local modules, package initializers and function-local imports."""
    package = '.'.join(Path(path).parent.parts)
    modules = set()
    for node in ast.walk(ast.parse(source, filename=path)):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            name = node.module or ''
            if node.level:
                name = resolve_name('.' * node.level + name, package)
            modules.add(name)
            modules.update(name + '.' + alias.name for alias in node.names)
    for name in modules:
        base = Path(*name.split('.'))
        for candidate in (base.with_suffix('.py'),
                          *(parent/'__init__.py' for parent in (base, *base.parents))):
            if (root/candidate).is_file():
                yield candidate.as_posix()


def application_sources(root, pdk):
    from generators.klayout import lvs

    sources = dict(generated_runners(root))
    sources['LVS in-memory reference helper'] = lvs.REFERENCE_HELPER
    for path in sorted(pdk.rglob('*.py')):
        sources['installed/' + path.relative_to(pdk).as_posix()] = path.read_text()
    for path in sorted((pdk/'libs.tech/klayout').rglob('*.lym')):
        macro = ET.parse(path).getroot()
        if macro.findtext('interpreter') == 'python':
            sources['installed/' + path.relative_to(pdk).as_posix()] = macro.findtext('text')

    pending = set(APPLICATION_SCRIPTS)
    for name, source in sources.items():
        pending.update(local_imports(root, name.removeprefix('installed/'), source))
    while pending:
        path = pending.pop()
        if path not in sources:
            sources[path] = (root/path).read_text()
            pending.update(local_imports(root, path, sources[path]))
    return dict(sorted(sources.items()))


def interpreter_command(probe):
    if python := shutil.which('python3.9'):
        return [python, '-B', str(probe)]
    if klayout := shutil.which(executable('klayout')) or shutil.which('klayout'):
        return [klayout, '-b', '-r', str(probe)]
    raise AssertionError('KLayout Python compatibility test requires python3.9 on PATH '
                         'or the pinned KLayout application in TOOLS_PREFIX or on PATH')


def compile_sources(command, scratch):
    return guarded_run(command, cwd=ROOT, capture_output=True, text=True, timeout=COMPILE_SECONDS,
                       operation='KLayout Python 3.9 compile',
                       env={**os.environ, 'QT_QPA_PLATFORM': 'offscreen',
                            'KLAYOUT_HOME': str(scratch), 'PYTHONDONTWRITEBYTECODE': '1'})


class KLayoutPythonTests(unittest.TestCase):
    def test_batch_launch_inventory(self):
        expected = Counter((path, target) for path, targets in LAUNCHES.items()
                           for target in targets)
        self.assertEqual(discovered_launches(ROOT), expected)

    def test_missing_interpreter_is_an_error(self):
        with patch.object(shutil, 'which', return_value=None):
            with self.assertRaisesRegex(AssertionError, 'requires python3.9.*pinned KLayout'):
                interpreter_command(Path('probe.py'))

    def test_shadowed_macro_template_is_refused(self):
        source = """\
MACRO = 'pass'

def write(runner):
    MACRO = 'match x:\\n    case _:\\n        pass'
    runner.write_text(MACRO)
"""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root/'producer.py').write_text(source)
            with patch.dict(LAUNCHES, {'producer.py': {'runner': ('runner',)}}, clear=True):
                with self.assertRaisesRegex(ValueError, 'Unrecognized KLayout macro template: MACRO'):
                    list(generated_runners(root))

    def test_module_macro_template_with_ambiguous_bindings_is_refused(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with patch.dict(LAUNCHES, {'producer.py': {'runner': ('runner',)}}, clear=True):
                for rebind in ('from helper import *', 'globals()["MACRO"] = "replacement"',
                               'vars()["MACRO"] = "replacement"'):
                    with self.subTest(rebind=rebind):
                        (root/'producer.py').write_text(f"MACRO = 'pass'\n{rebind}\nrunner.write_text(MACRO)\n")
                        with self.assertRaisesRegex(ValueError, 'Unrecognized KLayout macro template: MACRO'):
                            list(generated_runners(root))

    def test_application_sources_compile_with_python39(self):
        from generators.klayout import pdk

        build = ROOT/'build'
        build.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(prefix='klayout-python-', dir=build) as directory:
            scratch = Path(directory)
            probe = scratch/'probe.py'
            command = interpreter_command(probe)
            installed = pdk.build(scratch/'pdk')
            sources = application_sources(ROOT, installed)
            pcell_library = 'generators/pcells/zpdk45_pcells.py'
            self.assertIn(pcell_library, sources)
            self.assertIn('installed/' + pcell_library, sources)
            self.assertIn('installed/libs.tech/klayout/lvs/zpdk45_reference.py', sources)
            self.assertIn('installed/libs.tech/klayout/pymacros/zpdk45.lym', sources)
            from generators.klayout import release
            selected = release.kit_version()
            self.assertIn('def res_poly_hr(', sources[pcell_library])
            self.assertEqual('def res_poly_hr(' in sources['installed/' + pcell_library], selected >= (4, 0))
            self.assertEqual('installed/generators/pcells/res_poly_hr_spec.py' in sources, selected >= (4, 0))
            self.assertEqual((installed/release.AC_RANGE).is_file(), selected >= (1, 3))
            self.assertEqual('installed/examples/analog/ldo/bench.py' in sources, selected >= (1, 4))
            (scratch/'sources.json').write_text(json.dumps(sources))
            probe.write_text(PROBE)
            result = compile_sources(command, scratch)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn('KLayout Python 3.9 compatibility passed', result.stdout,
                          result.stdout + result.stderr)
