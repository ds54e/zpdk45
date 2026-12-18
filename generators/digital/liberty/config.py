"""Project grids and cell contracts derived from the standard-cell topology."""
from dataclasses import dataclass
from functools import lru_cache
from itertools import product
from pathlib import Path
import re

from generators.digital.stdcells.candidate_topology import scan_selection
from generators.digital.stdcells.generate import topology, build
from generators.pcells.tapvia import Inputs

ROOT = Path(__file__).resolve().parents[3]
CORNERS = {'tt': (1.0, 27, 'tt_1p00V_27C'),
           'ss': (.9, 125, 'ss_0p90V_125C'),
           'ff': (1.1, -40, 'ff_1p10V_m40C')}

@dataclass(frozen=True)
class Grid:
    slews_ps: tuple
    loads_ff: tuple


GRIDS = {
    'shipped': Grid((10, 40, 160), (1, 4, 16)),
    'pilot': Grid((2, 5, 10, 20, 40, 80, 160), (.25, .5, 1, 2, 4, 8, 16)),
}
SHIPPED_GRID = GRIDS['shipped']
# The limits document describes the shipped electrical limits.
GRID_SLEWS_PS, GRID_LOADS_FF = SHIPPED_GRID.slews_ps, SHIPPED_GRID.loads_ff
PILOT_CELLS = ('INV_X1', 'NOR4_X1', 'DFF_X1', 'DFFR_X1')
# Release inventories are independent of when a cell starts being installed.
ALL_NAMES = (
    'INV_X1', 'NAND2_X1', 'DFF_X1', 'TAPCELL_X1', 'NOR2_X1', 'AOI21_X1',
    'OAI21_X1', 'TIEHI', 'TIELO', 'FILL_X1', 'FILL_X2', 'FILL_X4', 'BUF_X1',
    'AND2_X1', 'OR2_X1', 'XOR2_X1', 'MUX2_X1', 'NAND3_X1', 'NOR3_X1',
    'AOI22_X1', 'OAI22_X1', 'INV_X2', 'INV_X4', 'BUF_X2', 'BUF_X4', 'NAND2_X2',
    'NOR2_X2', 'DFFR_X1', 'DLH_X1', 'CLKBUF_X1', 'CLKBUF_X2', 'NAND4_X1',
    'NOR4_X1', 'AND3_X1', 'OR3_X1', 'XNOR2_X1', 'AOI211_X1', 'OAI211_X1',
)
FINAL_CELLS = ALL_NAMES + (
    'NAND2B_X1', 'NOR2B_X1', 'AOI31_X1', 'OAI31_X1', 'OAI221_X1', 'AOI221_X1',
    'NOR4_X2', 'DFFR_X2', 'DFF_X2', 'DFF_X4', 'INV_X8', 'BUF_X8', 'NAND2_X4',
    'NOR2_X4', 'SDFF_X1',
)
CONSTRAINT_TIMINGS = ('setup_rising', 'hold_rising', 'setup_falling',
                      'hold_falling', 'recovery_rising', 'removal_rising')


def corner_key(corner):
    return next((k for k, v in CORNERS.items() if v[2] == corner), corner)


def corner_conditions(corner):
    try:
        return CORNERS[corner_key(corner)]
    except KeyError:
        raise ValueError('Unknown characterization corner') from None


def corner_cdl(text, corner):
    """All corners, including typical, use the checked device interface."""
    corner_conditions(corner)
    for line in text.splitlines():
        if not re.match(r'(?i)^\s*m\S+\s', line):
            continue
        terms = re.findall(r'(?i)\b(as|ad|ps|pd)\s*=\s*(\S+)', line)
        if len(terms) != 4 or {k.lower() for k, _ in terms} != {'as', 'ad', 'ps', 'pd'}:
            raise ValueError('Missing or duplicate cell diffusion geometry')
    bound = re.sub(r'(?m)^M(\S+)( .*?\s)([np]fet_core)(\s)', r'X\1\2\3_x\4', text)
    if re.search(r'(?mi)^\s*m\S+\s', bound):
        raise ValueError('Unbound transistor in cell netlist')
    return bound


