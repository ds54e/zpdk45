# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Launch a fresh pMOS run from the adjacent SHA-256 inventory (Linux x86-64)."""
import hashlib
import json
import os
import sys


def restrict(inputs, output, ngspice, parent):
    """Landlock read/execute rules cover native extensions and subprocesses too."""
    import ctypes

    libc = ctypes.CDLL(None, use_errno=True)

    def call(number, *args):
        result = libc.syscall(number, *args)
        if result < 0:
            raise OSError(ctypes.get_errno(), os.strerror(ctypes.get_errno()))
        return result

    if os.uname().machine != 'x86_64' or call(444, 0, 0, 1) < 3:
        raise RuntimeError('requires Linux x86-64 and Landlock ABI 3 or later')
    execute, write, read, read_dir = 1, 2, 4, 8
    # Directory enumeration is needed by Python imports and contract discovery.
    rights = ((1 << 15) - 1) & ~read_dir
    rules = call(444, ctypes.byref(ctypes.c_uint64(rights)), 8, 0)

    class Beneath(ctypes.Structure):
        _pack_ = 1
        _fields_ = [('access', ctypes.c_uint64), ('fd', ctypes.c_int)]

    def allow(path, access):
        fd = os.open(path, os.O_PATH | os.O_CLOEXEC)
        try:
            call(445, rules, 1, ctypes.byref(Beneath(access, fd)), 0)
        finally:
            os.close(fd)

    for path in inputs:
        run = path == ngspice or os.path.basename(path).startswith('ld-linux')
        allow(path, read | (execute if run else 0))
    allow(output, rights & ~execute)
    # libc tmpfile() in ngspice uses /tmp even when TMPDIR is set.
    private_tmp = os.path.realpath(os.environ['HVT_PRIVATE_TMP'])
    if (os.path.commonpath([private_tmp, parent]) != parent
            or not os.path.samefile(private_tmp, '/tmp') or os.listdir(private_tmp)):
        raise ValueError('mount a fresh, empty run scratch directory at /tmp')
    allow(private_tmp, rights & ~execute)
    allow('/dev/null', read | write)
    if libc.prctl(38, 1, 0, 0, 0) != 0:  # PR_SET_NO_NEW_PRIVS
        raise OSError(ctypes.get_errno(), 'prctl')
    call(446, rules, 0)
    os.close(rules)


def selected_result(results):
    """Return the completed endpoint, or the start with the best diagnostic."""
    from math import isfinite
    candidates = [r for r in results if r['status'] == 'COMPLETED' and isfinite(r['loss'])]
    if candidates:
        return min(candidates, key=lambda r: r['loss']), True
    observed = (r for r in results if 'best_observed_objective' in r)
    return min(observed, key=lambda r: r['best_observed_objective']['loss'], default=None), False


def result_fields(document):
    """Retain the selection comparisons, their tie order and the winning endpoint."""
    results = document['results']
    winner, completed = selected_result(results)
    fields = []
    for result in results:
        row = {'status': result['status']}
        if row['status'] == 'COMPLETED':
            row['loss'] = result['loss']
        if not completed and 'best_observed_objective' in result:
            row['best_observed_objective'] = {'loss': result['best_observed_objective']['loss']}
        if result is winner:
            row['start'] = result['start']
            endpoint = result if completed else result['best_observed_objective']
            dest = row if completed else row['best_observed_objective']
            for key in ('parameters', 'measurements', 'failed_rows', 'row_residuals',
                        'objective_row_residuals', 'physical', 'physical_residuals', 'residuals', 'loss'):
                dest[key] = endpoint[key]
        fields.append(row)
    return fields


def plan_fields(plan, results):
    for row in results:
        if 'start' in row:
            start = row['start']
            return dict(tools=plan['tools'], starts={start: {
                'defaults_sha256': plan['starts'][start]['defaults_sha256']}})
    return {}


def verification_inputs(location, expected):
    from models.fit.hvt.inputs import field_digest

    def checked(filename, select, *args):
        name = 'models/fit/log/hvt/p/' + filename
        try:
            fields = select(json.loads((location / filename).read_bytes()), *args)
            digest = field_digest(fields)
        except (ValueError, KeyError, TypeError) as exc:
            raise ValueError('invalid verification input ' + name) from exc
        if digest != expected[name]:
            raise ValueError('stale verification input ' + name)
        return fields

    # A later verifier cannot read a field absent from these checked documents.
    results = checked('results.json', result_fields)
    return checked('starts.json', plan_fields, results), results


