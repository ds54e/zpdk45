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
from generators.symbols import generate as symbols
from tech.schemas_v40 import _validate_variation
from tools.strict_io import canonical_json, parse_strict_json

ROOT = Path(__file__).resolve().parents[2]
MC_REFERENCE_LIBRARY = 'models/lib/zpdk45_mc.lib'
PASSIVE_REFERENCE_LIBRARY = 'models/lib/zpdk45_passive.lib'
SAR_REPLAY_MODELS = 'models/lib/sar_replay'
SAR_WRITE_FIXTURE = 'examples/mixed/bundle_sar_write/fixture.py'

# Netgen identifies the compared layout and reference circuits by these numbers.
NETGEN_CIRCUIT_NUMBERS = (1, 2)

# The benches use a few definitions of source-tree tools whose other functions
# need the whole check suite or checkout. Install only these definitions.
REDUCED_MODULES = {
    'examples/analog/schematic.py': ('CORNERS', 'selectors'),
    'tools/clkbuf_handoff.py': ('_rename_noreplace',),
    'tools/release_closure.py': ('DIRECTORY_FLAGS', 'FILE_FLAGS', '_lstat', 'safe_path', 'open_entry',
                                 'open_directory', 'output_lock'),
}

def _is_repo_module(top_name):
    return bool(top_name) and ((ROOT / top_name).is_dir() or (ROOT / f'{top_name}.py').is_file())

def reduced_module(path, names):
    """Return the named top-level definitions of a source file and its library imports."""
    source = (ROOT/path).read_text()
    lines = source.split('\n')  # Match AST line numbers even across form feeds.
    parts = [line+'\n' for line in lines[:2] if line.lstrip().startswith('#')]
    parts.append('"""Definitions used by the installed benches."""\n')
    missing = set(names)
    for node in ast.parse(source).body:
        if isinstance(node, ast.ImportFrom):
            if node.level == 0 and node.module and not _is_repo_module(node.module.split('.')[0]):
                parts.append(ast.unparse(node)+'\n')
            continue
        if isinstance(node, ast.Import):
            kept = [alias for alias in node.names if not _is_repo_module(alias.name.split('.')[0])]
            if kept:
                parts.append(ast.unparse(ast.Import(names=kept))+'\n')
            continue
        targets = node.targets if isinstance(node, ast.Assign) else [node]
        found = missing.intersection(getattr(item, 'name', getattr(item, 'id', None)) for item in targets)
        if found:
            start = min(item.lineno for item in (node, *getattr(node, 'decorator_list', ())))
            # The AST span excludes decorators and any statements sharing the line.
            decorators = lines[start-1:node.lineno-1]
            parts.append('\n\n'+'\n'.join([*decorators, ast.get_source_segment(source, node)])+'\n')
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
    return {name: sorted(sections) for name, sections in symbols.discover(root).items()}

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
                if release.read(source) != projected:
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
                projected = lvs.project_passive_contract(contract, projection.version)
                if projected is not contract:
                    dest.write_text(json.dumps(projected, indent=2)+'\n')
                    continue
            if source.suffix == '.py':
                content = (release.installed_text(name+'/'+source.name, omitted=projection.omitted).encode()
                           if source.name in ('passive.py', 'zpdk45_pcells.py') else source.read_bytes())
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
        (out/'tech/thkox.json').unlink(missing_ok=True)
        marker['extended_reader_from'] = projection.ownership.files['tech/thkox.json']
    if omitted_contracts:
        # Once a later declaration is removed, its own release tag is no
        # longer available to a relocated reader checking for missing inputs.
        marker['non_mos_devices'] = sorted(non_mos_devices)
    (out/'tech/kit.json').write_text(json.dumps(marker)+'\n')
    # The spiral PCell builds the standard-library Segment objects of the inductance model.
    passive_modules = projection.ownership.required_installed(
        projection.version, source='generators/pcells/res_poly_hr_spec.py')
    passive_modules |= projection.ownership.required_installed(
        projection.version, source='generators/pex/complete_order.py')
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
    from generators.symbols import schematic

    analog = pdk/'examples/analog'
    out = analog/'hvt_inverter'
    for folder in ('layout', 'netlist', 'schematic', 'sim'):
        (out/folder).mkdir(parents=True, exist_ok=True)
    for name in ('analog_port.sym', 'xschemrc'):
        shutil.copyfile(analog/'schematic'/name, out/'schematic'/name)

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

