# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Compile the Python loaded by the pinned KLayout application with Python 3.9."""
import ast
from collections import Counter
from contextlib import redirect_stderr
from importlib.util import resolve_name
from io import StringIO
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

# Each -r argument found in checks and their user commands. For generated Python runners, list the
# write_text receivers that supply their source. Literal Python paths are checked directly. The
# remaining entries use Ruby or copy a runner that is already covered.
LAUNCHES = {
    'checks/digital/platform/physical.py': {'deck': ()},
    'checks/digital/routed_rc/check.py': {'checks/digital/routed_rc/application.py': ()},
    'checks/drc/runtime.py': {'deck': ()},
    'checks/drc/wide_space.py': {'deck': ()}, 'checks/fill/check.py': {'api': ()},
    'checks/lvs/check.py': {'deck': ()}, 'checks/lvs/gate_diagnostics.py': {'runner': ()},
    'checks/mixed/comparator_route.py': {'deck': ()}, 'checks/mixed/dual_domain_die_lvs.py': {'script': ()},
    'checks/models/inductor/check.py': {'checks/models/inductor/layout.py': ()},
    'checks/pcells/technology/check.py': {'checks/pcells/application.py': ()},
    'checks/pex/check.py': {'runner': ('runner',)}, 'checks/pex/complete_controls.py': {'macro': ('macro',)},
    # The second writer copies the first runner. Both use the measurement
    # wrapper, which also wraps complete_proof's runner when measuring resources.
    'checks/pex/complete_cost.py': {'runner': ('runner', 'observed'), 'macro': ()},
    'checks/pex/complete_live.py': {'runner': ('runner',)},
    'checks/pex/complete_proof.py': {'runner': ('runner',)},
    'checks/pex/field.py': {'runner': ('runner',)}, 'checks/pex/kelvin.py': {'macro': ('macro',)},
    'checks/pex/layout_rc/check.py': {'script_path': ('script_path',)},
    'checks/pex/qualification.py': {'runner': ('runner',)}, 'checks/sram/core/check.py': {'script': ('script',)},
    'tools/analog_pex_ext.py': {'deck': (), 'macro': ('macro',)},
    'tools/integrated_closure.py': {'work / mirrored.LVS_SCRIPT.name': ()},
    'tools/mirrored_block_closure.py': {'work / LVS_SCRIPT.name': ()},
    'tools/openrcx_rules.py': {'driver': ('driver',)}, 'tools/sram_tile_invariance.py': {'generated': ()},
    'tools/sram_tiled_compiler.py': {'script': ()}, 'tools/zpdk45_drc.py': {'selector': (), 'generated': ()},
    'tools/zpdk45_lvs.py': {'script': ()}, 'tools/zpdk45_pex.py': {'generators/pex/command.py': ()}}

APPLICATION_SCRIPTS = {arg for targets in LAUNCHES.values() for arg in targets if arg.endswith('.py')}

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
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == 'resolve':
        return launch_argument(node.func.value)
    if isinstance(node, ast.Call) and ast.unparse(node.func) == 'str':
        return launch_argument(node.args[0])
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div) and isinstance(node.right, ast.Constant):
        return node.right.value
    return node.value if isinstance(node, ast.Constant) else ast.unparse(node)

def discovered_launches(root):
    """Find batch launches regardless of the subprocess wrapper or flag order."""
    result = Counter()
    for folder in ('checks', 'tools'):
        for path in sorted((root/folder).rglob('*.py')):
            for node in ast.walk(ast.parse(path.read_bytes())):
                if not isinstance(node, (ast.List, ast.Tuple)):
                    continue
                flags = [item.value if isinstance(item, ast.Constant) else None for item in node.elts]
                if '-b' in flags and '-r' in flags:
                    result[path.relative_to(root).as_posix(), launch_argument(node.elts[flags.index('-r') + 1])] += 1
    return result

