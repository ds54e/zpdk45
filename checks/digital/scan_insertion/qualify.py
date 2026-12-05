# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Qualify the prototype scan description against the installed cell views."""
import argparse
import json
from itertools import product
from pathlib import Path
import re
import subprocess

from checks.cells.candidates.scan_counter import instances, replace_once
from checks.common import ROOT, write_json
from checks.digital import scan_liberty
from checks.digital.simulation import rising_samples
from checks.liberty import sta, validation
from env.lock import load_lock
from generators.digital.flow import scripts
from generators.digital.flow.run import Runner
from generators.digital.library import LIBERTY_PATH
from generators.digital.liberty import record
from generators.digital.liberty.characterize.config import GRIDS
from generators.digital.liberty.parse import parse
from generators.digital.stdcells.install import LIBRARY, VERILOG_VIEW
from generators.klayout.manifest import executable


TOP = 'scan_counter'
RTL = Path(__file__).with_name(TOP+'.v').resolve()
WIDTH = 4
BASE = 'DFF_X1'
SCAN = 'SDFF_X1'
ASYMMETRIC_STREAM = '110101101'


def require_rejection(check, message):
    try:
        check()
    except ValueError as exc:
        if message in str(exc):
            return str(exc)
        raise
    raise ValueError(f'Control escaped: expected {message}')


def qualify_views(out, source, cdl):
    trusted = ROOT/'liberty'
    trusted_record = (trusted/'record.json').read_bytes()
    if (source/'record.json').read_bytes() != trusted_record:
        raise ValueError('Installed Liberty record differs from the checkout record')
    published = record.verify(trusted)
    if published['views'] != ['min', 'max']:
        raise ValueError('Expected the published minimum and maximum Liberty pairs')
    if {path.name for path in source.glob('*.lib')} != published['files'].keys():
        raise ValueError('Installed Liberty file inventory differs from the checkout record')
    originals = {}
    for name, entry in published['files'].items():
        original = (source/name).read_bytes()
        if record.digest(original) != entry['sha256']:
            raise ValueError(f'Installed Liberty file differs from the checkout record: {name}')
        originals[name] = original

    views = {name: {} for name in published['views']}
    inventory = {}
    out.mkdir()
    for name, entry in published['files'].items():
        view, corner = entry['view'], entry['corner']
        original = originals[name]
        text = scan_liberty.add_test_cell(original.decode())
        if scan_liberty.strip_test_cell(text).encode() != original:
            raise ValueError(f'Prototype changed shipped Liberty bytes: {name}')
        data = scan_liberty.read_library(text, corner, names=published['cell_set']['cells'],
                                         grid=GRIDS['final'], library_suffix=f'__{view}')
        parsed = parse(text)
        count = validation.scan_structure(parsed, cdl)
        states = validation.sensitizing_states(parsed)
        group = scan_liberty.test_cell()
        roles = {'in': 'enable', 'enable': 'in'}
        bad_roles = replace_once(text, group, re.sub(
            r'test_scan_(in|enable);', lambda match: f'test_scan_{roles[match[1]]};', group))
        bad_edge = replace_once(text, group, group.replace('"CLK"', '"!CLK"'))
        missing_arc = validation.remove_timing_group(text, SCAN, 'CLK', condition='!D & SI')
        swapped = replace_once(cdl, '.subckt SDFF_X1 D SI ', '.subckt SDFF_X1 SI D ')
        header, = re.findall(r'^\.subckt SDFF_X1 .*$', cdl, re.M)
        extra_port = replace_once(cdl, header, header+'\n+ EXTRA')
        controls = {
            'missing_group': require_rejection(
                lambda: validation.scan_test_cell(parse(original.decode())), 'Expected one SDFF_X1 test cell'),
            'swapped_roles': require_rejection(
                lambda: validation.scan_test_cell(parse(bad_roles)), 'Incorrect SDFF_X1 test cell description'),
            'falling_test_clock': require_rejection(
                lambda: validation.scan_test_cell(parse(bad_edge)), 'Incorrect SDFF_X1 test cell description'),
            'cdl_terminal_order': require_rejection(
                lambda: validation.scan_structure(parse(text), swapped), 'terminal order mismatch'),
            'cdl_continued_extra_port': require_rejection(
                lambda: validation.scan_structure(parse(text), extra_port), 'terminal order mismatch'),
            'missing_se_constraint': require_rejection(
                lambda: validation.scan_structure(parse(missing_arc), cdl), 'sequential timing groups'),
        }
        (out/name).write_bytes(text.encode())
        views[view][corner] = text
        inventory[name] = dict(shipped_sha256=entry['sha256'], prototype_sha256=record.digest(text.encode()),
                               measurements=len(data['values']), sequential_groups=count,
                               sensitizing_states=states, controls=controls)
    write_json(out.parent/'views.json', dict(
        files=inventory, selection=published['selection'],
        published_record_sha256=record.digest(trusted_record),
        shipped_writer_sha256=published['inputs']['common']['files']['generators/digital/liberty/writer.py'],
        prototype_writer_sha256=record.digest(Path(scan_liberty.__file__).read_bytes())))
    return views, published


