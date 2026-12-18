# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Repair a 5T OTA in a fixed-load RC sensitivity test (not layout re-extraction); read MOS thermal noise, ngspice 44.2.
Both OTA inputs stay at vicm: no offset trim. The parasitics are stated values, not an extraction; they and the pair
mismatch stay fixed during a repair, so wider devices add no capacitance here. Predictive models, no silicon data."""
import hashlib, itertools, math, os, re, shutil, subprocess, tempfile
from pathlib import Path

from tools.strict_io import SIM_ERROR, canonical_json, parse_strict_json  # first: it stops bytecode writes
from examples.analog.bundle_sizing.replay import DEVICES, OP_NAMES, TARGETS, _response, judge
from generators.zprobe._runtime import single_thread_env
from generators.zprobe.schema import validate_receipt
from models.mc import generate, local_variation, targets as mismatch_targets
from tech.schemas_v40 import load_schema

ROOT = Path(__file__).resolve().parents[2]
OTA_LIBRARY = ROOT / 'models/lib/v40/zpdk45_v40_corner.lib'
NOISE_LIBRARY = ROOT / 'models/lib/zpdk45_mc.lib'
LIMITS = parse_strict_json((ROOT / 'devices/nfet_core.json').read_bytes(), 'nfet_core')['parameters']  # nm
PARASITICS = {'r_out_ohm': 200.0, 'c_out_par_f': 2.5e-13, 'c_load_par_f': 4e-14, 'c_tail_par_f': 3e-14,
              'mismatch_sigma': 0.25}  # with equal inputs the open-loop output saturates at larger mismatch
GRID_NM, IBIAS_MAX_SCALE = 5, 4.0  # layout grid; project bound on bias current relative to the input circuit
NOISE_FREQ_HZ = 1e10  # high enough that channel thermal noise exceeds flicker noise; each point is checked
NOISE_CONTROL = 'ntnoi_2x_doubles_thermal_psd'
NOISE_CASE_IDS = ('svt-thermal-noise-bias', '01-p3-v60-svt-thermal-noise-bias-grid')  # accepted on ingestion
GRID_CASE_ID = r'v60-svt-noise-[np]fet-l(50|90|120|180|400|1000)-(tt|ss|ff|sf|fs)'  # one r38 shard of that grid
NOISE_FREQ_FLOOR_HZ = 1e8  # the task reads thermal noise at 100 MHz or above
NOISE_POINTS = tuple(dict(polarity=p, l=l, vgs=vgs, vds=vds, temperature_c=t) for p, l, (vgs, vds), t in
                     itertools.product('np', (9e-8, 1.8e-7), ((0.4, 0.5), (0.8, 1.0)), (27, 105)))


def _digest(record):
    return hashlib.sha256(canonical_json({k: v for k, v in record.items() if k != 'sha256'})[:-1]).hexdigest()


def load_sealed_receipt(source):
    """Return a receipt (path or bytes) after checking its body SHA-256 and schema."""
    record = parse_strict_json(source if isinstance(source, bytes) else Path(source).read_bytes(), 'sealed receipt')
    if type(record) is not dict or record.get('sha256') != _digest(record):
        raise ValueError('sealed receipt: body sha256 is missing or does not match')
    return validate_receipt(record)


def _seal(metrics, **fields):
    record = dict(fields, schema_version=1, domain='analog', indistinguishable_candidates=[], next_best_probe=None,
                  consumer_gate=fields.get('consumer_gate', 'predictive models only; not a layout or silicon sign-off'),
                  waveform_bytes_retained=0, metrics=dict(metrics, waveform_bytes_retained=0))
    return validate_receipt(dict(record, sha256=_digest(record)))


def _spice(circuit, commands, outputs=()):
    """Run circuit lines and control commands in a temporary directory; return the log and the named outputs."""
    default = str(Path(os.environ['TOOLS_PREFIX'], 'bin/ngspice')) if os.environ.get('TOOLS_PREFIX') else 'ngspice'
    ngspice = shutil.which(os.environ.get('NGSPICE') or default)
    if not ngspice or not re.search(r'\bngspice-44\.2(?![\w.-])', subprocess.run(
            [ngspice, '-n', '-Dno_spinit', '--version'], capture_output=True, text=True, timeout=30).stdout):
        raise RuntimeError('pinned ngspice 44.2 is required')
    with tempfile.TemporaryDirectory() as work:
        deck = [*circuit, '.control', 'set numdgt=17', *commands, 'quit\n.endc\n.end\n']
        Path(work, 'deck.cir').write_text('\n'.join(deck))
        run = subprocess.run([ngspice, '-n', '-Dno_spinit', '-b', 'deck.cir'], cwd=work, capture_output=True,
                             text=True, timeout=120, env=single_thread_env(extra={'LC_ALL': 'C'}))
        log = run.stdout + run.stderr
        if run.returncode or SIM_ERROR.search(log) or re.search(r'(?i)could not find|aborted|redefinition of', log):
            raise RuntimeError(f'ngspice failed:\n{log[-2000:]}')
        return log, [Path(work, name).read_text() for name in outputs]


def _check_size(name, metres, key):  # refuses a size off the grid or outside the device contract
    limits, nm = LIMITS[key.upper()], metres * 1e9
    if not (limits['min'] - 1e-6 <= nm <= limits['max'] + 1e-6 and abs(nm / GRID_NM - round(nm / GRID_NM)) < 1e-6):
        raise ValueError(f'{name} {key}: {metres!r} m is off the 5 nm grid or outside the device contract')


def _check_devices(circuit):  # each role's model, and its W and L
    for role, key in itertools.product(('pair', 'load', 'tail'), 'wl'):
        if circuit[role]['model'] != ('pfet_core' if role == 'load' else 'nfet_core'):
            raise ValueError(f'{role}: unsupported model {circuit[role]["model"]!r}')
        _check_size(role, circuit[role][key], key)


def _calibrated_nm(pair):  # mismatch coefficients exist only at the measured drawn lengths
    nm, known = pair['l'] * 1e9, mismatch_targets.LENGTHS
    if not (found := [length for length in known if math.isclose(nm, length, rel_tol=0, abs_tol=1e-8)]):
        raise ValueError(f'No MC coefficients for drawn length {nm:g} nm; calibrated: {known}')
    return found[0]


def mismatch(pair, sigma, corner='tt'):
    """Return (delvto, mulu0) for m1 and m2, each at +-sigma of one device's spread, from the kit's Pelgrom
    coefficients and the sensitivities of this corner. A nonzero sigma needs a calibrated pair length."""
    if corner not in generate.CORNERS or not 0 <= sigma < math.inf:
        raise ValueError(f'unknown corner {corner!r} or mismatch sigma {sigma!r} is not finite and non-negative')
    if not sigma:
        return {'m1': (0.0, 1.0), 'm2': (0.0, 1.0)}
    length = _calibrated_nm(pair)
    family = load_schema('variation', ROOT / 'tech')['local']['mos']['nfet_core']
    vt, beta, cross = local_variation.coefficients(family, local_variation.sensitivity(corner, ROOT)['n'])[length]
    root_area = math.sqrt(2 * (pair['w'] * 1e6) * (pair['l'] * 1e6))
    log_mu = -sigma * beta / root_area
    shift = sigma * vt / root_area - cross * log_mu  # the form of models/mc/v40_injector.py
    return {'m1': (shift, math.exp(log_mu)), 'm2': (-shift, math.exp(-log_mu))}


def _fault(circuit, fault):
    named = [value for value in (fault, circuit.get('fault')) if value is not None]  # from either place
    if any(value != 'open_mirror' for value in named):
        raise ValueError(f'unknown fault in {named}')
    return named[0] if named else None


def simulate(circuit, parasitics, offsets=None, *, corner='tt', temperature_c=27, fault=None):
    """OP and AC of the replay OTA, both inputs at vicm, with the parasitics and pair offsets. offsets=None
    derives them from parasitics['mismatch_sigma'] (0 if absent) and this circuit's pair."""
    _check_devices(circuit)
    fault, sigma = _fault(circuit, fault), parasitics.get('mismatch_sigma', 0)
    rc_values = [parasitics.get(key, -1) for key in PARASITICS if key != 'mismatch_sigma']  # -1: a key is absent
    if corner not in generate.CORNERS or not all(0 <= value < math.inf for value in (*rc_values, sigma)):
        raise ValueError(f'unknown corner {corner!r}, or parasitics not present, finite and non-negative')
    if sigma:
        _calibrated_nm(circuit['pair'])
    offsets = mismatch(circuit['pair'], sigma, corner) if offsets is None else offsets
    num, vicm, probe = lambda v: format(float(v), '.17g'), circuit['vicm'], 'outx' if parasitics['r_out_ohm'] else 'out'
    deck = ['OTA with lumped parasitics', f'.temp {num(temperature_c)}', f'.lib "{OTA_LIBRARY}" {corner}',
            f'vdd vdd 0 {num(circuit["vdd"])}', f'ib vdd bias dc {num(circuit["ibias_a"])}',
            f'vip inp 0 dc {num(vicm)} ac 0.5', f'vin inn 0 dc {num(vicm)} ac -0.5',
            f'cl {probe} 0 {num(circuit["cload_f"])}']
    for node, key in ((probe, 'c_out_par_f'), ('load', 'c_load_par_f'), ('tail', 'c_tail_par_f')):
        deck += [f'c{key} {node} 0 {num(parasitics[key])}'] if parasitics[key] else []
    deck += [f'rout out outx {num(parasitics["r_out_ohm"])}'] if parasitics['r_out_ohm'] else []
    deck += ['rbreak mgate vdd 1e9'] if fault else []  # open mirror: its gates leave the diode node and turn off
    for name, (role, drain, gate, source, body) in DEVICES.items():
        gate, size = 'mgate' if fault and role == 'load' else gate, circuit[role]
        card = f'{size["model"]} w={num(size["w"])} l={num(size["l"])}' + (
            f' delvto={num(offsets[name][0])} mulu0={num(offsets[name][1])}' if name in offsets else '')
        deck.append(f'{name} {drain} {gate} {source} {body} {card}')
    prints = [f'print @{name}[{key}]' for name in DEVICES for key in OP_NAMES]
    log, (text,) = _spice(deck, ['op', *prints, 'ac dec 100 1 1e11', f'wrdata ac.txt v({probe})'], ['ac.txt'])
    printed = {(n, key): abs(float(v)) for n, key, v in re.findall(r'(?m)^@(m\d)\[(\w+)\] = (\S+)', log)}
    if len(printed) != len(DEVICES) * len(OP_NAMES) or not all(map(math.isfinite, printed.values())):
        raise RuntimeError('incomplete operating point')
    rows = [list(map(float, line.split())) for line in text.splitlines()]
    return {**_response([(row[0], complex(row[1], row[2])) for row in rows]),
            'headroom_v': min(printed[name, 'vds'] - printed[name, 'vdsat'] for name in DEVICES)}


