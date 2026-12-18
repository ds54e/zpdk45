# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Attribute SAR-write interference to the package (P), substrate (S) or write (W) pathway, repair, re-simulate."""
from collections import Counter, defaultdict
from hashlib import sha256
from math import fsum, isfinite
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from types import FunctionType, SimpleNamespace
from examples.mixed.bundle_sar_write import replay
from generators.klayout.manifest import executable
from generators.mixed.mom_cdac_array import CELL, build
from generators.pex.layout_ports_multi import extract
from generators.zprobe._runtime import single_thread_env
from generators.zprobe.schema import validate_receipt
from tools.strict_io import canonical_json

SIMULATOR, PATHWAYS, CODE, R_PKG = 'ngspice-44.2', ('P', 'S', 'W'), 544, 8.0
INJECTED = {None: 'P', 'cdac_top_aggressor': 'W', 'guard_ring_removed': 'S'}  # None: the package resistor.
LIMIT_V = replay.DETECTION_V  # The noiseless replay's detection floor, used as pass limit and resolution.
ROUNDING_V, MODEL_DIR = 1e-12, Path(__file__).resolve().parents[2]/'models/lib'  # ROUNDING_V: binary rounding only.
DEVICE_MODELS = frozenset(('nfet_core_x', 'pfet_core_x', 'cap_mom', 'res_poly'))
ACTIONS = dict(P='Split the shared package return to restore its 8 ohm series resistance.',
               S='Restore the p-tap guard ring, the drawn substrate return and the substrate-side capacitance.',
               W='Restore the spaced write-wire route and its extracted mutual capacitance.')
PROBE = 'Change one candidate element alone (package, guard return, wire or node capacitance) and compare all masks.'
WRITE_BANK = {'write_stimulus': ['vpower dvdd 0', 'vground dvss 0', 'vbl bl dvss', 'vblb blb dvss', 'vwl wl dvss', *(
    f'x{k}{q} {q} {o} {v} {v} {k}fet_core_x w=180n l=50n m=64' for q, o in (('q', 'qb'), ('qb', 'q'))
    for k, v in (('n', 'dvss'), ('p', 'dvdd'))), 'xaq q wl bl dvss nfet_core_x w=90n l=50n m=64',
    'xaqb qb wl blb dvss nfet_core_x w=90n l=50n m=64']}


def _bind(function, **names):  # Copy a replay function with some of its global names replaced.
    copy = FunctionType(function.__code__, {**function.__globals__, **names}, function.__name__, function.__defaults__)
    copy.__kwdefaults__ = function.__kwdefaults__
    return copy


def _isolated(args, **options):
    with TemporaryDirectory() as work:
        return subprocess.run(args, cwd=work, env=single_thread_env(), **options)


def _testbench(spice, subckt, trace, mask, r_pkg, tool=None, lib=None):  # Return the sampled differential in V.
    def run(tool, lib, circuit, commands):  # The ledger flags a replacement that did not happen.
        return spice(tool, lib, circuit.replace('\nRpkg rail ref 8\n', f'\nRpkg rail ref {r_pkg:g}\n'), commands)
    aperture = max(trace, key=lambda row: abs(row[1])+abs(row[2]))[0]
    rows, _ = _bind(replay.simulate, spice=run)(tool, lib, subckt, [CODE], mask=mask, trace=trace, aperture=aperture)
    return rows[0][1] - rows[0][0]


