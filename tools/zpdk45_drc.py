# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Run the generated predictive zpdk45 DRC deck with the pinned application.

Exit codes: 0 clean (possibly density warnings), 1 violations, 2 input/tool error.
Each invocation generates its deck in a private temporary directory.
"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from env.python_requirement import require_python
require_python()

import argparse
from collections import Counter
import os
import re
import subprocess
import tempfile
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[1]
from generators.klayout import generate
from generators.klayout.manifest import check_version, validate_manifest, executable


class CLIError(Exception):
    """A public diagnostic containing no user-provided paths or tool output."""


def deck(cache, tech=ROOT / 'tech'):
    """Reuse only byte-for-byte audited generator outputs for the current tech."""
    cache = Path(cache)
    doc = generate.load_tech(tech)
    expected = generate.render(doc)
    target = cache / 'libs.tech/klayout'
    try:
        outputs = {name: (target / name).read_text() for name in expected}
        generate.audit(outputs, doc)
    except (OSError, ValueError):
        # Rebuild from the same technology snapshot used for report validation.
        target = generate.generate(cache, doc=doc)
    return target / 'drc/zpdk45.drc', doc


def report_counts(path, doc):
    """Parse marker counts from a structurally valid native report."""
    root = ET.parse(path).getroot()
    item_lists = root.findall('items')
    if (root.tag != 'report-database' or root.find('categories') is None
            or len(item_lists) != 1 or root.find('item') is not None):
        raise CLIError('Invalid DRC report structure')
    items = item_lists[0]
    rules = {r['id']: r for r in generate.output_rules(doc)}
    categories = set()
    if any(node.tag != 'category' for node in root.find('categories')):
        raise CLIError('Invalid DRC report categories')
    if any(node.tag != 'item' for node in items):
        raise CLIError('Invalid DRC report items')
    for category in root.findall('./categories/category'):
        name = category.findtext('name')
        if name not in rules or name in categories:
            raise CLIError('Invalid DRC report category')
        categories.add(name)
    counts = Counter()
    for item in items:
        # KLayout serializes category references as quoted category paths.
        if len(item.findall('category')) != 1:
            raise CLIError('Invalid DRC report item')
        name = item.findtext('category', '')
        if len(name) >= 2 and name[0] == name[-1] == "'":
            name = name[1:-1]
        if name not in categories:
            raise CLIError('Invalid DRC report category reference')
        counts[name] += 1
    warnings = {identifier for identifier, rule in rules.items()
                if generate.rule_severity(rule) == 'warning'}
    return counts, warnings


def report_complete(path, generated, doc):
    """Require a category for every output in the audited, executed deck.

    Zero-marker categories count: an empty item list alone cannot establish
    completeness. Keep this separate from report_counts for existing callers.
    """
    outputs = re.findall(r'\.output\(\s*"([^"]+)"', Path(generated).read_text())
    expected = set(outputs)
    rules = {r['id'] for r in generate.output_rules(doc)}
    if not expected or len(outputs) != len(expected) or expected != rules:
        raise CLIError('Invalid DRC deck output categories')
    categories = {node.findtext('name') for node in ET.parse(path).findall('./categories/category')}
    missing = expected - categories
    if missing:
        raise CLIError('Incomplete DRC report; missing categories: ' + ', '.join(sorted(missing)))


def invoke(command, timeout=300, *, stream_rule=None):
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=timeout,
                                env={**os.environ, 'QT_QPA_PLATFORM': 'offscreen'})
    except (OSError, subprocess.SubprocessError):
        raise CLIError('KLayout application could not run') from None
    if result.returncode:
        if 'ZPDK45_UNREADABLE_STREAM' in result.stderr.splitlines():
            prefix = f'{stream_rule}: ' if stream_rule else ''
            raise CLIError(prefix + 'unverifiable input stream') from None
        if 'ZPDK45_FILL_TOUCH' in result.stderr.splitlines():
            raise CLIError('Fill touches drawn metal')
        raise CLIError('KLayout application failed') from subprocess.CalledProcessError(
            result.returncode, command, stderr=result.stderr)
    return result