def _project_sar_fixture(out):
    from examples.mixed.bundle_sar_write.fixture import CASE, DIGEST

    source = ROOT/SAR_WRITE_FIXTURE
    case = CASE.encode('utf-8')
    data = parse_strict_json(case, source.name)
    if canonical_json(data) != case or sha256(case).hexdigest() != DIGEST:
        raise ValueError('Extracted SAR case digest mismatch')
    for path in (MC_REFERENCE_LIBRARY, PASSIVE_REFERENCE_LIBRARY):
        model = Path(path).name
        if data['models_sha256'][model] != sha256((ROOT/path).read_bytes()).hexdigest():
            raise ValueError(f'Extracted SAR case model digest mismatch: {model}')
        data['models_sha256'][model] = sha256((out/path).read_bytes()).hexdigest()
    projected = canonical_json(data)
    header = source.read_text(encoding='utf-8').partition('\nCASE = ')[0]
    return f'{header}\nCASE = {projected.decode("utf-8")!r}\nDIGEST = {sha256(projected).hexdigest()!r}\n'

def install_zprobe(out, *, selected):
    """Install the Z-Probe command and its audits from release 5.5."""
    if selected < (5, 5):
        return
    owners = release.checkout_ownership()
    names = owners.required_installed(selected, source='generators/zprobe')
    names |= owners.required_installed(selected, source='generators/zprobe/pex_audit.py')
    for name in sorted(names - {'bin/zprobe'}):
        target = out/name
        target.parent.mkdir(parents=True, exist_ok=True)
        if name.startswith('generators/zprobe/') and target.suffix == '.py':
            target.write_bytes(release.installed_text(name, selected=selected).encode('utf-8'))
        else:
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

TIMING_QUALIFICATION = Path('libs.ref/zpdk45_std/liberty_qualification')

def install_timing(out, *, root, selected):
    from generators.digital.library import install as liberty_install

    target = liberty_install(out, root=root, selected=selected)
    qualification = Path(out)/TIMING_QUALIFICATION
    if selected >= (6, 0):
        from generators.digital.liberty.min_pulse_width import install_projection

        # The pulse and capture measurements bind to the six min/max views
        # and their original grid. Keep them separate from the Euler library.
        install_projection(qualification, Path(root)/'liberty')
    elif qualification.exists():
        shutil.rmtree(qualification)
    return target

def build(out, *, liberty_root=ROOT, selected=None):
    out = Path(out)
    if selected is None:
        selected = release.kit_version()
    projection = release.Projection(selected=selected)
    install_timing(out, root=liberty_root, selected=selected)
    generate.generate(out, doc=generate.load_tech(projection=projection))
    install_inputs(out, projection)
    lvs.generate(out, out/'tech')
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
    install_netgen_setups(out, out/'tech')
    (out/'libs.tech/klayout/lvs/library_selectors.json').write_text(json.dumps(library_selectors(), indent=2)+'\n')
    from generators.symbols import schematic
    schematic.install(out, selected=selected)
    from generators.digital.flow.kit_select import uses_euler
    from generators.digital.library import LIBERTY_PATH, check_euler_areas
    from generators.digital.stdcells import install as standard_cells
    if uses_euler(selected):
        timing = release.read(out/LIBERTY_PATH/'record.json')['provenance']
        standard_cells.install_euler(out, characterized=timing['euler3cell_cdl_sha256'], selected=selected)
        check_euler_areas(out)
    else:
        standard_cells.install(out)
    from generators.io.views import install as io_cells
    io_cells(out, selected=selected)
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
        tank_install(out, selected=selected)
    from examples.first_exercise import install as first_exercise_install
    first_exercise_install(out)
    from generators.pex import generate as pex
    install_post_sim_sources(out, selected=selected)
    pex.install(out, selected=selected)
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
        restore_installed_sources(out, later)
    return out

def restore_installed_sources(out, omitted):
    """Restore shared source files to their published bytes in earlier kits."""
    for group in omitted:
        for record in group.get('installed_source_patches', ()):
            name = record['path']
            path = out/name
            if not path.is_file():
                continue
            raw = path.read_bytes()
            digest = sha256(raw).hexdigest()
            if digest in (record['output_sha256'], SHIPPED_45.get(name), SHIPPED_50_DIGESTS.get(name)):
                continue
            if digest != record['input_sha256']:
                raise ValueError(f'{name}: installed source differs from the projection input')
            lines = raw.decode('utf-8').splitlines(keepends=True)
            for start, count, replacement in record['patches']:
                lines[start:start+count] = [replacement]
            projected = ''.join(lines).encode('utf-8')
            if sha256(projected).hexdigest() != record['output_sha256']:
                raise ValueError(f'{name}: projected source differs from the published bytes')
            path.write_bytes(projected)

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

