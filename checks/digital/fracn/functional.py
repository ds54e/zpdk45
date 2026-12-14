# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exercise the serial frame, divider, gate and MASH with pinned Yosys."""
from itertools import groupby
from math import gcd
from pathlib import Path

from checks.digital.simulation import (
    compare_mapped, equivalence, mapped_fault_mismatch, mapped_faults, rising_samples)
from generators.digital.flow.run import Runner
from generators.klayout.manifest import executable


WORD_BITS = 19
SCALE = 1 << WORD_BITS
INTEGER, FRACTION, MODE, GATE, STATUS = range(5)
MASH_MODULUS = 11
LOW_BIT_WORDS = (0x5a5a5, 0x2b66f)
WIDE_MODULUS = 4097


class Mash:
    def __init__(self):
        self.residue = [0, 0, 0]
        self.last2 = self.last3 = self.older3 = 0

    def state(self):
        return (*self.residue, self.last2, self.last3, self.older3)

    def step(self, fraction, order):
        carries = []
        for index in range(3):
            carry, fraction = divmod(self.residue[index] + fraction, SCALE)
            self.residue[index] = fraction
            carries.append(carry)
        c1, c2, c3 = carries
        second = c1 + c2 - self.last2
        third = second + c3 - 2 * self.last3 + self.older3
        self.last2, self.last3, self.older3 = c2, c3, self.last3
        return (0, c1, second, third)[order]


def check_mash_identity(words):
    # Each section has Δresidue = input - SCALE * carry. The carry sum
    # applies successive differences, leaving the last residue's third difference.
    for word in sorted(words):
        mash = Mash()
        previous = older = oldest = 0
        for tick in range(256):
            step = mash.step(word, 3)
            residue = mash.residue[2]
            third_difference = residue - 3 * previous + 3 * older - oldest
            assert step * SCALE == word - third_difference, (
                f'MASH residue identity fails for fractional word {word} at tick {tick}')
            previous, older, oldest = residue, previous, older


class Stimulus:
    def __init__(self):
        self.pins = []
        self.writes = {}
        self.reads = {}
        self.sequences = []
        self.wait(8, reset=0)
        self.wait(8)

    def wait(self, clocks, *, reset=1):
        self.pins.extend([8 * reset + 1] * clocks)

    def frame(self, address, value=None):
        read = value is None
        command = 128 * read + address
        payload = (command << WORD_BITS) | (0 if read else value)
        self.pins.extend([8] * 8)  # Select the device before changing SCLK.
        edges = []
        for index in reversed(range(8 + WORD_BITS)):
            pin = 8 + 2 * ((payload >> index) & 1)
            self.pins.extend([pin] * 4)
            edges.append(len(self.pins))
            self.pins.extend([pin + 4] * 4)
        self.wait(8)
        # The serial edge is acted on two clk edges after the pin transition.
        if read:
            self.reads[edges[7] + 2] = address, [edge + 1 for edge in edges[8:]]
        else:
            self.writes[edges[-1] + 2] = address, value
        return edges[-1] + 2

    def mash_run(self, order, word):
        self.frame(MODE, 0)
        self.frame(FRACTION, word)
        self.frame(FRACTION)
        changed = self.frame(MODE, 2 * order + 1)
        self.wait(900)
        self.sequences.append((changed, len(self.pins), order, word))


