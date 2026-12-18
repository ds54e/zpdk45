# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Add isolated metal fill to flat rectangular GDS using technology rules.

Exit codes: 0 all selected density windows met, 1 residual density windows
(recorded in the report), 2 refused input or resource/tool failure. Existing
shapes are preserved. Output is published only after fill finishes.
"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from env.python_requirement import require_python
require_python()

import hashlib
import json
import os
import subprocess
import tempfile
from generators.fill import FillEngine
from generators.fill.gds import MAX_FILE_BYTES, REFUSALS, layer_selection
from generators.klayout.generate import load_tech
from generators.klayout.manifest import executable
from tools.strict_io import parse_strict_json
from tools.zpdk45_drc import Parser, CLIError, add_timeout_argument, run_tool

ROOT = Path(__file__).resolve().parents[1]


def report_totals(data, layers, engine):
    records = data['layers']
    if not isinstance(records, list):
        raise ValueError('Invalid fill report layer list')
    remaining = set(layers)
    count = residual = 0
    for record in records:
        name = record['layer']
        if name not in remaining:
            raise ValueError('Unexpected or repeated fill report layer')
        remaining.remove(name)
        shapes = record['fill_shapes']
        windows = record['after']
        if type(shapes) is not int or shapes < 0:
            raise ValueError('Invalid fill shape count')
        if not isinstance(windows, list) or not windows:
            raise ValueError('Invalid fill report final windows')
        minimum = engine._rule('PRJ.DENSITY.1', 'density_min', 'percent', name)['value'] / 100
        maximum = engine._rule('PRJ.DENSITY.2', 'density_max', 'percent', name)['value'] / 100
        count += shapes
        for window in windows:
            fraction = window['fraction']
            if type(fraction) not in (int, float) or not 0 <= fraction <= 1:
                raise ValueError('Invalid fill report density fraction')
            below = window['below_minimum']
            above = window['above_maximum']
            if type(below) is not bool or type(above) is not bool:
                raise ValueError('Invalid fill report density flags')
            if below != (fraction < minimum) or above != (fraction > maximum):
                raise ValueError('Fill report density flags contradict the fraction')
            residual += below or above
    if remaining:
        raise ValueError('Missing requested fill report layer')
    return count, residual


def run(layout, output, report, layers, top=None, keepouts=None, *, timeout=None):
    if keepouts == '':
        raise CLIError('--keepouts requires a non-empty filename')
    layout, output, report = (Path(p).resolve() for p in (layout, output, report))
    keepouts = Path(keepouts) if keepouts is not None else None
    paths = [layout, output, report] + ([keepouts.resolve()] if keepouts is not None else [])
    if len(set(paths)) != len(paths):
        raise CLIError('Input, output, report and keepouts must differ')
    if not layout.is_file() or layout.stat().st_size > MAX_FILE_BYTES:
        raise CLIError('Layout is missing or exceeds the supported file size')
    if output.is_dir() or report.is_dir():
        raise CLIError('Output and report destinations must be files')
    if output.suffix.lower() != '.gds':
        raise CLIError('Output must be a GDS file')
    tech = load_tech()
    layer_selection(layers, tech)
    blocks = []
    if keepouts is not None:
        if keepouts.stat().st_size > MAX_FILE_BYTES:
            raise CLIError('Keepouts exceed the supported file size')
        blocks = parse_strict_json(keepouts.read_bytes(), 'keepouts')
    # Staging beside the output makes the final GDS replacement atomic.
    with tempfile.TemporaryDirectory(prefix='.zpdk45-fill-', dir=output.parent) as temporary:
        work = Path(temporary)
        job = dict(layout=str(layout), output=str(work/'filled.gds'), report=str(work/'report.json'),
                   layers=layers, top=top, keepouts=blocks)
        (work/'job.json').write_text(json.dumps(job, allow_nan=False))
        try:
            result = run_tool([executable('python'), '-m', 'generators.fill.gds', str(work/'job.json')],
                              cwd=ROOT, capture_output=True, timeout=timeout)
        except (OSError, subprocess.SubprocessError):
            raise CLIError('Fill exceeded its time limit or the pinned tool could not run') from None
        if result.returncode:
            token = result.stderr.strip()
            token = token.decode('ascii') if token in {t.encode('ascii') for t in REFUSALS} else 'READER_FAILURE'
            raise CLIError(f'{token}: {REFUSALS[token]}')
        data = json.loads((work/'report.json').read_text())
        count, residual = report_totals(data, layers, FillEngine(tech['rules.json']))
        summary = f'Fill: {count} shapes, {residual} density windows remain; see report'
        data['output_gds_sha256'] = hashlib.sha256((work/'filled.gds').read_bytes()).hexdigest()
        # Stage the report before publishing either result; do not truncate a
        # previous output when an invalid report destination is supplied.
        staged = tempfile.NamedTemporaryFile(dir=report.parent, prefix='.zpdk45-fill-', delete=False)
        try:
            with staged:
                staged.write((json.dumps(data, indent=2, sort_keys=True, allow_nan=False)+'\n').encode('utf-8'))
            os.replace(work/'filled.gds', output)
            try:
                os.replace(staged.name, report)
            except OSError:
                raise CLIError('Report replacement failed; the output GDS was already replaced; rerun to publish a matching pair') from None
        finally:
            Path(staged.name).unlink(missing_ok=True)
    print(summary)
    return int(bool(residual))


def main(argv=None):
    parser = Parser(description=__doc__, prog='zpdk45_fill.py', allow_abbrev=False)
    parser.add_argument('--layout', required=True)
    parser.add_argument('--output', required=True)
    parser.add_argument('--report', required=True)
    parser.add_argument('--layers', nargs='+', required=True)
    parser.add_argument('--top')
    parser.add_argument('--keepouts', help='JSON array of rectangles [x0,y0,x1,y1] in nm')
    add_timeout_argument(parser, 'fill process')
    try:
        args = parser.parse_args(argv)
        return run(args.layout, args.output, args.report, args.layers, args.top, args.keepouts,
                   timeout=args.timeout)
    except CLIError as error:
        print(f'Error: {error}', file=sys.stderr)
    except (OSError, ValueError, KeyError, TypeError):
        print('Error: invalid fill input, technology or output destination', file=sys.stderr)
    return 2


if __name__ == '__main__':
    raise SystemExit(main())