PROBE_SOURCE = 'tools/stage0_p1_m1_probes.py'

# Release 4.5 shipped the ngspice runner inside the probe module. The sources now keep it in
# tools/strict_io.py. A 4.5 kit gets the three shipped files back, byte for byte.
SHIPPED_45 = {
    'generators/mixed/v45_sar10b.py': 'aab22e340d9f65ce1c922e41e47c16c0122365d51cfe5cb40c985f199ddb9130',
    PROBE_SOURCE: '5e3c0d1e06abd3a23ef57ff804a9e9a069f0c6ffcad0f4d796f46f57515c6b71',
    'tools/strict_io.py': '2f4f467f7245f6621915de598ef34d0e289acfdf234b04c46a28d16cf725718e',
}
SHIPPED_50_DIGESTS = {
    'generators/digital/flow/kit_select.py': 'a157239e80dbd7be298269eb0ab0aac66039dbcdbc9ba5485b8d44513cd1324f',
}

def swap_source(text, old, new=''):
    if text.count(old) != 1:
        raise ValueError(f'Legacy release sources: expected one {old[:50]!r}')
    return text.replace(old, new)

def shipped_55_sar_source(root):
    """Recover the SAR source before the historical models were archived."""
    sar = (root/'generators/mixed/v45_sar10b.py').read_text()
    start = sar.index('        library = ROOT /')
    stop = sar.index('        start = contents.index(', start)
    sar = sar[:start] + "        contents = (ROOT / 'models/lib' / name).read_text('ascii')\n" + sar[stop:]
    sar = swap_source(sar, 'count,\n                                                      '
                      'kit_version=selected, historical_models=historical_models)',
                      'count, kit_version=selected)')
    return (sar.replace(', *, historical_models=False', '')
            .replace(', historical_models=False', '')
            .replace(', historical_models=historical_models', '')
            .replace(', historical_models=True', ''))

def shipped_sar_source(root):
    """Recover the SAR source before the 5.5 comparator evaluation window."""
    sar = shipped_55_sar_source(root)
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

def shipped_probe_source(probes):
    """Recover the probe before version-aware card selection and provenance."""
    libraries = probes.index('\nLIBRARIES = ')
    legacy = probes.index('\nLEGACY_THKOX = ', libraries)
    probes = probes[:libraries] + '''
LIBRARIES = {
    f"{polarity}fet_{option}": ROOT / "models/lib" / f"zpdk45{suffix}.lib"
    for polarity in ("n", "p")
    for option, suffix in (("core", ""), ("hvt", "_hvt"), ("thkox", "_thkox"))
}''' + probes[legacy:]
    load = probes.index('def load_card(')
    cards = probes.index('    cards = re.findall(', load)
    probes = probes[:load] + '''def load_card(family, path=None):
    text = (path or LIBRARIES[family]).read_text(encoding="ascii").lower()
''' + probes[cards:]
    probes = swap_source(probes, '    source = path.relative_to(ROOT) if path.is_relative_to(ROOT) else path\n'
                         '    return Card(name, kind, parameters, {"card_source": source.as_posix(), '
                         '"card_sha256": sha256(data).hexdigest()})\n', '    return Card(name, kind, parameters)\n')
    for line in ('from hashlib import sha256\n', 'from generators.symbols.schematic import thkox_library_source\n',
                 '    provenance: dict = field(default_factory=dict, compare=False, repr=False)\n',
                 '\n        **card.provenance,', '\n            **card.provenance,',
                 '\n        "historical_diagnostic": True,'):
        probes = swap_source(probes, line)
    return swap_source(probes, 'from dataclasses import dataclass, field, replace\n',
                       'from dataclasses import dataclass, replace\n')

def shipped_45_sources(root=ROOT):
    """Rebuild the 4.5 bytes of the moved runner; refuse any result that differs from the release."""
    sar = shipped_sar_source(root)
    probes, shared = ((root/name).read_text() for name in tuple(SHIPPED_45)[1:])
    probes = shipped_probe_source(probes)
    swap = swap_source
    # Release 6.0 changed two places of the shared runner; the 4.5 bytes keep the earlier text.
    shared = swap(shared, '    path = path.absolute()\n    fd = os.open(path.anchor, SEARCH_FLAGS)',
                  '    fd = os.open(path.anchor, SEARCH_FLAGS)')
    shared = swap(shared, 'ast.ExceptHandler) and all(\n'
                  '                    isinstance(item, ast.Pass) or isinstance(item, ast.Expr) '
                  'and isinstance(item.value, ast.Constant)\n                    for item in node.body):',
                  'ast.ExceptHandler) and all(isinstance(item, ast.Pass) for item in node.body):')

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

