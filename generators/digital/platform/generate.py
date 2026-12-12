# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Install relocatable OpenROAD scripts alongside the generated digital views."""
import json
from pathlib import Path

from generators.digital.stdcells.generate import ALL_NAMES, build
from generators.digital.stdcells.lef import SITE, generate as cell_lef
from generators.digital.techlef.generate import generate as tech_lef
from generators.digital.library import LIBERTY_PATH, read
from generators.digital.platform.routing import layer_map, scripts, signal_layers
from generators.digital.platform.choices import SYNTH_DONT_USE, TAP_MASTER
from generators.pcells.tapvia import ROOT


def config(root=ROOT, *, libraries=None):
    libraries = libraries or read(Path(root)/'liberty')
    # A release record names its own cells; kit 5.0 adds three to the legacy set.
    names = libraries.record.get('cell_set', {}).get('cells', ALL_NAMES)
    metals = signal_layers(root)
    fields = dict(TECH_LEF='../lef/zpdk45.tech.lef',
                  SC_LEF='../../libs.ref/zpdk45_std/lef/zpdk45_std.lef',
                  LIB_FILES=f'../../{LIBERTY_PATH}/{libraries.path("tt").name}',
                  DONT_USE_CELLS=' '.join(SYNTH_DONT_USE),
                  GDS_FILES=' '.join('../../libs.ref/zpdk45_std/gds/'+n+'.gds' for n in names),
                  PLACE_SITE=SITE, TAP_CELL_NAME=TAP_MASTER,
                  MIN_ROUTING_LAYER=metals[0], MAX_ROUTING_LAYER=metals[-1])
    return '# Generated paths relative to this platform directory.\n'+''.join(
        f'export {key} = {value}\n' for key, value in fields.items())


def generate(output, root=ROOT, *, libraries=None):
    output = Path(output)
    libraries = libraries or read(Path(root)/'liberty')
    texts = scripts(libraries.path('tt').name, root=root)
    texts['config.mk'] = config(root, libraries=libraries)
    lef = tech_lef(Path(root)/'tech') + cell_lef([build(n, root=root) for n in ALL_NAMES], root=root)
    texts['def-gds-map.json'] = json.dumps(layer_map(lef, root=root), indent=2)+'\n'
    output.mkdir(parents=True, exist_ok=True)
    for name, content in texts.items():
        (output/name).write_text(content)
    return output


def install(out, *, libraries=None):
    return generate(Path(out)/'libs.tech/openroad', libraries=libraries or read(Path(out)/LIBERTY_PATH))
