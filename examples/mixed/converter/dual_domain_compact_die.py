# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Assemble the four-rail converter with the compact comparator master."""

import argparse
from hashlib import sha256
from pathlib import Path
from shutil import copyfile
import sys
from tempfile import TemporaryDirectory

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from env.python_requirement import require_python
if __name__ == '__main__':
    require_python()

from checks.common import ROOT, write_json
from examples.analog.layout import comparator_compact as compact
from examples.analog.layout.build import write_gds
from examples.mixed.converter import dual_domain_die as die
from examples.mixed.converter import io_slew_cells
from generators.io.frame import Frame

COMPACT_GDS = 'comparator_compact_cell.gds'
COMPARATOR_CDL = 'comparator.cdl'
HANDOFF_ARGS = {
    '--die-dir': 'die',
    '--comparator-gds': 'handoff/comparator.gds',
    '--comparator-spice': 'handoff/comparator.cdl',
}
HANDOFF_ARGV = [arg for pair in HANDOFF_ARGS.items() for arg in pair]
# Riser columns and metal7 escape rows relative to the comparator origin.
# The two input gates share a row, and VDD and VRAMP nearly share a column.
# Take the latter two in opposite directions from their metal1 landings.
ESCAPES = {
    'VDD': (-16000, 11500),
    'VSS': (-24000, -11500),
    'VRAMP': (-14000, -7000),
    'VIN': (-12000, 7500),
    'IBIAS': (-20000, 3000),
    'CMP': (-10000, 16000),
}


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def comparator_escape(path, origin, frame):
    """Use a short metal6 landing and cross to the die riser on metal7."""
    at_start = path['from'].startswith('comparator.')
    endpoint = 'from' if at_start else 'to'
    pin = path[endpoint].split('.')[1]
    points, segments = path['points'], path['segments']
    if at_start:
        points.reverse()
        segments.reverse()
    column, row = (a + b for a, b in zip(origin, ESCAPES[pin], strict=True))
    x, y = points[-1]
    track = points[-3][1]
    points[-3:] = [[column, track], [column, row], [x, row], [x, y]]
    segments[-2:] = ['metal6', 'metal7', 'metal6']
    if pin == 'CMP':
        # Move the first via away from the adjacent inverter gate contact.
        landing = x + 75
        # Extend metal7 past its off-center via enclosure at this narrow exit.
        overhang = frame.rule_dbu('width', 'metal7') // 2
        points[-2:] = [[landing+overhang, row], [landing, row], [landing, y], [x, y]]
        segments[-1:] = ['metal7', 'metal6', 'metal1']
    if at_start:
        points.reverse()
        segments.reverse()


def description(work, library, *, wires=None):
    spec = die.description(work, library, wires=wires)
    frame = Frame()
    comparator, = [block for block in spec['blocks'] if block['cell'] == 'COMPARATOR']
    comparator['gds'] = COMPACT_GDS
    for net in spec['nets']:
        if net['name'] == 'cmp':
            net['width_multiple'] = 1
        for path in net['paths']:
            if any(path[end].startswith('comparator.') for end in ('from', 'to')):
                comparator_escape(path, comparator['origin'], frame)
    return spec


def build_leaves(work, pdk):
    """Route the controller and write the exact comparator used for both die and PEX."""
    library = die.build_leaves(work, pdk)
    io_slew_cells.install(library)
    physical = compact.build(pdk)
    gds = work/COMPACT_GDS
    # The GDS writer promotes the design name to COMPARATOR. Keep internal
    # labels for standalone PEX. Mixed LVS strips all child-cell text.
    write_gds(physical.layout, gds, pdk)
    copyfile(gds, work/'comparator.gds')  # Input basename used by die.description.
    write_json(work/'comparator_placements.json', physical.placements)
    return library


def assemble(work, library, out):
    """Publish the die and its portable, digest-pinned PEX inputs together."""
    if out.exists():
        raise ValueError(f'Output already exists: {out}')
    out.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=out.parent, prefix='compact-assembly-') as scratch:
        staged = Path(scratch)/'converter'
        record = die.assemble(description(work, library), work, library, staged/'die')
        handoff = staged/'handoff'
        handoff.mkdir()
        gds, cdl = handoff/'comparator.gds', handoff/COMPARATOR_CDL
        leaf = staged/COMPACT_GDS
        copyfile(work/COMPACT_GDS, leaf)
        copyfile(leaf, gds)
        copyfile(work/COMPARATOR_CDL, cdl)
        if record['masters']['COMPARATOR'] != dict(gds=digest(gds), cdl=digest(cdl)):
            raise AssertionError('Comparator handoff differs from the assembled master')
        write_json(handoff/'handoff.json', dict(
            schema_version=1, cwd='..', argv=HANDOFF_ARGV,
            sha256={path.relative_to(staged).as_posix(): digest(path) for path in (
                staged/'die'/die.GDS, staged/'die'/die.CDL, staged/'die'/'placement.json',
                leaf, gds, cdl)},
        ))
        staged.rename(out)
    return record


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--pdk', type=Path, default=die.DEFAULT_PDK)
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args(argv)
    out = args.out.resolve()
    if out.exists():
        parser.error(f'Output already exists: {out}')
    build = ROOT/'build'
    build.mkdir(exist_ok=True)
    with TemporaryDirectory(dir=build, prefix='compact-die-leaves-') as scratch:
        work = Path(scratch)
        library = build_leaves(work, args.pdk.resolve())
        assemble(work, library, out)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
