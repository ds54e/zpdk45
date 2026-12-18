#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Digital command interoperability on generated inputs and project timing fixtures."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from env.python_requirement import require_python
require_python()

import copy
import json
import math
import os
import re
import shutil
import signal
import subprocess
import tempfile
from checks.common import ROOT, main, job_budget
from checks.digital.platform import fixture as platform_fixture
from checks.techlef.oracle import check_lef
from generators.digital.flow.kit_select import LATER_RELEASE_MASTERS
from generators.digital.flow.scripts import quote, read_liberty
from generators.digital.flow.kit_select import uses_euler
from generators.digital.library import EULER_NAMES, LIBERTY_PATH, read
from generators.klayout import release
from generators.digital.stdcells.install import VERILOG_VIEW
from generators.digital.techlef.generate import generate as technology_lef
from generators.digital.stdcells.generate import ALL_NAMES, build
from generators.digital.stdcells.lef import generate as cell_lef

FIXTURE = Path(__file__).with_name('fixtures') / 'smoke_fixture.lib'
READLINE_NOTICE = 'Failed to load tclreadline.tcl'
DIAGNOSTIC = re.compile(r'\b(?:warning|error|failed)\b', re.I)
# The complete tool smoke check took 1.352 s, including the launcher control.
TOOL_HANG_SECONDS = 60


def diagnostics(result, allow_readline=False):
    text = result.stdout + result.stderr
    lines = text.split('\n')
    # The unmodified pinned OpenSTA prints this optional-package notice once.
    # Do not accept prefixes, suffixes, repeats or any other diagnostic.
    if allow_readline and lines.count(READLINE_NOTICE) == 1:
        lines.remove(READLINE_NOTICE)
    return '\n'.join(lines)


def clean(result, allow_readline=False):
    return result.returncode == 0 and not DIAGNOSTIC.search(diagnostics(result, allow_readline))


def control_detected(name, result):
    if result.returncode < 0:
        return False
    expected = {
        'unknown-cell': '[ERROR ORD-2013] instance bad LEF master MISSING_FIXTURE_CELL not found.',
        'liberty-syntax': 'Error: 164 broken.lib line 1, syntax error',
        'missing-library': 'digital runtime: missing library directory',
    }
    if name == 'missing-library':
        return result.returncode == 126 and result.stderr == expected[name] + '\n'
    return (not clean(result, allow_readline=name == 'liberty-syntax')
            and expected[name] in (result.stdout + result.stderr).splitlines())


def slacks(text):
    lines = [line.split() for line in text.splitlines() if line.strip()]
    number = r'[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?'
    values = {}
    for kind, delay in (('SETUP', 'max'), ('HOLD', 'min')):
        error = f'expected one complete, finite {kind} slack reading'
        markers = [index for index, line in enumerate(lines) if line == [kind]]
        readings = [index for index, line in enumerate(lines) if line[:3] == ['worst', 'slack', delay]]
        assert len(markers) == 1 and readings == [markers[0] + 1], error
        fields = lines[readings[0]][3:]
        assert len(fields) == 1 and re.fullmatch(number, fields[0]), error
        value = float(fields[0])
        assert math.isfinite(value), error
        values[kind.lower() + '_slack_ns'] = value
    return values


def database_counts(text, expected):
    found = re.findall(r'^COUNTS (\d+) (\d+) (\d+) (\d+)$', text, re.M)
    assert len(found) == 1, 'missing unambiguous OpenROAD counts'
    actual = dict(zip(('layers', 'vias', 'library_cells', 'instances'), map(int, found[0])))
    assert actual == expected, 'OpenROAD counts disagree with generated kit inputs'
    return actual


def require_link_counts(stdout, reader, expected):
    """Require one inventory line whose decimal fields match the expected counts."""
    lines = [line.split() for line in stdout.splitlines()]
    linked = [fields[1:] for fields in lines if fields[:1] == ['LINKED']]
    assert len(linked) == 1 and len(linked[0]) == len(expected) and all(
        re.fullmatch(f'0*{count}', field) for field, count in zip(linked[0], expected)
    ), f'{reader} expected exactly one LINKED line with counts {expected}'


