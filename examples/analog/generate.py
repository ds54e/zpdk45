# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Generate portable analog views without requiring an EDA tool at build time."""
from pathlib import Path
from examples.analog import schematic
from examples.analog.layout.build import build
from examples.analog.sim import benches, netlist


def install(out):
    out = Path(out)/'examples/analog'
    schematic.generate(out/'schematic')
    netlist.generate(out/'netlist')
    benches.generate(out/'sim')
    layouts = out/'layout'; layouts.mkdir(parents=True, exist_ok=True)
    for name in netlist.DESIGN_NAMES:
        (layouts/(name+'.json')).write_bytes(build(netlist.load(name)).canonical_bytes())
    (out/'README.md').write_text((netlist.ROOT/'examples/analog/README.md').read_text())
    return out
