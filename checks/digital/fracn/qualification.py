# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check the routed fractional-N controller, its behavior and resource use."""
from collections import Counter
import json
import os
from pathlib import Path
import re
import resource
from threading import Event, Thread

from checks.common import CheckFailure, ROOT, job_budget, main as check_main
from checks.digital.fracn.functional import verify
from checks.digital.routed import run_example
from generators.digital.library import LIBERTY_PATH, read
from generators.digital.flow import choices
from generators.digital.flow.physical import inventory
from generators.digital.stdcells.install import VERILOG_VIEW

RESET_SYNC_NET = 'reset_sample'


class ProcessMemory:
    """Sample Linux process high-water marks and retain the overall kernel maximum."""
    TOOL_NAMES = {
        'openroad': 'openroad', 'sta': 'sta', 'yosys': 'yosys', 'yosys-abc': 'yosys-abc',
        'klayout': 'klayout', 'netgenexec': 'netgen',
        'python': 'python', 'python3': 'python', 'python3.12': 'python',
    }

    def __init__(self):
        self.done = Event()
        self.peaks = {}
        self.thread = Thread(target=self.sample)

    def sample(self):
        while not self.done.is_set():
            pending = [str(os.getpid())]
            while pending:
                pid = pending.pop()
                try:
                    status = Path('/proc', pid, 'status')
                    fields = dict(line.split(':', 1) for line in status.read_text().splitlines())
                    name = fields['Name'].strip()
                    if name == '.image-loader':
                        # The pinned digital binaries run through an ELF loader.
                        # Its argument list supplies the program's real name.
                        args = status.with_name('cmdline').read_bytes().split(b'\0')
                        if b'--argv0' in args[:-1]:
                            name = os.fsdecode(args[args.index(b'--argv0')+1])
                    tool = self.TOOL_NAMES.get(name)
                    if tool and 'VmHWM' in fields:
                        self.peaks[tool] = max(self.peaks.get(tool, 0), int(fields['VmHWM'].split()[0]))
                    pending.extend((status.parent/'task'/pid/'children').read_text().split())
                except (FileNotFoundError, ProcessLookupError):
                    # A child can exit between reading the parent's list and its status.
                    continue
            self.done.wait(0.005)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_):
        self.done.set()
        self.thread.join()

    def measurements(self):
        peak = max(resource.getrusage(who).ru_maxrss for who in
                   (resource.RUSAGE_SELF, resource.RUSAGE_CHILDREN))
        return dict(peak_process_rss_kib=peak, sampled_tool_peak_rss_kib=self.peaks)


def reset_tree(synth, cells, pins, buffers):
    # Check both stages at the mapped flop pins before inspecting the routed reset tree.
    def signal(name):
        return synth['netnames'][name]['bits'][0]

    first, second = (signal(name) for name in (RESET_SYNC_NET, 'running'))

    def consumers(bit):
        return {(name, pin) for name, cell in synth['cells'].items()
                for pin, bits in cell['connections'].items()
                if cell['port_directions'][pin] == 'input' and bit in bits}

    def stage(d, q):
        stages = [name for name, cell in synth['cells'].items()
                  if cell['type'] in ('DFF_X1', 'DFF_X2', 'DFF_X4') and cell['connections']['D'] == [d]
                  and cell['connections']['Q'] == [q]]
        assert len(stages) == 1 and consumers(d) == {(stages[0], 'D')}, (
            'Reset stage must be the only load of its input')
        return stages[0]

    raw, synced = stage(signal('rst_n'), first), stage(first, second)
    assert pins[raw]['D'] == 'rst_n' and pins[raw]['Q'] == pins[synced]['D'], (
        'The routed reset synchronizer must be directly connected')
    assert pins[raw]['Q'] == RESET_SYNC_NET, 'The routed reset synchronizer must use the protected net'
    reset_nets = {pins[synced]['Q']}
    while True:
        downstream = {pins[name]['Y'] for name in buffers if pins[name]['A'] in reset_nets}
        if downstream <= reset_nets:
            break
        reset_nets.update(downstream)
    return dict(Counter(cells[name] for name in buffers if pins[name]['A'] in reset_nets))