def installed_smoke(out, command, pdk, libraries):
    """Link an explicit instance of every signal cell to the published views."""
    library = pdk/LIBERTY_PATH.parent
    # The selected release names the inventory; the installed record cannot lower it.
    euler = uses_euler(release.kit_version())
    masters = (*platform_fixture.LOGIC, *LATER_RELEASE_MASTERS) if euler else platform_fixture.LOGIC
    (out/'installed.v').write_text(platform_fixture.generate(masters))
    typical = libraries.path('tt')
    for label, view in (
        ('liberty', f'read_liberty -lib "{typical}"'),
        ('verilog', f'read_verilog "{library/VERILOG_VIEW}"'),
    ):
        script = out/f'installed-{label}.ys'
        output = out/f'installed-{label}.json'
        script.write_text(view+'\nread_verilog installed.v\n'
                          'hierarchy -check -top route_fixture\n'
                          f'proc\nwrite_json {output.name}\n')
        output.unlink(missing_ok=True)
        result = command('yosys', ['-Q', '-T', '-s', script.name], f'installed-{label}')
        assert result.returncode == 0, f'Yosys cannot link the installed {label} view'
        assert output.is_file(), f'Yosys installed {label} view did not write {output.name}'
        modules = json.loads(output.read_text())['modules']
        instances = modules['route_fixture']['cells']
        assert len(instances) == len(masters) and {cell['type'] for cell in instances.values()} == set(masters), (
            f'Yosys installed {label} instance inventory differs')
    link = (read_liberty(libraries.timing('tt')) +
            'read_verilog installed.v\nlink_design route_fixture\n')
    sta_script = out/'installed-sta.tcl'
    sta_script.write_text(link + 'puts "LINKED [llength [get_cells *]]"\nexit\n')
    result = command('sta', ['-exit', sta_script.name], 'installed-sta')
    assert clean(result, allow_readline=True), 'OpenSTA cannot link the installed views'
    require_link_counts(result.stdout, 'OpenSTA', (len(masters),))
    road = out/'installed-road.tcl'
    road.write_text(f'read_lef {quote(pdk/"libs.tech/lef/zpdk45.tech.lef")}\n'
                    f'read_lef {quote(library/"lef/zpdk45_std.lef")}\n' + link +
                    'set masters 0\nforeach lib [[ord::get_db] getLibs] {'
                    ' incr masters [llength [$lib getMasters]] }\n'
                    'puts "LINKED $masters [llength [[ord::get_db_block] getInsts]]"\nexit\n')
    result = command('openroad', ['-exit', road.name], 'installed-road')
    assert clean(result), 'OpenROAD cannot link the installed views'
    cells = len(EULER_NAMES if euler else ALL_NAMES)
    require_link_counts(result.stdout, 'OpenROAD', (cells, len(masters)))
    return dict(installed_lef_cells=cells, installed_linked_signal_cells=len(masters))


