# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Generate the layouts and a relocatable KLayout PCell library."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from env.python_requirement import require_python
if __name__ == '__main__':
    require_python()

import argparse
import ast
from dataclasses import replace
from hashlib import sha256
import json
import re
import shutil
import xml.etree.ElementTree as ET
try:
    from generators.digital.library import LibraryError
except ModuleNotFoundError:
    class LibraryError(ValueError):
        pass
from generators.klayout import generate, lvs, release
from generators.symbols import schematic
from tools.strict_io import parse_strict_json

ROOT = Path(__file__).resolve().parents[2]

# Netgen identifies the compared layout and reference circuits by these numbers.
NETGEN_CIRCUIT_NUMBERS = (1, 2)

# The benches use a few definitions of source-tree tools whose other functions
# need the whole check suite or checkout. Install only these definitions.
REDUCED_MODULES = {
    'examples/analog/schematic.py': ('CORNERS', 'selectors'),
    'tools/clkbuf_handoff.py': ('RENAME_NOREPLACE', '_rename_noreplace'),
    'tools/release_closure.py': ('DIRECTORY_FLAGS', 'FILE_FLAGS', '_lstat', 'safe_path', 'open_entry',
                                 'open_directory', 'output_lock'),
}


def reduced_module(path, names):
    """Return the named top-level definitions of a source file and its library imports."""
    source = (ROOT/path).read_text()
    lines = source.splitlines(keepends=True)
    parts = [*lines[:2], '"""Definitions used by the installed benches."""\n']
    missing = set(names)
    for node in ast.parse(source).body:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            module = node.module if isinstance(node, ast.ImportFrom) else node.names[0].name
            if not (ROOT/module.split('.')[0]).is_dir():
                parts.append(ast.unparse(node)+'\n')
            continue
        targets = node.targets if isinstance(node, ast.Assign) else [node]
        found = missing.intersection(getattr(item, 'name', getattr(item, 'id', None)) for item in targets)
        if found:
            start = min(item.lineno for item in (node, *getattr(node, 'decorator_list', ())))
            parts.append('\n\n'+''.join(lines[start-1:node.end_lineno]))
            missing -= found
    if missing:
        raise ValueError(f'{path}: missing definitions {sorted(missing)}')
    return ''.join(parts)


def netgen_setup(tech=None, *, include_io=False, selected=None):
    """Generate the shared MOS setup from the device contracts."""
    if selected is None:
        from generators.klayout.netlist_ref import reference_kit_version

        selected = reference_kit_version() if tech is not None else release.kit_version()
    models = lvs.mos_specification(tech if tech is not None else lvs.load_tech(),
                                   include_io=include_io)['devices']
    lines = ['# Generated from devices; predictive MOS-only netgen setup.']

    def add(command, option, number, name):
        line = f'{command} "-circuit{number} {name}" {option}'
        # Netgen only creates classes instantiated in each input circuit.
        if include_io:
            line = f'if {{"{name}" in [cells list all -circuit{number}]}} {{ {line} }}'
        lines.append(line)

    for name, contract in sorted(models.items()):
        for number in NETGEN_CIRCUIT_NUMBERS:
            add('model', 'nmos' if contract['well'] == 'pwell' else 'pmos', number, name)
    lines.extend(('permute default', 'property default'))
    # Floating-point text initializes netgen's floating property tolerance.
    # From 5.5, keep distinct MOS units separate so Netgen can match their properties.
    for name in sorted(models):
        for number in NETGEN_CIRCUIT_NUMBERS:
            add('property', 'tolerance {w 0.0} {l 0.0} {nf 0.0}', number, name)
            if selected >= (5, 5) or 'body_tap' in models[name]:
                add('property', 'parallel disable', number, name)
    return '\n'.join(lines) + '\n'


def install_netgen_setups(out, directory=ROOT/'tech'):
    tech = lvs.load_tech(directory)
    selected = release.kit_version(directory)
    target = out/'libs.tech/klayout/lvs/zpdk45_setup.tcl'
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(netgen_setup(tech, selected=selected))
    if release.includes(lvs.ROUTED_IO_SETUP, selected):
        (out/lvs.ROUTED_IO_SETUP).write_text(netgen_setup(tech, include_io=True, selected=selected))


def library_selectors(root=ROOT):
    """Build-only inventory: the reference reader never opens model libraries."""
    return {name: sorted(sections) for name, sections in schematic.symbols.discover(root).items()}


