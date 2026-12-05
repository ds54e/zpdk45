# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Write predictive metal/via R and wire C for a flat layout.

Supply the matching analog design JSON or a user schematic and placements.
The opt-in IO prototype reads a saved pad or shifter and its flat reference.
Exit codes: 0 written, 2 invalid input or tool failure.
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
from tools.zpdk45_drc import CLIError, add_timeout_argument, run_tool
from tools.zpdk45_lvs import report_aliases_input


def os_reason(exc):
    """Keep the OS reason without either filename (including temporary files)."""
    if exc.strerror:
        return exc.strerror
    return str(exc.args[0]) if exc.args else 'Operating-system error'


def _reject_report_constant(constant):
    raise ValueError(f'Invalid JSON report constant {constant}')


def io_mask_check(folder, tech):
    """Run a marker-only layout read in the pinned application before extraction."""
    markers = lvs.excluded_markers(tech)
    if markers:
        marker, = markers
        layers = tech['layers.json']
    else:
        # The earlier kit omits the IO layer, but core PEX must still refuse it.
        marker = lvs.release.read(ROOT/'tech/thkox.json')['marker']
        layers = lvs.release.read(ROOT/'tech/layers.json')
    layer = next(row for row in layers['layers'] if row['name'] == marker)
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


def run(layout, design, output, application, section_limit=5000, section_store=None, *, timeout=None):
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
    if any(report_aliases_input(output, source) for source in (layout, design)):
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

    def invoke(arguments):
        try:
            return run_tool([*command, *arguments], env=env,
                            capture_output=True, text=True, timeout=timeout, check=True)
        except OSError as exc:
            raise ValueError(f'Application {typed["Application"]}: {os_reason(exc)}') from exc

    try:
        version = invoke(['-b', '-v'])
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
                        '-rd', 'request='+str(request)])
            except subprocess.TimeoutExpired as exc:
                layout_name = typed['Layout input']
                if Path(layout_name).is_absolute():
                    layout_name = Path(layout_name).name
                raise ValueError(f'Layout input {layout_name}: native extraction timed out after '
                                 f'{exc.timeout:g} seconds with --section-limit {section_limit}') from exc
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
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--design', help='Design JSON for a shipped analog layout')
    mode.add_argument('--cell', help='Top cell and subcircuit name for a saved user layout')
    parser.add_argument('--netlist', help='Flat guarded-X SPICE schematic for --cell')
    parser.add_argument('--placements', help='MOS and tap placement JSON for core MOS with --cell')
    parser.add_argument('--rc-corner', help='Wire corner for --cell (default: typ)')
    parser.add_argument('--routed-io-prototype', action='store_true',
                        help='Extract mixed IO devices and the full pad stack from a saved layout')
    parser.add_argument('--field-reference', action='append', default=[], metavar='NET=RETURN',
                        help='Assign a route to its bank return in the IO prototype')
    parser.add_argument('--output', required=True)
    parser.add_argument('--klayout', default=executable('klayout'))
    parser.add_argument('--section-limit',type=int,default=5000,help='Maximum distinct solved sections (default: 5000)')
    parser.add_argument('--section-store', default=os.environ.get('ZPDK45_PEX_SECTION_STORE'),
                        help='Reuse solved sections in this directory (or name it with '
                             'ZPDK45_PEX_SECTION_STORE; default: no persistent store)')
    add_timeout_argument(parser)
    args = parser.parse_args(argv)
    if args.design is not None and any(value is not None for value in
                                      (args.netlist, args.placements, args.rc_corner)):
        parser.error('--netlist, --placements and --rc-corner require --cell')
    if args.cell is not None and args.netlist is None:
        parser.error('--cell requires --netlist and --placements for core MOS')
    if args.routed_io_prototype and (args.cell is None or args.placements is not None):
        parser.error('--routed-io-prototype requires --cell and --netlist')
    if args.field_reference and not args.routed_io_prototype:
        parser.error('--field-reference requires --routed-io-prototype')
    try:
        if args.cell is not None:
            selector = 'typ' if args.rc_corner is None else args.rc_corner
            if args.routed_io_prototype:
                from generators.pex import routed_io
                report = routed_io.run(args.layout, args.cell, args.netlist, args.output, args.klayout,
                                       args.section_limit, args.section_store, selector, args.field_reference,
                                       timeout=args.timeout)
            elif args.placements is None:
                from generators.pex import thkox
                report = thkox.run(args.layout, args.cell, args.netlist, args.output, args.klayout,
                                   args.section_limit, args.section_store, selector, timeout=args.timeout)
            else:
                from generators.pex import layout_rc
                report = layout_rc.run(args.layout, args.cell, args.netlist, args.placements, args.output,
                                       args.klayout, args.section_limit, args.section_store, selector,
                                       timeout=args.timeout)
            print(report, file=sys.stderr)
            return 0
        return run(args.layout, args.design, args.output, args.klayout, args.section_limit,
                   args.section_store, timeout=args.timeout)
    except (CLIError, OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        cause = str(exc)
        if isinstance(exc, subprocess.CalledProcessError):
            cause = f'Application {args.klayout}: failed with exit code {exc.returncode}'
        elif isinstance(exc, subprocess.TimeoutExpired):
            app_name = Path(args.klayout).name if Path(args.klayout).is_absolute() else args.klayout
            cause = f'Application {app_name}: timed out after {exc.timeout:g} seconds'
        elif isinstance(exc, OSError):
            cause = os_reason(exc)
        print('Extraction failed: '+cause, file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
