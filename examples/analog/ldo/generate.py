# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Generate the regulator views from one core analog design."""
import json
from pathlib import Path
import shutil

from examples.analog import schematic
from examples.analog.layout.build import write_gds
from examples.analog.ldo import bench, layout
from examples.analog.sim import netlist
from generators.klayout import netlist_ref
from generators.pcells.tapvia import Inputs

DESIGN = Path(__file__).with_name('design.json')
CORE_MOS = {'nfet_core', 'pfet_core'}


def load_design(path, spec, root=netlist.ROOT):
    design = json.loads(Path(path).read_text(), object_pairs_hook=bench._unique_object)
    if design['name'] != 'ldo' or design['pins'] != spec['interface']['pins']:
        raise ValueError('LDO design name or ordered ports differ from the specification')
    inputs = Inputs(root)
    for device in design['devices']:
        parameters = device['parameters']
        if (device['device'] not in CORE_MOS or
                (parameters['NF'], parameters['M']) != (1, 1)):
            raise ValueError('LDO requires core MOS with NF=1 and M=1')
        inputs.parameters(device['device'], parameters)
    netlist.specification(design)
    return design


def install(pdk):
    pdk = Path(pdk)
    spec = bench.load_spec()
    design = load_design(DESIGN, spec)
    analog = pdk/'examples/analog'
    out = analog/'ldo'
    for folder in ('schematic', 'netlist'):
        (out/folder).mkdir(parents=True, exist_ok=True)
    shutil.copyfile(DESIGN, out/DESIGN.name)
    shutil.copyfile(analog/'schematic/analog_port.sym', out/'schematic/analog_port.sym')
    rc = (analog/'schematic/xschemrc').read_text()
    (out/'schematic/xschemrc').write_text(
        'if {[info exists env(TMPDIR)]} {set XSCHEM_TMP_DIR $env(TMPDIR)}\n'+rc)
    for case in spec['cases']:
        corner = case['corner']
        directory = out/'schematic'/corner
        directory.mkdir(exist_ok=True)
        (directory/'LDO.sch').write_text(schematic.render(design, corner))
    (out/'netlist/ldo.spice').write_text(netlist.render(design))
    lvs_spec = netlist.specification(design)
    (out/'netlist/ldo.json').write_text(netlist_ref.dumps(lvs_spec)+'\n')
    write_gds(layout.build(design, kit=pdk), out/'layout/ldo.gds')
    shutil.copyfile(DESIGN.with_name('README.md'), out/'README.md')