def declared_boundaries(pins, r_pkg, trace, mask):  # One mask's testbench: each card required exactly as often.
    controls = ['reset', 'track', 'track_late', 'eval', *(f'{side}{i}' for i in range(10) for side in ('hi', 'lo'))]
    names, die = ' '.join(controls), ' '.join('0' if pin == 'vss' else pin for pin in pins)
    drives = (('ipkg', 'ref', '0', 0, 1, 1.), ('isub', '0', 'sub', 1, 2, .05),  # source, nets, mask bit, column, gain
              ('vwire', 'wr', '0', 2, 3, 1.), ('ireturn', '0', 'wrret', 0, 2, 1.))
    return {
        'bootstrap_drive': ['.subckt bootstrap_drive vin track gate', 'bootstrap_drive/rgatedrive drive gate 20',
                            'bootstrap_drive/bboost drive 0 v=v(track)*(1+v(vin))',
                            'xboot vin track gate bootstrap_drive', 'xlate vin track_late gate_late bootstrap_drive'],
        'sar_control_logic': [f'.subckt sar_control_logic {names}', f'xlogic {names} sar_control_logic',
                              *(f'sar_control_logic/v{node} {node} 0' for node in controls)],
        'hold_and_bias': ['ch held 0 150f', 'rh held 0 100g', 'rdcf xdie.fine cm 10g', 'rdcd xdie.dac cm 10g'],
        'sources_and_returns': [f'vcm cm 0 {replay.COMMON}', 'vavdd avdd 0 1', f'vref rail 0 {replay.SWING}',
                                f'rpkg rail ref {r_pkg:g}', 'rkel kelvin 0 2', 'vin vin 0', f'xdie {die} {CELL}'],
        'write_stimulus': [replay.pwl(f'{name}signal', plus, minus, [(0, 0), *(
            (row[0], row[column]*gain if mask[bit] == '1' else 0) for row in trace)])
            for name, plus, minus, bit, column, gain in drives]}


def _cards(text):  # Join continuation lines, drop comments, refuse quotes and characters that could hide a card.
    if not text.isascii() or any(c in '"\'' or c < ' ' and c not in '\n\t' for c in text):
        raise ValueError('unsupported character in netlist')
    cards = []
    for raw in text.split('\n'):
        line = raw.split(';', 1)[0].strip().lower()
        if line.startswith('+') and cards:
            cards[-1] += ' ' + line[1:]
        elif line and (not line.startswith('*') or line.startswith('*#')):
            cards.append(line)
    return [' '.join(card.split()) for card in cards]


def audit_ideal_ledger(netlist_text, declared_boundaries, *, extracted=(), library='', models=''):
    """FAIL unless the netlist is exactly the declared and `extracted` cards and `library` is exactly `models`."""
    def named(scope, card):  # Shorten a long card but keep its scope and instance (or subcircuit) name whole.
        keep = len(' '.join(card.split()[:2 if card.startswith('.') else 1]))
        return (f'{scope}/' if scope else '') + card[:keep+100]
    unlisted = [f'unknown boundary {key}' for key in declared_boundaries if key not in replay.BEHAVIORAL_BOUNDARIES]
    allowed = Counter((scope, *rest.split()) for key, cards in declared_boundaries.items()
                      if key in replay.BEHAVIORAL_BOUNDARIES for c in cards
                      for scope, rest in [(c if '/' in c.split()[0] else '/'+c).lower().split('/', 1)])
    allowed.update(('' if c[0] == '.' else CELL, *c.split())
                   for c in _cards('\n'.join(extracted)) if not c.startswith('.ends'))
    files, prefix, inside = _cards(models), _cards(library), False
    outside = list((Counter(prefix) - Counter(files)).elements())
    for card in files:
        inside = card.startswith('.subckt ') or inside and not card.startswith('.ends')
        outside += [card] if card[0] in 'befgh' or card[0] != '.' and not inside else []  # Only model subcircuits.
    unlisted += [named('library', c) for c in outside] + ['library differs from the model files']*(prefix != files)
    scope, ideal = '', sum(card[0] in 'befghivrcl' for card in outside)
    for card in _cards(netlist_text) or ['?empty netlist']:  # Nothing to audit is a failure, not a pass.
        tag = (words := card.split())[0]
        if tag == '.ends':
            unlisted, scope = unlisted + ([] if scope and words[1:] in ([], [scope]) else [card]), ''
            continue
        scope = [*words, '?'][1] if tag == '.subckt' else scope  # A header counts once, like any other card.
        key = ('' if tag == '.subckt' else scope, *words)
        key = key[:4] if tag[0] in 'vi' and key not in allowed else key  # A source declared by name and nets.
        physical = tag.startswith('cpex') or tag[0] == 'x' and not DEVICE_MODELS.isdisjoint(words)
        ideal_ok = tag[0] in 'befghivrclmx' and not (tag[0] in 'vi' and replay.BRANCH_REFERENCE.search(card))
        listed = allowed[key] > 0 and (tag == '.subckt' or (physical if scope == CELL else ideal_ok))
        ideal += tag[0] in 'befghivrcl' and not (listed and scope == CELL)  # Extracted parasitics are physical.
        unlisted += [] if listed else [named(key[0], card)]
        allowed[key] -= 1
    unlisted += [f'missing {named(key[0], " ".join(key[1:]))}' for key in +allowed]
    unlisted += [f'unclosed subcircuit {scope}'] if scope else []
    return dict(verdict='FAIL' if unlisted else 'PASS', ideal_element_count=ideal,
                declared_boundary_count=len(declared_boundaries), unlisted_ideal_elements=unlisted)