def install_inputs(out, projection=None):
    """Install the relocatable layout readers and their technology and device data."""
    projection = projection or release.Projection()
    marker = dict(version='.'.join(map(str, projection.version)))
    if projection.oxide:
        marker['thkox_body_modes'] = projection.body_modes
    # An optional supplement can disappear between builds into the same directory.
    for path in (release.LAYOUT_OPTION, release.AC_RANGE):
        if not projection.includes(path) or not (projection.ownership.root/path).is_file():
            (out/path).unlink(missing_ok=True)
    non_mos_devices = []
    omitted_contracts = any('technology' in group for group in projection.omitted)
    for name in ('tech', 'devices', 'devices/hvt', 'devices/thkox', 'generators/pcells'):
        if not projection.includes(name):
            continue
        target = out/name
        target.mkdir(parents=True, exist_ok=True)
        source_dir = ROOT/name
        if name == 'tech':
            source_dir = projection.directory
        elif name.startswith('devices') and (projection.directory.parent/'devices').is_dir():
            source_dir = projection.directory.parent/name
        for source in source_dir.iterdir():
            if source.suffix not in ('.json', '.py'):
                continue
            if not name.startswith('devices') and not projection.includes(name+'/'+source.name):
                continue
            dest = target/source.name
            if name == 'tech':
                if source.name not in projection.data:
                    continue
                projected = projection.data[source.name]
                if json.loads(source.read_bytes()) != projected:
                    dest.write_text(json.dumps(projected, indent=2, ensure_ascii=False)+'\n')
                    continue
            if source.name == 'hvt_rules.py':
                _, source = release.mos_reader(projection.oxide)
            if name.startswith('devices'):
                path = name+'/'+source.name
                contract = release.read(source)
                if not projection.includes(path, contract):
                    if path != release.AC_RANGE:
                        omitted_contracts = True
                    dest.unlink(missing_ok=True)
                    continue
                device = release.device_name(path, contract)
                if device is not None and not contract.get('spice_model'):
                    non_mos_devices.append(device)
            if source.suffix == '.py':
                content = (release.installed_text(name+'/'+source.name, omitted=projection.omitted).encode()
                           if source.name == 'zpdk45_pcells.py' else source.read_bytes())
                if dest.is_file() and dest.read_bytes() == content:
                    continue
                dest.with_suffix('.pyc').unlink(missing_ok=True)
                for cache in (dest.parent/'__pycache__').glob(dest.stem + '.*.pyc'):
                    if release.module_path(str(cache)) == str(dest):
                        cache.unlink()
                dest.write_bytes(content)
            else:
                shutil.copyfile(source, dest)
    if not projection.oxide:
        marker['extended_reader_from'] = projection.ownership.files['tech/thkox.json']
    if omitted_contracts:
        # Once a later declaration is removed, its own release tag is no
        # longer available to a relocated reader checking for missing inputs.
        marker['non_mos_devices'] = sorted(non_mos_devices)
    (out/'tech/kit.json').write_text(json.dumps(marker)+'\n')
    # The spiral PCell builds the standard-library Segment objects of the inductance model.
    passive_modules = projection.ownership.required_installed(
        projection.version, source='generators/pcells/res_poly_hr_spec.py')
    for name in ('generators/inductor/geometry.py', 'generators/pex/__init__.py',
                 'generators/pex/rules.py', 'env/python_requirement.py',
                 *(path for path in sorted(passive_modules) if path.startswith('generators/pex/'))):
        if not projection.includes(name):
            continue
        target = out/name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT/name, target)