def _limits_before_60(root):
    page = (root/'docs/limits.md').read_bytes().decode().partition('\n---\n\n**Release 6.0 scope**\n')[0]
    return re.sub(r'\nIn release 6\.0 the capacitance extraction of routed digital designs '
                  r'.*?\n\n(?=Wire capacitance includes)', '\n', page, count=1, flags=re.S)

def shipped_55_limits(root):
    data = _limits_before_60(root).encode()
    if sha256(data).hexdigest() != '5e77a033828210eaa55aab69c726dea9bc4608dbcb484a3103da221f6e8e1419':
        raise ValueError('release 5.5 limits differ from the shipped file')
    return data

def shipped_50_limits(root):
    """Recover the published 5.0 page when a direct build starts with 5.5 docs."""
    page, *later = re.split(r'\n#{2,3} Release 5\.5 evidence cards\n', _limits_before_60(root), maxsplit=1)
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

RELEASE_60_CAPABILITIES = {
    "circuit_replays": {
        "consumer_gate": "ngspice fixed-load OTA repair, SVT thermal noise and SAR-write replay with checked ideal elements",
        "limit_ids": [
            "limit.release-45-circuit-benches"
        ],
        "status": "source-tree"
    },
    "hierarchical_physical_sram": {
        "consumer_gate": "64×32 (256 B) SRAM tile placement and netlist checks for an unrouted layout",
        "limit_ids": [
            "limit.sram-read-timing"
        ],
        "status": "source-tree"
    },
    "portable_probes_and_pex": {
        "consumer_gate": "synthetic PDK portability checks and synthetic PEX fault controls. PASS requires a baseline from a 3D field solver. A clean synthetic run returns UNSUPPORTED. A detected native fault or failed control returns FAIL.",
        "limit_ids": [
            "limit.parasitic-extraction"
        ],
        "status": "installed"
    },
    "predictive_hvt_lvf": {
        "consumer_gate": "typical corner only at 1.00 V and 27 °C, with one checked HVT-native formula",
        "limit_ids": [
            "limit.high-threshold-transistors"
        ],
        "status": "source-tree"
    }
}

def selected_capabilities(root, *, selected):
    """Project the capability registry for the selected limits page."""
    data = (root/'models/capabilities.json').read_bytes()
    capabilities = parse_strict_json(data, 'models/capabilities.json')
    entries = capabilities['limits']
    groups = capabilities['capabilities']
    digital = groups['digital']
    changed = False
    if selected < (6, 0) and 'v60' in groups:
        del groups['v60']
        changed = True
    elif selected >= (6, 0) and 'v60' not in groups:
        groups['v60'] = RELEASE_60_CAPABILITIES
        changed = True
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

def _shipped_60_budget_base(root):
    """Verify the common source after removing the 6.0 loader audit and path changes."""
    budget = (root/'tools/code_budget_gate.py').read_bytes().decode()
    start = budget.index('\n# BEGIN_V60_LOADER_AUDIT\n') + 1
    stop = budget.rindex('\n# END_V60_LOADER_AUDIT\n', start) + len('\n# END_V60_LOADER_AUDIT\n')
    if not budget.startswith('\n\n', stop):
        raise ValueError('missing blank lines after the loader audit')
    budget = budget[:start] + budget[stop + 2:]
    for current, shipped in (
            ('ROOT = Path(__file__).resolve().parents[1]\n', 'ROOT = Path(__file__).absolute().parents[1]\n'),
            ('            try:\n                safe_path(root / relative)\n            except FileNotFoundError:\n'
             '                # The index still lists unstaged deletions.\n                continue\n',
             '            safe_path(root / relative)\n'),
            ('tools/sram_a2_release.py checks.sram.timing.check\n', ''),
            ("    resolved, unresolved = _audit_loader_calls(tree, relative)\n"
             "    found.extend(f'{relative}:{line}: {name.lstrip(\".\")}' for line, name in resolved if _staged(name))\n"
             '    return found + unresolved\n', '    return found\n'),
            ("def _prod_verif_imports(tree, root, relative=''):", 'def _prod_verif_imports(tree, root):'),
            ("    yield from (name for _, name in _audit_loader_calls(tree, relative)[0]"
             " if name.partition('.')[0] in VERIFICATION_DIRS)\n", ''),
            ('set(_prod_verif_imports(tree, root, name))', 'set(_prod_verif_imports(tree, root))'),
            ("        checks['new_prod_verif_imports'].extend(_audit_loader_calls(tree, name)[1])\n", '')):
        budget = swap_source(budget, current, shipped)
    data = budget.encode()
    if sha256(data).hexdigest() != 'a29d038b568fcf461e527d0cdd0367c19218eb3a9e229a7d3bbf52bcf5221f25':
        raise ValueError('unexpected code budget source outside the loader audit')
    return data

