# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Write predictive metal/via R and area, fringe, lateral and substrate C for a flat analog example layout.

Supply the matching analog design JSON. Supported layout routing is metal1,
metal2 and via1. Exit codes: 0 written, 2 invalid input or tool failure.
"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from env.python_requirement import require_python
require_python()

import argparse
import json
import os
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[1]
from generators.klayout import lvs
from generators.klayout.manifest import executable
from generators.pex.extract import application_version
from generators.pex.rules import NETLIST_BYTE_LIMIT
from examples.analog.sim.netlist import specification


def os_reason(exc):
    """Keep the OS reason without either filename (including temporary files)."""
    if exc.strerror:
        return exc.strerror
    return str(exc.args[0]) if exc.args else 'Operating-system error'


def _reject_report_constant(constant):
    raise ValueError(f'Invalid JSON report constant {constant}')


def native_timeout(section_limit):
    # Reserve startup time and a serial budget even when only one process is
    # allocated. Each pair section can require three field solves.
    seconds = 60 + 10 * section_limit
    # The subprocess poll timeout is limited by a signed millisecond count.
    return seconds if seconds < (2**31-1)//1000 else None


def io_mask_check(folder, tech):
    """Run a marker-only layout read in the pinned application before extraction."""
    markers = lvs.excluded_markers(tech)
    if not markers:
        return []
    marker, = markers
    layer = next(row for row in tech['layers.json']['layers'] if row['name'] == marker)
    script = folder/'check_io_mask.py'
    script.write_text(f'''import json
from pathlib import Path
import pya

job = json.loads(Path(request).read_text())
try:
    drawing = pya.LayerInfo({layer['gds_layer']}, {layer['purposes']['drawing']})
    mapping = pya.LayerMap()
    mapping.map(drawing, 0)
    options = pya.LoadLayoutOptions()
    options.set_layer_map(mapping, False)
    options.text_enabled = False
    layout = pya.Layout()
    layout.read(job['layout'], options)
    index = layout.find_layer(drawing)
    if index is not None and any(not cell.shapes(index).is_empty() for cell in layout.each_cell()):
        raise ValueError('PEX_UNSUPPORTED_THICK_OXIDE_IO_MASK: '+{marker!r})
except Exception as error:
    try:
        Path(job['error']).write_text(json.dumps(dict(error=str(error))))
    finally:
        # An exception in a KLayout startup macro alone does not stop the main script.
        pya.Application.instance().exit(2)
''')
    return ['-rm', str(script)]