def check_timing(out, views, names):
    summary = {}
    for view, texts in views.items():
        result = sta.evaluate(out/view, texts, names=names, library_suffix=f'__{view}',
                              early_texts=views['min'] if view == 'max' else None,
                              check_paths=view != 'min', scan_views=True)
        summary[view] = {key: len(result[key]) for key in ('rows', 'path_rows', 'scan_rows', 'controls')}
        if len(result['scan_rows']) != 24*len(texts):
            raise ValueError(f'{view}: missing OpenSTA scan probes')
        for key in ('rows', 'path_rows', 'scan_rows'):
            failures = [row for row in result[key] if not row['passed']]
            if failures:
                raise ValueError(f'{view}: OpenSTA {key} failures {failures[:2]}')
        if not result['controls'] or any(not row['detected'] for row in result['controls']):
            raise ValueError(f'{view}: OpenSTA control escaped')
        write_json(out/(view+'.json'), result)
    return summary


def tool_versions():
    pin = next(p for p in load_lock(ROOT/'env/tools.lock.json') if p['name'] == 'openroad')
    versions = {}
    for name, component, flag in (('openroad', 'openroad', '-version'),
                                  ('sta', 'opensta', '-version'), ('yosys', 'yosys', '-V')):
        actual = subprocess.check_output([executable(name), flag], text=True, timeout=30).split()
        version = pin['components'][component]['version']
        version_fields = actual[1:2] if name == 'yosys' and actual[:1] == ['Yosys'] else actual
        if version_fields != [version]:
            raise ValueError(f'Expected pinned {name} {version}')
        versions[name] = version
    return versions


def design(path):
    return json.loads(path.read_text())['modules'][TOP]


def registers(module, cell):
    found = {name: body['connections'] for name, body in module['cells'].items() if body['type'] == cell}
    if not found:
        return {}
    state = module['netnames']['state']['bits']
    if len(found) != WIDTH or sorted(p['Q'][0] for p in found.values()) != sorted(state):
        raise ValueError(f'Expected {WIDTH} {cell} instances for the counter state')
    return found


def reported_chain(log):
    report = re.search(r'^Report DFT Plan\nNumber of chains: (\d+)\nClock domain: No Mix\n\*+\n(.*?)\Z',
                       log, re.M | re.S)
    if report is None:
        raise ValueError('Missing OpenROAD DFT plan')
    count = int(report[1])
    if count == 0:
        return count, []
    chain = re.match(r"\s*Scan chain '[^']+' has 4 cells \(4 bits\)\n\n"
                     r"  (\S+) \(clk, rising\)\n((?:  [^\s]+\n){3})\n", report[2])
    if count != 1 or chain is None:
        raise ValueError('Expected one rising-edge OpenROAD chain with four cells')
    return count, [chain[1], *chain[2].split()]


def net_bit_names(module):
    names = {}
    for name, net in module['netnames'].items():
        for index, bit in enumerate(net['bits'], net.get('offset', 0)):
            names.setdefault(bit, set()).add((name, index))
    return names


def verify_replacement(module, synthesized):
    """Match functional pins across separate Yosys reads, which renumber nets."""
    scan = registers(module, SCAN)
    expected = registers(synthesized, BASE)
    if registers(module, BASE) or scan.keys() != expected.keys():
        raise ValueError('Automatic scan replacement count or register identities differ')
    original_names, replacement_names = net_bit_names(synthesized), net_bit_names(module)
    original_state = synthesized['netnames']['state']['bits']
    replacement_state = module['netnames']['state']['bits']
    for name, pins in scan.items():
        original_d, = expected[name]['D']
        connected = pins.get('D', [])
        aliases = original_names.get(original_d, set())
        if len(connected) != 1 or aliases.isdisjoint(replacement_names.get(connected[0], ())):
            raise ValueError(f'Functional D connection differs on {name}')
        state_bit = original_state.index(expected[name]['Q'][0])
        if pins['Q'] != [replacement_state[state_bit]]:
            raise ValueError(f'Functional Q connection differs on {name}')
    return scan