def _closed_loop(circuit, targets, run, max_iterations, calibrated):
    """One bounded move per missed target, on the grid, within the contract; with mismatch the pair stays calibrated."""
    current, measured, levers, iterations = circuit, run(circuit), [], 0
    before, every, ibias_max = measured, ('pair', 'load', 'tail'), IBIAS_MAX_SCALE * circuit['ibias_a']

    def move(lever, roles, factor, keys='w'):
        if lever not in levers:
            levers.append(lever)
        for role, key in itertools.product(roles, keys):
            limits, nm = LIMITS[key.upper()], round(new[role][key] * 1e9 * factor / GRID_NM) * GRID_NM
            new[role][key] = min(max(nm, limits['min']), limits['max']) * 1e-9
    while judge(measured, targets) and iterations < max_iterations:
        new = {key: dict(value) if type(value) is dict else value for key, value in current.items()}
        below = {key[:-4]: measured[key[:-4]] is None or not measured[key[:-4]] >= targets[key] for key in TARGETS}
        if below['gain_db']:
            nm = new['pair']['l'] * 1e9
            longer = nm * 1.25
            if calibrated:
                longer = min((x for x in mismatch_targets.LENGTHS if x > nm * 1.001), default=nm)
            if longer > nm:
                move('lengthen pair at constant W/L for gain', ('pair',), longer / nm, 'wl')
            move('lengthen load at constant W/L for gain', ('load',), 1.25, 'wl')
        if below['headroom_v']:
            move('widen pair, load and tail at the same current for headroom', every, 1.25)
        if below['gbw_hz']:
            gbw = measured['gbw_hz']
            k = 1.5 if gbw is None else max(1.05 * targets['gbw_hz_min'] / gbw, 1.05)
            k = min(k, 2.0, ibias_max / new['ibias_a'])
            if k > 1:
                new['ibias_a'] *= k
                move('raise bias current and all widths together for unity-gain frequency', every, k)
        elif below['pm_deg']:
            move('widen load to raise the mirror pole for phase margin', ('load',), 1.25)
        if new == current:
            break
        current, measured, iterations = new, run(new), iterations + 1
    return before, current, measured, levers, iterations


