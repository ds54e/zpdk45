# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Simulate a five-transistor OTA in ngspice 44.2 and judge it against its targets."""
from pathlib import Path
import argparse, cmath, hashlib, json, math, os, re, shutil, subprocess, sys, tempfile  # before any added path
sys.dont_write_bytecode = True
# Only this call may precede the version guard: the helper comes from the kit named by --pdk wherever the bundle sits,
# and only without it from a checkout around it; every uncaught error of the command exits 2.
sys.path.insert(0, str(__name__ == '__main__' and setattr(sys, 'excepthook', lambda kind, error, _: (
    print(f'cannot run: {kind.__name__}: {error}', file=sys.stderr, flush=True), os._exit(2))) or (
    (early := argparse.ArgumentParser(description=__doc__),
     early.add_argument('--pdk', type=Path, help='installed kit directory (build/pdk)'),
     (early.parse_known_args()[0].pdk or next((root for root in Path(__file__).resolve().parents[3:4]
                                               if (root / 'env').is_dir()), None) or early.error('--pdk is required')
      ).resolve())[-1] if __name__ == '__main__' else Path(__file__).resolve().parents[3])))
from env.python_requirement import require_python
require_python()

# name: (model role, drain, gate, source, body)
DEVICES = {'m1': ('pair', 'load', 'inp', 'tail', '0'), 'm2': ('pair', 'out', 'inn', 'tail', '0'),
           'm3': ('load', 'load', 'load', 'vdd', 'vdd'), 'm4': ('load', 'out', 'load', 'vdd', 'vdd'),
           'm5': ('tail', 'tail', 'bias', '0', '0'), 'm6': ('tail', 'bias', 'bias', '0', '0')}
TARGETS, OP_NAMES = ('gain_db_min', 'gbw_hz_min', 'pm_deg_min', 'headroom_v_min'), ('id', 'gm', 'vds', 'vdsat', 'vgs')


def simulate(circuit, library, corner='tt', temperature_c=27):
    """Return operating points, open-loop gain, unity-gain frequency, phase margin and headroom."""
    if corner not in ('tt', 'ss', 'ff', 'sf', 'fs'):
        raise ValueError(f'unknown corner {corner!r}')
    for role in ('pair', 'load', 'tail'):
        if not re.fullmatch(r'[np]fet_(core|hvt)', circuit[role]['model']):
            raise ValueError(f'unsupported model {circuit[role]["model"]!r}')
    number = lambda value: format(float(value), '.17g')
    deck = ['five-transistor OTA replay', f'.temp {number(temperature_c)}',
            f'.lib "{Path(library).resolve()}" {corner}', f'vdd vdd 0 {number(circuit["vdd"])}',
            f'ib vdd bias dc {number(circuit["ibias_a"])}', f'vip inp 0 dc {number(circuit["vicm"])} ac 0.5',
            f'vin inn 0 dc {number(circuit["vicm"])} ac -0.5', f'cl out 0 {number(circuit["cload_f"])}']
    for name, (role, *nodes) in DEVICES.items():
        model, w, l = (circuit[role][key] for key in ('model', 'w', 'l'))
        deck.append(f'{name} {" ".join(nodes)} {model} w={number(w)} l={number(l)}')
    deck += ['.control', 'set numdgt=17', 'op', *(f'print @{name}[{key}]' for name in DEVICES for key in OP_NAMES),
             'ac dec 100 1 1e11', 'wrdata ac.txt v(out)', 'quit', '.endc', '.end', '']
    prefix = os.environ.get('TOOLS_PREFIX')
    ngspice = shutil.which(os.environ.get('NGSPICE') or (f'{prefix}/bin/ngspice' if prefix else 'ngspice'))
    if not ngspice or not re.search(r'\bngspice-44\.2(?![\w.-])', subprocess.run(
            [ngspice, '-n', '-Dno_spinit', '--version'], capture_output=True, text=True, timeout=10).stdout):
        raise RuntimeError('pinned ngspice 44.2 is required')
    with tempfile.TemporaryDirectory() as work:
        Path(work, 'ota.cir').write_text('\n'.join(deck))
        run = subprocess.run([ngspice, '-n', '-Dno_spinit', '-b', 'ota.cir'], cwd=work, capture_output=True,
                             text=True, timeout=60, env=dict(os.environ, LC_ALL='C', OMP_THREAD_LIMIT='1'))
        log = run.stdout + run.stderr
        if run.returncode or re.search(r'(?im)\b(error|fatal):|could not find|no such|aborted', log):
            raise RuntimeError(f'ngspice failed:\n{log[-2000:]}')
        rows = [list(map(float, line.split())) for line in Path(work, 'ac.txt').read_text().splitlines()]
    printed = re.findall(r'(?m)^@(m\d)\[(\w+)\] = (\S+)', log)
    # ngspice prints vds in the device's own polarity (PMOS forward = +): keep the sign, so reverse bias stays negative.
    op = {name: {key: float(value) if key == 'vds' else abs(float(value)) for owner, key, value in printed
                 if owner == name} for name in DEVICES}
    if any(set(values) != set(OP_NAMES) or not all(map(math.isfinite, values.values())) for values in op.values()):
        raise RuntimeError('incomplete operating point')
    return {**_response([(row[0], complex(row[1], row[2])) for row in rows]), 'devices': op,
            'headroom_v': min(values['vds'] - values['vdsat'] for values in op.values())}