def install_hvt_example(pdk):
    """Install the matched inverter views and benches that use the kit's TT libraries."""
    from examples.analog.hvt_inverter import bench, layout
    from examples.analog.sim.netlist import render
    from generators.digital.stdcells.gds import write_gds
    from generators.klayout import netlist_ref

    analog = pdk/'examples/analog'
    out = analog/'hvt_inverter'
    for folder in ('layout', 'netlist', 'schematic', 'sim'):
        (out/folder).mkdir(parents=True, exist_ok=True)
    for name in ('analog_port.sym', 'xschemrc'):
        shutil.copyfile(analog/'schematic'/name, out/'schematic'/name)

    symbols = schematic.symbols
    symbol_dir = pdk/'libs.tech/xschem/zpdk45'
    geometries = layout.build_pair()
    pins = [pin[2] for pin in geometries['svt'].pins]
    circuits = {}
    for geometry in geometries.values():
        cell = geometry.name.upper()
        name = geometry.name+'.cdl'
        source = ROOT/'examples/analog/hvt_inverter'/name
        reference, _ = netlist_ref.parse(source.read_text(), cell)
        design = dict(schema_version=1, units='nm', name=geometry.name, pins=pins,
                      nets=[net[0] for net in reference['expected_nets']], devices=reference['devices'])
        circuits[cell] = render(design)
        shutil.copyfile(source, out/'netlist'/name)

        # The flat writer takes GDS text pins together with the other labels.
        gds = replace(geometry, name=cell, labels=geometry.labels+geometry.pins, pins=())
        write_gds(gds, out/'layout'/(geometry.name+'.gds'))

        instances = [dict(contract=d['device'], symbol=d['device']+'_x.sym',
                          name='X'+d['name'], values=d['parameters'], nets=d['terminals'])
                     for d in reference['devices']]
        text = schematic.schematic(dict(selector=symbols.MIXED_SYMBOL, instances=instances), symbol_dir)
        for index, pin in enumerate(pins):
            text += f'C {{analog_port.sym}} 800 {index*100} 0 0 {{name=p{index} lab={pin}}}\n'
        (out/'schematic'/(cell+'.sch')).write_text(text)

    libraries = [f'.lib ../../../../libs.tech/ngspice/{name} tt' for name in symbols.MIXED_LIBRARIES]
    for analysis in bench.ANALYSES:
        text, _ = bench.deck(circuits, libraries, pins, analysis)
        (out/'sim'/(analysis+'.cir')).write_text(text)


# The installed command. It stays within old Python syntax so that an old
# interpreter reaches the version message, and no failure of it exits 0 to 3.
# REUSE-IgnoreStart
ZPROBE_LAUNCHER = '''#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Run the Z-Probe command of this installed kit."""
import os
from pathlib import Path
import sys

sys.dont_write_bytecode = True


def fail_closed(kind, error, trace):
    try:
        sys.stderr.write('zprobe: internal error: ' + kind.__name__ + ': ' + str(error) + '\\n')
        sys.stderr.flush()
    finally:
        os._exit(70)


sys.excepthook = fail_closed
if sys.version_info < (3, 12):
    sys.stderr.write('zprobe: Python 3.12 or later is required\\n')
    raise SystemExit(5)
pdk_root = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(pdk_root))
from generators.zprobe.cli import main
code = main()
try:
    sys.stdout.flush()
except (OSError, ValueError):
    os._exit(70)  # a lost receipt must not turn into the interpreter's own exit code
raise SystemExit(code)
'''
# REUSE-IgnoreEnd


def install_zprobe(out, *, selected):
    """Install the Z-Probe command and its audits from release 5.5."""
    if selected < (5, 5):
        return
    names = release.checkout_ownership().required_installed(selected, source='generators/zprobe')
    for name in sorted(names - {'bin/zprobe'}):
        target = out/name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT/name, target)
    launcher = out/'bin/zprobe'
    launcher.parent.mkdir(parents=True, exist_ok=True)
    launcher.write_text(ZPROBE_LAUNCHER)
    launcher.chmod(0o755)


