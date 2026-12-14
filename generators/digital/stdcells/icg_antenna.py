# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Clock gates `ICG_X1`/`ICG_X2` (SVT and `<CELL>_HVT`) and the protection diode `ANTENNA_X1`.

Only transistor models of models/lib/v40/zpdk45_v40_corner.lib are referenced. LEF is an abstract
(Euler v2 site and row height, unrouted placeholder pins). Benches run the pinned ngspice on stdin.
"""
import math
from pathlib import Path
import re
import subprocess
import tempfile

from checks.common import single_thread_env
from generators.digital.stdcells import euler_v2
from generators.digital.stdcells.lef import SITE
from generators.klayout.manifest import executable
from generators.pcells.tapvia import ROOT

MODEL = ROOT / 'models/lib/v40/zpdk45_v40_corner.lib'
ICG_PORTS = ('CLK', 'EN', 'TE', 'GCLK', 'VDD', 'VSS')
ICG_DRIVE = {'ICG_X1': 1, 'ICG_X2': 2}
MODELS = {'svt': ('nfet_core', 'pfet_core'), 'hvt': ('nfet_hvt', 'pfet_hvt')}
L_NM, W_NM, VDD = 50, 200, 1.0
# The shipped BSIM4 cards themselves print these notices (the last one only for the HVT cards,
# whose moin is 24.999999999999996); nothing else is tolerated.
KNOWN_NOTICES = ('Warning: nsub is ignored because k1 or k2 is given.',
                 'Warning: xt is ignored because k1 or k2 is given.',
                 'Warning: Moin = 25 is too large.')
ANTENNA_W_NM = 1000
ANTENNA_AREA_UM2 = ANTENNA_W_NM * 215 / 1e6  # ANTENNADIFFAREA of pin A
SWEEP_VOLTS = tuple(round(-1 + k * .05, 3) for k in range(41))


def _line(identity, polarity, d, g, s, width, flavor, nf=1):
    """One CDL transistor. Junctions are the Euler end-diffusion footprint (107.5 nm), unrouted."""
    area = width * 107.5e-18
    perimeter = (2 * width + 215) * 1e-9
    body = 'VSS' if polarity == 'n' else 'VDD'
    return (f'M{identity} {d} {g} {s} {body} {MODELS[flavor][polarity != "n"]} W={width}n L={L_NM}n '
            f'AS={area:.4g} AD={area:.4g} PS={perimeter:.4g} PD={perimeter:.4g} NF={nf} M=1')


def icg_devices(drive):
    """(identity, polarity, drain, gate, source, total width nm, fingers); the output stage scales with drive."""
    small = [('INC', 'n', 'NCLK', 'CLK', 'VSS'), ('IPC', 'p', 'NCLK', 'CLK', 'VDD'),
             # ENB = NOR(EN, TE): high when the clock is disabled.
             ('NEN', 'n', 'ENB', 'EN', 'VSS'), ('NTE', 'n', 'ENB', 'TE', 'VSS'),
             ('PEN', 'p', 'PX', 'EN', 'VDD'), ('PTE', 'p', 'ENB', 'TE', 'PX'),
             # Transparent-low latch: pass gate, inverter and clock-high feedback tri-state.
             ('TGN', 'n', 'ENB', 'NCLK', 'D'), ('TGP', 'p', 'ENB', 'CLK', 'D'),
             ('LIN', 'n', 'QB', 'D', 'VSS'), ('LIP', 'p', 'QB', 'D', 'VDD'),
             ('FPQ', 'p', 'FP', 'QB', 'VDD'), ('FPC', 'p', 'D', 'NCLK', 'FP'),
             ('FNC', 'n', 'D', 'CLK', 'FN'), ('FNQ', 'n', 'FN', 'QB', 'VSS')]
    # GCLK = CLK AND QB as NAND2 + inverter.
    big = [('ANN', 'n', 'GB', 'CLK', 'AN'), ('ANQ', 'n', 'AN', 'QB', 'VSS'), ('APC', 'p', 'GB', 'CLK', 'VDD'),
           ('APQ', 'p', 'GB', 'QB', 'VDD'), ('ONN', 'n', 'GCLK', 'GB', 'VSS'), ('ONP', 'p', 'GCLK', 'GB', 'VDD')]
    return [(*r, W_NM, 1) for r in small] + [(*r, W_NM * drive, drive) for r in big]


def icg_cdl(cell, flavor='svt'):
    name = cell + ('_HVT' if flavor == 'hvt' else '')
    lines = ['* Project-generated abstract clock gate: latch (EN|TE) while CLK=0, then AND with CLK.',
             f'.subckt {name} ' + ' '.join(ICG_PORTS)]
    lines += [_line(i, p, d, g, s, w, flavor, nf) for i, p, d, g, s, w, nf in icg_devices(ICG_DRIVE[cell])]
    return '\n'.join([*lines, f'.ends {name}', ''])


def icg_verilog(cell, flavor='svt'):
    name = cell + ('_HVT' if flavor == 'hvt' else '')
    # REUSE-IgnoreStart
    return f'''// SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
// SPDX-License-Identifier: Apache-2.0
// Functional model only: latch (EN | TE) while CLK is low, then GCLK = CLK & latch.
// clock_gating_integrated_cell : "latch_posedge_precontrol"
// clock_gate_clock_pin : CLK ; clock_gate_enable_pin : EN ; clock_gate_test_pin : TE ; clock_gate_out_pin : GCLK
module {name}(
  input CLK,
  input EN,
  input TE,
  output wire GCLK
`ifdef USE_POWER_PINS
  , inout VDD, inout VSS
`endif
);
  reg latched;
  always @* if (!CLK) latched = EN | TE;
  assign GCLK = CLK & latched;
endmodule
'''
    # REUSE-IgnoreEnd


def antenna_cdl(flavor='svt'):
    """A diode-connected NFET: both diffusions on A, gate and body on VSS (an N+/P-sub diode)."""
    name = 'ANTENNA_X1' + ('_HVT' if flavor == 'hvt' else '')
    area, perimeter = ANTENNA_W_NM * 107.5e-18, (2 * ANTENNA_W_NM + 215) * 1e-9
    return (f'* Project-generated abstract protection diode, reverse biased for 0 <= V(A) <= VDD.\n'
            f'.subckt {name} A VDD VSS\n'
            f'MD A VSS A VSS {MODELS[flavor][0]} W={ANTENNA_W_NM}n L={L_NM}n AS={area:.4g} AD={area:.4g} '
            f'PS={perimeter:.4g} PD={perimeter:.4g} NF=1 M=1\n.ends {name}\n')


def antenna_verilog(flavor='svt'):
    name = 'ANTENNA_X1' + ('_HVT' if flavor == 'hvt' else '')
    # REUSE-IgnoreStart
    return f'''// SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
// SPDX-License-Identifier: Apache-2.0
// Functional model only: a protection diode has no logic function.
module {name}(
  input A
`ifdef USE_POWER_PINS
  , inout VDD, inout VSS
`endif
);
endmodule
'''
    # REUSE-IgnoreEnd


def columns(master):
    """Width of a master in placement sites: the one source for the LEF and for the check of it."""
    base = master.removesuffix('_HVT')
    if base == 'ANTENNA_X1':
        return 2
    if base not in ICG_DRIVE:
        raise ValueError(f'No LEF for unknown master {master}')
    devices = icg_devices(ICG_DRIVE[base])
    return max(sum(d[6] for d in devices if d[1] == p) for p in 'np') + 1


def lef(cell):
    """Abstract LEF of a master (`ICG_X1`, `ICG_X1_HVT`, `ANTENNA_X1`, ...): whole sites on the Euler site and
    row height, full-width metal1 rails as Euler draws them, one M2 placeholder per signal pin."""
    arch = euler_v2.architecture()
    base = cell.removesuffix('_HVT')
    um, width = euler_v2.um, columns(cell) * arch.pitch
    ports = ('A', 'VDD', 'VSS') if base == 'ANTENNA_X1' else ICG_PORTS
    rail = arch.rail
    out = ['# Project-generated predictive cell abstract (placeholder pins, no routing).', 'VERSION 5.8 ;',
           f'SITE {SITE}', '  CLASS CORE ;', '  SYMMETRY Y ;',
           f'  SIZE {um(arch.pitch)} BY {um(arch.height)} ;', f'END {SITE}',
           f'MACRO {cell}', '  CLASS CORE ANTENNACELL ;' if base == 'ANTENNA_X1' else '  CLASS CORE ;',
           '  ORIGIN 0 0 ;',
           f'  SIZE {um(width)} BY {um(arch.height)} ;', '  SYMMETRY X Y ;', f'  SITE {SITE} ;']
    signals = [p for p in ports if p not in ('VDD', 'VSS')]
    for name in ports:
        use = {'VDD': 'POWER', 'VSS': 'GROUND'}.get(name, 'SIGNAL')
        if use == 'SIGNAL':
            k = signals.index(name)
            x, y = k * arch.pitch + arch.pitch // 2, arch.pin_tracks[k % len(arch.pin_tracks)]
            half_w, half_h, layer = arch.port_width // 2, arch.port_height // 2, 'metal2'
            box = (x - half_w, y - half_h, x + half_w, y + half_h)
        else:
            top = name == 'VDD'
            box, layer = (0, arch.height - rail if top else 0, width, arch.height if top else rail), 'metal1'
        direction = 'OUTPUT' if name == 'GCLK' else 'INOUT' if use != 'SIGNAL' else 'INPUT'
        out += [f'  PIN {name}', f'    DIRECTION {direction} ;', f'    USE {use} ;']
        if name == 'A':
            out.append(f'    ANTENNADIFFAREA {ANTENNA_AREA_UM2:.6g} ;')
        out += ['    PORT', f'      LAYER {layer} ;', '      RECT ' + ' '.join(map(um, box)) + ' ;',
                '    END', f'  END {name}']
    return '\n'.join([*out, f'END {cell}', 'END LIBRARY', ''])


# ---------------------------------------------------------------- ngspice benches

def pwl(points):
    return 'PWL(' + ' '.join(f'{t}n {v}' for t, v in points) + ')'


def clock_pwl(rises, high=1.0, edge=.02, stop=9):
    pts = [(0, 0)]
    for t in rises:
        pts += [(t, 0), (round(t + edge, 3), VDD), (t + high, VDD), (round(t + high + edge, 3), 0)]
    return pwl(pts + [(stop, 0)])


def resolve_ngspice(ngspice=None):
    """Return the pinned ngspice-44.2 path, or None when it is missing or another version."""
    ngspice = ngspice or executable('ngspice')
    try:
        out = subprocess.run([ngspice, '--version'], capture_output=True, text=True, timeout=30).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    return ngspice if re.search(r'\bngspice-44\.2\s*:', out) else None


class Refused(ValueError):
    """ngspice ran and rejected the deck: it exited with an error of its own or printed an unexpected message."""


def run_ngspice(deck, ngspice, timeout=600, cwd=None):
    """Run a deck on stdin in a private directory made inside `cwd` and removed on every exit path.

    A waveform file left there is an error. Files the caller already has in `cwd` are never touched.
    ngspice itself writes a small `bsim4.out` log there; it is not a waveform.
    """
    with tempfile.TemporaryDirectory(dir=cwd) as scratch:
        try:
            run = subprocess.run([ngspice, '-n', '-Dno_spinit', '-b'], input=deck, text=True, cwd=scratch,
                                 capture_output=True, timeout=timeout, env=single_thread_env())
        except subprocess.TimeoutExpired as error:
            raise ValueError(f'ngspice timed out after {timeout} s') from error
        except (OSError, subprocess.SubprocessError) as error:
            raise ValueError(f'ngspice could not run: {error}') from error
        waveforms = sorted(p.name for p in Path(scratch).rglob('*') if p.suffix in ('.raw', '.dat'))
        if waveforms:
            raise ValueError('ngspice left waveform files: ' + ', '.join(waveforms))
    lines = [line.strip() for line in (run.stdout + run.stderr).splitlines()]
    if run.returncode != 0:
        # A negative code is a signal (killed, out of memory): that says nothing about the deck.
        kind = Refused if run.returncode > 0 else ValueError
        said = [line for line in lines if re.search(r'(?i)bail|mismatch|could not|error', line)]
        raise kind(' '.join([f'ngspice exit code {run.returncode}', *said[:3]])[:300])
    for line in lines:
        if re.match(r'(?i)(warning|error|fatal)', line) and line not in KNOWN_NOTICES:
            raise Refused('unexpected ngspice message: ' + line)
    return run.stdout


def values(stdout, names):
    out = {}
    for name in names:
        match = re.search(rf'(?m)^{name}\s*=\s*(\S+)', stdout)
        out[name] = float(match.group(1)) if match else math.nan
        if not math.isfinite(out[name]):
            raise ValueError(f'ngspice measurement {name} missing or not finite')
    return out


def _naive_gate(flavor):
    """The control: NAND2 + INV with the unlatched enable on one input."""
    n, p = MODELS[flavor]
    return '\n'.join(['.subckt NAIVE CLK EN GCLK VDD VSS',
                      *(_line(i, pol, d, g, s, W_NM, flavor) for i, pol, d, g, s in (
                          ('N1', 'n', 'GB', 'CLK', 'AN'), ('N2', 'n', 'AN', 'EN', 'VSS'),
                          ('P1', 'p', 'GB', 'CLK', 'VDD'), ('P2', 'p', 'GB', 'EN', 'VDD'),
                          ('N3', 'n', 'GCLK', 'GB', 'VSS'), ('P3', 'p', 'GCLK', 'GB', 'VDD'))),
                      '.ends NAIVE', ''])


# One timeline (ns): the clock is high for 1 ns from 1, 3, 5, 7, 9 and 11.
#  1..2  EN is high at the rise and falls at 1.45 while CLK is high: GCLK must stay high (fall_hold).
#  3..4  disabled.
#  5..6  EN pulses 0-1-0 at 5.3..5.7 with the latch closed (the glitch probe): GCLK must show no pulse.
#  7..10 EN stays low and TE is high from 6.52 to 10.2, across two full clock pulses: GCLK must stay low until
#        the first rise (te_pre), follow it (tpd_te, te_hi), return low in the low phase between the pulses
#        while TE is still high (te_lo), then follow the second pulse (te_hi2).
#  11..12 EN is high at the rise (TE low from 10.22) and pulses 1-0-1 at 11.3..11.6: GCLK must stay high (dip_min).
CLK_RISES = (1, 3, 5, 7, 9, 11)
EN_WAVE = [(0, 0), (.3, 0), (.32, 1), (1.45, 1), (1.47, 0), (5.3, 0), (5.32, 1), (5.7, 1), (5.72, 0),
           (10.5, 0), (10.52, 1), (11.3, 1), (11.32, 0), (11.6, 0), (11.62, 1), (13, 1)]
TE_WAVE = [(0, 0), (6.5, 0), (6.52, 1), (10.2, 1), (10.22, 0), (13, 0)]
STOP_NS = 13
MEASURES = ('.meas tran tpd trig v(clk) val=0.5 rise=1 targ v(gclk) val=0.5 rise=1',
            '.meas tran en_hi min v(gclk) from=1.4n to=1.44n',
            '.meas tran fall_hold min v(gclk) from=1.5n to=1.95n',
            '.meas tran en_lo max v(gclk) from=2.4n to=2.9n',
            '.meas tran off_max max v(gclk) from=3.0n to=4.9n',
            '.meas tran glitch_max max v(gclk) from=5.0n to=6.45n',
            '.meas tran te_pre max v(gclk) from=6.7n to=6.95n',
            # `when` + `param` (not trig/targ) so an early GCLK rise gives a negative delay, not a meas error.
            '.meas tran t_gclk when v(gclk)=0.5 rise=2', '.meas tran t_clk when v(clk)=0.5 rise=4',
            ".meas tran tpd_te param='t_gclk-t_clk'",
            # te_lo is the low phase between the two TE-only pulses (CLK low 8.02..9.0), TE still high.
            '.meas tran te_hi min v(gclk) from=7.5n to=7.9n', '.meas tran te_lo max v(gclk) from=8.4n to=8.9n',
            '.meas tran te_hi2 min v(gclk) from=9.5n to=9.9n',
            '.meas tran dip_min min v(gclk) from=11.3n to=11.95n')
MEASURE_NAMES = ('tpd', 'en_hi', 'fall_hold', 'en_lo', 'off_max', 'glitch_max', 'te_pre', 'tpd_te', 'te_hi', 'te_lo',
                 'te_hi2', 'dip_min')


def clock_gate_deck(cell, flavor, naive=False, load_ff=16, cdl=None):
    """`cdl` replaces the clock-gate subcircuit text (defect fixtures); it must define the same cell name."""
    body = _naive_gate(flavor) if naive else cdl or icg_cdl(cell, flavor)
    inst = ('XDUT CLK EN GCLK VDD VSS NAIVE' if naive else
            f'XDUT CLK EN TE GCLK VDD VSS {cell}' + ('_HVT' if flavor == 'hvt' else ''))
    return '\n'.join([f'{cell} {flavor} clock gate bench', f'.lib "{MODEL}" tt', '.temp 27', body,
                      f'VDD VDD 0 {VDD}', 'VSS VSS 0 0', f'VCLK CLK 0 {clock_pwl(CLK_RISES, stop=STOP_NS)}',
                      f'VEN EN 0 {pwl(EN_WAVE)}', f'VTE TE 0 {pwl(TE_WAVE)}', inst, f'CL GCLK 0 {load_ff}f',
                      f'.tran 1p {STOP_NS}n', *MEASURES, '.end', ''])


def measure_clock_gate(cell, flavor, ngspice, naive=False, timeout=600, cwd=None, cdl=None):
    deck = clock_gate_deck(cell, flavor, naive, cdl=cdl)
    stdout = run_ngspice(deck, ngspice, timeout, cwd)
    return values(stdout, ('glitch_max',) if naive else MEASURE_NAMES)


def icg_verdict(m):
    """PASS only when the gate follows CLK (also after a TE-only enable, never early, and back low between two TE-only pulses while TE stays high), stays off, shows no pulse on the glitch probe, and holds high
    through an enable that falls or dips while the clock is high."""
    ok = (set(MEASURE_NAMES) <= set(m) and all(map(math.isfinite, m.values()))
          and m['en_hi'] > .8 * VDD and m['en_lo'] < .2 * VDD and m['te_hi'] > .8 * VDD and m['te_hi2'] > .8 * VDD
          and m['te_lo'] < .1 * VDD
          and m['fall_hold'] > .8 * VDD and m['dip_min'] > .8 * VDD
          and m['tpd'] > 0 and m['tpd_te'] > 0 and m['te_pre'] < .1 * VDD and m['off_max'] < .05 * VDD and m['glitch_max'] < .15 * VDD)
    return 'PASS' if ok else 'FAIL'


def antenna_deck(reversed_polarity=False, flavor='svt'):
    """DC sweep of V(A). The reversed fixture puts the N+ on VSS and the P body on A."""
    if reversed_polarity:
        body = _line('R', 'n', 'VSS', 'VSS', 'VSS', ANTENNA_W_NM, flavor).replace('VSS VSS VSS VSS', 'VSS VSS VSS A')
    else:
        body = f'{antenna_cdl(flavor)}XD A VDD VSS {"ANTENNA_X1" + ("_HVT" if flavor == "hvt" else "")}'
    return '\n'.join(['antenna bench', f'.lib "{MODEL}" tt', '.temp 27', body, f'VDD VDD 0 {VDD}', 'VSS VSS 0 0',
                      'VA A 0 0', '.control', 'dc VA -1 1 0.05', 'print i(VA)', 'quit', '.endc', '.end', ''])


def measure_antenna(ngspice, reversed_polarity=False, flavor='svt', timeout=600, cwd=None):
    """Return {V(A): I into the node A source} from the DC sweep (A current is -I(VA))."""
    stdout = run_ngspice(antenna_deck(reversed_polarity, flavor), ngspice, timeout, cwd)
    rows = [(float(v), float(i)) for v, i in re.findall(r'(?m)^\d+\s+(\S+)\s+(\S+)\s*$', stdout)]
    if not all(math.isfinite(x) for row in rows for x in row):
        raise ValueError('antenna sweep has a non-finite voltage or current')
    if sorted(round(v, 3) for v, _ in rows) != list(SWEEP_VOLTS):
        raise ValueError('antenna sweep does not cover the 41 points from -1 V to 1 V in 50 mV steps')
    return {round(v, 3): -i for v, i in rows}


def antenna_metrics(sweep):
    """Leakage over 0..VDD, clamp current at -0.8 V and -1.0 V (current into the diode from A)."""
    inside = [abs(i) for v, i in sweep.items() if 0 <= v <= VDD]
    return dict(leak_max_a=max(inside), clamp_0p8_a=abs(sweep[-0.8]), clamp_1p0_a=abs(sweep[-1.0]),
                forward_vdd_a=abs(sweep[1.0]))


def antenna_verdict(m):
    return 'PASS' if m['leak_max_a'] < 1e-6 and m['clamp_0p8_a'] > 1e-4 and m['clamp_1p0_a'] > 1e-4 else 'FAIL'