def run(layout, report, application, top=None):
    layout, report = Path(layout).resolve(), Path(report).resolve()
    if not layout.is_file():
        raise CLIError('Layout is missing or is not a file')
    try:
        same_file = layout == report or report.samefile(layout)
    except (FileNotFoundError, NotADirectoryError):
        same_file = False
    except OSError:
        raise CLIError('Report is not writable') from None
    if same_file:
        raise CLIError('Report must differ from layout')
    if not application or application == 'wheel':
        raise CLIError('Set TOOLS_PREFIX or specify --klayout')
    # A bare binary name must not trigger an implicit PATH search.
    app = Path(application).expanduser()
    if not app.is_file():
        raise CLIError('KLayout application is missing')
    app = str(app.resolve())
    data = validate_manifest()
    pin = data['tools']['klayout']['application']
    if pin is None:
        raise CLIError('No pinned KLayout application is available')
    version = invoke([app, '-b', '-v'], 30)
    match = re.fullmatch(r'KLayout\s+(\d+\.\d+\.\d+)\s*', version.stdout)
    if not match:
        raise CLIError('Unrecognized KLayout application version')
    try:
        check_version(match[1], pin['version'])
    except ValueError:
        raise CLIError(f"KLayout version mismatch: expected {pin['version']}, got {match[1]}") from None
    try:
        # Opening verifies writability; unlinking prevents accepting stale evidence.
        with report.open('w'):
            pass
        report.unlink()
    except OSError:
        raise CLIError('Report is not writable') from None
    with tempfile.TemporaryDirectory(prefix='zpdk45-drc-') as directory:
        generated, doc = deck(Path(directory))
        policy = generate.oxide_policy(doc)
        stream_rule = next((r['id'] for r in policy['rules'] if r['kind'] == 'supported_drawing'),
                           None) if policy else None
        selected_args = []
        if top is not None:
            if not top:
                raise CLIError('Top cell must be nonempty')
            directory = Path(directory)
            selector = directory / 'select.rb'
            selected = directory / 'selected.gds'
            selector.write_text('''layout = RBA::Layout.new
begin
  layout.read($input)
rescue RuntimeError
  $stderr.puts "ZPDK45_UNREADABLE_STREAM"
  raise
end
cell = layout.cell($top)
raise "Unknown top cell" unless cell
options = RBA::SaveLayoutOptions.new
options.gds2_write_timestamps = false
options.select_cell(cell.cell_index)
layout.write($selected, options)
''')
            invoke([app, '-b', '-r', str(selector), '-rd', f'input={layout}',
                    '-rd', f'top={top}', '-rd', f'selected={selected}'], stream_rule=stream_rule)
            if not selected.is_file():
                raise CLIError('Top cell selection failed')
            # Limit the native checks to this cell. Keep the original GDS for
            # the drawing-form check, which needs the unrevised STRANS and AREF.
            selected_args = ['-rd', f'selected_layout={selected}']
        invoke([app, '-b', '-r', str(generated), '-rd', f'input={layout}', '-rd', f'report={report}', *selected_args],
               stream_rule=stream_rule)
        if not report.is_file():
            raise CLIError('KLayout did not write a report')
        counts, warnings = report_counts(report, doc)
        report_complete(report, generated, doc)
    for identifier, count in sorted(counts.items()):
        print(f'{identifier}: {count}' + (' (warning)' if identifier in warnings else ''))
    errors = sum(count for identifier, count in counts.items() if identifier not in warnings)
    print(f'DRC: {errors} violations, {sum(counts[i] for i in warnings)} warnings')
    return 1 if errors else 0


class Parser(argparse.ArgumentParser):
    def error(self, message):
        # argparse's default diagnostic echoes arbitrary user input.
        raise CLIError('Invalid command arguments; use --help')


def main(argv=None):
    parser = Parser(description=__doc__, prog='zpdk45_drc.py')
    parser.add_argument('--layout', required=True)
    parser.add_argument('--top')
    parser.add_argument('--report', required=True)
    parser.add_argument('--klayout', default=executable('klayout'))
    try:
        args = parser.parse_args(argv)
        return run(args.layout, args.report, args.klayout, args.top)
    except CLIError as error:
        print(f'Error: {error}', file=sys.stderr)
    except (OSError, ValueError, KeyError, TypeError, ET.ParseError):
        print('Error: invalid technology, manifest or report', file=sys.stderr)
    return 2


if __name__ == '__main__':
    sys.exit(main())
