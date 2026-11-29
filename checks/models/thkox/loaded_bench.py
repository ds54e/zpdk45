# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Meter the loaded circuit and the reverse-bias transfer coupons in ngspice."""
from dataclasses import dataclass
from decimal import Decimal

from checks.models.thkox import bench, criteria

CORE_V = 1.0
ARM_V = 0.850
ARM_OHM = 500
TERMINATION_OHM = 100
REFERENCE_A = 34.375e-6
MIRROR_UNITS = 128
STEERING_UNITS = 64
REVERSE_STEP_V = Decimal('0.05')


def sign(contract):
    return 1 if contract['polarity'] == 'nmos' else -1


def body_rail(contract):
    return {'ground': '0', 'VDDIO': 'raw'}[contract['layout']['source_and_body_net']]


def loaded_geometry(contract):
    parameters = contract['parameters']
    return parameters['W']['max'], min(parameters['L']['values'])


@dataclass(frozen=True)
class Bank:
    name: str
    contract: dict
    nets: tuple
    width: float
    length: int
    count: int

    @property
    def pins(self):
        return {pin: f'{self.name}_{pin}' for pin in bench.TERMINALS}

    @property
    def meters(self):
        return {pin: f'v{self.name}_{pin}' for pin in bench.TERMINALS}


class Circuit:
    def __init__(self, paths, settings):
        self.lines = ['Installed thick-oxide loaded DC bench',
                      *(f'.lib "{path}" tt' for path in paths),
                      f".temp {settings['temperature_C']}", 'Btemp celsius 0 v=temper']
        self.branches = {}
        self.nodes = dict.fromkeys(('0', 'celsius'))
        self.banks = {}
        self.source('vraw', 'raw', '0', settings['supply_V'])

    def meter(self, name, start, end):
        self.branches[name] = (start, end)
        self.nodes[start] = None
        if end is not None:
            self.nodes[end] = None

    def source(self, name, start, end, value):
        self.lines.append(f'{name} {start} {end} {value}')
        self.meter(name, start, end)

    def element(self, name, start, end, value, *, connected=True):
        """Meter the element with a series short from its start terminal."""
        middle = name + '_sense'
        self.lines.append(f'v{name} {start} {middle} 0')
        if connected:
            self.lines.append(f'{name} {middle} {end} {value}')
        self.meter('v' + name, start, end)

    def device(self, name, contract, nets, count=1, *, width=None, length=None):
        default_width, default_length = loaded_geometry(contract)
        width = default_width if width is None else width
        length = default_length if length is None else length
        group = Bank(name, contract, nets, width, length, count)
        for net, pin, meter in zip(nets, group.pins.values(), group.meters.values(), strict=True):
            self.lines.append(f'{meter} {net} {pin} 0')
            self.meter(meter, net, None)
        pins = ' '.join(group.pins.values())
        self.lines.extend(f"x{name}{i} {pins} {contract['spice_wrapper']} w={width}n l={length}n nf=1 m=1"
                          for i in range(count))
        self.banks[name] = group

    def vectors(self):
        nodes = dict.fromkeys(self.nodes)
        for group in self.banks.values():
            nodes.update(dict.fromkeys(group.pins.values()))
        nodes.pop('0')
        return [*(f'v({node})' for node in nodes), *(f'i({name})' for name in self.branches)]

    def deck(self, analyses):
        vectors = ' '.join(self.vectors())
        lines = [*self.lines, '.control', 'set wr_singlescale', 'set wr_vecnames', 'set numdgt=17']
        for label, commands, _ in analyses:
            lines.extend([*commands, f'wrdata {label}.dat {vectors}'])
        return '\n'.join([*lines, 'quit', '.endc', '.end', ''])

    def read(self, directory, analyses, code, log):
        vectors = self.vectors()
        # Check simulator diagnostics separately from the observation inventory.
        convergence = bench.convergence(code, log, [], required=[])
        if convergence['verdict'] != 'PASS':
            yield None, None, convergence
            return
        connections = [
            (group.name, terminal.upper(), f'v({pin})', f'v({net})')
            for group in self.banks.values()
            for (terminal, pin), net in zip(group.pins.items(), group.nets, strict=True)
        ]
        for label, _, count in analyses:
            try:
                values = list(bench.data(directory, label, vectors, count))
                points = [{'v(0)': 0.0, **dict(zip(vectors, row, strict=True))} for row in values]
                for index, point in enumerate(points):
                    for bank, terminal, pin, net in connections:
                        pin_v, net_v = point[pin], point[net]
                        # Use the loaded audit's twelve-decimal-place voltage differences.
                        if round(pin_v - net_v, 12) != 0:
                            raise ValueError(f'{label}[{index}]: {bank}.{terminal} meter voltage mismatch: '
                                             f'private {pin}={pin_v} V, external {net}={net_v} V')
            except ValueError as exc:
                yield label, None, str(exc)
                continue
            yield label, points, None