def shipped_50_budget(root):
    """Undo the later budget rules and verify the restored release source."""
    budget = _shipped_60_budget_base(root).decode()

    def strip(first, following):
        nonlocal budget
        start = budget.index(first)
        budget = budget[:start] + budget[budget.index(following, start):]

    strip('# Release 5.5 limits.', 'VERSIONED_NAME = ')
    strip('def _literal_string_arg(', 'def _stage0_imports(')
    strip('def _prod_verif_imports(', 'def _inline(')
    strip('def _export_git_ref(', 'def budget_report(')
    strip('    v60_tools_py_count = ', '    versioned, stage0_imports, unreadable_cases = ')
    strip('        if include_v60:\n            if python:', '        if not counted_before_50:')
    strip('    v55_ok = ', '    status = {stage:')
    strip('    if include_v60:\n        prod_ok', '    selected = stage_counts')
    strip("    if include_v60:\n        report['v60_checks']", '\n\ndef main(')
    strip("    parser.add_argument('--base-ref'", '    args = parser.parse_args(argv)')
    strip('    if args.base_ref is not None', '    sys.stdout.buffer.write')
    budget = swap_source(budget, '    sys.stdout.buffer.write', '    report = budget_report(ROOT, args.stage)\n    sys.stdout.buffer.write')
    for line in ('from contextlib import nullcontext', 'from importlib.util import resolve_name',
                 'from shutil import copyfileobj', 'import tarfile', 'from tempfile import TemporaryDirectory',
                 'sys.path.insert(0, str(Path(__file__).resolve().parents[1]))',
                 '    Include the release 6.0 results when requested or selecting that stage.',
                 "    include_v60 = include_v60 or stage == 'v60'",
                 '    structure_ok = not (versioned or stage0_imports or unreadable_cases or any(limits.values()))'):
        budget = swap_source(budget, line + '\n')
    edits = (
        ('import _assignment_targets, _open_directory', 'import _open_directory'),
        ('def _stage0_imports(tree,', 'def _stage0_imports(source,'),
        ('for node in ast.walk(tree):', 'for node in ast.walk(ast.parse(source)):'),
        ('        elif literal := _literal_module_call(node, expanded=False):\n            names = [literal]',
         '        elif isinstance(node, ast.Call) and node.args and isinstance(node.args[0], ast.Constant):\n'
         "            called = getattr(node.func, 'attr', getattr(node.func, 'id', None))\n"
         "            if called in ('import_module', '__import__', 'run_module') and isinstance(node.args[0].value, str):\n"
         '                names = [node.args[0].value]'),
        ('stage=None, *, include_v60=False, base_root=None, allow_bugfix=False', 'stage=None'),
        ('# A bad receipt must not stop stages before 5.0.',
         '# Only release 5.0 reads these files, so a bad one must not stop the earlier stages.'),
        ('# Stages from 5.0 match', '# Release 5.0 matches'),
        ("            if folder == 'tools':\n                v60_tools_py_count += 1\n"
         "                if relative.parent == Path('tools'):\n                    tools_py_count += 1",
         "            if relative.parent == Path('tools'):\n                tools_py_count += 1"),
        ("            if counted_before_50 and not (stage == 'v60' and python):\n                raise\n"
         "            if include_v60 and python:\n                _v60_python_checks(None, folder, name, v60_checks, root)\n"
         "            # Record unreadable inputs without stopping the release 6.0 report.",
         '            if counted_before_50:\n                raise\n'
         '            # Only release 5.0 reads a bare-suffix file, so a bad one must not stop the earlier stages.'),
        ('        frozen = FROZEN_REFERENCES.get(name)', '        frozen = FROZEN_REFERENCES.get(relative.as_posix())'),
        ('        check_stage0 = folder in PRODUCT_CODE_DIRS and python and not shipped_probe\n'
         '        tree = None\n        try:\n            if check_stage0 or (include_v60 and python):\n'
         '                tree = ast.parse(raw)\n            if check_stage0:\n'
         '                stage0_imports.update(_stage0_imports(tree, name, root))\n'
         '        except (SyntaxError, ValueError, RecursionError):\n            if check_stage0:',
         '        if folder in PRODUCT_CODE_DIRS and python and not shipped_probe:\n'
         '            try:\n                stage0_imports.update(_stage0_imports(raw, name, root))\n'
         '            except (SyntaxError, ValueError, RecursionError):'),
        ('# Releases 5.0 and 5.5 count', '# Release 5.0 counts'),
        ('and tools_py_count <= V50_TOOLS_LIMIT and structure_ok)',
         'and tools_py_count <= V50_TOOLS_LIMIT\n'
         '              and not (versioned or stage0_imports or unreadable_cases or any(limits.values())))'),
        (", ('v55', v55_ok)", ''),
        ("('v50', v50_prod_loc, v50_verif_loc),\n"
         "                                              ('v55', v50_prod_loc, v50_verif_loc)",
         "('v50', v50_prod_loc, v50_verif_loc)"),
        ('    report = {', '    return {'),
        (", 'v55', 'v60'", ''),
    )
    for original, restored in edits:
        budget = swap_source(budget, original, restored)
    data = budget.encode()
    if sha256(data).hexdigest() != '325dffa83ffb50089ceb0b115dd2ad0c7f5540ef0313b50fa659aadffef31bfd':
        raise ValueError('release 5.0 code budget source differs from the shipped file')
    return data