def main(inventory):
    if not (sys.flags.isolated and sys.flags.no_site and sys.dont_write_bytecode
            and sys.pycache_prefix == '/dev/null' and sys.version_info[:2] == (3, 12)):
        raise SystemExit('launch pinned Python with -ISB -X pycache_prefix=/dev/null')

    path = os.path
    here = path.dirname(path.abspath(__file__))
    root = path.abspath(path.join(here, '../../../../..'))
    prefix = path.realpath(os.environ['TOOLS_PREFIX'])
    local = path.relpath(here, root)
    modes = ('defaults', 'fit', 'verify')
    # Only verification may read the saved start and selection records.
    mode = next((arg for arg in sys.argv[1:] if arg in modes), None)
    if mode == 'verify':
        # Archived optimizer checkpoints are admissible only for remeasurement.
        with open(path.join(here, 'verify-inputs.json'), 'rb') as handle:
            extra = json.load(handle)['sha256']
        if extra.keys() != {path.join(local, name) for name in ('starts.json', 'results.json')}:
            raise ValueError('verification input inventory differs')
        inventory['sha256'].update(extra)
    bases = {'$TOOLS_PREFIX': prefix, '$SYSTEM': '/'}
    inputs = {}
    for name, expected in inventory['sha256'].items():
        label, _, relative = name.partition('/')
        base = bases.get(label)
        source = path.join(base, relative) if base else path.join(root, name)
        if name == '$SYSTEM/usr/bin/python3.12':
            source = sys.executable
        canonical = path.realpath(source)
        if not base and canonical != source:
            raise ValueError('symlink in repository input ' + name)
        # Defer repository data to the field selector under confinement. Only
        # the simulator and running interpreter use lock versions for identity.
        data = not base and (name.endswith('.json') or name.endswith('/SHA256SUMS'))
        if not data and name not in ('$TOOLS_PREFIX/bin/ngspice', '$SYSTEM/usr/bin/python3.12'):
            with open(source, 'rb') as handle:
                if hashlib.file_digest(handle, 'sha256').hexdigest() != expected:
                    raise ValueError('stale SHA-256 for ' + name)
        inputs[canonical] = name

    parent = path.join(root, 'build/model-fit/hvt/p')
    if path.realpath(parent) != parent:
        raise ValueError('symlinked run directory')
    os.makedirs(parent, exist_ok=True)
    # Create the directory without loading helpers before Landlock.
    run_directory = path.join(parent, f'round-3-{mode or "run"}-' + os.urandom(16).hex())
    os.mkdir(run_directory, 0o700)
    exe = path.realpath(path.join(prefix, 'bin/ngspice'))
    restrict(inputs, run_directory, exe, parent)
    seen = set()

    def audit(event, arguments):
        if event == 'open' and isinstance(arguments[0], (str, bytes)):
            source = path.realpath(os.fsdecode(arguments[0]))
            if path.commonpath([source, run_directory]) == run_directory or source == '/dev/null':
                return
            if source not in inputs or arguments[2] & (os.O_WRONLY | os.O_RDWR | os.O_CREAT):
                raise PermissionError('unlisted input or output: ' + path.basename(source))
            seen.add(inputs[source])
        if event == 'subprocess.Popen' and path.realpath(arguments[0]) != exe:
            raise PermissionError('unlisted executable')
        if event.startswith('socket.connect'):
            raise PermissionError('offline fit')

    sys.addaudithook(audit)

    import argparse
    from pathlib import Path

    parser = argparse.ArgumentParser()
    parser.add_argument('--polarity', required=True, choices=['p'])
    parser.add_argument('mode', choices=modes)
    args = parser.parse_args()
    output = Path(run_directory)
    location = Path(here)
    sys.path[:0] = [root, path.join(prefix, 'lib/python3.12/site-packages')]
    os.environ.update(SPICE_SCRIPTS=run_directory, HOME=run_directory, TMPDIR=run_directory,
                      OMP_NUM_THREADS='1', OPENBLAS_NUM_THREADS='1')
    os.chdir(output)
    print(path.relpath(output, root), flush=True)
    try:
        from models.fit.hvt import inputs as declared
        local_inputs = {path.join(local, name) for name in ('guard.py', 'fit.py', 'run.sh')}
        if mode == 'verify':
            local_inputs.update(extra)
        declared.verify_inventory({k: v for k, v in inventory['sha256'].items()
                                   if not k.startswith('$') and k not in local_inputs}, 'p')
        if mode == 'verify':
            plan, results = verification_inputs(location, extra)
        sim, version, _ = declared.start_simulator(exe, output)
        if args.mode == 'defaults':
            defaults, raw = sim.defaults('p', deck_path=output / 'default.cir')
            (output / 'defaults.json').write_text(json.dumps(defaults, indent=2) + '\n')
            (output / 'showmod.log').write_text(raw)
        else:
            import runpy
            run = runpy.run_path(str(location / 'fit.py'))
            if args.mode == 'fit':
                run['fit'](sim, output, version)
            else:

                def defaults_for(start):
                    values, raw = sim.defaults('p', deck_path=output / 'default.cir')
                    (output / 'showmod.log').write_text(raw)
                    return values

                run['verify'](sim, output, plan, results, defaults_for)
    finally:
        (output / 'reads.json').write_text(json.dumps(sorted(seen), indent=2) + '\n')