@dataclass(frozen=True)
class BoardPath:
    loop_ohm: float = 0.140071
    impedance_ohm: float = 100.3
    gain: float = 0.9975495

    def goal(self):
        diff = 0.400
        current = diff / TERMINATION_OHM
        a = (diff + self.impedance_ohm * current) / 2
        b = (diff - self.impedance_ohm * current) / 2
        land = a / self.gain + self.gain * b
        land_current = (a / self.gain - self.gain * b) / self.impedance_ohm
        pad = land + self.loop_ohm * land_current
        diagonal = land_current + pad / (2 * ARM_OHM)
        return dict(differential_V=diff, termination_mean_V=ARM_V, I_100_A=current,
                    differential_land_V=land, differential_pad_V=pad,
                    arm_A=pad / (2 * ARM_OHM), diagonal_A=diagonal,
                    mirror_unit_A=diagonal / MIRROR_UNITS, steering_unit_A=diagonal / STEERING_UNITS,
                    raw_supply_A=diagonal + 2 * REFERENCE_A)

    def install(self, circuit):
        # For the differential line ABCD matrix, A=D=(1/g+g)/2 and
        # C=(1/g-g)/(2Z). A symmetric resistive T has shunt 1/C and
        # series (A-1)/C at each end. Split series resistances across
        # the two wires to preserve common mode. Add the DC loop loss at the pads.
        c = (1 / self.gain - self.gain) / (2 * self.impedance_ohm)
        series = self.impedance_ohm * (1 - self.gain) / (1 + self.gain)
        for side in ('plus', 'minus'):
            circuit.element('rloop_' + side, 'pad_' + side, 'land_' + side, self.loop_ohm / 2)
            circuit.element('rline_in_' + side, 'land_' + side, 'line_' + side, series / 2)
            circuit.element('rline_out_' + side, 'line_' + side, 'clk_' + side, series / 2)
        circuit.element('rline_shunt', 'line_plus', 'line_minus', 1 / c)


def output_circuit(paths, contracts, drive, *, termination=True):
    n, p = (contracts[k] for k in 'np')
    lo, hi = map(body_rail, (n, p))
    circuit = Circuit(paths, n['bench'])
    circuit.source('vcore', 'core', lo, CORE_V)
    circuit.source('einput', 'drive', lo, f'core {lo} {drive}')
    circuit.source('ecomplement', 'complement', lo, 'core drive 1')
    circuit.source('varm', 'arm', lo, ARM_V)
    # The low-side reference draws from raw, the high-side reference returns
    # to ground. Core controls each ideal reference without supplying its current.
    circuit.element('gref_n', hi, 'ref_n', f'core {lo} {REFERENCE_A / CORE_V}')
    circuit.element('gref_p', 'ref_p', lo, f'core {lo} {REFERENCE_A / CORE_V}')
    circuit.device('ref_n', n, ('ref_n', 'ref_n', lo, lo))
    circuit.device('ref_p', p, ('ref_p', 'ref_p', hi, hi))
    circuit.device('mirror_n', n, ('sink', 'ref_n', lo, lo), MIRROR_UNITS)
    circuit.device('mirror_p', p, ('feed', 'ref_p', hi, hi), MIRROR_UNITS)
    for side, other, gate in [('plus', 'minus', 'drive'), ('minus', 'plus', 'complement')]:
        latch, buffer, pad = (f'{node}_{side}' for node in ('latch', 'buffer', 'pad'))
        opposite = 'latch_' + other
        circuit.device('latch_n_' + side, n, (latch, gate, lo, lo), 8)
        circuit.device('latch_p_' + side, p, (latch, opposite, hi, hi))
        circuit.device('buffer_n_' + side, n, (buffer, latch, lo, lo), 2)
        circuit.device('buffer_p_' + side, p, (buffer, latch, hi, hi), 2)
        circuit.device('steer_n_' + side, n, (pad, buffer, 'sink', lo), STEERING_UNITS)
        circuit.device('steer_p_' + side, p, (pad, buffer, 'feed', hi), STEERING_UNITS)
        circuit.element('rarm_' + side, pad, 'arm', ARM_OHM)
    BoardPath().install(circuit)
    circuit.element('r100', 'clk_plus', 'clk_minus', TERMINATION_OHM, connected=termination)
    return circuit


def reverse_axis(bounds):
    lo, hi = map(criteria.number, bounds['VSB_V'])
    endpoint = hi if hi > 0 else lo
    steps = abs(endpoint) / REVERSE_STEP_V
    if steps != int(steps):
        raise ValueError('reverse-bias endpoint is off the sweep grid')
    step = REVERSE_STEP_V.copy_sign(endpoint)
    return [i * step for i in range(int(steps) + 1)]


def bias_circuit(paths, contract, vsb, vds, vgs, *, width=None, length=None):
    rail = body_rail(contract)
    circuit = Circuit(paths, contract['bench'])
    circuit.device('dut', contract, ('drain', 'gate', 'source', rail), width=width, length=length)
    circuit.source('vsource', 'source', rail, vsb)
    circuit.source('vdrain', 'drain', 'source', vds)
    circuit.source('vgate', 'gate', 'source', vgs)
    return circuit


def transfer_circuit(paths, contract, width, length, direction, bounds, reverse):
    circuit = bias_circuit(paths, contract, 0, direction['VDS_V'], 0, width=width, length=length)
    increment = criteria.number(direction['gate_step_magnitude_V'])
    rail_span = max(map(abs, map(criteria.number, bounds['VGB_V'])))
    analyses = []
    for i, vsb in enumerate(reverse):
        steps = int((rail_span - abs(vsb)) / increment)
        gate_end = sign(contract) * steps * increment
        commands = [f'alter vsource {vsb:f}', f'dc vgate 0 {gate_end:f} {increment.copy_sign(gate_end):f}']
        analyses.append((f'vsb_{i:02}', commands, steps + 1))
    return circuit, analyses