def _response(points):
    """Gain at the lowest frequency; unity crossing and phase margin, or None without one."""
    phase, previous = cmath.phase(low := points[0][1]), points[0]
    result = {'gain_db': None, 'gbw_hz': None, 'pm_deg': None}
    if not abs(low) > 0 or not math.isfinite(abs(low)):
        return result  # No AC response at all: no metrics, not a math domain error.
    result['gain_db'] = 20 * math.log10(abs(low))
    if abs(low) <= 1 or abs(phase) > 0.1:
        return result
    for frequency, value in points[1:]:
        if not all(math.isfinite(x) and x > 0 for x in (previous[0], frequency, abs(previous[1]), abs(value))):
            raise ValueError('nonfinite or zero AC point at unity crossing')  # Never a ZeroDivisionError.
        step = cmath.phase(value / previous[1])
        if abs(value) <= 1:
            t = math.log(abs(previous[1])) / math.log(abs(previous[1]) / abs(value))
            result['gbw_hz'] = previous[0] * (frequency / previous[0]) ** t
            result['pm_deg'] = 180 + math.degrees(phase + t * step)
            break
        phase, previous = phase + step, (frequency, value)
    return result


def judge(measured, targets):
    """Return the list of missed targets; an empty list is a PASS."""
    if set(targets) != set(TARGETS):
        raise ValueError(f'targets must be exactly {TARGETS}')
    named = ((key.removesuffix('_min'), minimum) for key, minimum in targets.items())
    return [f'{name}={measured[name]} below {minimum}' for name, minimum in named  # "not >=" also refuses NaN
            if measured[name] is None or not measured[name] >= minimum]


def main():
    here = Path(__file__).resolve().parent
    library = (early.parse_args().pdk or early.error('--pdk is required')) / 'models/lib/v40/zpdk45_v40_corner.lib'
    manifest = json.loads((here / 'manifest.json').read_bytes())
    for path, digest in [(library, manifest['library_sha256']),
                         *((here / name, value) for name, value in manifest['files'].items())]:
        if hashlib.sha256(path.read_bytes()).hexdigest() != digest:
            raise ValueError(f'{path.name} differs from the bundle manifest')
    ok = True
    for name in ('nominal', 'fault', 'repaired'):
        case = json.loads((here / f'{name}.json').read_bytes())
        measured = simulate(case['circuit'], library, case['corner'], case['temperature_c'])
        failures, recorded = judge(measured, case['targets']), case['recorded']
        result = {'verdict': 'FAIL' if failures else 'PASS', 'failures': failures, 'reproduced': all(
            measured[key] is not None and math.isclose(measured[key], value, rel_tol=1e-3, abs_tol=1e-5)
            for key, value in recorded.items()), **{key: measured[key] for key in recorded}}
        ok &= result['reproduced'] and result['verdict'] == case['expect']
        print(name, json.dumps(result, sort_keys=True))
    return 0 if ok else 1


if __name__ == '__main__':
    raise SystemExit(main())