def switch_value(rows, inputs, output):
    """Resolve rail-driven switch networks, rejecting floating/shorted outputs.

    A diode-connected tie bias tends to its source rail. This digital limit
    only derives logic; the analog bench measures its actual output voltage.
    """
    fixed = dict(inputs, VDD=1, VSS=0)
    for _, polarity, drain, gate, source in rows:
        if drain == gate and source == ('VSS' if polarity == 'n' else 'VDD'):
            fixed[gate] = fixed[source]
    values = dict(fixed)
    for _ in range(len(rows) + 2):
        edges = [(d, s) for _, p, d, g, s in rows if values.get(g) == int(p == 'n')]
        new = dict(fixed)
        for node in {n for row in rows for n in row[2:]}:
            reached = {node}
            while True:
                more = {b for a, b in edges + [(s, d) for d, s in edges] if a in reached}
                if more <= reached:
                    break
                reached |= more
            drives = {fixed[n] for n in reached if n in fixed}
            if len(drives) > 1:
                raise ValueError('Shorted logic topology')
            if drives:
                new[node] = drives.pop()
        if new == values:
            if output not in new:
                raise ValueError('Floating or sequential logic topology')
            return new[output]
        values = new
    raise ValueError('Logic topology did not settle')


@lru_cache(None)
def truth_table(name):
    ports, rows = topology(name)
    if 'Y' not in ports:
        raise ValueError('Not a combinational cell')
    return _truth_table(rows, ports[:-3], 'Y')


def _truth_table(rows, pins, output):
    return tuple((bits, switch_value(rows, dict(zip(pins, bits)), output))
                 for bits in product((0, 1), repeat=len(pins)))


def logic_value(name, inputs):
    pins = topology(name)[0][:-3]
    if set(inputs) != set(pins) or any(type(v) is not int or v not in (0, 1) for v in inputs.values()):
        raise ValueError('Invalid binary input vector')
    return dict(truth_table(name))[tuple(inputs[p] for p in pins)]


def function(name):
    return _function(topology(name)[0][:-3], truth_table(name))


def _function(pins, table):
    if all(v == table[0][1] for _, v in table):
        return str(table[0][1])
    # Canonical sum of products, with no second manually maintained truth table.
    return ' | '.join('(' + ' & '.join(('' if bit else '!') + pin
                        for pin, bit in zip(pins, bits)) + ')'
                      for bits, value in table if value)


