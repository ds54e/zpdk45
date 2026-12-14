# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Run the pinned place-and-route proof on the three frozen digital RTLs.

Routed-closure STA uses one selected PVT Liberty for setup and hold,
with no cross-corner pairing or OCV. The default is the sealed Euler v2 library.
"""

from pathlib import Path
import sys

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from env.python_requirement import require_python
require_python()

import argparse
from collections import Counter, defaultdict
from contextlib import contextmanager, suppress
from decimal import Decimal
from hashlib import file_digest as hash_file, sha256
from itertools import pairwise
import math
import os
import re
import shutil
import signal
import stat
import subprocess
from tempfile import TemporaryDirectory, mkdtemp
from xml.etree.ElementTree import ParseError

from checks.common import single_thread_env

if __name__ == '__main__':
    # Pin the in-process solver before NumPy loads the kit's OpenBLAS.
    os.environ.update(OMP_THREAD_LIMIT='1', OMP_NUM_THREADS='1', OPENBLAS_NUM_THREADS='1')

from generators.digital.liberty.config import CORNERS
from generators.digital.rcx import geometry, routed, spef, wire
from generators.pex import corners, extract
from tools import field_rc
from generators.digital.flow import choices, kit_select, physical, scripts
from generators.digital.flow.validate import scalar_bits
from generators.digital.platform import routing
from generators.digital.stdcells import euler_publish, euler_v2 as euler, gds, lef, generate as stdcells
from generators.digital.techlef.generate import generate as techlef
from generators.klayout import pdk as klayout_pdk
from generators.klayout.manifest import executable
from tools import zpdk45_drc as drc, zpdk45_lvs as lvs
from tools._receipt_io import canonical, pinned_directory, read_file, stage_output, trusted_parent, write_private_file
from tools.clkbuf_handoff import _rename_noreplace
from tools.release_closure import _json, open_directory, open_entry, safe_path

ROOT = Path(__file__).resolve().parents[1]
BENCHMARKS = {
    'fracn': ('fracn', 'fracn.v', 'fracn.sdc'),
    'ramp_ctrl': ('ramp_ctrl', 'ramp_ctrl.v', 'ramp_ctrl.sdc'),
    'sram_ctrl': ('sram_ctrl_logic', 'controller.v', 'sram_ctrl_logic.sdc'),
}
RECEIPT = 'm2-rtl-pnr-receipt.json'
LIBERTY = ROOT / 'liberty/zpdk45_std__tt_1p00V_27C__max.lib'
TAP = 'TAPCELL_X1'
FILLERS = stdcells.FILLERS
PHYSICAL_ONLY = (TAP, *FILLERS)
TARGET_UTILIZATION = 70
INPUT_ERRORS = (OSError, ValueError, RuntimeError, KeyError, TypeError, ArithmeticError, ParseError, drc.CLIError)
SRAM_BOUNDARY_COVERAGE = '''
set complete [check_setup -verbose -no_input_delay -no_output_delay -unconstrained_endpoints]
set incomplete "Incomplete standalone SRAM controller timing constraints"
foreach {direction names} {
    -from {macro_read_data[0] macro_read_data[1]}
    -to {macro_request macro_write_enable macro_address[0] macro_address[1] macro_write_data[0] macro_write_data[1]}
} {
    foreach name $names {
        set port [get_ports -quiet $name]
        foreach bound {min max} {
            if {[llength $port] != 1 || ![llength [find_timing_paths -path_delay $bound $direction $port]]} {
                error "$incomplete: missing $bound path for $name"
            }
        }
    }
}
if {!$complete} {error $incomplete}
'''


def run_tool(argv, work, name, *, kit=None, verdict=False, detailed_routing=False):
    env = {name: value for name, value in os.environ.items() if name not in ('PDK', 'PDK_ROOT')}
    if kit:
        env.update(PDK_ROOT=str(kit.parent), PDK=kit.name)
    env = single_thread_env(env, extra={'QT_QPA_PLATFORM': 'offscreen', 'PYTHONDONTWRITEBYTECODE': '1'})
    if name == 'yosys':
        # The pinned Yosys/ABC exchange stalls with TERM unset or set to dumb.
        env['TERM'] = 'xterm'
        if not env.get('TMPDIR'):
            env['TMPDIR'] = str(work.resolve())
    if detailed_routing:
        # TritonRoute probes a team of two at startup even with OpenROAD -threads 1.
        env['OMP_THREAD_LIMIT'] = '2'
    log = work / (name + '.log')
    with log.open('wb') as stream, subprocess.Popen(
            argv, cwd=work, stdin=subprocess.DEVNULL, stdout=stream, stderr=subprocess.STDOUT,
            env=env, start_new_session=True,
    ) as process:
        try:
            status = process.wait()
        except BaseException:
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            process.wait()
            raise
    if status != 0 and not (verdict and status == 1):
        raise ValueError(f'{name} exited with status {status}. See {log.name} in the proof output')
    return status


def install_lvs_inputs(kit):
    setup = kit / 'libs.tech/klayout/lvs/zpdk45_setup.tcl'
    setup.parent.mkdir(parents=True)
    for name in ('tech', 'devices'):
        (kit / name).symlink_to(ROOT / name, target_is_directory=True)
    setup.write_text(klayout_pdk.netgen_setup())


def build_views(kit, cells_dir, pads):
    manifest = euler_publish.synthesize(cells_dir, pads)
    library = kit / 'libs.ref/zpdk45_std'
    platform = kit / 'libs.tech/openroad'
    technology_lef = kit / 'libs.tech/lef/zpdk45.tech.lef'
    cdl = library / 'cdl/zpdk45_std.cdl'
    cell_lef = library / 'lef/zpdk45_std.lef'
    install_lvs_inputs(kit)
    for path in (technology_lef.parent, cdl.parent, cell_lef.parent, library / 'gds', platform):
        path.mkdir(parents=True, exist_ok=True)
    technology = techlef(ROOT / 'tech')
    technology_lef.write_text(technology)
    (platform / 'def-gds-map.json').write_bytes(canonical(routing.layer_map(technology)))
    for name in manifest['cells']:
        (library / 'gds' / f'{name}.gds').symlink_to(cells_dir / f'{name}.gds')

    utilities = [euler.utility_cell(name) for name in PHYSICAL_ONLY]
    utility_lef = lef.generate(utilities).replace(f'SITE {lef.SITE}', f'SITE {euler.RAIL_PROFILE}')
    utility_lef = utility_lef.replace(f'END {lef.SITE}', f'END {euler.RAIL_PROFILE}')
    utility_lef = utility_lef.replace('  CLASS CORE ;\n  ORIGIN 0 0 ;',
                                      '  CLASS CORE ;\n  ORIGIN 0 0 ;\n  SYMMETRY X Y ;')
    for cell in utilities:
        kind = 'WELLTAP' if cell.name == TAP else 'SPACER'
        utility_lef = utility_lef.replace(f'MACRO {cell.name}\n  CLASS CORE ;',
                                          f'MACRO {cell.name}\n  CLASS CORE {kind} ;')
        (library / 'gds' / f'{cell.name}.gds').write_bytes(gds.encode(cell))
    abstracts = [utility_lef.split('END LIBRARY')[0]]
    for name in manifest['cells']:
        text = (cells_dir / f'{name}.lef').read_text()
        macro = text[text.index('MACRO '):text.index('END LIBRARY')]
        abstracts.append(macro.replace(f'SITE {lef.SITE} ;', f'SITE {euler.RAIL_PROFILE} ;'))
    cell_lef.write_text(''.join(abstracts) + 'END LIBRARY\n')
    cdl.write_text(''.join((cells_dir / f'{name}.cdl').read_text() for name in manifest['cells']) +
                   ''.join(stdcells.cdl(cell) for cell in utilities))
    liberty = cells_dir.parent / LIBERTY.name
    liberty.write_text(LIBERTY.read_text())
    platform_scripts = routing.scripts(liberty.name)
    for name in ('tracks.tcl', 'rc.tcl', 'pdn.tcl'):
        (platform / name).write_text(platform_scripts[name])
    return {**manifest, 'utilities': utility_dimensions(utilities)}, liberty


def synthesize(work, top, rtl, liberty):
    source = scripts.synthesis(top, [rtl], liberty)
    source = source.replace('clean\ncheck -assert',
                            'hilomap -hicell TIEHI Y -locell TIELO Y\nclean\ncheck -assert')
    (work / 'synth.ys').write_text(source)
    run_tool([executable('yosys'), '-s', 'synth.ys'], work, 'yosys')
    return _json((work / 'synth.json').read_bytes(), 'Yosys synthesis inventory')['modules'][top]


SIGNAL_TERMINALS = r'''
set f [open signal-terminals.tsv w]
foreach net [$block getNets] {
    if {[$net getSigType] in {POWER GROUND}} {continue}
    puts $f "NET\t[$net getName]\t[expr {[$net getWire] ne "NULL"}]"
    foreach pin [$net getITerms] {
        puts $f "TERM\tI\t[[$pin getInst] getName]\t[[$pin getMTerm] getName]"
        foreach geometry [$pin getGeometries] {
            lassign $geometry layer box
            puts $f [join [list [$layer getName] [odb::Rect_xMin $box] [odb::Rect_yMin $box] \
                [odb::Rect_xMax $box] [odb::Rect_yMax $box]] "\t"]
        }
    }
    foreach term [$net getBTerms] {
        puts $f "TERM\tB\t[$term getName]"
        foreach pin [$term getBPins] {
            foreach box [$pin getBoxes] {
                puts $f [join [list [[$box getTechLayer] getName] [$box xMin] [$box yMin] \
                    [$box xMax] [$box yMax]] "\t"]
            }
        }
    }
}
close $f
'''


def route_script(kit, liberty, sdc, top, manifest, utilization=TARGET_UTILIZATION, seed=1):
    platform = kit / 'libs.tech/openroad'
    library = kit / 'libs.ref/zpdk45_std/lef/zpdk45_std.lef'
    technology = kit / 'libs.tech/lef/zpdk45.tech.lef'
    hor, ver = routing.pin_layers()
    tap_distance = manifest['tap_distance_nm'] / 1000
    # OpenROAD takes a signed C++ int. Keep seed 1 on the original placement path.
    native_seed = 1 + (seed - 1) % (2**31 - 1)
    refine = f'improve_placement -random_seed {native_seed} -enable_extra_dpl 0\n' if seed != 1 else ''
    return f'''
read_lef {scripts.quote(technology)}
read_lef {scripts.quote(library)}
{scripts.read_liberty(liberty)}read_verilog synth.v
link_design {top}
set block [ord::get_db_block]
foreach net [$block getNets] {{
    if {{![llength [$net getITerms]] && ![llength [$net getBTerms]]}} {{
        odb::dbNet_destroy $net
    }}
}}
foreach term [$block getBTerms] {{
    set net [$term getNet]
    set name [$term getName]
    if {{[$net getName] ne $name && ![$net rename $name]}} {{
        error "Cannot preserve the top-level port name $name"
    }}
}}
read_sdc {scripts.quote(sdc)}
source {scripts.quote(platform / 'rc.tcl')}
initialize_floorplan -site {euler.RAIL_PROFILE} -utilization {utilization} -core_space 2.8
set rows [$block getRows]
set f [open rows.tsv w]
foreach row $rows {{
    puts $f [join [list [$row getOrient] {{*}}[$row getOrigin] [$row getSiteCount]] "\t"]
}}
close $f
source {scripts.quote(platform / 'tracks.tcl')}
set_wire_rc -signal -layer {hor}
set_wire_rc -clock -layer {hor}
tapcell -distance {tap_distance / 2} -tapcell_master {TAP} -endcap_master {TAP}
place_pins -hor_layers {hor} -ver_layers {ver}
global_placement
detailed_placement
{refine}check_placement -verbose
clock_tree_synthesis -root_buf {choices.CLOCK_ROOT} -buf_list {{{' '.join(choices.CLOCK_BUFFERS)}}} {' '.join(choices.CTS_OPTIONS)}
report_cts
detailed_placement
check_placement -verbose
filler_placement {{{' '.join(reversed(FILLERS))}}}
check_placement -verbose
source {scripts.quote(platform / 'pdn.tcl')}
foreach net {{VDD VSS}} {{
    check_power_grid -net $net -error_file power-$net.rpt
}}
write_def placed.def
global_route -guide_file route.guide -congestion_report_file congestion.rpt -verbose
detailed_route -or_seed {native_seed} -output_drc route.drc -output_guide_coverage guide-coverage.rpt
puts "ROUTE_DRVS [detailed_route_num_drvs]"
write_def routed.def
write_db routed.odb
''' + scripts.INVENTORY.rsplit('if {$unwired != 0}', 1)[0] + '''
set f [open placements.tsv w]
foreach inst [$block getInsts] {
    set bbox [$inst getBBox]
    puts $f [join [list [$inst getName] [$inst getOrient] [$inst getPlacementStatus] {*}[$inst getOrigin] \
        [$bbox xMin] [$bbox yMin] [$bbox xMax] [$bbox yMax]] "\t"]
}
close $f
''' + SIGNAL_TERMINALS


def check_drc(work, top, layout='merged.gds'):
    prefix = [executable('python'), '-B']
    status = run_tool([*prefix, ROOT / 'tools/zpdk45_drc.py', '--layout', layout,
                       '--top', top, '--report', 'drc.lyrdb'], work, 'drc', verdict=True)
    counts, _ = drc.report_counts(work / 'drc.lyrdb', drc.generate.load_tech(ROOT / 'tech'))
    non_density = sum(count for rule, count in counts.items() if not rule.startswith('PRJ.DENSITY.'))
    if status != bool(non_density):
        raise ValueError('Native DRC status disagrees with marker counts')
    return non_density


def check_lvs(work, kit, top):
    prefix = [executable('python'), '-B']
    status = run_tool([*prefix, ROOT / 'tools/zpdk45_lvs.py', '--layout', 'merged.gds',
                       '--routed-netlist', 'routed.cdl', '--cell', top, '--report', 'lvs.rpt'],
                      work, 'lvs', kit=kit, verdict=True)
    comparison = lvs.read_netgen_report((work / 'lvs.rpt').read_bytes(), top)
    if (status == 0) != comparison['matches']:
        raise ValueError('Native LVS status disagrees with comparison report')
    return comparison['matches']


def site_area(manifest):
    return Decimal(manifest['site_pitch_nm'] * manifest['row_height_nm']) / 1_000_000


def utility_dimensions(utilities):
    def footprint(cell):
        return Decimal(euler.um(cell.width)) * Decimal(euler.um(cell.height))

    return {cell.name: (footprint(stdcells.build(cell.name)), footprint(cell)) for cell in utilities}


def area(inventory, manifest, field):
    utility_index = ('v1_sites', 'sites').index(field)
    active_sites = 0
    utility_area = Decimal(0)
    for name, count in inventory.items():
        if name in PHYSICAL_ONLY:
            utility_area += count * manifest['utilities'][name][utility_index]
        else:
            width = manifest['cells'][name][field]
            if type(width) is not int or width <= 0:
                raise ValueError(f'Missing positive {field} for {name}')
            active_sites += count * width
    return active_sites * site_area(manifest) + utility_area


def check_rows(path, cells, placements, units, manifest):
    pitch = manifest['site_pitch_nm'] * units // 1000
    height = manifest['row_height_nm'] * units // 1000
    reach = manifest['tap_distance_nm'] * units // 1000
    taps = defaultdict(list)
    for name, master in cells.items():
        if master == TAP:
            _, status, _, _, left, bottom, right, top = placements[name]
            if status not in ('FIRM', 'LOCKED') or top - bottom != height:
                raise ValueError('Unfixed or misaligned tap')
            taps[bottom].append((left, right))
    rows = sorted((int(y), orientation, int(x), int(count))
                  for orientation, x, y, count in (line.split() for line in path.read_text().splitlines()))
    if not rows or taps.keys() != {row[0] for row in rows}:
        raise ValueError('Missing mirrored rows or row taps')
    for index, (y, orientation, left, count) in enumerate(rows):
        if y != rows[0][0] + index * height or orientation != ('R0', 'MX')[index % 2]:
            raise ValueError('Rows do not alternate the mirrored rail profile')
        row_taps = sorted(taps[y])
        if (row_taps[0][0] != left or row_taps[-1][1] != left + count * pitch
                or any(second[0] - first[0] > reach for first, second in pairwise(row_taps))):
            raise ValueError('Row tap interval exceeds the allowed distance or does not reach the row ends')
    return sum(row[-1] for row in rows)


def route_metrics(path, *, require_clean=False):
    log = path.read_text()
    lengths = re.findall(r'^Total wire length = (\d+) um\.$', log, re.M)
    violations = re.findall(r'^ROUTE_DRVS (\d+)$', log, re.M)
    congestion = re.findall(r'^Total\s+\d+\s+\d+\s+([\d.]+)%\s+\d+\s+/\s*\d+\s+/\s*(\d+)\s*$', log, re.M)
    if not lengths or len(violations) != 1 or len(congestion) != 1:
        raise ValueError('Missing detailed wire length, router violations or global congestion')
    router_violations = int(violations[0])
    if require_clean and router_violations:
        raise ValueError(f'Fresh detailed route reported ROUTE_DRVS {router_violations}')
    usage, overflow = congestion[0]
    percentage = float(usage)
    if not math.isfinite(percentage):
        raise ValueError('Nonfinite global congestion')
    return dict(wirelength_um=int(lengths[-1]), router_violations=router_violations,
                global_route_usage_pct=percentage, global_route_overflow=int(overflow))


def routed_inventory(path):
    """Keep the geometry and connectivity inventory even when a route has opens."""
    cells, pins, ports, counts = {}, {}, [], {}
    for line in path.read_text().splitlines():
        kind, *fields = line.split('\t')
        if kind == 'CELL' and len(fields) == 2 and fields[0] not in cells:
            name, master = fields
            cells[name], pins[name] = master, {}
        elif kind == 'PIN' and len(fields) == 3 and fields[0] in pins and fields[1] not in pins[fields[0]]:
            name, pin, net = fields
            pins[name][pin] = net
        elif kind == 'PORT' and len(fields) == 6:
            name, layer, *coords = fields
            ports.append((name, layer, tuple(map(int, coords))))
        elif kind in ('UNITS', 'NETS', 'UNWIRED') and len(fields) == 1 and kind not in counts:
            counts[kind] = int(fields[0])
        else:
            raise ValueError('Invalid routed inventory entry')
    if (not cells or not ports or counts.keys() != {'UNITS', 'NETS', 'UNWIRED'}
            or min(counts['UNITS'], counts['NETS']) <= 0 or not 0 <= counts['UNWIRED'] <= counts['NETS']):
        raise ValueError('Incomplete routed inventory')
    return cells, pins, ports, counts


def placed_components(path):
    sections = re.findall(r'^COMPONENTS (\d+) ;\n(.*?)^END COMPONENTS$', path.read_text(), re.M | re.S)
    if len(sections) != 1:
        raise ValueError('Missing or repeated placed DEF component section')
    count, section = sections[0]
    entries = []
    for line in section.splitlines():
        component = re.fullmatch(r'\s*-\s+(\S+)\s+(\S+)\s+.*\+ (?:PLACED|FIXED|COVER) .*;\s*', line)
        if component is None:
            raise ValueError('Invalid placed DEF component')
        entries.append(component.groups())
    components = dict(entries)
    if not components or len(components) != len(entries) or len(entries) != int(count):
        raise ValueError('Incomplete placed DEF inventory')
    return components


def signal_terminals(path):
    nets = {}
    terminals = None
    rectangles = None
    for line in path.read_text().splitlines():
        kind, *fields = line.split('\t')
        if kind == 'NET' and len(fields) == 2 and fields[0] and fields[0] not in nets and fields[1] in ('0', '1'):
            name, wired = fields
            terminals, rectangles = {}, None
            nets[name] = (wired == '1', terminals)
        elif (kind == 'TERM' and terminals is not None and fields
              and (fields[0], len(fields)) in (('I', 3), ('B', 2))):
            terminal = tuple(fields[1:])
            if terminal in terminals:
                raise ValueError('Invalid signal terminal report')
            rectangles = terminals[terminal] = []
        elif kind not in ('NET', 'TERM') and len(fields) == 4 and rectangles is not None:
            box = tuple(map(int, fields))
            if box[0] >= box[2] or box[1] >= box[3]:
                raise ValueError('Invalid signal terminal rectangle')
            rectangles.append((kind, box))
        else:
            raise ValueError('Invalid signal terminal report')
    if not nets or any(not terms or not all(terms.values()) for _, terms in nets.values()):
        raise ValueError('Incomplete signal terminal report')
    return nets


def disconnected_signals(layout, top, tech, scale, nets):
    """Find signal nets whose terminals do not share a drawn metal component."""
    import klayout.db as db

    layers = {row['name']: row for row in tech['layers.json']['layers']}
    stack = [row['layer'] if row['type'] == 'conductor' else row['via_layer']
             for row in tech['stack.json']['rows']]
    stack = stack[stack.index('metal1'):]
    extractor = db.LayoutToNetlist(top.name, layout.dbu)
    material = {}
    for name in stack:
        layer = layers[name]
        index = layout.find_layer(layer['gds_layer'], layer['purposes']['drawing'])
        region = db.Region() if index is None else db.Region(top.begin_shapes_rec(index))
        extractor.register(region, name)
        material[name] = region
        extractor.connect(region)
    for lower, upper in pairwise(stack):
        extractor.connect(material[lower], material[upper])
    extractor.extract_netlist()

    def components(rectangles):
        hits = set()
        for layer, (x0, y0, x1, y1) in rectangles:
            point = db.Point(round((x0 + x1) / (2 * scale)), round((y0 + y1) / (2 * scale)))
            net = extractor.probe_net(material[layer], point)
            if net is not None:
                hits.add(net.cluster_id)
        return hits

    return [name for name, (wired, terms) in sorted(nets.items())
            if not wired or not set.intersection(*(components(rectangles) for rectangles in terms.values()))]


def check_connectivity(module, cells, pins, ports):
    """Prove the layout reference preserves every synthesized terminal and port."""
    original = module['cells']
    if any(cells.get(name) != cell['type'] for name, cell in original.items()):
        raise ValueError('Synthesized cell inventory changed')
    buffers = {name for name in cells.keys() - original.keys() if cells[name] not in PHYSICAL_ONLY}
    if not buffers or any(cells[name] not in choices.CLOCK_BUFFERS for name in buffers):
        raise ValueError('Missing clock tree or unexpected inserted master')
    branches = {pins[name]['Y']: pins[name]['A'] for name in buffers}
    if len(branches) != len(buffers):
        raise ValueError('Multiple clock buffers drive the same branch')
    public = {pin: bit for name, port in module['ports'].items()
              for pin, bit in scalar_bits(name, port).items()}
    if {name for name, _, _ in ports} != public.keys() | set(euler.RAILS):
        raise ValueError('Top-level ports changed')
    nets = {bit: pin for pin, bit in public.items()}
    used = set()
    for name, cell in original.items():
        if set(pins[name]) != cell['connections'].keys() | set(euler.RAILS):
            raise ValueError(f'Synthesized pin inventory changed at {name}')
        for pin, bits in cell['connections'].items():
            bit, = bits
            net = pins[name][pin]
            if pin == 'CLK':
                visited = set()
                while net in branches:
                    if net in visited:
                        raise ValueError('Clock buffer cycle')
                    visited.add(net)
                    net = branches[net]
                if net != 'clk' or not visited:
                    raise ValueError(f'Unbuffered or disconnected clock at {name}')
                used.update(visited)
            elif net in branches or net in euler.RAILS:
                raise ValueError(f'Data pin {name}/{pin} connects to a clock branch or supply')
            if type(bit) is not int or nets.setdefault(bit, net) != net:
                raise ValueError(f'Connectivity changed at {name}/{pin}')
    if used != branches.keys() or len(set(nets.values())) != len(nets):
        raise ValueError('Unused clock branches or shorted synthesized signals')
    if any(connections.get(rail) != rail for connections in pins.values() for rail in euler.RAILS):
        raise ValueError('A placed supply terminal changed')


def triggered(row):
    return row['area_ratio'] > 0.50 or row['drc_non_density'] > 0 or row['routing_opens'] > 0


def run_rtl(name, work, kit, manifest, liberty, utilization=TARGET_UTILIZATION, seed=1):
    top, rtl, sdc = BENCHMARKS[name]
    sources = ROOT / 'examples/digital' / name
    module = synthesize(work, top, sources / rtl, liberty)
    (work / 'route.tcl').write_text(route_script(kit, liberty, sources / sdc, top, manifest, utilization, seed))
    run_tool([executable('openroad'), '-threads', '1', '-exit', 'route.tcl'], work, 'openroad',
             detailed_routing=True)
    cells, pins, ports, counts = routed_inventory(work / 'inventory.tsv')
    check_connectivity(module, cells, pins, ports)
    placements = physical.placement_rows(work / 'placements.tsv')
    sites = check_rows(work / 'rows.tsv', cells, placements, counts['UNITS'], manifest)
    layouts, top_cell, actual = physical.read_def(work / 'routed.def', kit, top,
                                                   Counter(cells.values()), work / 'def.map')
    placed = placed_components(work / 'placed.def')
    if placed != cells:
        raise ValueError('Placed and routed DEF component inventories differ')
    tech = drc.generate.load_tech(ROOT / 'tech')
    layers = {row['name']: row for row in tech['layers.json']['layers']}
    scale = counts['UNITS'] * layouts.dbu
    source_layouts = {master: kit / 'libs.ref/zpdk45_std/gds' / f'{master}.gds' for master in actual}
    physical.check_placements(layouts, top_cell, cells, placements, source_layouts, scale)
    nets = signal_terminals(work / 'signal-terminals.tsv')
    expected = defaultdict(set)
    for instance, connections in pins.items():
        for pin, net in connections.items():
            if net not in euler.RAILS:
                expected[net].add((instance, pin))
    for port, _, _ in ports:
        if port not in euler.RAILS:
            expected[port].add((port,))
    if ({name: set(terms) for name, (_, terms) in nets.items()} != expected
            or sum(not wired for wired, _ in nets.values()) != counts['UNWIRED']):
        raise ValueError('Signal terminal report disagrees with routed inventory')
    opens = disconnected_signals(layouts, top_cell, tech, scale, nets)
    (work / 'routing-opens.txt').write_text(''.join(f'{name}\n' for name in opens))
    mapping = physical.write_cdl(top, cells, pins, ports, kit / 'libs.ref/zpdk45_std', work / 'routed.cdl')
    physical.add_net_labels(layouts, top_cell, ports, pins, {}, mapping, layers, scale, None)
    import klayout.db as db
    options = db.SaveLayoutOptions()
    options.gds2_write_timestamps = False
    layouts.write(str(work / 'merged.gds'), options)
    drc_count = check_drc(work, top)
    lvs_match = check_lvs(work, kit, top)
    placed = Counter(placed.values())
    active = Counter({master: count for master, count in placed.items() if master not in PHYSICAL_ONLY})
    mapped = Counter(cell['type'] for cell in module['cells'].values())
    v1 = area(placed, manifest, 'v1_sites')
    v2 = area(placed, manifest, 'sites')
    active_area = area(active, manifest, 'sites')
    row = dict(cell_count=placed.total(), v1_area_um2=float(v1), v2_area_um2=float(v2),
               area_ratio=float(v2 / v1), utilization_pct=float(active_area / (sites * site_area(manifest)) * 100),
               synthesized_cell_count=sum(mapped.values()),
               synthesized_v1_area_um2=float(area(mapped, manifest, 'v1_sites')),
               synthesized_v2_area_um2=float(area(mapped, manifest, 'sites')),
               routed_odb_sha256=file_digest(work / 'routed.odb'),
               drc_non_density=drc_count, lvs_match=lvs_match, routing_opens=len(opens),
               field_poly_routes=sum(manifest['cells'][master]['field_poly_routes'] * count
                                     for master, count in active.items()),
               **route_metrics(work / 'openroad.log'))
    row['ks5_triggered'] = triggered(row)
    return row


def file_digest(path):
    with path.open('rb') as stream:
        return hash_file(stream, 'sha256').hexdigest()


def seal(record):
    return {**record, 'sha256': sha256(canonical(record)).hexdigest()}


def row_failed(row):
    return (row['ks5_triggered'] or not row['lvs_match']
            or row['field_poly_routes'] > 0 or row['router_violations'] > 0)


def exit_status(result):
    return int(result['ks5_triggered'] or any(row_failed(row) for row in result['benchmarks'].values()))


def output_path(path):
    out = safe_path(path)
    if not out.name:
        raise FileExistsError(f'Output already exists: {out}')
    installed = ROOT / 'build/pdk'
    if installed == out or installed in out.parents:
        raise ValueError('Output cannot be inside the installed kit')
    return out


@contextmanager
def private_stage(parent, prefix):
    name = Path(mkdtemp(prefix=prefix, dir=f'/proc/self/fd/{parent}')).name
    identity = os.stat(name, dir_fd=parent, follow_symlinks=False)
    if not stat.S_ISDIR(identity.st_mode) or identity.st_mode & 0o077 or identity.st_uid != os.geteuid():
        raise ValueError('Unsafe staging directory')
    try:
        with open_entry(parent, name, directory=True, inspected=identity) as directory:
            yield name, directory
    finally:
        with suppress(FileNotFoundError):
            if os.path.samestat(identity, os.stat(name, dir_fd=parent, follow_symlinks=False)):
                shutil.rmtree(name, dir_fd=parent)


def publish_stage(parent, name, directory, destination):
    if not os.path.samestat(os.stat(name, dir_fd=parent, follow_symlinks=False), os.fstat(directory)):
        raise ValueError('Staging directory changed during the proof')
    _rename_noreplace(parent, name, destination)


def run(names, out, pads, utilization=TARGET_UTILIZATION, seed=1):
    names = tuple(names)
    selected = set(names)
    if len(names) not in (1, len(BENCHMARKS)) or len(selected) != len(names) or selected - BENCHMARKS.keys():
        raise ValueError('Invalid proof benchmark selection')
    if type(pads) is not int or pads not in (0, 4):
        raise ValueError('Invalid sequential padding')
    if type(utilization) is not int or not 30 <= utilization <= 90 or type(seed) is not int or seed < 1:
        raise ValueError('Utilization must be 30..90 and seed must be >= 1')
    out = output_path(out)
    with open_directory(out.parent) as parent:
        try:
            os.stat(out.name, dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            raise FileExistsError(f'Output already exists: {out}')
        prefix = '.m2-proof-' if not out.name.startswith('.m2-proof-') else '.m2-stage-'
        failures = []
        with private_stage(parent, prefix) as (staged, directory), \
                TemporaryDirectory(prefix='m2-rtl-pnr-') as scratch:
            # All writes, including child cwd, stay anchored if either pathname moves.
            stage = Path(f'/proc/self/fd/{directory}')
            scratch = Path(scratch)
            kit = scratch / 'kit'
            rows = {}
            try:
                run_tool([executable('python'), '-B', ROOT / 'generators/digital/flow/identity.py'],
                         stage, 'tool-identity')
                manifest, liberty = build_views(kit, scratch / 'cells', pads)
                for name in names:
                    work = stage / name
                    work.mkdir()
                    try:
                        rows[name] = run_rtl(name, work, kit, manifest, liberty, utilization, seed)
                    except INPUT_ERRORS as error:
                        failures.append(f'{name}: {error}')
            except INPUT_ERRORS as error:
                failures.append(str(error))
            if not failures:
                data = seal(dict(schema_version=1, seq_pad_sites=pads, rail_profile=euler.RAIL_PROFILE,
                                 target_utilization_pct=utilization, seed=seed, benchmarks=rows,
                                 ks5_triggered=any(triggered(row) for row in rows.values())))
                validate_receipt(data)
                write_private_file(stage / RECEIPT, canonical(data))
            with open_directory(out.parent) as current:
                if not os.path.samestat(os.fstat(current), os.fstat(parent)):
                    raise ValueError('Output parent changed during the proof')
            publish_stage(parent, staged, directory, out.name)
    if failures:
        raise ValueError('\n'.join(failures))
    return data


def verify(out):
    out = safe_path(out)
    with open_directory(out.parent) as parent, pinned_directory(parent, out.name) as directory:
        data = read_sealed(directory, RECEIPT)
        with open_directory(out.parent) as current:
            if not os.path.samestat(os.fstat(current), os.fstat(parent)):
                raise ValueError('Receipt parent changed during verification')
    validate_receipt(data)
    return data


def read_sealed(directory, name):
    raw = read_file(directory, name, limit=128 * 1024)
    data = _json(raw, name)
    if not isinstance(data, dict) or raw != canonical(seal({k: v for k, v in data.items() if k != 'sha256'})):
        raise ValueError('Receipt is unsealed or noncanonical')
    return data


def validate_receipt(data):
    seed = data.get('seed', 1)
    if (type(data.get('schema_version')) is not int or data['schema_version'] != 1
            or type(data.get('seq_pad_sites')) is not int or data['seq_pad_sites'] not in (0, 4)
            or data.get('rail_profile') != euler.RAIL_PROFILE
            or type(data.get('target_utilization_pct')) is not int
            or not 30 <= data['target_utilization_pct'] <= 90 or type(seed) is not int or seed < 1):
        raise ValueError('Invalid proof receipt parameters')
    rows = data.get('benchmarks')
    if not isinstance(rows, dict) or not rows or rows.keys() - BENCHMARKS.keys():
        raise ValueError('Invalid proof benchmark inventory')
    if len(rows) not in (1, len(BENCHMARKS)):
        raise ValueError('Incomplete proof benchmark inventory')
    counts = ('cell_count', 'synthesized_cell_count', 'drc_non_density', 'routing_opens', 'field_poly_routes',
              'router_violations', 'global_route_overflow')
    measures = ('v1_area_um2', 'v2_area_um2', 'area_ratio', 'utilization_pct', 'wirelength_um',
                'synthesized_v1_area_um2', 'synthesized_v2_area_um2')
    for name, row in rows.items():
        if not isinstance(row, dict) or any(type(row.get(key)) is not int or row[key] < 0 for key in counts):
            raise ValueError(f'Invalid proof counts for {name}')
        if any(type(row.get(key)) not in (int, float) or not 0 < row[key] <= sys.float_info.max
               for key in measures):
            raise ValueError(f'Invalid proof measurements for {name}')
        usage = row.get('global_route_usage_pct')
        if type(usage) not in (int, float) or not 0 <= usage <= sys.float_info.max:
            raise ValueError(f'Invalid global congestion for {name}')
        if (not 0 < row['synthesized_cell_count'] <= row['cell_count'] or row['utilization_pct'] > 100 or
                not math.isclose(row['area_ratio'], row['v2_area_um2'] / row['v1_area_um2'], rel_tol=1e-12)):
            raise ValueError(f'Inconsistent physical area for {name}')
        if type(row.get('lvs_match')) is not bool or row.get('ks5_triggered') is not triggered(row):
            raise ValueError(f'Inconsistent proof verdict for {name}')
        odb_sha = row.get('routed_odb_sha256')
        if 'routed_odb_sha256' in row and (not isinstance(odb_sha, str) or not re.fullmatch(r'[0-9a-f]{64}', odb_sha)):
            raise ValueError(f'Invalid routed database digest for {name}')
    if data.get('ks5_triggered') is not any(triggered(row) for row in rows.values()):
        raise ValueError('Inconsistent aggregate proof verdict')


def captured(path):
    path = safe_path(path)
    with open_directory(path.parent) as parent:
        return read_file(parent, path.name, limit=1024**3)


def select_closure_liberty(pvt, explicit_liberty=None):
    """Capture the requested Liberty and validate its seal or nominal conditions."""
    voltage, temperature, tag = CORNERS[pvt]
    if explicit_liberty is not None:
        lib_bytes = captured(explicit_liberty)
        text = lib_bytes.decode('utf-8')
        if not kit_select.liberty_cells(text):
            raise ValueError('Explicit Liberty library has no cells')
        if kit_select.liberty_conditions(text) != (voltage, temperature):
            raise ValueError(f'Explicit Liberty nominal voltage or temperature differs from the {pvt} corner')
        return lib_bytes

    directory = ROOT / 'liberty/v40'
    manifest = _json(captured(directory / 'assembly_manifest.json'), 'Liberty assembly manifest')
    if not isinstance(manifest, dict) or manifest.get('cell_netlist_parasitics') != 'euler_v2_diffusion_geometry_cdl':
        raise ValueError('Liberty assembly manifest must declare Euler v2 cell parasitics')
    ownership = manifest.get('parasitic_ownership')
    if not isinstance(ownership, dict) or ownership.get('double_counting') is not False:
        raise ValueError('Liberty assembly manifest must exclude double counting')
    filename = f'zpdk45_v40_{tag}.lib'
    files = manifest.get('files')
    digest = files.get(filename) if isinstance(files, dict) else None
    if not isinstance(digest, str) or not re.fullmatch(r'[0-9a-f]{64}', digest):
        raise ValueError(f'Missing or malformed SHA-256 for {filename} in Liberty assembly manifest')
    lib_bytes = captured(directory / filename)
    if sha256(lib_bytes).hexdigest() != digest:
        raise ValueError(f'Liberty SHA-256 mismatch for {filename}')
    return lib_bytes


def prepare_closure_route(work, rtl, pads, routed_dir):
    """Snapshot a saved route or run the same synthesis and detailed routing as the proof."""
    top, source, constraints = BENCHMARKS[rtl]
    inputs = ROOT / 'examples/digital' / rtl
    sdc = work / 'constraints.sdc'
    write_private_file(sdc, captured(inputs / constraints))
    odb, definition = work / 'routed.odb', work / 'routed.def'
    compare_def = False
    router_violations = None
    if routed_dir is not None:
        directory = safe_path(routed_dir)
        expected_odb = None
        if safe_path(directory / RECEIPT).is_file():
            receipt = verify(directory)
            if rtl not in receipt['benchmarks'] or receipt['seq_pad_sites'] != pads:
                raise ValueError('Saved proof differs from requested RTL or padding')
            expected_odb = receipt['benchmarks'][rtl].get('routed_odb_sha256')
            if expected_odb:
                router_violations = receipt['benchmarks'][rtl]['router_violations']
            directory = safe_path(directory / rtl)
        for target in (odb, definition):
            candidate = safe_path(directory / target.name)
            if candidate.exists():
                write_private_file(target, captured(candidate))
        if not (odb.exists() or definition.exists()):
            raise ValueError('Missing routed.odb or routed.def')
        if expected_odb and (not odb.exists() or sha256(odb.read_bytes()).hexdigest() != expected_odb):
            raise ValueError('Saved proof and routed database digest differ')
        compare_def = odb.exists() and definition.exists()
    module = None
    if not odb.exists():
        kit = work / 'kit'
        manifest, liberty = build_views(kit, work / 'cells', pads)
        if definition.exists():
            script = (f'read_lef {scripts.quote(kit / "libs.tech/lef/zpdk45.tech.lef")}\n'
                      f'read_lef {scripts.quote(kit / "libs.ref/zpdk45_std/lef/zpdk45_std.lef")}\n'
                      'read_def routed.def\nwrite_db routed.odb\n')
        else:
            module = synthesize(work, top, inputs / source, liberty)
            script = route_script(kit, liberty, sdc, top, manifest)
        (work / 'route.tcl').write_text(script)
        run_tool([executable('openroad'), '-threads', '1', '-exit', 'route.tcl'], work, 'route',
                 detailed_routing=routed_dir is None)
        if routed_dir is None:
            router_violations = route_metrics(work / 'route.log', require_clean=True)['router_violations']
    if module is None:
        module = synthesize(work, top, inputs / source, LIBERTY)
    export = ('set ::env(ZPDK45_ROUTED_ODB) routed.odb\n'
              f'source {scripts.quote(routed.HERE / "read_odb.tcl")}\n'
              'write_verilog routed.v\n'
              'set f [open masters.tsv w]\n'
              'foreach inst [$block getInsts] {set used([[$inst getMaster] getName]) [$inst getMaster]}\n'
              'foreach master [array names used] {puts $f "$master\t[$used($master) getWidth]\t[$used($master) getHeight]"}\n'
              'close $f\n') + scripts.INVENTORY.rsplit('if {$unwired != 0}', 1)[0]
    (work / 'export.tcl').write_text(export)
    run_tool([executable('openroad'), '-threads', '1', '-exit', 'export.tcl'], work, 'export')
    if compare_def and (work / 'reopened.def').read_bytes() != definition.read_bytes():
        raise ValueError('Routed DEF differs from reopened database')
    route = geometry.read_odb_geometry((work / 'geometry.tsv').read_text())
    cells, pins, ports, _ = routed_inventory(work / 'inventory.tsv')
    check_connectivity(module, cells, pins, ports)
    if route.top != top:
        raise ValueError('Routed top differs from requested RTL')
    for line in (work / 'masters.tsv').read_text().splitlines():
        name, width, height = line.split()
        cell = euler.utility_cell(name) if name in PHYSICAL_ONLY else euler.place(name, pads).cell
        expected = [Decimal(euler.um(size)) * route.units for size in (cell.width, cell.height)]
        if expected != [int(width), int(height)]:
            raise ValueError(f'{name}: routed dimensions differ from requested Euler padding')
    return route, sdc, router_violations


def extract_closure_spef(work, route, corner, route_sha):
    import klayout.db as db

    tech = extract.technology()
    if route.units * tech['dbu_nm'] != 1000:
        raise ValueError('Route and extraction database units differ')
    inventory = {}
    for name, net in route.nets.items():
        terms = tuple(spef.Terminal(pin, direction, route.instances[pin.rsplit('/', 1)[0]][0]
                                    if '/' in pin else None) for pin, (direction, _) in net.pins.items())
        inventory[name] = spef.LogicalNet(net.kind, terms)
    inventory = spef.Inventory(route.top, inventory)
    regions = {name: masks for name, masks, _ in geometry.route_regions(route, tech, db, macro_route=True)}
    routed.width_limits(route, regions, tech)
    included = {n: net for n, net in route.nets.items() if net.kind != 'pg' and len(net.pins) > 1}
    # Euler LEF ports can meet a routed segment along a positive-length edge.
    # The native binder admits this for one instance at a time. Present the
    # placed terminals as pins of one block for this geometry-only operation,
    # preserving top ports, then restore their exact names for the resistor graph.
    access_nets, terminal_names = {}, {}
    for name, net in included.items():
        names = {f'placed/{index}' if '/' in pin else pin: pin
                 for index, pin in enumerate(net.pins)}
        access_nets[name] = geometry.Net(net.kind, {alias: net.pins[pin] for alias, pin in names.items()})
        terminal_names[name] = names
    signals = geometry.Route(route.top, route.units, route.instances, access_nets)
    landings = field_rc.indexed_contacts(signals, regions, tech, db, edge_access_instance='placed')
    contacts = {name: {terminal_names[name][alias]: shapes for alias, shapes in pins.items()}
                for name, pins in landings.items()}
    vertices = {n: field_rc.indexed_segment_sites(net.masks, contacts[n], db) for n, net in included.items()}
    job = wire.resistance_request({n: regions[n] for n in included}, contacts, vertices,
                                  pdk=ROOT / 'build/pdk', corner=corner.selector, result=work / 'resistance.json')
    write_private_file(work / 'request.json', canonical(job))
    routed.run_resistance_request(work, work / 'request.json')
    native = _json((work / 'resistance.json').read_bytes(), 'routed resistance')
    segments = []
    for name, masks in sorted(regions.items()):
        for layer, region in masks.items():
            if tech['layers'][layer]['type'] == 'conductor':
                metal = int(layer.removeprefix('metal'))
                segments.extend(field_rc.conductor_segments(name, metal, region, masks))
    segments.sort(key=lambda s: (s.net, s.layer, s.box))
    design = field_rc.Design(segments, inventory, wire.network_elements(inventory, native), route.units,
                             route_sha, {n: row['anchors'] for n, row in native.items()},
                             field_rc.exposed_boundaries(segments))
    network, extraction = field_rc.compute(design, corner, stripes=4)
    data = spef.serialize(network, inventory, release=True).encode('ascii')
    write_private_file(work / 'routed.spef', data)
    return data, extraction


def closure_timing(work, route, sdc):
    """Use selected.lib for both setup (-path_delay max) and hold (-path_delay min)."""
    top = route.top
    # The other benchmarks intentionally false-path asynchronous inputs.
    coverage_check = SRAM_BOUNDARY_COVERAGE if top == BENCHMARKS['sram_ctrl'][0] else ''
    commands = f"""