def diagnose_and_repair(circuit, parasitics, targets, *, corner='tt', temperature_c=27, max_iterations=6,
                        fault=None):
    """Measure, repair and re-measure under unchanged parasitics; return a sealed receipt. A fault, given here
    or as circuit['fault'], is present in every simulation of this circuit."""
    if (set(parasitics) != set(PARASITICS) or set(targets) != set(TARGETS)
            or not all(0 <= value < math.inf for value in parasitics.values())
            or not all(map(math.isfinite, targets.values()))
            or not all(0 < circuit[key] < math.inf for key in ('vdd', 'vicm', 'ibias_a', 'cload_f'))):
        raise ValueError('parasitics, targets or circuit values are missing, extra, non-finite or out of sign')
    _check_devices(circuit)
    fault, calibrated = _fault(circuit, fault), bool(parasitics['mismatch_sigma'])
    offsets = mismatch(circuit['pair'], parasitics['mismatch_sigma'], corner)
    def run(candidate, rc=parasitics, fault=fault):
        return simulate(candidate, rc, offsets, corner=corner, temperature_c=temperature_c, fault=fault)
    before, repaired, after, levers, iterations = _closed_loop(circuit, targets, run, max_iterations, calibrated)
    severe = dict(parasitics, c_out_par_f=4 * circuit['cload_f'], c_load_par_f=5e-13)
    broken = _closed_loop(circuit, targets, lambda c: run(c, fault='open_mirror'), max_iterations, calibrated)[2]
    controls = [dict(control_id=name, expected='FAIL', observed='FAIL' if judge(measured, targets) else 'PASS',
                     passed=bool(judge(measured, targets))) for name, measured in (
        ('degraded_postpex_fails_before_repair', run(circuit, severe)), ('open_mirror_fault_stays_fail', broken))]
    missed, failed = judge(before, targets), judge(after, targets)
    verdict = 'FAIL' if failed or not all(control['passed'] for control in controls) else 'PASS'
    metrics = {'repair_iterations': iterations, 'ibias_a_after': repaired['ibias_a'],
               'delvto_m1_v': offsets['m1'][0], 'mulu0_m1': offsets['m1'][1]}
    for prefix, measured in (('', after), ('before_', before), ('after_', after), ('open_mirror_', broken)):
        metrics.update({prefix + key: 0.0 if value is None else value for key, value in measured.items()})
        metrics[prefix + 'unity_gain_reached'] = int(measured['gbw_hz'] is not None)  # 0: GBW, PM recorded as 0
    metrics['unity_gain_crossed'] = metrics['unity_gain_reached']  # a second name, kept for callers
    return _seal(case_id='ota5t-postpex-closed-loop', verdict=verdict, metrics=metrics, negative_controls=controls,
                 summary=f'{len(missed)} targets missed before repair, {len(failed)} after; '
                         'fixed-load RC sensitivity test (not layout re-extraction)',
                 consumer_gate='predictive models only; fixed-load RC sensitivity test (not layout re-extraction)',
                 levers=levers or ([] if verdict == 'PASS' else ['no bounded repair move was applied']),
                 limit_ids=[f'limit.{name}' for name in
                            ('analog-examples', 'parasitic-extraction', 'release-40-transistor-library-fit')],
                 circuit=circuit, repaired_circuit=repaired, parasitics=parasitics, targets=targets, corner=corner,
                 temperature_c=temperature_c, fault=fault, failures_before=missed, failures_after=failed,
                 library_sha256=hashlib.sha256(OTA_LIBRARY.read_bytes()).hexdigest())