def shipped_55_budget(root):
    """Restore the 5.5 limits and checks from their 5.0 counterparts."""
    budget = shipped_50_budget(root).decode()
    check = budget[budget.index('    v50_ok = '):budget.index('    status = {stage:')]
    for old, new in (
            ('V50_TOOLS_LIMIT = 60\n', 'V50_TOOLS_LIMIT = 60\n# Release 5.5 limits. They count the same lines as '
             'release 5.0.\nV55_VERIF_LIMIT = 165_000\nV55_PROD_LIMIT = 128_000\nV55_TOOLS_LIMIT = 60\n'),
            ('Only release 5.0 reads these', 'Only releases 5.0 and 5.5 read these'),
            ('Only release 5.0 reads a bare', 'Only releases 5.0 and 5.5 read a bare'),
            ('Release 5.0 matches', 'Releases 5.0 and 5.5 match'),
            ('Release 5.0 counts', 'Releases 5.0 and 5.5 count'),
            (check, check + check.replace('V50_', 'V55_').replace('v50_ok', 'v55_ok')),
            ("('v50', v50_ok)", "('v50', v50_ok), ('v55', v55_ok)"),
            ("('v50', v50_prod_loc, v50_verif_loc)", "('v50', v50_prod_loc, v50_verif_loc),\n"
             "                                              ('v55', v50_prod_loc, v50_verif_loc)"),
            ("'v40', 'v50')", "'v40', 'v50', 'v55')")):
        budget = swap_source(budget, old, new)
    data = budget.encode()
    if sha256(data).hexdigest() != 'b47237af5fbbc906c3ccf2e96bdf7fa6420728410b0cdb9cde7ea9a64780a1ee':
        raise ValueError('release 5.5 code budget source differs from the shipped file')
    return data