def installed_notice(root=ROOT, *, selected=None):
    """Rewrite the installed notice from 5.5 onward and preserve earlier bytes."""
    if selected is None:
        selected = release.kit_version(root/'tech')
    path = root/'NOTICE'
    if selected < (5, 5):
        return path.read_bytes()

    ncsu = release.read(root/'sources/ncsu-freepdk45-page.json')['license_statement']
    method = release.read(root/'models/fit/log/shipped/provenance.json')['method']
    repository = 'In the ZPDK45 source repository (not installed in this kit),\n'
    replacements = (
        (' See\nmodels/fit/README.md for the clean-room breaches involving an earlier\n'
         "project card and historical fit records. The earlier fit's read log is\n"
         'outside the public tree. See models/targets/README.md for the pilot\n'
         'comparison and the gaps in what is known about its influence on the targets.',
         '\n' + repository +
         'models/fit/README.md describes the clean-room breaches involving an earlier\n'
         'project card and historical fit records. models/targets/README.md describes\n'
         'the pilot comparison and the gaps in what is known about its influence on\n'
         "the targets. The earlier fit's read log is outside the public tree."),
        (' The source record quotes the full\nlicence statement.',
         "\nNC State's FreePDK45 documentation states the following.\n"
         f'"{ncsu}"\n'
         'The quotation refers to the FreePDK45 distribution. This kit provides\n'
         'the Apache License in LICENSE.'),
        ('The source record gives the capture identity and the page restriction.',
         repository + 'sources/sakurai-spn-20000471-capacitance.json gives the capture identity\n'
         'and the page restriction.'),
        ('The BSIM4 default values were obtained by running the pinned simulator,\n'
         'without reading its source files for those values. See the method field in\n'
         'models/fit/log/shipped/provenance.json and the showmod extraction in\n'
         'models/fit/spice.py.',
         'The BSIM4 default values were extracted at runtime using the pinned ngspice\n'
         'showmod command, without reading the simulator source for those values.\n'
         + repository +
         'models/fit/spice.py implements the extraction and\n'
         'models/fit/log/shipped/provenance.json records the fit method.\n'
         f'"{method}"'),
        ('The source record gives "Copyright 1985-2018',
         repository + 'sources/ngspice-44.2.json gives "Copyright 1985-2018'),
        ('See the BSIM4\nsource records above.',
         'The BSIM4 attribution\nis given above.'),
        (' See the source record for the excerpt.',
         '\n' + repository + 'sources/netgen-1.5.328.json contains the excerpt.'),
        (' The source record lists the bundled files. Their\n'
         'individual grants remain unverified.',
         ' Their individual grants remain unverified.\n'
         + repository + 'sources/klayout-0.30.7.json lists the bundled files.'),
        ('identified\nin sources/klayout-0.30.7.json. That record details its bundled libraries.',
         'identified\nin sources/klayout-0.30.7.json in the ZPDK45 source repository.\n'
         'That record details its bundled libraries.'),
        ('listed in the source record. Berkeley ABC\n',
         'listed in sources/openroad-orfs-26Q2.json.\nBerkeley ABC '),
        ('The source\nrecord describes the evidence and scope of the file inventory.',
         'The ZPDK45 source\nrepository record describes the file inventory and the evidence for it.'),
    )
    notice = path.read_text(encoding='utf-8')
    for original, replacement in replacements:
        if notice.count(original) != 1:
            raise ValueError(f'Expected one occurrence in NOTICE of {original!r}')
        notice = notice.replace(original, replacement)
    version = '.'.join(map(str, selected))
    scope = (
        f'Installed ZPDK45 kit, version {version}\n'
        'Paths under sources/, models/fit/, and models/targets/ refer to the\n'
        'matching version of the ZPDK45 source repository at\n'
        'https://github.com/ds54e/zpdk45. Those records are not bundled in this kit.\n\n'
    )
    return (scope + notice).encode('utf-8')