def hold_margins(repair_log, check_log, hold_buffers):
    protected = re.findall(r'^HOLD_PROTECTED_NET (.+)$', repair_log, re.M)
    assert protected == [RESET_SYNC_NET], 'Missing reset synchronizer hold protection'
    buffers = re.findall(r'^HOLD_BUFFERS (\d+)$', repair_log, re.M)
    assert buffers == [str(hold_buffers)], 'Hold buffer report disagrees with routed cells'
    slacks = {}
    for label, log in (('BEFORE', repair_log), ('AFTER', check_log), ('OTHER', check_log)):
        values = re.findall(rf'^HOLD_{label}\nworst slack min ([-+0-9.eE]+)$', log, re.M)
        assert len(values) == 1, f'Missing {label} hold margin report'
        slacks[f'estimated_hold_{label.lower()}_ns'] = float(values[0])
    direct = re.findall(r'^HOLD_DIRECT ([-+0-9.eE]+) \S+ \S+$', check_log, re.M)
    assert len(direct) == 1, 'Missing direct hold margin report'
    slacks['estimated_hold_direct_ns'] = float(direct[0])
    assert slacks['estimated_hold_direct_ns'] >= choices.DIRECT_HOLD_MARGIN_NS, (
        'Estimated fast-corner direct hold margin missed')
    assert slacks['estimated_hold_other_ns'] >= choices.HOLD_MARGIN_NS, (
        'Estimated fast-corner hold margin missed')
    return slacks


def powered_rows(definition, row_height, rail_layer):
    rows = set(re.findall(
        r'^ROW \S+ \S+ (\d+) (\d+) N DO (\d+) BY 1 STEP (\d+) 0 ;$', definition, re.M))
    assert rows, 'Missing unmirrored placement rows'
    special = definition.split('SPECIALNETS ', 1)[1].split('END SPECIALNETS', 1)[0]
    for net, offset in (('VDD', row_height), ('VSS', 0)):
        body = re.search(r'\n\s*- '+net+r'\s(.*?);', special, re.S)
        assert body, f'Missing {net} special net'
        rails = {(int(x1), int(x2), int(y1)) for x1, y1, x2, y2 in re.findall(
            rf'\b{rail_layer} \d+ \+ SHAPE FOLLOWPIN '
            r'\( (\d+) (\d+) \) \( (\d+) (\d+) \)', body[1]) if y1 == y2}
        expected = {(x, x + sites * pitch, y + offset)
                    for x, y, sites, pitch in (map(int, row) for row in rows)}
        assert rails == expected, f'Incomplete {net} followpins across the placement rows'
    return len(rows)


