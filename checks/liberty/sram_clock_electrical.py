"""Replay a driven clock at the electrically loaded SRAM public port."""
from hashlib import sha256
import json
import math

from checks.cells.candidates.sram_clock import CENTERS_PS, pulse_metrics
from checks.common import ROOT, command, write_json, single_thread_env
from checks.liberty.oracle import Oracle, checked_netlist, validate_samples
from checks.liberty.sram_clock_load import EDGES, MASTER, clock_model, read_clock_pins
from checks.sram.core.check import extract_loads, physical
from generators.digital.liberty.config import CORNERS
from generators.digital.stdcells.generate import SRAM_CLOCK_PROTOTYPE, build, cdl
from generators.klayout.manifest import executable
from generators.sram.core import loads
from generators.sram.core.layout import Core
from generators.sram.timing.sweep import frozen_networks

SOURCE_SLEW_PS = 20
OVERLOAD_CORNER, OVERLOAD_WIRE_FF = 'ss', 30  # Project negative control.
CLOCK_LIMITS = ('high', 'low', 'period')


def driven_deck(oracle, wire_ff, label):
    source = oracle.wave(0, list(zip(CENTERS_PS, (1, 0, 1), strict=True)), SOURCE_SLEW_PS)
    wire = f'Cwire memclk 0 {wire_ff:.16g}f\n' if wire_ff else ''
    return f'''SRAM public CLK pin with a transistor-level clock source
.lib {oracle.model} {oracle.corner}
.include driver.cdl
.include sram.cdl
.temp {oracle.temperature}
.options tnom=27
Vsupply vdd 0 {oracle.voltage}
Vsource source 0 {source}
Xdriver source memclk vdd 0 {SRAM_CLOCK_PROTOTYPE}
Xsram memclk 0 0 0 0 0 0 dout1 dout0 vdd 0 {MASTER}
{wire}Cout1 dout1 0 4f
Cout0 dout0 0 4f
.control
set wr_singlescale
set numdgt=17
save v(source) v(memclk) i(Vsource) i(Vsupply)
tran 0.1p 2.5n 0 0.1p
wrdata {label}.dat v(source) v(memclk) i(Vsource) i(Vsupply)
quit
.endc
.end
'''


def clock_margins(metrics, pin):
    lower, upper = pin.slew_limits_ps
    margins = {edge: min(metrics['edges'][edge]['transition_ps'] - lower,
                         upper - metrics['edges'][edge]['transition_ps']) for edge in EDGES}
    margins.update({key: metrics[key+'_ps']-getattr(pin, key+'_ps') for key in CLOCK_LIMITS})
    return margins


def clock_failures(row, pin):
    failures = {}
    lower, upper = pin.slew_limits_ps
    for key, margin in clock_margins(row, pin).items():
        if not math.isfinite(margin) or margin < 0:
            if key in EDGES:
                value = row['edges'][key]['transition_ps']
                limit = lower if value < lower else upper
                quantity = f'{key} slew'
            else:
                value, limit = row[key+'_ps'], getattr(pin, key+'_ps')
                quantity = key
            failures[key] = (f"{row['corner']} mem/CLK {quantity} {value:.6g} ps "
                             f"violates {limit:g} ps limit")
    return failures


def driven_sram(work, wire_ff):
    if not math.isfinite(wire_ff) or wire_ff < 0:
        raise ValueError('Wire capacitance must be finite and nonnegative')
    work = work.resolve()
    work.mkdir(parents=True, exist_ok=True)
    (work/'result.json').unlink(missing_ok=True)
    kit = ROOT/'build/pdk'
    macro = kit/'libs.ref/zpdk45_sram'
    limits = read_clock_pins(macro/'liberty')
    record = json.loads((macro/'liberty/record.json').read_bytes())
    core = Core()
    circuit = loads.Circuit(core)
    physical(core, work)
    if (work/'core.gds').read_bytes() != (macro/'gds'/(MASTER+'.gds')).read_bytes():
        raise ValueError('Regenerated and installed SRAM GDS differ')
    request = dict(points=circuit.points, coefficients=loads.cap_coefficients(core),
                   active_layer=[core.tech.layers['active']['gds_layer'], 0],
                   gds=str(work/'core.gds'), pitch=core.array.site.height//4)
    networks = extract_loads(work, 'nominal', request)
    numbered = frozen_networks(networks, record['replay_reference']['numbering'])
    loaded, _ = circuit.loaded(numbered)
    circuit_digest = sha256(loaded.encode()).hexdigest()
    if any(binding['circuit'] != circuit_digest for binding in record['inputs'].values()):
        raise ValueError('Electrical SRAM circuit differs from the released CLK measurement circuit')
    (work/'sram.cdl').write_text(loaded)
    name = SRAM_CLOCK_PROTOTYPE
    driver = cdl(build(name))
    (work/'driver.cdl').write_text(checked_netlist(driver))
    binary = executable('ngspice')

    def measure(corner, wire, label):
        voltage, temperature, _ = CORNERS[corner]
        model = clock_model(corner)
        (work/model).write_bytes((kit/'libs.tech/ngspice'/model).read_bytes())
        oracle = Oracle(work, binary, voltage, temperature, model, corner)
        deck = driven_deck(oracle, wire, label)
        path = work/(label+'.cir')
        path.write_text(deck)
        samples_path = work/(label+'.dat')
        samples_path.unlink(missing_ok=True)
        command([binary, '-n', '-b', path.name], work/(label+'.log'),
                cwd=work, timeout=300, extra_env=single_thread_env({}))
        samples = [tuple(map(float, line.split())) for line in samples_path.read_text().splitlines()]
        validate_samples(samples, stop=2.5e-9)
        try:
            metrics = pulse_metrics(samples, voltage)
        except ValueError as exc:
            raise ValueError(f'{corner} mem/CLK: {exc}') from exc
        return dict(corner=corner, voltage_v=voltage, temperature_c=temperature, **metrics,
                    margin_ps=clock_margins(metrics, limits[corner]),
                    deck_sha256=sha256(deck.encode()).hexdigest(),
                    model_sha256=sha256((work/model).read_bytes()).hexdigest())

    results = [measure(corner, wire_ff, f'{corner}-driven-sram') for corner in CORNERS]
    failures = [failure for row in results for failure in clock_failures(row, limits[row['corner']]).values()]
    if failures:
        raise ValueError('\n'.join(failures))
    pin = limits[OVERLOAD_CORNER]
    control = measure(OVERLOAD_CORNER, OVERLOAD_WIRE_FF, f'{OVERLOAD_CORNER}-overloaded-sram')
    failures = clock_failures(control, pin)
    if failures.keys() != {'rise'} or control['edges']['rise']['transition_ps'] <= pin.slew_limits_ps[1]:
        raise ValueError(f'{OVERLOAD_CORNER} mem/CLK: overload control expected only an upper rise slew violation')
    control['violations'] = list(failures.values())
    write_json(work/'result.json', dict(master=name, wire_ff=wire_ff, source_slew_ps=SOURCE_SLEW_PS,
                                      circuit_sha256=circuit_digest, observations=results,
                                      netlist_sha256=sha256(driver.encode()).hexdigest(),
                                      overload=control))
    print('Driven SRAM clock met slew, width and period at TT, SS and FF', flush=True)
    print(control['violations'][0], flush=True)