def decompose(volts):  # Exact Moebius terms (delta_*) and Shapley shares (shapley_*) of the eight mask voltages.
    if set(volts) != set(replay.MASKS) or not all(type(v) in (int, float) and abs(v) < 1e300 for v in volts.values()):
        raise ValueError('expected a finite voltage for each of the eight masks')
    deltas = {''.join(p for p, bit in zip(PATHWAYS, term) if bit == '1'):
              fsum((-1)**(term.count('1')-part.count('1'))*volts[part] for part in replay.MASKS
                   if all(a <= b for a, b in zip(part, term))) for term in replay.MASKS[1:]}
    return {**{f'delta_{name}': value for name, value in deltas.items()},
            **{f'shapley_{p}': fsum(v/len(name) for name, v in deltas.items() if p in name) for p in PATHWAYS}}


def diagnose(measured, golden, *, limit_v=LIMIT_V, resolution_v=LIMIT_V):  # Name the offending pathway.
    if not (0 < limit_v < 1 and 0 < resolution_v < 1):
        raise ValueError('limit and resolution must lie between 0 and 1 V')
    decompose(measured), decompose(golden)  # Refuse a missing or non-finite voltage.
    excess = {mask: measured[mask]-golden[mask] for mask in replay.MASKS}
    result = dict(verdict='PASS', disturbance_v=max(map(abs, excess.values())), effects=decompose(excess),
                  dominant=None, candidates=[], probe=None)
    if result['disturbance_v'] < limit_v:  # A value at the limit is not below it.
        return result
    top = max(PATHWAYS, key=(size := {p: abs(result['effects'][f'shapley_{p}']) for p in PATHWAYS}).get)
    quiet = ['quiet_offset']*(abs(excess['000']) >= size[top] - ROUNDING_V)  # A shift with every aggressor off.
    tied = quiet + [p for p in PATHWAYS if size[top]-size[p] <= resolution_v + ROUNDING_V]
    probe = dict(probe_id='separate_'+'_'.join(tied), measurement=PROBE, discriminates=tied)
    return result | (dict(verdict='FAIL', dominant=top) if len(tied) == 1 else
                     dict(verdict='INCONCLUSIVE', dominant='INDISTINGUISHABLE', candidates=tied, probe=probe))


def extract_coupon(fault=None):  # Build and extract: LVS-matched device cards and each net pair's capacitance.
    with TemporaryDirectory() as work:
        gds, cdl, report = (Path(work)/name for name in ('sar.gds', 'sar.cdl', 'sar.lvsdb'))
        build(gds, cdl, fault=fault)
        result = extract(gds, cdl, report=report, substrate='sub', timeout=120)
        cards = cdl.read_text().splitlines()[:-1]
    caps = defaultdict(float)
    for _, pair, _, value in result.edges:
        caps[tuple(sorted(pair))] += value
    if not caps or not all(map(isfinite, caps.values())):
        raise ValueError('extraction returned no capacitance or a non-finite one')
    return cards, dict(caps)