def check_design(work, runner, _lvs, top, source, constraints, counts, measurements):
    flow = runner.out
    pdk = ROOT/'build/pdk'
    synth = json.loads((flow/'synth.json').read_text())['modules'][top]
    by_type = Counter(cell['type'] for cell in synth['cells'].values())
    size = sum(by_type.values())
    flip_flops = sum(by_type[name] for name in ('DFF_X1', 'DFF_X2', 'DFF_X4'))
    assert 2000 < size <= 3500 and flip_flops >= 250, 'Mapped design size or flop count'
    counts['synthesized_cells_by_type'] = dict(sorted(by_type.items()))
    counts['synthesized_cells'] = size
    counts['flip_flops'] = flip_flops
    cells, pins, _, inventory_counts = inventory(flow/'inventory.tsv')
    buffers = (flow/'design-buffers.txt').read_text().splitlines()
    clock_repair = set((flow/'clock-repair-buffers.txt').read_text().splitlines())
    counts['reset_buffers_by_type'] = reset_tree(synth, cells, pins, buffers)
    assert counts['reset_buffers_by_type'], 'Missing buffers on the synchronized reset net'
    counts['clock_buffers_by_type'] = dict(Counter(
        master for name, master in cells.items()
        if name in clock_repair or name not in synth['cells'] and master in choices.CLOCK_BUFFERS))
    counts['hold_buffers_by_type'] = dict(Counter(
        master for name, master in cells.items()
        if name not in synth['cells'] and name not in buffers and name not in clock_repair
        and master in choices.HOLD_BUFFERS))
    counts['hold_buffers'] = sum(counts['hold_buffers_by_type'].values())
    counts.update(hold_margins((flow/'hold-repair.log').read_text(),
                               (flow/'hold-check.log').read_text(), counts['hold_buffers']))

    period = float(re.search(r'-period (\S+)', constraints.read_text())[1])
    slack_fraction = choices.FRACN_SETUP_SLACK_FRACTION
    assert counts['timing_tt']['setup_slack_ns'] >= slack_fraction * period, (
        f'Typical setup slack below {slack_fraction:.0%} of period')
    for corner in ('tt', 'ss', 'ff'):
        log = (flow/f'timing-{corner}.log').read_text()
        skew = re.findall(r'^([-+0-9.eE]+) (setup|hold) skew$', log, re.M)
        assert [kind for _, kind in skew] == ['setup', 'hold'], f'Missing {corner} clock skew'
        counts['clock_skew_'+corner+'_ns'] = {kind: float(value) for value, kind in skew}

    values = (flow/'scaled-floorplan.tsv').read_text().split()
    counts['floorplan'] = dict(zip(('core_width_um', 'core_height_um',
                                   'synthesized_area_with_taps_um2', 'target_tapped_utilization'),
                                  map(float, values), strict=True))
    lef = (pdk/'libs.ref/zpdk45_std/lef/zpdk45_std.lef').read_text()
    row_height_um = float(re.search(r'^SITE \S+\n.*?\bSIZE [\d.]+ BY ([\d.]+) ;',
                                   lef, re.M | re.S)[1])
    pdn = (pdk/'libs.tech/openroad/pdn.tcl').read_text()
    rail_layer = re.search(r'^add_pdn_stripe -grid core -layer (\w+).* -followpins$', pdn, re.M)[1]
    counts['powered_placement_rows'] = powered_rows((flow/'routed.def').read_text(),
        round(row_height_um * inventory_counts['UNITS']), rail_layer)
    liberty = read(pdk/LIBERTY_PATH).path('tt')
    functional = verify(work, source, flow/'synth.v', liberty,
                        liberty.parent.parent/VERILOG_VIEW, job_budget())
    control = functional.pop('serial_read_bit_flip_detected')
    mapped_controls = functional.pop('mapped_verilog_controls')
    counts['functional'] = functional
    receipt = json.loads((work/'functional/flow.json').read_text())
    measurements['functional_stage_wall_seconds'] = {
        stage['name']: stage['wall_seconds'] for stage in receipt['stages']}
    return dict(mapped_controls, serial_read_bit_flip_detected=control, low_fraction_bits_detected=True,
                wide_divider_truncation_detected=True)


def run(out):
    error = None
    with ProcessMemory() as memory:
        try:
            result = run_example(out, 'fracn', check_design, [
                'Predictive fractional-N controller with one system clock and sampled serial inputs.',
                'Setup and hold are required at all three Liberty corners using nominal placement RC '
                'on signal and clock nets, with area and fringe capacitance.',
                'Typical timing also requires zero slew and capacitance violations.',
                'Voltage drop, current capacity, routed extraction and fill are outside this flow.',
            ], hold_dont_touch=(RESET_SYNC_NET,))
        except AssertionError as failure:
            error = failure
    resources = memory.measurements()
    resident_limit = choices.FRACN_PEAK_RSS_LIMIT_BYTES
    over_limit = resources['peak_process_rss_kib'] * 1024 > resident_limit
    memory_error = f'A check process exceeded {resident_limit / 10**9:g} GB of resident memory'
    if error is not None:
        measurements = {**(getattr(error, 'measurements', None) or {}), **resources}
        errors = str(error).splitlines()
        if over_limit:
            errors.append(memory_error)
        raise CheckFailure(errors, getattr(error, 'counts', {}), getattr(error, 'versions', {}),
                           measurements=measurements) from error
    result['measurements'].update(resources)
    if over_limit:
        raise CheckFailure([memory_error], result['counts'], result['tool_versions'],
                           measurements=result['measurements'])
    return result


def main():
    # This check launches the user commands as child processes. Their own
    # children inherit the cap, including the KLayout LVS extractor.
    inherited = resource.getrlimit(resource.RLIMIT_AS)
    limit = min(cap for cap in (choices.FRACN_ADDRESS_SPACE_BYTES, *inherited)
                if cap != resource.RLIM_INFINITY)
    resource.setrlimit(resource.RLIMIT_AS, (limit, limit))
    return check_main('digital/fracn', run)