def shipped_50_sources(root):
    """Rebuild the published 5.0 command support files from the current sources."""
    schema = swap_source((root/'generators/zprobe/schema.py').read_text(),
                         '.parents[2]', '.parents[1]')
    selector = (root/'generators/digital/flow/kit_select.py').read_text()
    selector = swap_source(selector, "'5.0', '5.5', '6.0'", "'5.0'")
    selector = swap_source(selector, 'the release 5.0 and 5.5 profile must find every',
                           'a profile at 5.0 or later must find every')
    boundary = selector.index('def uses_euler(')
    selector = selector[:boundary] + selector[selector.index('def resolve_stdcell_profile(', boundary):]
    selector = swap_source(selector, 'if uses_euler(value) else LEGACY',
                           'if value >= EULER_FIRST else LEGACY')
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
    cut = selector.index('def _liberty_name(')                  # 5.0 reads a group argument by strip alone
    selector = selector[:cut] + selector[selector.index('def _liberty_tokens(', cut):]
    cut = selector.index('KIT_DBU_PER_MICRON = ')               # 5.0 has no shared LEF site reader
    selector = selector[:cut] + selector[selector.index('def _view_cells(', cut):]
    for guard, legacy in (
            ("_LEF_WORD = re.compile(r'\"[^\"\\n]*\"|;|[^\\s;\"]+')",
             "_LEF_WORD = re.compile(r'#[^\\n]*|\"[^\"\\n]*\"|;|[^\\s;\"#]+')"),
            ("    \"\"\"Words of a LEF file (`;` is a word, `#` after whitespace"
             " is a comment).\"\"\"\n",
             "    \"\"\"Words of a LEF file (`;` is a word, `#` comments are dropped);"
             " ValueError for an unterminated string.\"\"\"\n"),
            ("    tokens, position, at_bound = [], 0, True\n",
             "    tokens, position = [], 0\n"),
            ("            at_bound = True\n"
             "            continue\n"
             "        if at_bound and text[position] == '#':\n"
             "            end = text.find('\\n', position)\n"
             "            position = len(text) if end < 0 else end\n"
             "            continue\n"
             "        at_bound = False\n",
             "            continue\n"),
            ("        tokens.append(match.group(0))\n"
             "        position = match.end()\n"
             "    return tokens\n",
             "        if not match.group(0).startswith('#'):\n"
             "            tokens.append(match.group(0))\n"
             "        position = match.end()\n"
             "    return tokens\n"),
            ("    if kind in (BOUNDARY, BOX):\n        # shoelace formula: twice the signed area\n"
             "        twice = sum(x0 * y1 - x1 * y0 for x0, y0, x1, y1 in zip(xs, ys, xs[1:], ys[1:]))\n"
             "        return len(xs) >= 4 and (xs[0], ys[0]) == (xs[-1], ys[-1]) "
             "and wide > 0 and high > 0 and abs(twice) > 0\n"
             "    return kind == PATH and len(xs) >= 2 and width > 0 and (wide > 0 or high > 0)\n",
             "    if kind in (BOUNDARY, BOX):\n"
             "        return len(xs) >= 4 and (xs[0], ys[0]) == (xs[-1], ys[-1]) and wide > 0 and high > 0\n"
             "    return kind == PATH and len(xs) >= 2 and (wide > 0 or high > 0 or width > 0)\n"),
            ("            if not groups:\n"
             "                raise ValueError(f'attribute {token!r} outside the library group')\n"
             "            end = position + 2\n",
             "            end = position + 2\n"),
            ("                    if len(arguments) != 1 or not arguments[0]:\n"
             "                        raise ValueError('a library group needs exactly one name')\n"
             "                    libraries += 1\n", "                    libraries += 1\n"),
            ("    tokens, depth, found, in_library = _liberty_tokens(text), 0, {}, False\n",
             "    tokens, depth, found = _liberty_tokens(text), 0, {}\n"),
            ("            if depth == 0:                                     "
             "# a top-level `{` must open `library (name)`\n"
             "                in_library = position > 3 and tokens[position - 4:position - 2] == ['library', '(']\n",
             ''),
            ("        elif (depth == 1 and in_library and token in ('nom_voltage', 'nom_temperature')\n"
             "              and tokens[position + 1:position + 2] == [':']):\n",
             "        elif depth == 1 and token in ('nom_voltage', 'nom_temperature') "
             "and tokens[position + 1:position + 2] == [':']:\n"),
            ("            arguments = [_liberty_name(t) for t in tokens[position + 2:end] if t != ',']\n",
             "            arguments = [t.strip('\"').strip() for t in tokens[position + 2:end] if t != ',']\n"),
            ("    liberty_cells(text)                                # the one top group is `library (name)` "
             "(ValueError otherwise)\n"
             "    library = _liberty_name(_liberty_tokens(text)[2])     # as the grammar reads it\n",
             "    tokens = _liberty_tokens(text)\n    index = tokens.index('library') if 'library' in tokens else -1\n"
             "    library = tokens[index + 2].strip('\"') "
             "if index >= 0 and tokens[index + 1:index + 2] == ['('] else ''\n"),
            ("            body = tokens[position + 2:end - 2]                # after the site name, before `END name`\n"
             "            size = [i for i, token in enumerate(body) if token == 'SIZE']\n"
             "            sites[name] = tuple(float(body[size[-1] + k]) for k in (1, 3)) if size else None"
             "      # the last SIZE wins\n",
             "            size = [i for i, token in enumerate(tokens[position:end]) if token == 'SIZE']\n"
             "            sites[name] = tuple(float(tokens[position + size[0] + k]) for k in (1, 3)) "
             "if size else None\n"),
            ("        read = lef_site_size(text, SITE)\n",
             "        read = re.search(rf'^SITE {re.escape(SITE)}\\n.*?\\bSIZE ([\\d.]+) BY ([\\d.]+) ;', "
             "text, re.M | re.S)   # as scripts.floorplan\n"),
            ("    match = re.search(r'__(min|max)\\.lib\\Z', name)\n    return match[1] if match else 'default'\n",
             "    match = re.search(r'__(min|max)\\.lib', name)\n"
             "    return match[1] if match and match.end() == len(name) else 'default'\n"),
            ("element[2] = struct.unpack('>i', body)[0]                  # signed: a negative width draws nothing\n",
             "element[2] = abs(struct.unpack('>i', body)[0])\n")):
        selector = swap_source(selector, guard, legacy)
    return {'checks/evidence_schema.py': schema.encode(),
            'generators/digital/flow/kit_select.py': selector.encode(),
            'docs/limits.md': shipped_50_limits(root),
            'models/capabilities.json': selected_capabilities(root, selected=(5, 0)),
            'tools/code_budget_gate.py': shipped_50_budget(root)}