def double_ntnoi(text):
    """Return a library text with NTNOI doubled in every core model (BSIM4 default 1)."""
    def edit(match):
        block, count = re.subn(r'(?m)^\+ ntnoi=(\S+)$', lambda m: f'+ ntnoi={2 * float(m[1]):.17g}', match[0])
        return block if count else block[:-len('+ )')] + '+ ntnoi=2\n+ )'
    text, count = re.subn(r'(?ms)^\.model (?:zpdk45_)?[np]fet_core\.\d+ [np]mos \($.*?^\+ \)$', edit, text)
    if not count:
        raise ValueError('no core MOS model found to mutate')
    return text


def measure_noise(point, library=NOISE_LIBRARY, corner='tt', freq_hz=NOISE_FREQ_HZ):
    """Drain-current noise at freq_hz and twice that of one core transistor; bias as source-referred magnitudes."""
    text = Path(library).read_text()  # the corner is checked before its name reaches a SPICE directive
    if corner not in generate.CORNERS or f'.lib {corner}' not in text.splitlines() or not 0 < freq_hz < math.inf:
        raise ValueError(f'unknown corner {corner!r}, no such library section, or bad noise frequency {freq_hz!r}')
    p, vgs, vds, l, temperature_c = (point[key] for key in ('polarity', 'vgs', 'vds', 'l', 'temperature_c'))
    if p not in ('n', 'p') or not (0 < vgs <= 1.1 and 0 < vds <= 1.1 and -40 <= temperature_c <= 125):
        raise ValueError(f'unsupported polarity, bias or temperature: {point}')
    w, sign = point.get('w', 1e-6), 1 if p == 'n' else -1
    _check_size('noise device', w, 'w'), _check_size('noise device', l, 'l')
    wrapped = f'.subckt {p}fet_core_x ' in text
    name, model, device = ('x1', f'{p}fet_core_x', 'm.x1.m1') if wrapped else ('m1', f'{p}fet_core', 'm1')
    printed = f'print onoise.{device}.id onoise.{device}.1overf onoise_spectrum'
    commands = ['op', f'print @{device}[gm]',  # with h1 = 1 ohm, v(out) noise is drain-current noise
                *(x for hz in (freq_hz, 2 * freq_hz) for x in (f'noise v(out) vg lin 1 {hz!r} {hz!r} 1', printed))]
    log = _spice(['core MOS noise', f'.lib "{Path(library).resolve()}" {corner}', f'.temp {temperature_c}',
                  f'vd d 0 {sign * vds}', f'vg g 0 dc {sign * vgs} ac 1',
                  f'{name} d g 0 0 {model} w={w:.17g} l={l:.17g}', 'h1 out 0 vd 1'],
                 [*commands, 'alter vd dc=0', 'op', f'print @{device}[gds]'])[0]
    def values(vector, count):
        found = [float(v) for v in re.findall(rf'(?m)^{re.escape(vector)} = (\S+)', log)]
        if len(found) != count or not all(map(math.isfinite, found)):
            raise RuntimeError(f'missing ngspice vector {vector}')
        return found
    thermal, high = (v * v for v in values(f'onoise.{device}.id', 2))
    flicker, total = (values(v, 2)[0] ** 2 for v in (f'onoise.{device}.1overf', 'onoise_spectrum'))
    gm, gd0 = abs(values(f'@{device}[gm]', 1)[0]), abs(values(f'@{device}[gds]', 1)[0])
    if not min(thermal, high, gm, gd0) > 0:
        raise RuntimeError('no active thermal noise at this bias')
    return {'freq_hz': freq_hz, 's_id_thermal_a2_hz': thermal, 's_id_flicker_a2_hz': flicker, 's_id_total_a2_hz': total,
            'flicker_to_thermal': flicker / thermal, 'white_ratio': high / thermal, 'gm_s': gm, 'gd0_s': gd0,
            'gamma': thermal / (4 * 1.380649e-23 * (temperature_c + 273.15) * gd0)}