def apply_repair(pathway, faulty, golden, r_pkg):  # No aggressor or ground is touched.
    if pathway == 'P':
        return faulty, min(r_pkg, R_PKG)  # Splitting a return never raises the shared resistance.
    nets, (cards, caps) = dict(S={'sub', 'vss'}, W={'wr'})[pathway], faulty
    caps = {pair: value for pair, value in caps.items() if not nets.intersection(pair)}
    caps.update((pair, value) for pair, value in golden[1].items() if nets.intersection(pair))
    if pathway == 'S':
        shunt = ['sub', 'res_poly']  # The first node and the model of a drawn substrate return resistor.
        cards = [c for c in cards if c.split()[1:4:2] != shunt] + [c for c in golden[0] if c.split()[1:4:2] == shunt]
    return (cards, caps), r_pkg


class Bench:  # The pinned simulator, the write-bank stimulus and the fault-free reference.
    def __init__(self):
        self.tool = executable('ngspice')
        if SIMULATOR+' ' not in _isolated([self.tool, '--version'], capture_output=True, text=True, timeout=30).stdout:
            raise ValueError(f'{SIMULATOR} is required')
        self.lib, self.models = replay.libraries(MODEL_DIR)
        write = self._audited(audits := [], declared_boundaries=WRITE_BANK)
        self.trace = _bind(replay.write_trace, spice=write)(self.tool, self.lib)
        if not self.trace or not all(isfinite(value) for row in self.trace for value in row):
            raise ValueError('empty or non-finite write trace')
        self.write_ledger = audits[0][1]
        self.golden = extract_coupon()
        self.golden_v, self.golden_ledger = self.measure(self.golden)

    def _audited(self, audits, **bounds):  # Audit the library and circuit that are about to be simulated.
        engine = _bind(replay.spice, subprocess=SimpleNamespace(**{**vars(subprocess), 'run': _isolated}))
        def run(tool, lib, net, commands):  # The model files are read anew, not taken from the simulated payload.
            audits.append((net, audit_ideal_ledger(net, **bounds, library=lib, models=replay.libraries(MODEL_DIR)[0])))
            return engine(tool, lib, net, commands)
        return run

    def measure(self, coupon, r_pkg=R_PKG):  # The eight mask voltages and the ledger with its Bcheat control.
        cards, caps = coupon  # The permitted stamps come from this extraction, never from the rendered deck.
        extracted = [*cards, *(f'Cpex{i} {a} {b} {c:.17g}' for i, ((a, b), c) in enumerate(sorted(caps.items())))]
        text, audits, volts = replay.deck_from_fixture([*cards, f'.ends {CELL}'], caps), [], {}
        for mask in replay.MASKS:
            declared = declared_boundaries(cards[0].split()[2:], r_pkg, self.trace, mask)
            run = self._audited(audits, declared_boundaries=declared, extracted=extracted)
            volts[mask] = _testbench(run, text, self.trace, mask, r_pkg, self.tool, self.lib)
        rows = [self.write_ledger, *(row for _, row in audits)]
        return volts, dict(unlisted={name for row in rows for name in row['unlisted_ideal_elements']}, counts=dict(
            ideal_element_count=rows[0]['ideal_element_count']+max(row['ideal_element_count'] for row in rows[1:]),
            declared_boundary_count=len(set(declared) | set(WRITE_BANK))), control=audit_ideal_ledger(
                audits[-1][0]+'\nBcheat held 0 v=0', declared, extracted=extracted)['verdict'])


