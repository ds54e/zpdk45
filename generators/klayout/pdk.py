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
import json
import shutil
import xml.etree.ElementTree as ET
from generators.klayout import generate, lvs
from generators.symbols import schematic

ROOT = Path(__file__).resolve().parents[2]

# Netgen identifies the compared layout and reference circuits by these numbers.
NETGEN_CIRCUIT_NUMBERS = (1, 2)


def netgen_setup():
    """Generate the shared MOS setup from the device contracts."""
    models = lvs.mos_specification(lvs.load_tech())['devices']
    setup = '# Generated from devices; predictive MOS-only netgen setup.\n'
    for name, contract in sorted(models.items()):
        for number in NETGEN_CIRCUIT_NUMBERS:
            setup += 'model "-circuit'+str(number)+' '+name+'" '+('nmos' if contract['well']=='pwell' else 'pmos')+'\n'
    setup += 'permute default\nproperty default\n'
    # Floating-point text initializes netgen's floating property tolerance.
    for name in sorted(models):
        for number in NETGEN_CIRCUIT_NUMBERS:
            setup += ('property "-circuit'+str(number)+' '+name+
                      '" tolerance {w 0.0} {l 0.0} {nf 0.0}\n')
    return setup


def library_selectors(root=ROOT):
    """Build-only inventory: the reference reader never opens model libraries."""
    return {name: sorted(sections) for name, sections in schematic.symbols.discover(root).items()}


def build(out, *, liberty_root=ROOT):
    out = Path(out)
    from generators.digital.library import install as liberty_install
    liberty_install(out, root=liberty_root)
    generate.generate(out)
    lvs.generate(out)
    for name in ('tech', 'devices', 'generators/pcells'):
        target = out/name
        target.mkdir(parents=True, exist_ok=True)
        for source in (ROOT/name).iterdir():
            if source.suffix in ('.json', '.py'):
                shutil.copyfile(source, target/source.name)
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
    (out/'libs.tech/klayout/lvs/zpdk45_setup.tcl').write_text(netgen_setup())
    (out/'libs.tech/klayout/lvs/library_selectors.json').write_text(
        json.dumps(library_selectors(), indent=2)+'\n')
    schematic.install(out)
    from generators.digital.stdcells.install import install as standard_cells
    standard_cells(out)
    from generators.io.views import install as io_cells
    io_cells(out)
    from generators.digital.platform.generate import install as platform_install
    platform_install(out)
    from examples.analog.generate import install as analog_install
    analog_install(out)
    from examples.first_exercise import install as first_exercise_install
    first_exercise_install(out)
    from generators.pex.generate import install as pex_install
    pex_install(out)
    for name in ('LICENSE', 'NOTICE'):
        shutil.copyfile(ROOT/name, out/name)
    shutil.copytree(ROOT/'LICENSES', out/'LICENSES', dirs_exist_ok=True)
    return out


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', type=Path, default=ROOT/'build/pdk')
    from generators.digital.library import LibraryError
    try:
        print(build(parser.parse_args().out))
    except LibraryError as exc:
        raise SystemExit(str(exc)) from None