def _grid_shard(record):  # r38 shard: 90 channel PSDs in A^2/Hz and a passed NTNOI 2x control
    metrics, rows = record['metrics'], record.get('rows')
    low, high, *errors = map(metrics.get, ('gamma_min', 'gamma_max', 'max_sum_rel_err', 'max_transfer_rel_err'))
    sound = (all(type(value) is float for value in (low, high, *errors))  # what the producer needs for its PASS
             and 0 < low <= high and all(0 <= error < 1e-8 for error in errors))
    return ((sound or record['verdict'] != 'PASS') and re.fullmatch(GRID_CASE_ID, record['case_id']) is not None
            and type(rows) is list and len(rows) == metrics.get('points_measured') == 90
            and all(type(row) is dict and type(psd := row.get('channel_floor_a2hz')) is float and psd > 0
                    for row in rows)
            and type(ratio := metrics.get('ntnoi_2x_ratio')) is float and 1.9 <= ratio <= 2.1  # 2x within 5 %
            and any(control['control_id'] == 'ntnoi_2x_thermal_floor_doubles' and control['passed']
                    for control in record['negative_controls']))


def _thermal_family(record):  # refuses a sealed receipt that is not a thermal-noise result
    metrics, kept = record['metrics'], 'waveform_bytes_retained'
    local = (record['case_id'] in NOISE_CASE_IDS and {'s_id_thermal_a2_hz', 'ntnoi_2x_ratio'} <= metrics.keys()
             and NOISE_CONTROL in [control['control_id'] for control in record['negative_controls']])
    required = record if local else metrics  # where this format must state the count: local receipts at top level
    if local and record['verdict'] == 'PASS':  # the live PASS criteria, on each recorded number or interval end
        psd, ratio, white, flicker, worst, freq = (
            tuple(v.values()) if type(v) is dict else (v,) for v in (metrics.get(key, math.nan) for key in (
                's_id_thermal_a2_hz', 'ntnoi_2x_ratio', 'white_ratio', 'flicker_to_thermal',
                'max_flicker_to_thermal_ratio', 'freq_hz')))  # an absent one is NaN and fails
        local = (min(psd) > 0 and all(abs(x - 2.0) <= 0.05 for x in ratio) and all(abs(x - 1) <= 0.05 for x in white)
                 and all(0 <= x < 1 for x in (*flicker, *worst)) and min(freq) >= NOISE_FREQ_FLOOR_HZ)
    zero = required.get(kept) == 0 and all(part.get(kept, 0) == 0 for part in (record, metrics))  # every count stated
    if record['domain'] != 'analog' or not zero or not (local or _grid_shard(record)):
        raise ValueError(f'receipt {record["case_id"]!r} ({record["domain"]}) is not a thermal-noise result')
    return record