def chain_order(module, reported, synthesized):
    scan = verify_replacement(module, synthesized)
    ports = module['ports']
    for pin, direction in (('clk', 'input'), ('scan_en', 'input'), ('scan_in', 'input'), ('scan_out', 'output')):
        if pin not in ports or ports[pin]['direction'] != direction or len(ports[pin]['bits']) != 1:
            raise ValueError(f'Incorrect scan port {pin}')
    state = module['netnames']['state']['bits']
    links = {}
    for instance, pins in scan.items():
        if (pins.keys() != {'CLK', 'D', 'Q', 'SE', 'SI'} or any(len(bits) != 1 for bits in pins.values())
                or pins['CLK'] != ports['clk']['bits'] or pins['SE'] != ports['scan_en']['bits']):
            raise ValueError('Incorrect scan register pinout, clock or enable')
        source = pins['SI'][0]
        if source in links:
            raise ValueError('Scan chain branches')
        links[source] = (instance, pins['Q'][0])
    link, = ports['scan_in']['bits']
    order, bits = [], []
    while link in links:
        name, link = links.pop(link)
        order.append(name)
        bits.append(state.index(link))
    if links or order != reported or [link] != ports['scan_out']['bits']:
        raise ValueError('Scan chain connectivity differs from the OpenROAD plan')
    return order, bits


def insert(runner, pdk, library, *, label):
    platform = pdk/'libs.tech/openroad'
    inputs = [library, pdk/'libs.tech/lef/zpdk45.tech.lef',
              pdk/'libs.ref'/LIBRARY/'lef'/(LIBRARY+'.lef'),
              *(platform/name for name in ('floorplan.tcl', 'tracks.tcl', 'rc.tcl', 'config.mk'))]
    script = scripts.setup(pdk, library, None) + f'''read_verilog synth.v
link_design {TOP}
create_clock -period 2 [get_ports clk]
set_dft_config -max_chains 1 -scan_enable_name_pattern scan_en -scan_in_name_pattern scan_in -scan_out_name_pattern scan_out
scan_replace
write_verilog {label}-replaced.v
source {scripts.quote(platform/'floorplan.tcl')}
source {scripts.quote(platform/'tracks.tcl')}
place_pins -hor_layers metal3 -ver_layers metal2
global_placement -density 0.45
detailed_placement
check_placement -verbose
report_dft_plan -verbose
execute_dft_plan
write_verilog {label}.v
'''
    log = runner.openroad(label, script, executable('openroad'), inputs=inputs,
                          outputs=[f'{label}-replaced.v', f'{label}.v'])
    if re.search(r'^\[ERROR ', log, re.M):
        raise RuntimeError(f'{label}: OpenROAD error')
    read_netlist(runner, library, label)
    read_netlist(runner, library, f'{label}-replaced', check_connections=False)
    return reported_chain(log)


def read_netlist(runner, library, name, *, check_connections=True):
    out = runner.out
    ys = out/(name+'-read.ys')
    check = 'check -assert\n' if check_connections else ''
    ys.write_text(f'read_liberty -lib "{library}"\nread_verilog {name}.v\n'
                  f'hierarchy -check -top {TOP}\n{check}write_json {name}.json\n')
    runner.stage(name+'-read', [executable('yosys'), '-s', ys], [library, ys, out/(name+'.v')],
                 [name+'.json'])


def rewire(text, instance, pin, source):
    match, = (m for m in instances(text, SCAN) if m[2] == instance)
    body, count = re.subn(rf'\.{pin}\([^()]+\)', f'.{pin}({source})', match[0])
    if count != 1:
        raise ValueError(f'Expected one {pin} pin on {instance}')
    return replace_once(text, match[0], body)


def vectors(stream, step):
    return [(1, int(bit), 0) for bit in stream] + [(0, 0, step)] + [(1, 0, 0)]*WIDTH


def reference(order, stimuli, fault=None):
    """Return pre-clock scan-out and post-clock parallel state for every edge."""
    state, rows = ['x']*WIDTH, []
    for enable, serial, step in stimuli:
        scan_out = state[order[-1]]
        if enable:
            incoming = [str(serial), *(state[bit] for bit in order[:-1])]
            state = list(state)
            for bit, value in zip(order, incoming, strict=True):
                state[bit] = value
            active = 'SI'
        else:
            value = (int(''.join(reversed(state)), 2)+step) % (1 << WIDTH)
            state = list(reversed(f'{value:0{WIDTH}b}'))
            active = 'D'
        if fault and fault[0] == active:
            state[fault[1]] = str(fault[2])
        rows.append((scan_out, ''.join(reversed(state))))
    return rows


def unload(rows):
    return ''.join(serial for serial, _ in rows[-WIDTH:])