read_liberty selected.lib
read_verilog routed.v
if {{![link_design {top}]}} {{error "Cannot link routed Verilog"}}
set_cmd_units -time ns -capacitance pF
read_sdc {scripts.quote(sdc)}
{coverage_check}
read_spef routed.spef
set_propagated_clock [all_clocks]
foreach bound {{max min}} {{
    if {{![llength [find_timing_paths -path_delay $bound]]}} {{error "Missing $bound timing path"}}
}}
puts "wns_ps [expr {{1e12 * [sta::worst_slack_cmd max]}}]"
puts "tns_ps [expr {{1e12 * [sta::total_negative_slack_cmd max]}}]"
puts "hold_wns_ps [expr {{1e12 * [sta::worst_slack_cmd min]}}]"
set slew 0.0
set cap 0.0
foreach net [get_nets -hierarchical *] {{
    set cap [expr {{max($cap, [$net capacitance [sta::cmd_scene] max])}}]
    foreach pin [sta::net_connected_pins_sorted $net] {{
        foreach vertex [$pin vertices] {{
            foreach edge {{rise fall}} {{
                set slew [expr {{max($slew, [$vertex slew $edge max])}}]
            }}
        }}
    }}
}}
puts "max_transition_ps [expr {{1e12 * $slew}}]"
puts "max_cap_ff [expr {{1e15 * $cap}}]"
report_parasitic_annotation -report_unannotated
"""
    (work / 'timing.tcl').write_text('if {[catch {\n' + commands +
                                     '\n} msg]} {puts stderr $msg; exit 1}\nputs COMPLETE\nexit 0\n')
    run_tool([executable('sta'), '-threads', '1', '-exit', 'timing.tcl'], work, 'timing')
    log = (work / 'timing.log').read_text()
    diagnostic = re.search(r'^(?:Error|Warning)(?: \d+)?:.*$', log, re.M | re.I)
    if diagnostic:
        raise ValueError(f'OpenSTA: {diagnostic[0]}')
    if 'COMPLETE' not in log.splitlines():
        raise ValueError('Missing OpenSTA completion marker')
    annotation = re.search(r'^Found (\d+) unannotated drivers\.\n(.*?)^Found (\d+) partially unannotated drivers\.\nCOMPLETE$',
                           log, re.M | re.S)
    if annotation is None or int(annotation[3]):
        raise ValueError('Missing or partial SPEF annotation')
    missing = annotation[2].split()
    excluded = {pin for net in route.nets.values() if len(net.pins) == 1 or net.kind == 'pg' for pin in net.pins}
    if len(missing) != int(annotation[1]) or set(missing) - excluded:
        raise ValueError(f'OpenSTA did not annotate routed signal drivers: {set(missing) - excluded}')
    result = {}
    for name in ('wns_ps', 'tns_ps', 'hold_wns_ps', 'max_transition_ps', 'max_cap_ff'):
        row, = re.findall(rf'^{name} (\S+)$', log, re.M)
        result[name] = float(row)
    if not all(math.isfinite(v) for v in result.values()) or min(result['max_cap_ff'], result['max_transition_ps']) <= 0:
        raise ValueError('Invalid native OpenSTA measurement')
    return result


@contextmanager
def closure_workspace():
    with TemporaryDirectory(prefix='routed-closure-', dir=ROOT / 'build') as temp:
        work = Path(temp)
        try:
            yield work
        except ValueError as error:
            # The scratch tree is private and will disappear. Preserve the native diagnostic.
            for path in work.glob('*.log'):
                if f'See {path.name} ' in str(error):
                    with path.open('rb') as stream:
                        stream.seek(max(0, path.stat().st_size - 2048))
                        tail = stream.read().decode(errors='replace').strip()
                    raise ValueError(f'{path.stem} failed:\n{tail}') from error
            raise


def closure(args):
    out = output_path(args.out)
    if out.exists():
        raise FileExistsError(out)
    with open_directory(out.parent, create=True) as parent:
        trusted_parent(parent)
    corner_path = ROOT / 'tech/extraction_corners.json'
    declaration = captured(corner_path)
    corner = corners.parse_corners(declaration, corner_path)[args.wire_corner]
    if captured(ROOT / 'build/pdk' / corners.INSTALLED) != declaration:
        raise ValueError('Installed extraction declaration differs from the selected wire corners')
    pvt = args.pvt_corner
    lib_bytes = select_closure_liberty(pvt, args.liberty)
    pads = args.seq_pad_sites or 0
    with closure_workspace() as work:
        write_private_file(work / 'selected.lib', lib_bytes)
        run_tool([executable('python'), '-B', ROOT / 'generators/digital/flow/identity.py'], work, 'tool-identity')
        route, sdc, router_violations = prepare_closure_route(work, args.rtl, pads, args.routed_dir)
        route_sha = sha256((work / 'routed.odb').read_bytes()).hexdigest()
        data, extraction = extract_closure_spef(work, route, corner, route_sha)
        metrics = closure_timing(work, route, sdc)
        passed = (not router_violations and extraction['accepted']
                  and min(metrics['wns_ps'], metrics['hold_wns_ps'], metrics['tns_ps']) >= 0
                  and metrics['max_transition_ps'] <= 120 and metrics['max_cap_ff'] <= 128)
        result = dict(schema='zpdk45-v40-routed-closure-v1', rtl=args.rtl, seq_pad_sites=pads,
                      wire_corner=corner.selector, pvt_corner=pvt, liberty_sha256=sha256(lib_bytes).hexdigest(),
                      timing_view_policy='single_corner_selected_liberty_for_setup_and_hold',
                      spef_sha256=sha256(data).hexdigest(), routed_odb_sha256=route_sha,
                      router_violations=router_violations,
                      extraction_corners_sha256=sha256(declaration).hexdigest(),
                      metal_sheet_r_multiplier=float(corner.metal_sheet_r_multiplier),
                      via_r_per_cut_multiplier=float(corner.via_r_per_cut_multiplier),
                      interconnect_c_multiplier=float(corner.interconnect_c_multiplier),
                      extraction_accepted=extraction['accepted'], u_trunc_pct=extraction['u_trunc_pct'],
                      sdc_sha256=sha256(captured(sdc)).hexdigest(),
                      routed_verilog_sha256=sha256((work / 'routed.v').read_bytes()).hexdigest(),
                      double_counting=False, annotated_nets=len(extraction['annotations']), passed=passed, **metrics)
    raw = canonical(result)
    with stage_output(out) as stage:
        write_private_file(stage / 'closure.json', raw)
        write_private_file(stage / 'sha256.json', canonical({'closure.json': sha256(raw).hexdigest()}))
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    for name in ('run-rtl', 'run-all', 'verify'):
        command = commands.add_parser(name)
        command.add_argument('--out', required=True, type=Path)
        command.add_argument('--seq-pad-sites', type=int, choices=(0, 4), default=None if name == 'verify' else 0)
        if name == 'run-rtl':
            command.add_argument('rtl', nargs='?', choices=BENCHMARKS)
            command.add_argument('--rtl', dest='rtl_option', choices=BENCHMARKS)
            command.add_argument('--util', type=int, default=TARGET_UTILIZATION)
            command.add_argument('--seed', type=int, default=1)
        if name == 'verify':
            command.add_argument('--rtl', choices=BENCHMARKS)
            command.add_argument('--wire-corner', choices=('low', 'typ', 'high'))
            command.add_argument('--pvt-corner', choices=CORNERS)
            command.add_argument('--liberty', type=Path,
                                 help='Liberty for setup (max) and hold (min) at the selected PVT corner '
                                      '(default: sealed Euler v2 Liberty, no cross-corner pairing or OCV)')
            command.add_argument('--routed-dir', type=Path)
    args = parser.parse_args(argv)
    if args.command == 'run-rtl':
        if not (args.rtl or args.rtl_option) or (args.rtl and args.rtl_option and args.rtl != args.rtl_option):
            parser.error('run-rtl requires one RTL selection; positional rtl and --rtl must agree')
        if not 30 <= args.util <= 90 or args.seed < 1:
            parser.error('Utilization must be 30..90 and seed must be >= 1')
    try:
        if args.command == 'verify':
            if any((args.wire_corner, args.pvt_corner, args.routed_dir, args.liberty)):
                if not all((args.wire_corner, args.pvt_corner, args.rtl)):
                    parser.error('Routed closure requires --wire-corner, --pvt-corner and --rtl together')
                try:
                    result = closure(args)
                except INPUT_ERRORS as error:
                    parser.exit(2, f'{error}\n')
                print(canonical(result).decode(), end='')
                return int(not result['passed'])
            result = verify(args.out)
            if args.rtl and args.rtl not in result['benchmarks']:
                raise ValueError('RTL does not match the proof receipt')
            if args.seq_pad_sites is not None and args.seq_pad_sites != result['seq_pad_sites']:
                raise ValueError('Sequential padding does not match the proof receipt')
        elif args.command == 'run-rtl':
            result = run((args.rtl or args.rtl_option,), args.out, args.seq_pad_sites, args.util, args.seed)
        else:
            result = run(BENCHMARKS, args.out, args.seq_pad_sites)
        print(canonical(result).decode(), end='')
        return exit_status(result)
    except INPUT_ERRORS as error:
        parser.exit(1, f'{error}\n')


def _terminate(signum, _frame):
    raise SystemExit(128 + signum)


if __name__ == '__main__':
    signal.signal(signal.SIGTERM, _terminate)
    sys.exit(main())