def build(out, *, liberty_root=ROOT, selected=None):
    out = Path(out)
    if selected is None:
        selected = release.kit_version()
    projection = release.Projection(selected=selected)
    from generators.digital.library import (EULER_FIRST, LIBERTY_PATH, check_euler_areas,
                                            install as liberty_install)
    liberty_install(out, root=liberty_root, selected=selected)
    generate.generate(out, doc=generate.load_tech(projection=projection))
    lvs.generate(out)
    install_inputs(out, projection)
    macro = ET.Element('klayout-macro')
    code = '''from pathlib import Path
import sys
import pya
root = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(root))
from generators.pcells.zpdk45_pcells import register
register(pya, root)
'''
    for key, value in [('description', 'ZPDK45 predictive PCells'), ('version', '1.0'),
                       ('autorun', 'true'), ('interpreter', 'python'), ('text', code)]:
        ET.SubElement(macro, key).text = value
    target = out/'libs.tech/klayout/pymacros/zpdk45.lym'
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(ET.tostring(macro, encoding='unicode')+'\n')
    # Optional routed LVS uses the same device contracts as the KLayout deck.
    install_netgen_setups(out)
    (out/'libs.tech/klayout/lvs/library_selectors.json').write_text(
        json.dumps(library_selectors(), indent=2)+'\n')
    schematic.install(out)
    from generators.digital.stdcells import install as standard_cells
    if selected >= EULER_FIRST:
        timing = release.read(out/LIBERTY_PATH/'record.json')['provenance']
        standard_cells.install_euler(out, characterized=timing['euler3cell_cdl_sha256'])
        check_euler_areas(out)
    else:
        standard_cells.install(out)
    from generators.io.views import install as io_cells
    io_cells(out)
    from generators.digital.platform.generate import install as platform_install
    platform_install(out)
    from generators.digital.librelane.generate import install as librelane_install
    librelane_install(out)
    from examples.analog.generate import install as analog_install
    analog_install(out)
    install_hvt_example(out)
    install_ldo_bench(out)
    if release.includes('examples/inductor'):
        from examples.inductor.tank.generate import install as tank_install
        tank_install(out)
    from examples.first_exercise import install as first_exercise_install
    first_exercise_install(out)
    from generators.pex.generate import install as pex_install
    pex_install(out, selected=selected)
    install_post_sim_sources(out, selected=selected)
    install_release_assets(out, selected=selected)
    shutil.copyfile(ROOT/'LICENSE', out/'LICENSE')
    (out/'NOTICE').write_bytes(installed_notice(ROOT, selected=selected))
    shutil.copytree(ROOT/'LICENSES', out/'LICENSES', dirs_exist_ok=True)
    from generators.sram.install import install_views
    install_views(out)
    install_zprobe(out, selected=selected)
    # Clear release-owned outputs of an earlier build into the same directory.
    later = release.later_components(selected)
    if later:
        parents = {parent for group in later for name in group['installed']
                   for parent in (out/name).parents if parent.is_relative_to(out)}
        parents |= {parent/'__pycache__' for parent in parents}
        for path in sorted(out.rglob('*'), reverse=True):
            relative = path.relative_to(out).as_posix()
            if path.is_file() and release.later_file(relative, later):
                path.unlink()
            elif (path.is_dir() and (path in parents or release.later_file(relative + '/', later))
                  and not any(path.iterdir())):
                path.rmdir()
    return out


def verify_v40_liberty_manifest(out):
    """Check the installed Liberty files against their assembly manifest."""
    manifest_path = out/'liberty/v40/assembly_manifest.json'
    try:
        manifest = release.loads_strict(manifest_path.read_bytes(), source='Liberty manifest')
        installed = {path.name for path in manifest_path.parent.iterdir() if path.name.endswith('.lib')}
    except (OSError, ValueError) as exc:
        raise LibraryError(f'{manifest_path}: {exc}') from exc
    files = manifest.get('files') if isinstance(manifest, dict) else None
    if not isinstance(files, dict) or not files:
        raise LibraryError(f'{manifest_path}: expected a non-empty files mapping')
    for name, expected_sha in sorted(files.items()):
        if not name or name == '.' or any(token in name for token in ('/', '\\', '..', '\0')):
            raise LibraryError(f'{manifest_path}: invalid filename {name!r}')
        if not isinstance(expected_sha, str) or not re.fullmatch(r'[0-9a-f]{64}', expected_sha):
            raise LibraryError(f'{manifest_path}: invalid SHA-256 for {name}')
        path = manifest_path.parent/name
        try:
            if path.is_symlink() or not path.is_file():
                raise LibraryError(f'{path}: expected a regular file')
            actual_sha = sha256(path.read_bytes()).hexdigest()
        except OSError as exc:
            raise LibraryError(f'{path}: {exc.strerror}') from exc
        if actual_sha != expected_sha:
            raise LibraryError(f'{path}: SHA-256 mismatch (expected {expected_sha}, got {actual_sha})')
    if unlisted := sorted(installed - files.keys()):
        raise LibraryError(f'{", ".join(unlisted)}: unlisted in {manifest_path}')


# Release 4.5 shipped the ngspice runner inside the probe module; the sources now keep it in
# tools/strict_io.py. A 4.5 kit gets the three shipped files back, byte for byte.
SHIPPED_45 = {
    'generators/mixed/v45_sar10b.py': 'aab22e340d9f65ce1c922e41e47c16c0122365d51cfe5cb40c985f199ddb9130',
    'tools/stage0_p1_m1_probes.py': '5e3c0d1e06abd3a23ef57ff804a9e9a069f0c6ffcad0f4d796f46f57515c6b71',
    'tools/strict_io.py': '2f4f467f7245f6621915de598ef34d0e289acfdf234b04c46a28d16cf725718e',
}


