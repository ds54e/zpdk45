# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Launch a fresh pMOS run from the adjacent SHA-256 inventory (Linux x86-64)."""
import argparse
import ctypes
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[4]
PREFIX = Path(os.environ['TOOLS_PREFIX']).resolve()


def resolve(name):
    if name.startswith('$TOOLS_PREFIX/'):
        return PREFIX / name.removeprefix('$TOOLS_PREFIX/')
    if name.startswith('$SYSTEM/'):
        return Path('/') / name.removeprefix('$SYSTEM/')
    return ROOT / name


def restrict(inputs, output, ngspice):
    """Landlock read/execute rules cover native extensions and subprocesses too."""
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
        allow(path, read | (execute if path == ngspice or path.name.startswith('ld-linux') else 0))
    allow(output, rights & ~execute)
    # libc tmpfile() in ngspice uses /tmp even when TMPDIR is set.
    private_tmp = Path(os.environ['HVT_PRIVATE_TMP']).resolve()
    if (not private_tmp.is_relative_to(ROOT / 'build/model-fit/hvt/p')
            or not private_tmp.samefile('/tmp') or any(private_tmp.iterdir())):
        raise ValueError('mount a fresh, empty run scratch directory at /tmp')
    allow(private_tmp, rights & ~execute)
    allow('/dev/null', read | write)
    if libc.prctl(38, 1, 0, 0, 0) != 0:  # PR_SET_NO_NEW_PRIVS
        raise OSError(ctypes.get_errno(), 'prctl')
    call(446, rules, 0)
    os.close(rules)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--polarity', required=True, choices=['p'])
    parser.add_argument('mode', choices=['defaults', 'fit'])
    args = parser.parse_args()
    if not (sys.flags.isolated and sys.flags.no_site and sys.dont_write_bytecode
            and sys.pycache_prefix and sys.version_info[:2] == (3, 12)):
        parser.error('launch pinned Python with -I -S -B and an empty -X pycache_prefix')
    inventory = json.loads((HERE / 'inputs.json').read_text())
    inputs = {}
    for name, expected in inventory['sha256'].items():
        path = resolve(name)
        if not name.startswith('$') and path.resolve() != path:
            raise ValueError('symlink in repository input ' + name)
        if hashlib.sha256(path.read_bytes()).hexdigest() != expected:
            raise ValueError('stale SHA-256 for ' + name)
        inputs[path.resolve()] = name
    parent = ROOT / 'build/model-fit/hvt/p'
    if parent.resolve() != parent:
        raise ValueError('symlinked run directory')
    parent.mkdir(parents=True, exist_ok=True)
    output = Path(tempfile.mkdtemp(dir=parent, prefix='round-2-' + args.mode + '-'))
    exe = (PREFIX / 'bin/ngspice').resolve()
    restrict(inputs, output, exe)
    seen = set()

    def audit(event, arguments):
        if event == 'open' and isinstance(arguments[0], (str, bytes)):
            path = Path(os.fsdecode(arguments[0])).resolve()
            if path.is_relative_to(output) or path == Path('/dev/null'):
                return
            if path not in inputs or arguments[2] & (os.O_WRONLY | os.O_RDWR | os.O_CREAT):
                raise PermissionError('unlisted input or output: ' + path.name)
            seen.add(inputs[path])
        if event == 'subprocess.Popen' and Path(arguments[0]).resolve() != exe:
            raise PermissionError('unlisted executable')
        if event.startswith('socket.connect'):
            raise PermissionError('offline fit')

    sys.addaudithook(audit)
    sys.path[:0] = [str(ROOT), str(PREFIX / 'lib/python3.12/site-packages')]
    os.environ.update(SPICE_SCRIPTS=str(output), HOME=str(output), TMPDIR=str(output),
                      OMP_NUM_THREADS='1', OPENBLAS_NUM_THREADS='1')
    os.chdir(output)
    print(output.relative_to(ROOT), flush=True)
    try:
        from models.fit.hvt import inputs as declared
        verified = declared.inventory(declared.declared('p'), 'p')
        if any(inventory['sha256'][name] != digest for name, digest in verified.items()):
            raise ValueError('HVT input digest mismatch')
        from models.fit.spice import Simulator
        sim = Simulator(option='hvt', scratch=output, execution_log=output / 'executions.jsonl')
        sim.executable = str(exe)
        version = sim.version()
        if args.mode == 'defaults':
            defaults, raw = sim.defaults('p', deck_path=output / 'default.cir')
            (output / 'defaults.json').write_text(json.dumps(defaults, indent=2) + '\n')
            (output / 'showmod.log').write_text(raw)
        else:
            import runpy
            run = runpy.run_path(str(HERE / 'fit.py'))
            run['fit'](sim, output, version)
    finally:
        (output / 'reads.json').write_text(json.dumps(sorted(seen), indent=2) + '\n')