def verify_svt_thermal_noise(points=NOISE_POINTS, *, library=NOISE_LIBRARY, corner='tt', receipts=(),
                             mutate=double_ntnoi, freq_hz=NOISE_FREQ_HZ):
    """Measure channel thermal noise (the simulator's own source) and show that it follows NTNOI. PASS also needs
    flicker below it at every point. `receipts` are sealed ones to check too; tests replace `mutate`."""
    if not freq_hz >= NOISE_FREQ_FLOOR_HZ:
        raise ValueError(f'noise frequency {freq_hz!r} Hz is below the 100 MHz floor of the verification')
    points, ingested = list(points), [_thermal_family(load_sealed_receipt(item)) for item in receipts]
    rows = [dict(point, **measure_noise(point, library, corner, freq_hz)) for point in points]  # none: min() refuses
    with tempfile.TemporaryDirectory() as work:
        (control := Path(work, 'ntnoi_control.lib')).write_text(mutate(Path(library).read_text()))
        for point, row in zip(points, rows):
            doubled = measure_noise(point, control, corner, freq_hz)['s_id_thermal_a2_hz']
            row['ntnoi_2x_ratio'] = doubled / row['s_id_thermal_a2_hz']
    keys = ('s_id_thermal_a2_hz', 'gamma', 'flicker_to_thermal', 'white_ratio', 'ntnoi_2x_ratio')
    metrics = {key: {'lower': min(row[key] for row in rows), 'upper': max(row[key] for row in rows)} for key in keys}
    causal = all(abs(row['ntnoi_2x_ratio'] - 2.0) <= 0.05 for row in rows)
    thermal_dominated = all(row['s_id_flicker_a2_hz'] < row['s_id_thermal_a2_hz'] for row in rows)
    good = causal and thermal_dominated and all(abs(row['white_ratio'] - 1) <= 0.05 for row in rows)
    metrics.update(points=len(rows), freq_hz=freq_hz,
                   max_flicker_to_thermal_ratio=max(row['flicker_to_thermal'] for row in rows))
    verdict = 'PASS' if good and all(item['verdict'] == 'PASS' for item in ingested) else 'FAIL'
    control = dict(control_id=NOISE_CONTROL, expected='2.0 within 0.05', passed=causal,
                   observed='{lower:.6f}..{upper:.6f}'.format(**metrics['ntnoi_2x_ratio']))
    return _seal(case_id=NOISE_CASE_IDS[0], verdict=verdict, metrics=metrics, negative_controls=[control],
                 summary=f'channel thermal noise at {len(rows)} bias points',
                 levers=[] if verdict == 'PASS' else ['check NTNOI binding, whiteness, flicker, ingested verdicts'],
                 limit_ids=['limit.checked-transistor-instances'], rows=rows, corner=corner,
                 library_sha256=hashlib.sha256(Path(library).read_bytes()).hexdigest(),
                 ingested_receipt_sha256=[item['sha256'] for item in ingested])