def stimulus():
    wave = Stimulus()
    for register in (INTEGER, FRACTION, MODE, GATE, STATUS, 5):
        wave.frame(register)
    wave.frame(INTEGER, MASH_MODULUS)
    wave.frame(INTEGER, 3)  # Out of range, so the accepted value stays 11.
    wave.frame(INTEGER)
    wave.frame(GATE, 59)
    wave.frame(GATE, 0)
    wave.frame(GATE)
    for order, word in ((1, SCALE // 4), (2, SCALE // 2), (3, SCALE // 4), (3, SCALE // 2), (3, 7 * SCALE // 8)):
        wave.mash_run(order, word)
        wave.frame(MODE)
        wave.frame(STATUS)
    wave.frame(STATUS, SCALE - 1)  # The measuring logic owns the status word.
    wave.frame(STATUS)
    wave.wait(8, reset=0)
    wave.wait(96)
    wave.frame(INTEGER)
    wave.frame(GATE)
    return wave


def low_bits_stimulus(words):
    wave = Stimulus()
    wave.frame(INTEGER, MASH_MODULUS)
    for word in words:
        wave.mash_run(3, word)
    return wave


def boundary_stimulus():
    # Keep the long interval in a separate simulation with few serial transitions.
    wave = Stimulus()
    wave.frame(FRACTION, SCALE // 2)
    wave.frame(MODE, 3)  # Enable the first-order modulator.
    wave.frame(INTEGER, WIDE_MODULUS)
    wave.frame(INTEGER)
    wave.wait(4 * (WIDE_MODULUS + 1))  # Exercise both wide divider loads twice.
    wave.frame(INTEGER, SCALE - 5)
    wave.frame(INTEGER)
    wave.frame(INTEGER, SCALE - 4)  # The first refused value leaves the maximum in place.
    wave.frame(INTEGER)
    return wave


def mapped_stimulus():
    wave = Stimulus()
    wave.frame(FRACTION, SCALE // 4)
    wave.frame(MODE, 7)  # Enable the third-order modulator.
    wave.frame(MODE)
    wave.wait(96)
    return wave


def bench(pins_file, cycles, runs):
    cycle_bits = (cycles - 1).bit_length()
    index_bits = (runs - 1).bit_length()
    return f'''module bench(
    input wire clk,
    output reg [31:0] cycle = 0,
    output wire serial_out, tick,
    output wire [{WORD_BITS-1}:0] modulus_used
);
    reg [{index_bits-1}:0] run_index = 0;
    reg [{cycle_bits+3}:0] pins [0:{runs-1}];
    initial $readmemh("{pins_file}", pins);
    wire [{cycle_bits-1}:0] last_cycle;
    wire rst_n, serial_clk, serial_in, serial_cs_n;
    assign {{last_cycle, rst_n, serial_clk, serial_in, serial_cs_n}} = pins[run_index];
    always @(negedge clk) begin
        cycle <= cycle + 1;
        if (cycle == last_cycle)
            run_index <= run_index + 1'b1;
    end
    fracn dut(clk, rst_n, serial_clk, serial_in, serial_cs_n, serial_out, tick, modulus_used);
endmodule
'''


def samples(path, cycles):
    """Read the public testbench pins at each positive system clock edge."""
    observations = rising_samples(path, 'clk', ('cycle', 'serial_out', 'tick', 'modulus_used'))
    trace = {}
    for expected, (index, *outputs) in zip(range(cycles), observations):
        cycle = int(index, 2)
        assert cycle == expected, f'Expected simulation cycle {expected}, got {cycle}'
        trace[cycle] = tuple(int(bits, 2) if set(bits) <= {'0', '1'} else None for bits in outputs)
    assert len(observations) == cycles, f'Expected {cycles} simulation cycles, got {len(observations)}'
    return trace


def mash_period(fraction, order):
    mash = Mash()
    visited = {}
    output = []
    while mash.state() not in visited:
        visited[mash.state()] = len(output)
        output.append(mash.step(fraction, order))
    prefix = visited[mash.state()]
    period = output[prefix:]
    assert sum(period) * SCALE == fraction * len(period), 'Incorrect MASH period mean'
    return prefix, period


def compare(wave, trace):
    assert trace.keys() == set(range(len(wave.pins))), 'Simulation cycle inventory differs from stimulus'
    reads = {}
    ticks = {}
    for cycle in range(2, len(wave.pins)):
        serial, tick, modulus = trace[cycle]
        frame = wave.reads.get(cycle)
        if frame:
            address, edges = frame
            word = registers.get(address, 0)
            reads[cycle] = word
            bits = [trace[edge][0] for edge in edges]
            assert bits == [word >> index & 1 for index in reversed(range(WORD_BITS))], (
                f'Serial register {address} differs at cycle {cycle}')
        if not (wave.pins[cycle - 2] & 8):
            registers = {INTEGER: 8, FRACTION: 0, MODE: 0, GATE: 64, STATUS: 0}
            mash = Mash()
            pending, used, elapsed, remaining, count = 8, 8, 0, 64, 0
            fired = False
        else:
            change = wave.writes.get(cycle)
            restart = change and change[0] in (FRACTION, MODE)
            enabled = registers[MODE] & 1 and not restart
            if not enabled:
                mash = Mash()
            elapsed += 1
            fired = elapsed == pending
            if fired:
                used = pending
                step = mash.step(registers[FRACTION], registers[MODE] >> 1) if enabled else 0
                pending = registers[INTEGER] + step
                elapsed = 0
                ticks[cycle] = modulus
            count += fired
            remaining -= 1
            if remaining == 0:
                registers[STATUS] = count
                remaining, count = registers[GATE], 0
            if change:
                address, word = change
                if (address in (MODE, FRACTION) or address == INTEGER and 4 <= word <= SCALE - 5
                        or address == GATE and word):
                    registers[address] = word & 7 if address == MODE else word
        assert (tick, modulus) == (int(fired), used), (
            f'Divider differs at cycle {cycle}: expected {(int(fired), used)}, got {(tick, modulus)}')

    sequences = []
    for start, stop, order, word in wave.sequences:
        # The first tick completes the division already in progress at the write.
        observed = [value - MASH_MODULUS for cycle, value in ticks.items() if start < cycle < stop][1:]
        assert observed, 'Missing completed MASH divisions'
        evidence = dict(order=order, fraction_word=word, checked_ticks=len(observed),
                        min_step=min(observed), max_step=max(observed))
        # The first residue alone repeats no sooner than this. Over a short
        # window starting from reset, the third difference telescopes to
        # one second difference of residues. Its magnitude is below 2 * SCALE.
        residue_period = SCALE // gcd(word, SCALE)
        if residue_period > len(observed):
            total = sum(observed)
            assert order == 3 and abs(total * SCALE - word * len(observed)) < 2 * SCALE, (
                f'Incorrect finite-window MASH mean for fractional word {word}')
            sequences.append(dict(evidence, observed_sum=total, minimum_period_ticks=residue_period,
                                  observed_mean=total / len(observed), expected_mean=word / SCALE,
                                  mean_error_bound=2 / len(observed)))
            continue
        prefix, period = mash_period(word, order)
        actual = observed[prefix:]
        assert len(actual) >= 2 * len(period) and all(
            step == period[index % len(period)] for index, step in enumerate(actual)
        ), f'Wrong repeating modulus sequence for order {order}, fractional word {word}'
        sequences.append(dict(evidence, transient_ticks=prefix, period_ticks=len(period), period_sum=sum(period)))
    return dict(cycles=len(wave.pins), serial_reads=len(reads), divider_ticks=len(ticks),
                wide_modulus_ticks=sum(value == WIDE_MODULUS for value in ticks.values()), mash_sequences=sequences)


def verify(work, source, netlist, liberty, models, jobs):
    wave = stimulus()
    low_bits = low_bits_stimulus(LOW_BIT_WORDS)
    identity_words = {word for _, _, order, word in wave.sequences if order == 3} | set(LOW_BIT_WORDS)
    check_mash_identity(identity_words)
    folder = work/'functional'
    folder.mkdir()
    runner = Runner(folder, [source, netlist, liberty, models, Path(__file__)], jobs)

    def simulate(name, verilog, wave, library=None):
        cycles = len(wave.pins)
        pins = folder/(name+'.hex')
        # Each entry packs the last cycle of a run and its four pin values.
        entries = []
        end = 0
        for value, clocks in groupby(wave.pins):
            end += sum(1 for _ in clocks)
            entries.append(f'{(end - 1) << 4 | value:x}\n')
        pins.write_text(''.join(entries))
        testbench = folder/(name+'-bench.v')
        testbench.write_text(bench(pins.name, cycles, len(entries)))
        script = folder/(name+'.ys')
        read_models = f'read_verilog "{library}"\n' if library else ''
        script.write_text(f'''{read_models}read_verilog "{verilog}"
read_verilog {testbench.name}
hierarchy -check -top bench
proc
memory_collect
memory_map bench
opt -fast bench
sim -q -clock clk -n {cycles} -vcd {name}.vcd bench
''')
        vcd = folder/(name+'.vcd')
        try:
            runner.stage(name, [executable('yosys'), '-s', str(script)],
                         [script, testbench, pins, verilog] + ([library] if library else []), [vcd.name])
            return samples(vcd, cycles)
        finally:
            # Raw waveforms are large. The stage receipt keeps their digest.
            vcd.unlink(missing_ok=True)

    gate = f'read_liberty -ignore_miss_func "{liberty}"\nread_verilog "{netlist}"'
    trace = simulate('rtl', source, wave)
    result = compare(wave, trace)
    short = mapped_stimulus()

    def samples_after_reset(trace):
        # The synchronous reset takes two cycles to reach the controller.
        return [trace[cycle] for cycle in range(2, len(short.pins))]

    reference = samples_after_reset(simulate('mapped-reference', source, short))
    observed = samples_after_reset(simulate('mapped-verilog', netlist, short, models))
    compare_mapped(reference, observed)
    faults = mapped_faults(folder, models, netlist, 'XNOR2_X1', '(~A & ~B)', 'DFF_X1')
    mapped_controls = {}
    for fault in faults:
        altered = samples_after_reset(simulate('mapped-'+fault.stem, netlist, short, fault))
        key = 'mapped_'+fault.stem.replace('-', '_')+'_detected'
        mapped_controls[key] = mapped_fault_mismatch(reference, altered, fault.stem)
    result['mapped_verilog_cycles'] = len(observed)
    result['mapped_verilog_controls'] = mapped_controls
    fractions = compare(low_bits, simulate('low-bits', source, low_bits))
    boundary = boundary_stimulus()
    wide_trace = simulate('wide-divider', source, boundary)
    wide = compare(boundary, wide_trace)
    assert any(tick and modulus == WIDE_MODULUS + 1 for _, tick, modulus in wide_trace.values()), (
        'Missing completed division with the wide modulus incremented by the modulator')
    assert wide['wide_modulus_ticks'] >= 2, f'Missing completed divisions by {WIDE_MODULUS}'
    for count in ('cycles', 'serial_reads', 'divider_ticks', 'wide_modulus_ticks'):
        result[count] += fractions[count] + wide[count]
    result['mash_sequences'].extend(fractions['mash_sequences'])
    result['mash_identity_words'] = sorted(identity_words)
    capture, (address, edges) = next(iter(wave.reads.items()))
    serial, tick, modulus = trace[edges[0]]
    trace[edges[0]] = 1 - serial, tick, modulus
    try:
        compare(wave, trace)
    except AssertionError as error:
        assert str(error) == f'Serial register {address} differs at cycle {capture}'
    else:
        raise AssertionError('Flipped serial read bit escaped the reference check')
    result['serial_read_bit_flip_detected'] = True

    original = source.read_text()

    def source_fault(name, find, replacement, wave, run_name, key, uninjectable, escaped):
        """Simulate one edited RTL source. The reference model must reject its divider."""
        fault_source = folder/name
        assert original.count(find) == 1, uninjectable
        fault_source.write_text(original.replace(find, replacement))
        control_trace = simulate(run_name, fault_source, wave)
        try:
            compare(wave, control_trace)
        except AssertionError as error:
            assert str(error).startswith('Divider differs at cycle '), str(error)
            result[key] = str(error)
        else:
            raise AssertionError(escaped)

    source_fault('ignore-low-fraction-bits.v', "{1'b0, fraction_word}", "{1'b0, fraction_word[18:3], 3'b0}",
                 low_bits_stimulus(LOW_BIT_WORDS[:1]), 'low-bits-control', 'low_fraction_bits_fault',
                 'Cannot inject the fraction-bit fault', 'Ignoring the low fraction bits escaped the reference check')
    # Leave the unmodulated load intact so only the enabled wide test can
    # expose this fault.
    source_fault('truncate-modulated-divider.v', 'divider_left <= adjusted;', "divider_left <= {7'b0, adjusted[11:0]};",
                 boundary, 'wide-divider-control', 'wide_divider_truncation_fault',
                 'Cannot inject the modulated divider fault',
                 'Truncating the modulated divider load escaped the reference check')

    script = folder/'equivalence.ys'
    script.write_text(equivalence('fracn', source, gate))
    runner.stage('equivalence', [executable('yosys'), '-s', str(script)], [script])
    result['mapped_verification'] = 'Yosys equivalence'
    return result