def witness(order, fault):
    for bits, step in product(range(1 << WIDTH), (0, 1)):
        stream = f'{bits:0{WIDTH}b}'
        stimuli = vectors(stream, step)
        if unload(reference(order, stimuli)) != unload(reference(order, stimuli, fault)):
            return stream, step
    raise ValueError(f'No distinguishing pattern for {fault}')


def simulate(runner, model, netlist, label, stimuli):
    out = runner.out
    bench = out/(label+'-bench.v')
    masks = [''.join(map(str, column)) for column in zip(*stimuli, strict=True)]
    width = len(stimuli)
    bench.write_text(f'''module bench(input clk, output [{WIDTH-1}:0] state,
                  output reg serial, output reg [7:0] sample);
  reg [7:0] cycle = 0;
  always @(negedge clk) cycle <= cycle + 1'b1;
  localparam [{width-1}:0] ENABLE = {width}'b{masks[0]};
  localparam [{width-1}:0] INPUTS = {width}'b{masks[1]};
  localparam [{width-1}:0] STEPS = {width}'b{masks[2]};
  wire [7:0] idx = {width-1} - cycle;
  wire scan_out;
  wire [{WIDTH-1}:0] q;
  {TOP} dut(.clk(clk), .step(STEPS[idx]), .q(q), .scan_en(ENABLE[idx]),
            .scan_in(INPUTS[idx]), .scan_out(scan_out));
  assign state = ~q;
  always @(posedge clk) begin
    serial <= scan_out;
    sample <= cycle;
  end
endmodule
''')
    script = out/(label+'.ys')
    script.write_text(f'''read_verilog "{model}" "{netlist}" "{bench}"
hierarchy -check -top bench
prep -top bench -flatten
sim -q -clock clk -n {width} -vcd {label}.vcd
''')
    runner.stage(label, [executable('yosys'), '-s', script], [model, netlist, bench, script], [label+'.vcd'])
    samples = rising_samples(out/(label+'.vcd'), 'clk', ('sample', 'serial', 'state'))
    if [int(cycle, 2) for cycle, _, _ in samples] != list(range(width)):
        raise ValueError('Incomplete simulation')
    return [(serial, state.rjust(WIDTH, state[0] if state[0] in 'xz' else '0')) for _, serial, state in samples]


def verify_fault_observation(label, clean, faulty, expected_clean, expected_faulty):
    observed = unload(clean), unload(faulty)
    if observed[0] == observed[1]:
        raise ValueError(f'{label}: escaped after functional capture')
    if clean != expected_clean:
        raise ValueError(f'{label}: clean trace differed')
    if faulty != expected_faulty:
        raise ValueError(f'{label}: fault trace differed')
    return observed


def exercise_scan(runner, model, netlist, instances_in_order, order):
    stimuli = vectors(ASYMMETRIC_STREAM, 1)
    expected = reference(order, stimuli)
    actual = simulate(runner, model, netlist, 'shift-capture', stimuli)
    if actual != expected:
        raise ValueError(f'Shift/capture differed: {actual} != {expected}')

    source = netlist.read_text()
    loaded = len(ASYMMETRIC_STREAM)-1
    # The first and third positions hold equal bits after loading this stream.
    # Their earlier parallel states differ even though the loaded and captured
    # register values can pass a check that observes only those two cycles.
    wrong = [2, 1, 0, 3]
    modified = source
    previous = 'scan_in'
    for index in wrong:
        modified = rewire(modified, instances_in_order[index], 'SI', previous)
        previous = f'state[{order[index]}]'
    control = runner.out/'swapped-links.v'
    control.write_text(modified)
    swapped = simulate(runner, model, control, 'swapped-links', stimuli)
    if swapped != reference([order[index] for index in wrong], stimuli):
        raise ValueError('Swapped chain differed from its reference trace')
    if swapped[loaded:loaded+2] != actual[loaded:loaded+2]:
        raise ValueError('Swap control changed loaded or captured state')
    differing = [i for i in range(WIDTH-1, loaded) if swapped[i][1] != actual[i][1]]
    if not differing:
        raise ValueError('Swapped chain escaped the parallel shift check')

    faults = []
    by_bit = dict(zip(order, instances_in_order, strict=True))
    for (pin, bit), stuck in product((('D', 0), ('D', 2), ('SI', order[2])), (0, 1)):
        fault = pin, bit, stuck
        stream, step = witness(order, fault)
        pattern = vectors(stream, step)
        label = f'{pin}-{bit}-stuck-at-{stuck}'
        bad = runner.out/(label+'.v')
        bad.write_text(rewire(source, by_bit[bit], pin, f"1'b{stuck}"))
        clean_trace = simulate(runner, model, netlist, label+'-clean', pattern)
        faulty_trace = simulate(runner, model, bad, label+'-fault', pattern)
        clean_expected = reference(order, pattern)
        faulty_expected = reference(order, pattern, fault)
        observed = verify_fault_observation(label, clean_trace, faulty_trace, clean_expected, faulty_expected)
        faults.append(dict(pin=pin, state_bit=bit, instance=by_bit[bit], stuck_at=stuck,
                           load=stream, capture_step=step, unload_input='0'*WIDTH,
                           expected_clean=unload(clean_expected), actual_clean=observed[0],
                           expected_faulty=unload(faulty_expected), actual_faulty=observed[1],
                           detected=True))
    return dict(shift_capture=dict(stimuli=stimuli, expected=expected, actual=actual,
                                   swapped_links=swapped, differing_shift_cycles=differing),
                faults=faults, detected=sum(row['detected'] for row in faults), declared=len(faults))