def install_release_assets(out, *, selected):
    """Copy the model, technology, timing, bench, record and replay files added since 4.0."""
    if selected < (4, 0):
        return
    owners = release.checkout_ownership()
    manifest = 'liberty/v40/assembly_manifest.json'
    shipped = shipped_45_sources() if selected == (4, 5) else {}
    if (5, 0) <= selected < (6, 0):
        shipped[PROBE_SOURCE] = shipped_probe_source((ROOT/PROBE_SOURCE).read_text()).encode()
        name = 'generators/digital/stdcells/lef.py'
        shipped[name] = release.installed_text(name, selected).encode()
    if selected >= (6, 0):
        # The installed libraries have already been selected by schematic.install.
        probes = swap_source((ROOT/PROBE_SOURCE).read_text(),
                             'from generators.symbols.schematic import thkox_library_source\n')
        probes = swap_source(probes, 'thkox_library_source(root)', 'Path(root) / "libs.tech/ngspice/zpdk45_thkox.lib"')
        shipped[PROBE_SOURCE] = swap_source(probes, '"models/lib"', '"libs.tech/ngspice"').encode()
    if selected == (5, 0):
        shipped.update(shipped_50_sources(ROOT))
        shipped['generators/mixed/v45_sar10b.py'] = shipped_sar_source(ROOT).encode()
    if selected == (5, 5):
        shipped['docs/limits.md'] = shipped_55_limits(ROOT)
        shipped['models/capabilities.json'] = selected_capabilities(ROOT, selected=selected)
        shipped['generators/mixed/v45_sar10b.py'] = shipped_55_sar_source(ROOT).encode()
        shipped['tools/code_budget_gate.py'] = shipped_55_budget(ROOT)
    for source in ('models/lib/v40', 'tech/pvt.json', manifest,
                   'generators/mixed/v45_sar10b.py', 'models/lib/v45_receipts', 'models/lib/v50_receipts',
                   'models/lib/v55_receipts', SAR_REPLAY_MODELS, 'examples/repro_bundles', 'tools/zpdk45_cli.py',
                   'generators/sram/kib_replay.py', 'checks/mixed/dnwell_sub_rspread.py'):
        for name in sorted(owners.required_installed(selected, source=source)):
            target = out/name
            target.parent.mkdir(parents=True, exist_ok=True)
            if name in shipped:
                target.write_bytes(shipped[name])
            elif source == SAR_REPLAY_MODELS:
                shutil.copyfile(ROOT/'models/lib'/target.name, target)
            elif name == 'tech/variation.json' and selected >= (6, 0):
                from models.mc.local_variation import project_variation
                projected = project_variation(release.read(ROOT/name), selected)
                _validate_variation(projected)
                target.write_bytes(canonical_json(projected))
            elif name == 'liberty/v40/assembly_manifest.json' and selected >= (6, 0):
                assembly = release.read(ROOT/name)
                parasitics = assembly['parasitic_ownership']
                del parasitics['cell_internal_pex_in_liberty']
                parasitics.update(
                    mos_diffusion_geometry_in_liberty=['AS', 'AD', 'PS', 'PD'],
                    private_internal_cell_wire_capacitance_in_liberty=False,
                    private_internal_cell_wire_capacitance_deferred_until_release='7.0',
                )
                target.write_bytes(canonical_json(assembly))
            elif name == MC_REFERENCE_LIBRARY and selected >= (6, 0):
                from models.mc import generate as mc_generate
                target.write_text(mc_generate.render(root=ROOT, kit_version=selected), encoding='ascii')
            elif name == PASSIVE_REFERENCE_LIBRARY and selected >= (6, 0):
                from models.passive import generate as passive_generate
                projected = passive_generate.render(root=ROOT, kit_version=selected)
                target.write_text(projected, encoding='ascii')
            elif name == SAR_WRITE_FIXTURE and selected >= (6, 0):
                target.write_text(_project_sar_fixture(out), encoding='utf-8')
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