def swap_source(text, old, new=''):
    if text.count(old) != 1:
        raise ValueError(f'Legacy release sources: expected one {old[:50]!r}')
    return text.replace(old, new)


def shipped_sar_source(root):
    """Recover the SAR source before the 5.5 comparator evaluation window."""
    sar = (root/'generators/mixed/v45_sar10b.py').read_text()
    start = sar.index('TEN_EVAL_RELEASE = ')
    sar = sar[:start] + '\n\n' + sar[sar.index('def library_sections', start):]
    start = sar.index('    ]\n    if selected >= TEN_EVAL_RELEASE:')
    stop = sar.index("        f'Beval eval 0 v={evaluate}',\n", start)
    sar = sar[:start] + "        f'Beval eval 0 v={vdd}*v(clock)*v(convert)',\n" + sar[stop:].split('\n', 1)[1]
    start = sar.index('    selected = selected_kit_version()\n', sar.index('def verify('))
    sar = sar[:start] + sar[sar.index('    expected = dict(', start):]
    sar = swap_source(sar, 'input_digest=digest)', 'input_digest=input_digest(blocks(corner)))')
    sar = swap_source(sar, '    ])\n    for node in', '    ]\n    for node in')
    return (sar.replace('import re\n', '')
            .replace(', *, kit_version=None', '')
            .replace(', kit_version=selected', '')
            .replace('    selected = selected_kit_version() if kit_version is None else kit_version\n', '')
            .replace("    evaluate = f'{vdd}*v(clock)*v(convert)'\n", ''))


def shipped_45_sources(root=ROOT):
    """Rebuild the 4.5 bytes of the moved runner; refuse any result that differs from the release."""
    sar = shipped_sar_source(root)
    probes, shared = ((root/name).read_text() for name in tuple(SHIPPED_45)[1:])
    swap = swap_source

    def span(text, start, end):
        first = text.index(start)
        return text[first:text.index(end, first)]

    def block(start, end=None):
        text = span(shared, start, end) if end else shared[shared.index(start):]
        return text.rstrip('\n') + '\n\n\n'

    thread = span(shared, 'THREAD_ENV = ', 'SPICE_TIMEOUT_SECONDS = ')
    timeout = span(shared, 'SPICE_TIMEOUT_SECONDS = ', 'SIM_ERROR = ')
    error = span(shared, 'SIM_ERROR = ', '\n)\n') + '\n)\n'
    writer = block('@contextmanager\ndef output_parent', 'def raw_plots')
    runner = swap(block('def raw_plots').rstrip('\n') + '\n\n\n',
                  '    # Only the raw-file reader needs NumPy; every other user stays standard library.\n'
                  '    import numpy as np\n\n')

    sar = swap(sar, 'from tools.strict_io import Spice,', 'from tools.stage0_p1_m1_probes import Spice,')
    probes = swap(probes, span(probes, '# The ngspice runner', 'if __name__'), thread)
    for anchor, text in (('import argparse\n', 'from contextlib import contextmanager\n'),
                         ('import secrets\n', 'import stat\n'),
                         ('OP_METRICS = ("id", "vth", "gm", "gds", "cgg", "cgd")\n', error)):
        probes = swap(probes, anchor, anchor + text)
    for anchor, text in (('TERMINALS = ', timeout), ('def atomic_json(', writer), ('def num(', runner)):
        probes = swap(probes, anchor, text + anchor)

    shared = shared[:shared.index('@contextmanager\ndef output_parent')].rstrip('\n') + '\n'
    for old in (thread + timeout + error, 'import subprocess\n', 'from time import perf_counter\n',
                'ROOT = Path(__file__).resolve().parents[1]\n'):
        shared = swap(shared, old)
    shared = swap(shared, 'JSON, publish files through directory descriptors and run ngspice.',
                  'JSON, and publish files through directory descriptors.')

    sources = dict(zip(SHIPPED_45, (text.encode() for text in (sar, probes, shared)), strict=True))
    changed = [name for name, data in sources.items() if sha256(data).hexdigest() != SHIPPED_45[name]]
    if changed:
        raise ValueError(f'release 4.5 sources differ from the shipped files: {changed}')
    return sources