def qualify(out, pdk):
    # Shared STA and simulation readers also check native output with assertions.
    if not __debug__:
        raise ValueError('Scan insertion qualification requires Python assertions to be enabled')
    versions = tool_versions()
    library_root = pdk/'libs.ref'/LIBRARY
    source = pdk/LIBERTY_PATH
    out.mkdir(exist_ok=True, parents=True)
    views, published = qualify_views(out/'liberty', source, (library_root/'cdl'/(SCAN+'.cdl')).read_text())
    typical, = [name for name, entry in published['files'].items() if (entry['view'], entry['corner']) == ('max', 'tt')]
    library = out/'liberty'/typical
    run = out/'insertion'
    runner = Runner(run, [RTL, library], jobs=1, timeout=120)
    synthesis = run/'synth.ys'
    synthesis.write_text(scripts.synthesis(TOP, [RTL], library))
    runner.stage('synthesis', [executable('yosys'), '-s', synthesis], [synthesis], ['synth.v', 'synth.json'])
    initial = design(run/'synth.json')
    expected = registers(initial, BASE)
    if len(expected) != WIDTH or registers(initial, SCAN):
        raise ValueError('Unexpected ordinary synthesis mapping')
    count, planned = insert(runner, pdk, library, label='inserted')
    if count != 1:
        raise ValueError('Expected one automatic scan chain')
    verify_replacement(design(run/'inserted-replaced.json'), initial)
    order, bits = chain_order(design(run/'inserted.json'), planned, initial)

    feedback = 'functional-d-feedback'
    instance = order[bits.index(3)]
    (run/(feedback+'.v')).write_text(rewire((run/'inserted.v').read_text(), instance, 'D', 'state[3]'))
    read_netlist(runner, library, feedback)
    feedback_rejected = require_rejection(
        lambda: chain_order(design(run/(feedback+'.json')), planned, initial), 'Functional D connection differs')

    missing = out/'without-test-cell.lib'
    missing.write_text(scan_liberty.strip_test_cell(library.read_text()))
    chains, no_plan = insert(runner, pdk, missing, label='without-test-cell')
    skipped = design(run/'without-test-cell-replaced.json')
    if chains or no_plan or registers(skipped, SCAN) or registers(skipped, BASE).keys() != expected.keys():
        raise ValueError('Unexpected replacement without the test cell')
    rejected = require_rejection(lambda: chain_order(design(run/'without-test-cell.json'), no_plan, initial),
                                 'Automatic scan replacement count')
    simulation = exercise_scan(runner, library_root/VERILOG_VIEW, run/'inserted.v', order, bits)
    write_json(out/'dft.json', dict(tools=versions, replacements=len(order), chains=count, plan=planned,
                                   emitted_order=order, state_bit_order=bits, simulation=simulation,
                                   functional_d_feedback=dict(instance=instance, state_bit=3, rejection=feedback_rejected),
                                   no_test_cell=dict(replacements=0, chains=chains, rejection=rejected)))
    summary = check_timing(out/'sta', views, published['cell_set']['cells'])
    write_json(out/'result.json', dict(views=len(published['files']), timing=summary, replacements=len(order),
                                     chains=count, detected=simulation['detected'], declared=simulation['declared']))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--pdk', type=Path, default=ROOT/'build/pdk')
    args = parser.parse_args()
    out, pdk = args.out.resolve(), args.pdk.resolve()
    if ROOT/'build' not in out.parents or pdk in out.parents or out == pdk or (out.exists() and any(out.iterdir())):
        parser.error('Use an empty directory under build/ outside the installed kit')
    qualify(out, pdk)