def run(layout, design, output, application, section_limit=5000, section_store=None):
    if type(section_limit) is not int or section_limit<1:
        raise ValueError("--section-limit must be a positive integer")
    typed = dict(zip(('Layout input', 'Design input', 'Output', 'Application'),
                     map(os.fspath, (layout, design, output, application))))
    paths = {}
    for label, value in typed.items():
        try:
            paths[label] = Path(value).resolve()
        except OSError as exc:
            raise ValueError(f'{label} {value}: {os_reason(exc)}') from exc
    layout, design, output, app = paths.values()

    def diagnostic(cause, folder=None):
        # Native readers can include their resolved input or staging path.
        replacements = {str(path): typed[label] for label, path in paths.items()}
        if folder is not None:
            replacements[str(folder)] = 'temporary extraction files'
        for path in sorted(replacements, key=len, reverse=True):
            cause = cause.replace(path, replacements[path])
        return cause

    for label, path in (('Layout input', layout), ('Design input', design)):
        try:
            present = path.is_file()
        except OSError as exc:
            raise ValueError(f'{label} {typed[label]}: {os_reason(exc)}') from exc
        if not present:
            raise ValueError(f'{label} {typed[label]}: file does not exist or is not a regular file')
    if output in (layout, design):
        raise ValueError(f'Output {typed["Output"]}: must differ from both inputs')
    try:
        circuit = specification(json.loads(design.read_text()))
        tech = lvs.load_tech()
        for device in circuit['devices']:
            model = device['device']
            if model in tech.get('io_devices', {}):
                raise ValueError('PEX_UNSUPPORTED_THICK_OXIDE_IO: '+model)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        cause = os_reason(exc) if isinstance(exc, OSError) else diagnostic(str(exc))
        raise ValueError(f'Design input {typed["Design input"]}: {cause}') from exc
    try:
        present = app.is_file()
    except OSError as exc:
        raise ValueError(f'Application {typed["Application"]}: {os_reason(exc)}') from exc
    if not present:
        raise ValueError(f'Application {typed["Application"]}: set TOOLS_PREFIX or --klayout to the pinned application')
    env = {**os.environ, 'QT_QPA_PLATFORM': 'offscreen'}
    command = [str(app)]

    def invoke(arguments, timeout):
        try:
            return subprocess.run([*command, *arguments], env=env,
                                  capture_output=True, text=True, timeout=timeout, check=True)
        except OSError as exc:
            raise ValueError(f'Application {typed["Application"]}: {os_reason(exc)}') from exc

    try:
        version = invoke(['-b', '-v'], 30)
        application_version(version.stdout.strip())
        # All native validation finishes before replacing the requested output.
        ancestor = output.parent
        while not ancestor.exists():
            ancestor = ancestor.parent
        if not ancestor.is_dir():
            raise ValueError(f'Output {typed["Output"]}: parent path is not a directory')
        with tempfile.TemporaryDirectory(prefix='zpdk45-pex-', dir=ancestor) as folder:
            folder = Path(folder)
            command.extend(io_mask_check(folder, tech))
            destination = folder/'netlist.spice'
            request = folder/'request.json'
            error = folder/'error.json'
            report = folder/'report.json'
            request.write_text(json.dumps(dict(layout=str(layout), design=str(design),
                                              output=str(destination), error=str(error),
                                              section_limit=section_limit, report=str(report),
                                              section_store=str(Path(section_store).resolve()) if section_store else None)))
            try:
                invoke(['-b', '-r', str(ROOT/'generators/pex/command.py'),
                        '-rd', 'request='+str(request)], native_timeout(section_limit))
            except subprocess.TimeoutExpired as exc:
                raise ValueError(f'Layout input {typed["Layout input"]}: native extraction timed out after '
                                 f'{exc.timeout} seconds with --section-limit {section_limit}') from exc
            except subprocess.CalledProcessError as exc:
                if error.is_file():
                    cause = json.loads(error.read_text())['error']
                    cause = cause.replace(str(destination), typed['Output'])
                    cause = diagnostic(cause, folder)
                    raise ValueError(f'Layout input {typed["Layout input"]} with design '
                                     f'{typed["Design input"]}: {cause}') from exc
                raise
            if not destination.is_file() or not 0 < destination.stat().st_size < NETLIST_BYTE_LIMIT:
                raise ValueError('Native extraction did not write a valid netlist')
            report_text = None
            if os.path.lexists(report):
                report_data = json.loads(report.read_text(), parse_constant=_reject_report_constant)
                report_text = json.dumps(report_data, sort_keys=True)
            missing, created = [], []
            parent = output.parent
            while not parent.exists():
                missing.append(parent)
                parent = parent.parent
            try:
                for parent in reversed(missing):
                    try:
                        parent.mkdir()
                    except FileExistsError:
                        if not parent.is_dir():
                            raise
                    else:
                        created.append(parent)
                destination.replace(output)
                if report_text is not None:
                    print(report_text, file=sys.stderr)
            except OSError:
                for parent in reversed(created):
                    try:
                        parent.rmdir()
                    except OSError:
                        pass  # Remove only directories we created which are still empty.
                raise
    except OSError as exc:
        raise ValueError(f'Output {typed["Output"]}: {os_reason(exc)}') from exc
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--layout', required=True)
    parser.add_argument('--design', required=True)
    parser.add_argument('--output', required=True)
    parser.add_argument('--klayout', default=executable('klayout'))
    parser.add_argument('--section-limit',type=int,default=5000,help='Maximum distinct solved sections (default: 5000)')
    parser.add_argument('--section-store', default=os.environ.get('ZPDK45_PEX_SECTION_STORE'),
                        help='Reuse solved sections in this directory (or name it with '
                             'ZPDK45_PEX_SECTION_STORE; default: no persistent store)')
    args = parser.parse_args(argv)
    try:
        return run(args.layout, args.design, args.output, args.klayout, args.section_limit, args.section_store)
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        cause = str(exc)
        if isinstance(exc, subprocess.CalledProcessError):
            cause = f'Application {args.klayout}: failed with exit code {exc.returncode}'
        elif isinstance(exc, subprocess.TimeoutExpired):
            cause = f'Application {args.klayout}: timed out after {exc.timeout} seconds'
        elif isinstance(exc, OSError):
            cause = os_reason(exc)
        print('Extraction failed: '+cause, file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