def shipped_50_limits(root):
    """Recover the published 5.0 page when a direct build starts with 5.5 docs."""
    data = (root/'docs/limits.md').read_bytes()
    page, *later = re.split(r'\n#{2,3} Release 5\.5 evidence cards\n', data.decode(), maxsplit=1)
    if later:
        page = re.sub(r'(?<=\nits magnitude\. )In the release 1\.3 AC cards, [^\n]+',
                      'Body-effect values are unfitted BSIM4 defaults.', page)
        page = re.sub(r'(?<=\n## Library section selection\n\n)When you use passives.*?'
                      r'The base `zpdk45\.lib` may also supply direct',
                      'Select one transistor subcircuit section and one passive section per run\n'
                      'when both are needed. The base `zpdk45.lib` may also supply direct', page, flags=re.S)
        page = re.sub(r'cannot reliably reject this combination\.\n\nWith `zpdk45_mc\.lib`.*?'
                      r'(?=\n\nLoading the base library)',
                      'cannot reliably reject this combination. Combining passive sections\n'
                      'currently causes a parameter error. A zero exit status does not prove\n'
                      'that the intended corner was selected.', page, flags=re.S)
        page = re.sub(r'(?<=\n## Passive and multiplier checks\n\n)The shipped `res_poly` model.*?'
                      r'(?=\n\nThe square spiral)',
                      'The poly resistor loads in all three sections. Its resistance follows\n'
                      'the formula and project temperature coefficients in the passive library\n'
                      'header, checked within 0.1 % at -40, 27 and 125 °C. The low, typical\n'
                      'and high multipliers are project values, not measured process spread.', page, flags=re.S)
        data = page.encode()
    if sha256(data).hexdigest() != '2908d7f4cafbe478bd6d1400a69cbe2f4ae15cbd5991e2d3072286a3f13c46e5':
        raise ValueError('release 5.0 limits differ from the shipped file')
    return data


def selected_capabilities(root, *, selected):
    """Project the capability registry for the selected limits page."""
    data = (root/'models/capabilities.json').read_bytes()
    capabilities = parse_strict_json(data, 'models/capabilities.json')
    entries = capabilities['limits']
    digital = capabilities['capabilities']['digital']
    changed = False
    for introduced, anchor, heading, names in (
            ((5, 0), 'release-50-compact-standard-cells', 'Release 5.0 compact standard cells',
             ('standard_cell_liberty', 'standard_cells_and_tech_lef')),
            ((5, 0), 'release-50-evidence-cards', 'Release 5.0 evidence cards',
             ('routed_timing', 'standard_cell_liberty')),
            ((5, 5), 'release-55-evidence-cards', 'Release 5.5 evidence cards', ())):
        key = f'limit.{anchor}'
        if selected < introduced and key in entries:
            del entries[key]
            for name in names:
                digital[name]['limit_ids'].remove(key)
            changed = True
        elif selected >= introduced and key not in entries:
            entries[key] = dict(anchor=anchor, doc_path='docs/limits.md', heading=heading)
            for name in names:
                digital[name]['limit_ids'].append(key)
            changed = True
    return (json.dumps(capabilities, sort_keys=True, indent=2) + '\n').encode() if changed else data


def shipped_50_sources(root):
    """Rebuild the published 5.0 command support files from the current sources."""
    schema = swap_source((root/'generators/zprobe/schema.py').read_text(),
                         '.parents[2]', '.parents[1]')
    selector = (root/'generators/digital/flow/kit_select.py').read_text()
    selector = swap_source(selector, "'5.0', '5.5'", "'5.0'")
    selector = swap_source(selector, 'selectable releases of a source marker, or None without them',
                           'selectable pair of a source marker, or None without one')
    selector = swap_source(selector, 'The list contains at least two known releases',
                           'The pair is two known releases')
    selector = swap_source(selector, 'len(pair) < 2', 'len(pair) != 2')
    selector = swap_source(selector, 'must list at least two versions', 'must list exactly two versions')
    selector = swap_source(selector, "    numbers = [parse_version(tag, f'{label} selectable version', KNOWN) for tag in pair]\n"
                           '    if any(low >= high for low, high in zip(numbers, numbers[1:])):',
                           "    low, high = (parse_version(tag, f'{label} selectable version', KNOWN) for tag in pair)\n"
                           '    if low >= high:')
    selector = swap_source(selector, 'canonical versions in increasing order', 'two canonical versions, increasing')
    selector = swap_source(selector, 'without a list only the known releases', 'without a pair only the known releases')
    budget = (root/'tools/code_budget_gate.py').read_text()
    budget = swap_source(budget, budget[budget.index('# Release 5.5 limits.'):budget.index('VERSIONED_NAME = ')])
    budget = swap_source(budget, budget[budget.index('    v55_ok = '):budget.index('    status = {stage:')])
    budget = swap_source(budget, ", ('v55', v55_ok)")
    budget = swap_source(budget, "('v50', v50_prod_loc, v50_verif_loc),\n"
                         "                                              ('v55', v50_prod_loc, v50_verif_loc)",
                         "('v50', v50_prod_loc, v50_verif_loc)")
    budget = swap_source(budget, ", 'v55'")
    budget = (budget.replace('Only releases 5.0 and 5.5 read', 'Only release 5.0 reads')
              .replace('Releases 5.0 and 5.5 match', 'Release 5.0 matches')
              .replace('Releases 5.0 and 5.5 count', 'Release 5.0 counts'))
    return {'checks/evidence_schema.py': schema.encode(),
            'generators/digital/flow/kit_select.py': selector.encode(),
            'docs/limits.md': shipped_50_limits(root),
            'models/capabilities.json': selected_capabilities(root, selected=(5, 0)),
            'tools/code_budget_gate.py': budget.encode()}