@lru_cache(None)
def _contract(name):
    """Keep scalar output contracts and identify each arc target for multi-output cells."""
    scale = float(Inputs(ROOT).dbu_nm) / 1000
    scan = scan_selection(name)
    if name in ('FA_X1', 'SDFFR_X1'):
        from generators.digital.stdcells import euler_v2

        source = euler_v2.source_cell(name)
        ports, outputs = source.ports, source.outputs
        rows = [(fet.identity, fet.polarity, fet.right, fet.gate, fet.left) for fet in source.fets]
        cell = euler_v2.place(name).cell
        if name == 'SDFFR_X1':
            scan = ('DFFR_X1', 'D', 'SI', 'SE')
    else:
        ports, rows = topology(name)
        cell = build(name)
        outputs = tuple(p for p in ports if p in ('Y', 'Q'))
    output = outputs if len(outputs) > 1 else next(iter(outputs), None)
    spec = dict(inputs=[p for p in ports if p not in (*outputs, 'VDD', 'VSS')],
                output=output, supplies=['VDD', 'VSS'],
                area_um2=cell.width * cell.height * scale**2, arcs=[], measurements=[])
    if output is None:
        return spec
    if output != 'Q':
        pins = spec['inputs']
        functions = {}
        for target in outputs:
            table = truth_table(name) if target == 'Y' else _truth_table(rows, pins, target)
            functions[target] = _function(pins, table)
            values = dict(table)
            for index, pin in enumerate(pins):
                sides = pins[:index] + pins[index + 1:]
                for bits in product((0, 1), repeat=len(sides)):
                    before = values[bits[:index] + (0,) + bits[index:]]
                    after = values[bits[:index] + (1,) + bits[index:]]
                    if before == after:
                        continue
                    positive = after > before
                    side = dict(zip(sides, bits))
                    arc = dict(source=pin, side=side,
                        when=' & '.join(('' if bit else '!') + p for p, bit in side.items()),
                        sense='positive_unate' if positive else 'negative_unate', positive=positive)
                    if len(outputs) > 1:
                        arc['target'] = target
                    spec['arcs'].append(arc)
        spec['function'] = functions if len(outputs) > 1 else functions[output]
        return spec
    latch = 'G' in spec['inputs']
    clock = 'G' if latch else 'CLK'
    spec.update(function='IQ', state='IQ = D', clock=('level ' if latch else 'posedge ') + clock,
                sequential='latch' if latch else 'ff')
    def arc(method, source, target, timing, edges=('rise', 'fall'), sense='non_unate', when=''):
        spec['measurements'].append(dict(measurement=method, source=source, target=target,
            timing=timing, edges=list(edges), sense=sense, when=when))
    if scan is not None:
        _, data, alternate, select = scan
        reset = ['RN'] if 'RN' in spec['inputs'] else []
        if spec['inputs'] != [data, alternate, select, clock, *reset]:
            raise ValueError(f'{name}: unexpected scan topology ports')
        spec['scan'] = [data, alternate, select]
        spec['state'] = f'IQ = (!{select} & {data}) | ({select} & {alternate})'
        enabled = ' & RN' if reset else ''
        for condition in ('!'+select, select):
            arc('clock', clock, 'Q', 'rising_edge', when=condition + enabled)
        for axis in ('setup_rising', 'hold_rising'):
            arc('capture', clock, data, axis, when='!'+select + enabled)
            arc('capture', clock, alternate, axis, when=select + enabled)
            arc('capture', clock, select, axis, when=f'!{data} & {alternate}' + enabled)
            arc('capture', clock, select, axis, when=f'{data} & !{alternate}' + enabled)
    else:
        if latch:
            arc('data', 'D', 'Q', 'combinational', sense='positive_unate')
            arc('gate', clock, 'Q', 'rising_edge')
        else:
            arc('clock', clock, 'Q', 'rising_edge')
        for axis in ('setup', 'hold'):
            arc('capture', clock, 'D', axis + ('_falling' if latch else '_rising'))
    if 'RN' in spec['inputs']:
        spec['clear'] = '!RN'
        arc('clear', 'RN', 'Q', 'clear', ('fall',), 'positive_unate')
        for axis in ('recovery', 'removal'):
            arc(axis, clock, 'RN', axis + '_rising', ('rise',))
    return spec


def contracts(names=ALL_NAMES):
    from copy import deepcopy
    if len(names) != len(set(names)) or not set(names) <= set(FINAL_CELLS):
        raise ValueError('Invalid cell selection')
    return {name: deepcopy(_contract(name)) for name in names}


def power_plan(specs):
    plan = []
    for name, spec in specs.items():
        if spec['output'] is None:
            continue  # No modeled device or signal pin in fillers/tap cells.
        for pin in spec['inputs']:
            plan.append(dict(quantity='capacitance', cell=name, source=pin, target=pin,
                timing='capacitance', when='', x=40, y=4, edges=['rise', 'fall']))
        for bits in product((0, 1), repeat=len(spec['inputs'])):
            state = dict(zip(spec['inputs'], bits))
            plan.append(dict(quantity='leakage', cell=name, source='', target='', timing='leakage',
                x=0, y=0, edges=['static'], state=state,
                when=' & '.join(('' if b else '!') + p for p, b in state.items())))
    return plan


def stored_value(spec, state):
    """The input sampled by the initialization clock, or zero under clear."""
    if state.get('RN') == 0:
        return 0
    if 'scan' in spec:
        data, alternate, select = spec['scan']
        return state[alternate if state[select] else data]
    return state['D']


def scan_stimulus(spec, arc):
    """Return the pulsed input and constant pins for a scan timing group."""
    data, alternate, select = spec['scan']
    pin = arc['target']
    fixed = {token.lstrip('!'): int(not token.startswith('!'))
             for token in arc['when'].split(' & ')}
    if arc['measurement'] == 'clock':
        pin = alternate if fixed[select] else data
    if pin != select:
        fixed[alternate if pin == data else data] = 0
    return pin, fixed