def diagnose_and_repair(fault=None, *, r_pkg=R_PKG, repair=None, bench=None, limit_v=LIMIT_V, resolution_v=LIMIT_V):
    if not 0 < r_pkg < 1e6 or repair not in (None, *PATHWAYS):
        raise ValueError('invalid package resistance or repair pathway')
    bench, bounds = bench or Bench(), dict(limit_v=limit_v, resolution_v=resolution_v)
    coupon = bench.golden if fault is None else extract_coupon(fault)
    before_v, ledger = bench.measure(coupon, r_pkg)
    before = diagnose(before_v, bench.golden_v, **bounds)
    pathway = repair or (before['dominant'] if before['verdict'] == 'FAIL' else None)
    after_v, after, changed, ledgers = before_v, before, 0, [bench.golden_ledger, ledger]  # Reference included.
    if pathway:
        (cards, caps), fixed_r = apply_repair(pathway, coupon, bench.golden, r_pkg)
        changed = (len(set(coupon[0]) ^ set(cards)) + (fixed_r != r_pkg)
                   + sum(coupon[1].get(pair) != caps.get(pair) for pair in set(coupon[1]) | set(caps)))
        after_v, ledger = bench.measure((cards, caps), fixed_r)
        after, ledgers = diagnose(after_v, bench.golden_v, **bounds), [*ledgers, ledger]
    unlisted, above = set().union(*(row['unlisted'] for row in ledgers)), before['disturbance_v'] > limit_v
    checked = [('unlisted_behavioral_element_fails_ledger', 'FAIL', ledger['control'])]
    if fault is not None or r_pkg != R_PKG:  # An injected fault must exceed the limit and be named as injected.
        checked += [('fault_before_repair_fails', 'FAIL', before['verdict']), ('fault_exceeds_limit', True, above),
                    ('fault_attributed_as_injected', INJECTED.get(fault, 'undeclared'), before['dominant'] or 'none')]
    controls = [dict(control_id=n, expected=want, observed=got, passed=got == want) for n, want, got in checked]
    verdict = ('FAIL' if unlisted or ledger['control'] != 'FAIL' else 'INCONCLUSIVE' if before['candidates']  # A tie.
               else 'PASS' if after['verdict'] == 'PASS' and all(row['passed'] for row in controls) else 'FAIL')
    metrics = dict(**bounds, **{name: max(row['counts'][name] for row in ledgers) for name in ledger['counts']},
                   before_disturbance_v=before['disturbance_v'], after_disturbance_v=after['disturbance_v'],
                   repair_changed_elements=changed, waveform_bytes_retained=0, unlisted_ideal_element_count=len(unlisted))
    for state, volts, row in (('golden', bench.golden_v, {}), ('before', before_v, before), ('after', after_v, after)):
        metrics.update((f'{state}_mask_{mask}_v', value) for mask, value in volts.items())
        metrics.update((f'{state}_excess_{name}_v', value) for name, value in row.get('effects', {}).items())
    record = dict(
        schema_version=1, case_id='sar-write-closed-loop', domain='mixed_signal', verdict=verdict, metrics=metrics,
        summary=f'Write disturbance {1000*before["disturbance_v"]:.4f} mV, then {1000*after["disturbance_v"]:.4f} mV.',
        limit_ids=['limit.parasitic-extraction', 'limit.passive-and-multiplier-checks'], negative_controls=controls,
        levers=[ACTIONS[pathway]] if changed else [] if verdict == 'PASS' else ['check the ledger or the next probe'],
        indistinguishable_candidates=before['candidates'], next_best_probe=before['probe'], fault=fault or 'none',
        package_return_ohm=r_pkg, dominant_pathway=before['dominant'] or 'none', repaired_pathway=pathway or 'none',
        unlisted_ideal_elements=sorted(unlisted), behavioral_boundaries=replay.BEHAVIORAL_BOUNDARIES,
        consumer_gate='predictive_coupon_only', simulator=SIMULATOR, models_sha256=bench.models)
    return validate_receipt(record | {'sha256': sha256(canonical_json(record)[:-1]).hexdigest()})