def run(out):
    pdk = ROOT/'build/pdk'
    libraries = read(pdk/LIBERTY_PATH)
    prefix = Path(os.environ.get('TOOLS_PREFIX', ROOT / 'build/tools')).resolve()
    programs = {name: prefix / 'bin' / name for name in ('yosys', 'yosys-abc', 'sta', 'openroad')}
    for name, path in programs.items():
        if not path.is_file() or not os.access(path, os.X_OK):
            raise FileNotFoundError('missing prefix program: ' + name)
    # Keep imports of bootstrap helpers separate from the kit's Python modules.
    sys.path.insert(0, str(ROOT / 'env'))
    from check_tools import check_digital, digital_pins
    from lock import load_lock
    from digital_tools import PROGRAMS, LIBRARIES, RUNTIME
    pins = load_lock()
    assert check_digital(prefix, pins), 'digital version mismatch'
    versions = {k: v['version'] for k, v in digital_pins(pins).items()}
    def command(name, arguments, label):
        with subprocess.Popen([str(programs[name]), *map(str, arguments)], cwd=out,
                text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True,
                env={**os.environ, 'OMP_NUM_THREADS': str(job_budget()), 'TMPDIR': '.'}) as process:
            try:
                stdout, stderr = process.communicate(timeout=TOOL_HANG_SECONDS)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                stdout, stderr = process.communicate()
                (out / (label + '.log')).write_text(stdout + stderr)
                raise
            result = subprocess.CompletedProcess(process.args, process.returncode, stdout, stderr)
        (out / (label + '.log')).write_text(result.stdout + result.stderr)
        return result
    # Relative TMPDIR keeps ABC's interactive command lines short and puts
    # all temporary output inside this check's build directory.
    # Relative tool input names also exercise arbitrary working directories.
    (out / 'fixture.lib').write_bytes(FIXTURE.read_bytes())
    tech = technology_lef()
    (out / 'technology.lef').write_text(tech)
    (out / 'cells.lef').write_text(cell_lef([build(name) for name in ALL_NAMES]))
    expected_tech = check_lef(tech)
    (out / 'counter.v').write_text('module counter(input clk, output reg [2:0] q);\n'
                                   'always @(posedge clk) q <= q + 1\'b1;\nendmodule\n')
    (out / 'synthesis.ys').write_text('read_liberty -lib fixture.lib\nread_verilog counter.v\n'
        'synth -top counter -noabc\ndfflibmap -liberty fixture.lib\n'
        'abc -liberty fixture.lib\nclean\ncheck -assert\n'
        'write_verilog -noattr -noexpr mapped.v\nwrite_json mapped.json\n')
    result = command('yosys', ['-Q', '-T', '-s', 'synthesis.ys'], 'synthesis')
    # ABC reports informational warnings for a scalar fixture and a combinational
    # partition. Mapping success and cell identities are checked below.
    assert result.returncode == 0 and not re.search(r'\berror\b', result.stdout + result.stderr, re.I), (
        'Yosys failed; see synthesis.log')
    cells = json.loads((out / 'mapped.json').read_text())['modules']['counter']['cells']
    assert cells and all(c['type'] in ALL_NAMES for c in cells.values()), 'unmapped cells'
    assert sum(c['type'] == 'DFF_X1' for c in cells.values()) == 3, 'counter registers missing'
    timing = 'read_liberty fixture.lib\nread_verilog mapped.v\nlink_design counter\n'
    timing += ('create_clock -name core -period 2 [get_ports clk]\n'
               'puts SETUP\nreport_worst_slack -max\n'
               'puts HOLD\nreport_worst_slack -min\nexit\n')
    (out / 'timing.tcl').write_text(timing)
    result = command('sta', ['-exit', 'timing.tcl'], 'timing')
    assert clean(result, allow_readline=True), 'OpenSTA warning or error; see timing.log'
    slack = slacks(result.stdout)
    malformed, changes = re.subn(r'^([ \t]*worst[ \t]+slack[ \t]+max[ \t]+\S+)(?=[ \t]*$)',
                                r'\g<1>x', result.stdout, flags=re.M)
    assert changes == 1, 'could not corrupt one OpenSTA SETUP slack value'
    try:
        slacks(malformed)
    except AssertionError as error:
        assert 'SETUP slack' in str(error), 'OpenSTA timing control did not report a SETUP slack error'
    else:
        raise AssertionError('malformed OpenSTA SETUP slack was accepted')
    controls = 1
    reading = ('read_lef technology.lef\nread_lef cells.lef\nread_liberty fixture.lib\n'
               'read_verilog mapped.v\nlink_design counter\n')
    (out / 'database.tcl').write_text(reading + '''set db [ord::get_db]
set tech [$db getTech]
set masters 0
foreach lib [$db getLibs] { incr masters [llength [$lib getMasters]] }
set block [ord::get_db_block]
puts "COUNTS [llength [$tech getLayers]] [llength [$tech getVias]] $masters [llength [$block getInsts]]"
exit
''')
    result = command('openroad', ['-exit', 'database.tcl'], 'database')
    assert clean(result), 'OpenROAD warning or error; see database.log'
    counts = database_counts(result.stdout, dict(layers=expected_tech['layers'],
        vias=expected_tech['fixed_vias'], library_cells=len(ALL_NAMES), instances=len(cells)))
    (out / 'unknown.v').write_text('module counter(input clk); MISSING_FIXTURE_CELL bad(.A(clk)); endmodule\n')
    (out / 'broken.lib').write_text('library (broken) { cell ( syntax error }\n')
    for name, script in [('unknown-cell', reading.replace('mapped.v', 'unknown.v')),
                         ('liberty-syntax', 'read_liberty broken.lib\n')]:
        (out / (name + '.tcl')).write_text(script + 'puts CONTROL_ESCAPED\nexit\n')
        tool = 'openroad' if name == 'unknown-cell' else 'sta'
        result = command(tool, ['-exit', name + '.tcl'], name)
        assert control_detected(name, result), f'{name} did not exit normally with its specific tool diagnostic'
        terminated = copy.copy(result)
        terminated.returncode = -signal.SIGTERM
        assert not control_detected(name, terminated), f'{name} accepted a signal-terminated tool'
        controls += 1
    # Copy the installed launcher into a prefix-shaped fixture with one omitted
    # library directory. Even -version must fail before the executable starts.
    with tempfile.TemporaryDirectory(prefix='missing-library-', dir=out) as temporary:
        root = Path(temporary)
        for directory in LIBRARIES[:-1]:
            (root / directory).mkdir(parents=True)
        launcher = root / PROGRAMS['openroad']
        launcher.parent.mkdir(parents=True)
        shutil.copyfile(prefix / RUNTIME / PROGRAMS['openroad'], launcher)
        launcher.chmod(0o755)
        result = subprocess.run([str(launcher), '-version'], capture_output=True, text=True, timeout=TOOL_HANG_SECONDS)
        (out / 'missing-library.log').write_text(result.stdout + result.stderr)
        assert control_detected('missing-library', result), 'missing-library lacks its launcher diagnostic'
        terminated = copy.copy(result)
        terminated.returncode = -signal.SIGTERM
        assert not control_detected('missing-library', terminated), 'missing-library accepted a signal-terminated launcher'
        controls += 1
    installed_stdout = {}

    def installed_command(tool, arguments, label):
        result = command(tool, arguments, label)
        if tool in ('sta', 'openroad'):
            installed_stdout[tool] = result.stdout
        return result

    installed = installed_smoke(out, installed_command, pdk, libraries)
    counts.update(installed)
    instances = installed['installed_linked_signal_cells']
    for tool, reader, expected, conflict in (
        ('sta', 'OpenSTA', (instances,), 'LINKED 0'),
        ('openroad', 'OpenROAD', (installed['installed_lef_cells'], instances), 'LINKED 0 0'),
    ):
        try:
            require_link_counts(f'{installed_stdout[tool]}\n{conflict}\n', reader, expected)
        except AssertionError as error:
            assert str(error).startswith(f'{reader} expected exactly one LINKED line'), (
                f'{reader} conflicting LINKED control lacks its specific diagnostic')
        else:
            raise AssertionError(f'{reader} accepted a conflicting LINKED count')
        controls += 1
    counts.update(negative_controls=controls, **slack)
    return dict(counts=counts, tool_versions=versions, limits=[
        'The six-cell tool fixture uses invented timing. The installed release smoke checks structural linking.'])


if __name__ == '__main__':
    raise SystemExit(main('digital/tools', run))