def template_variants(node, definitions):
    """Keep literal macro source and supply inert values for runtime data."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return (node.value,)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return tuple(a + b for a, b in itertools.product(
            template_variants(node.left, definitions), template_variants(node.right, definitions)))
    if isinstance(node, ast.JoinedStr):
        quoted = repr('fixture')
        parts = (item.value if isinstance(item, ast.Constant)
                 else quoted if item.conversion in (ord('a'), ord('r')) else 'fixture' for item in node.values)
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
        if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            counts[node.id] += 1
        elif isinstance(node, ast.arg):
            counts[node.arg] += 1
        elif isinstance(node, ast.alias):
            counts[node.asname or node.name.split('.')[0]] += 1
        elif isinstance(node, ast.MatchMapping) and node.rest is not None:
            counts[node.rest] += 1
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef,
                               ast.ExceptHandler, ast.MatchAs, ast.MatchStar)) and node.name is not None:
            counts[node.name] += 1
    return counts

def generated_runners(root):
    for owner, targets in LAUNCHES.items():
        receivers = {name for writers in targets.values() for name in writers}
        if not receivers:
            continue
        tree = ast.parse((root/owner).read_bytes())
        counts = binding_counts(tree)
        constants = {target.id: (node.value.value,) for node in tree.body if isinstance(node,
                ast.Assign) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str)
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
        candidates = (base.with_suffix('.py'), *(parent/'__init__.py' for parent in (base, *base.parents)))
        yield from (candidate.as_posix() for candidate in candidates if (root/candidate).is_file())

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
        operation='KLayout Python 3.9 compile', env={**os.environ, 'QT_QPA_PLATFORM': 'offscreen',
            'KLAYOUT_HOME': str(scratch), 'PYTHONDONTWRITEBYTECODE': '1'})

class KLayoutPythonTests(unittest.TestCase):
    def test_batch_launch_inventory(self):
        expected = Counter((path, target) for path, targets in LAUNCHES.items() for target in targets)
        self.assertEqual(discovered_launches(ROOT), expected)

    def test_missing_interpreter_is_an_error(self):
        with patch.object(shutil, 'which', return_value=None):
            with self.assertRaisesRegex(AssertionError, 'requires python3.9.*pinned KLayout'):
                interpreter_command(Path('probe.py'))

    def test_shadowed_macro_template_is_refused(self):
        source = ("MACRO = 'pass'\n\n" 'def write(runner):\n'
            "    MACRO = 'match x:\\n    case _:\\n        pass'\n    runner.write_text(MACRO)\n")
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


class TiledCompilerTests(unittest.TestCase):
    def test_pdk_must_be_a_directory_disjoint_from_output(self):
        from tools import sram_tiled_compiler as compiler

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            kit = root/'kit'
            kit.mkdir()
            file = root/'file'
            file.touch()
            for size, out, pdk, error in (
                    ('16x4', root/'output', root/'missing', 'existing directory'),
                    ('16x4', root/'output', root/'missing'/'..'/'kit', 'existing directory'),
                    ('16x4', root/'output', file, 'existing directory'),
                    ('4x2', kit/'inside_pdk', kit, 'paths overlap'),
                    ('4x2', root, kit, 'paths overlap'),
                    ('4x2', kit, kit, 'paths overlap')):
                with (self.subTest(out=out, pdk=pdk), redirect_stderr(StringIO()) as stderr,
                      patch.object(compiler, 'new_output', side_effect=AssertionError) as publish):
                    self.assertEqual(compiler.main(['compile', '--size', size, '--out', str(out), '--pdk', str(pdk)]), 2)
                    self.assertIn(error, stderr.getvalue())
                    publish.assert_not_called()
            self.assertEqual(list(kit.iterdir()), [])
            self.assertFalse((root/'output').exists())

    def test_terminal_audit_requires_balanced_lef_and_verilog(self):
        from tools import sram_tiled_compiler as compiler

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            kit, out = root/'kit', root/'compiled'
            kit.mkdir()
            self.assertEqual(compiler.main(['compile', '--size', '16x4', '--out', str(out), '--pdk', str(kit)]), 0)
            cdl, lef, model, stub = [(out/name).read_text() for name in ('core.cdl', 'macro.lef', 'macro.v', 'macro_bb.v')]
        contract = compiler.macro_contract(16, 4)
        compiler.audit_terminals(contract, cdl, lef, model, stub)
        compact_lef = ' '.join(lef.splitlines()[1:])
        compiler.audit_terminals(contract, cdl, compact_lef, model, stub)
        for original, replacement in (
                ('END ZPDK45_SRAM_16X4\n', ''), ('END LIBRARY\n', ''), ('  END CLK\n', ''),
                ('  END CLK\n', '  END CEN\n'), ('    DIRECTION INPUT ;\n', ''),
                ('    DIRECTION INPUT ;\n', '    PORT\n    DIRECTION INPUT ;\n    END\n'),
                ('    DIRECTION INPUT ;\n', '    DIRECTION OUTPUT ;\n'),
                ('DIRECTION INPUT ;', 'DIRECTION USE SIGNAL ; INPUT ;'),
                ('PIN CLK', 'PIN USE SIGNAL ; CLK'),
                ('MACRO ZPDK45_SRAM_16X4', 'MACRO CLASS BLOCK ; ZPDK45_SRAM_16X4'),
                ('  END CLK', '  END USE SIGNAL ; CLK'),
                ('END ZPDK45_SRAM_16X4', 'END CLASS BLOCK ; ZPDK45_SRAM_16X4'),
                ('\n  PIN ', ' PIN EXTRA USE SIGNAL ; END EXTRA\n  PIN '),
                ('\n  PIN ', ' PIN EXTRA DIRECTION INPUT ; USE SIGNAL ; END EXTRA\n  PIN ')):
            with self.subTest(lef=original, replacement=replacement):
                self.assertIn(original, lef)
                with self.assertRaisesRegex(compiler.Regression, 'LEF interface'):
                    compiler.audit_terminals(contract, cdl, lef.replace(original, replacement, 1), model, stub)
        for broken in (model.replace('endmodule\n', ''), stub.replace('endmodule\n', '// endmodule\n'),
                       model + stub, model.replace('endmodule\n', '  module extra();\nendmodule\n'),
                       model.replace('endmodule\n', '/*\nendmodule\n'),
                       stub.replace('endmodule\n', '/*\nendmodule\n'),
                       model.replace('endmodule\n', '`define LAST endmodule\n'),
                       stub.replace('endmodule\n', '`define LAST endmodule\n'),
                       model + '/*'):
            with self.subTest(verilog=broken[-80:]):
                with self.assertRaisesRegex(compiler.Regression, 'one complete Verilog module'):
                    compiler.audit_terminals(contract, cdl, lef, broken)
        for view in (model, stub):
            broken = view.replace('  input CLK,', '  input [0:1] EXTRA, input CLK,', 1)
            with self.subTest(verilog=broken[:240]):
                self.assertNotEqual(broken, view)
                with self.assertRaisesRegex(compiler.Regression, 'ascending Verilog port range'):
                    compiler.audit_terminals(contract, cdl, lef, broken)
        quoted = r'  localparam \`LABEL = "escaped \" `module endmodule // /*";'
        commented = model.replace('endmodule\n', quoted + '\n/* `module // endmodule */ endmodule // `/*\n')
        compiler.audit_terminals(contract, cdl, lef, commented, stub)

    def test_injected_drc_control_requires_spacing_and_clean_rails(self):
        from tools import sram_tiled_compiler as compiler

        rail = compiler.RAIL_PROTRUSION
        rules = dict.fromkeys(('METAL1.2', 'METAL2.2', rail), 'error')
        result = dict(swapped_address_bit=dict(status=1, verdict='LVS: mismatch'), tampered_bitcell_tile=1,
                      unsupported_shape_refusal=dict.fromkeys(('(12, 4)', '(16, 3)', '(64, 32)', '(True, 4)'), 2),
                      hardening_probes=dict.fromkeys(('existing_output', 'symlink', 'duplicate_key', 'nonfinite_nan',
                                                      'nonfinite_infinity', 'nonfinite_overflow', 'boolean_integer',
                                                      'world_writable', 'shared_group', 'foreign_owned', 'posix_acl'), 2)
                      | {'user_private_group': 0})

        def fault(spacing, other_spacing, protrusions):
            markers = dict(zip(rules, (spacing, other_spacing, protrusions), strict=True))
            return dict(status=1, report_complete=True, non_density_errors=sum(markers.values()),
                        metal1_protrusions=protrusions, markers=markers)

        compiler.validate_control_results(dict(result, injected_drc_fault=fault(1, 0, 0)), rules)
        for bad_fault in (fault(0, 0, 1), fault(0, 1, 0), fault(1, 0, 1)):
            with self.subTest(markers=bad_fault['markers']):
                with self.assertRaisesRegex(ValueError, 'Injected spacing fault must produce METAL1.2'):
                    compiler.validate_control_results(dict(result, injected_drc_fault=bad_fault), rules)