def install_release_assets(out, *, selected):
    """Copy the model, technology, timing, bench, record and replay files added since 4.0."""
    if selected < (4, 0):
        return
    owners = release.checkout_ownership()
    manifest = 'liberty/v40/assembly_manifest.json'
    shipped = shipped_45_sources() if selected == (4, 5) else {}
    if selected == (5, 0):
        shipped.update(shipped_50_sources(ROOT))
        shipped['generators/mixed/v45_sar10b.py'] = shipped_sar_source(ROOT).encode()
    for source in ('models/lib/v40', 'tech/pvt.json', manifest,
                   'generators/mixed/v45_sar10b.py', 'models/lib/v45_receipts', 'models/lib/v50_receipts',
                   'models/lib/v55_receipts', 'examples/repro_bundles', 'tools/zpdk45_cli.py'):
        for name in sorted(owners.required_installed(selected, source=source)):
            target = out/name
            target.parent.mkdir(parents=True, exist_ok=True)
            if name in shipped:
                target.write_bytes(shipped[name])
            elif name in REDUCED_MODULES:
                target.write_text(reduced_module(name, REDUCED_MODULES[name]))
            else:
                try:
                    shutil.copyfile(ROOT/name, target)
                except OSError as exc:
                    if source != manifest:
                        raise
                    raise LibraryError(f'{name}: cannot copy release asset ({exc.strerror or exc})') from exc
    if (out/manifest).is_file():
        verify_v40_liberty_manifest(out)


def install_post_sim_sources(out, *, selected):
    paths = release.checkout_ownership().required_installed(
        selected, source='checks/pex/post_sim/check.py')
    for name in sorted(paths):
        target = out/name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT/name, target)


def install_ldo_bench(out):
    """Install the regulator views, bench and shared interpolation."""
    paths = release.checkout_ownership().required_installed(
        release.kit_version(), source='examples/analog/ldo/bench.py')
    for name in sorted(paths):
        target = out/name
        target.parent.mkdir(parents=True, exist_ok=True)
        if name == 'checks/examples/waveforms.py':
            from inspect import getsource
            from checks.examples.waveforms import crossing
            # Install the shared numerical routine without the OTA bench and
            # its source-tree netlist generators.
            header = (ROOT/name).read_text().splitlines()[:2]
            target.write_text('\n'.join([*header, '"""Shared waveform interpolation."""',
                                         '', '', getsource(crossing)]))
        elif name == 'checks/examples/ldo/measure.py':
            target.write_text(release.installed_text(name))
        else:
            shutil.copyfile(ROOT/name, target)
    if release.includes('examples/analog/ldo/generate.py'):
        from examples.analog.ldo.generate import install as ldo_install
        ldo_install(out)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', type=Path, default=ROOT/'build/pdk')
    try:
        out = build(parser.parse_args().out)
        if out.resolve() == ROOT/'build/pdk':
            from checks.status_inputs import record_install
            record_install(ROOT, out, release.read(out/'tech/kit.json')['version'])
        print(out)
    except LibraryError as exc:
        raise SystemExit(str(exc)) from None
