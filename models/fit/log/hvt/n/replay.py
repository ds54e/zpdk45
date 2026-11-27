# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Verify the input inventory and confine the fit and all ngspice children."""
import sys

if __name__ == '__main__':
    if sys.version_info[:2] < (3, 12):
        found = '.'.join(str(part) for part in sys.version_info[:3])
        sys.stderr.write(f'Python {found} was found; Python 3.12 or later is required; '
                         'select the pinned interpreter with TOOLS_PREFIX.\n')
        raise SystemExit(2)


def restrict(files, writable, executable):
    """Linux Landlock ABI 3, read and execute by inode, writes only in a fresh run."""
    import ctypes
    import os

    libc = ctypes.CDLL(None, use_errno=True)

    def checked(result):
        if result < 0:
            number = ctypes.get_errno()
            raise OSError(number, os.strerror(number))
        return result

    class PathRule(ctypes.Structure):
        _pack_ = 1
        _fields_ = [('rights', ctypes.c_uint64), ('fd', ctypes.c_int32)]

    # Leave directory listing available to Python's namespace package discovery.
    execute, read, listdir = 1, 4, 8
    rights = (1 << 15) - 1 - listdir
    if checked(libc.syscall(444, 0, 0, 1)) < 3:
        raise RuntimeError('Landlock ABI 3 required')
    mask = ctypes.c_uint64(rights)
    rules = checked(libc.syscall(444, ctypes.byref(mask), ctypes.sizeof(mask), 0))

    def grant(path, access):
        fd = os.open(path, os.O_PATH | os.O_CLOEXEC)
        try:
            checked(libc.syscall(445, rules, 1, ctypes.byref(PathRule(access, fd)), 0))
        finally:
            os.close(fd)

    try:
        for path in files:
            grant(path, read | (execute if path in executable else 0))
        grant(writable, rights & ~execute)
        grant('/dev/null', read | 2)
        checked(libc.prctl(38, 1, 0, 0, 0))  # PR_SET_NO_NEW_PRIVS
        checked(libc.syscall(446, rules, 0))
    finally:
        os.close(rules)


def main():
    # The cache prefix must apply at interpreter startup, including encodings.
    if not (sys.flags.isolated and sys.flags.no_site and sys.dont_write_bytecode
            and sys.pycache_prefix == '/dev/null'):
        raise SystemExit('invoke the pinned interpreter with -ISB -X pycache_prefix=/dev/null')

    import hashlib
    import os
    import tomllib

    def digest(path):
        with open(path, 'rb') as handle:
            return hashlib.file_digest(handle, 'sha256').hexdigest()

    path = os.path
    launcher = path.abspath(__file__)
    here = path.dirname(launcher)
    root = path.abspath(path.join(here, '../../../../..'))
    name = path.relpath(launcher, root)
    with open(path.join(here, 'inputs.toml'), 'rb') as handle:
        manifest = tomllib.load(handle)
    if path.realpath(launcher) != launcher or digest(launcher) != manifest['repo'][name]:
        raise ValueError('changed replay launcher ' + name)

    prefix = path.realpath(os.environ['TOOLS_PREFIX'])
    bases = {'repo': root, 'prefix': prefix, 'system': '/'}
    shim = path.realpath(os.environ['ZPDK45_TMPFILE_SHIM'])
    shim_name = path.basename(shim)
    files = {shim: 'runtime/' + shim_name}
    if digest(shim) != manifest['runtime'][shim_name]:
        raise ValueError('changed temporary-file adapter')
    for label, base in bases.items():
        for name, expected in manifest[label].items():
            source = path.join(base, name)
            # These two binary hashes document the fit installation. Compare
            # the running versions to the lock under confinement, before a deck.
            binary = (label, name) in {('system', 'usr/bin/python3.12'), ('prefix', 'bin/ngspice')}
            if (label, name) == ('system', 'usr/bin/python3.12'):
                source = path.realpath(sys.executable)
            if path.realpath(source) != source or path.commonpath([base, source]) != base:
                raise ValueError(f'noncanonical {label} input {name}')
            # The byte-checked HVT helper verifies repository data after Landlock.
            data = label == 'repo' and (name.endswith('.json') or name.endswith('/SHA256SUMS'))
            if not (binary or data or source == launcher) and digest(source) != expected:
                raise ValueError(f'changed {label} input {name}')
            files[source] = label + '/' + name
    if 'bin/ngspice' not in manifest['prefix'] or 'usr/bin/python3.12' not in manifest['system']:
        raise ValueError('missing runtime binary in HVT inventory')

    parent = path.join(root, 'build/model-fit/hvt/n')
    if path.realpath(parent) != parent:
        raise ValueError('noncanonical HVT build root')
    os.makedirs(parent, exist_ok=True)
    # Create the directory without loading helpers before Landlock.
    run_directory = path.join(parent, 'nominal-' + os.urandom(16).hex())
    os.mkdir(run_directory, 0o700)
    executable = path.join(prefix, 'bin/ngspice')
    # ELF execution also requires execute permission on the dynamic linker.
    interpreter = next(p for p in files if path.basename(p).startswith('ld-linux'))
    restrict(files, run_directory, {executable, interpreter})
    reads = set()

    def audit(event, data):
        if event == 'open' and isinstance(data[0], (bytes, str)):
            source = path.realpath(os.fsdecode(data[0]))
            if source in files:
                reads.add(files[source])
        elif event == 'subprocess.Popen' and data[0] != executable:
            raise PermissionError('only the pinned simulator may be executed')

    sys.addaudithook(audit)

    import argparse
    import json
    from pathlib import Path

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--polarity', choices=['n'], required=True)
    parser.add_argument('--defaults-only', action='store_true')
    args = parser.parse_args()
    output = Path(run_directory)
    print(path.relpath(output, root), flush=True)
    os.chdir(output)
    os.environ.clear()
    os.environ.update(LC_ALL='C', OPENBLAS_NUM_THREADS='1', OMP_NUM_THREADS='1',
                      TMPDIR=run_directory, LD_PRELOAD=shim, SPICE_LIB_DIR=run_directory)
    sys.path[:0] = [root, path.join(prefix, 'lib/python3.12/site-packages')]
    try:
        from models.fit.hvt import inputs
        local = {'models/fit/log/hvt/n/replay.py', 'models/fit/log/hvt/n/solve.py'}
        inputs.verify_inventory({k: v for k, v in manifest['repo'].items() if k not in local}, 'n')
        import numpy as np
        import scipy
        sim, version, ngspice = inputs.start_simulator(executable, output)
        defaults, raw = sim.defaults('n', deck_path=output / 'default.cir')
        (output / 'showmod.log').write_text(raw)
        (output / 'defaults.json').write_text(json.dumps(defaults, indent=2))
        (output / 'versions.json').write_text(json.dumps(
            dict(ngspice=ngspice, banner=version, python=sys.version.split()[0],
                 numpy=np.__version__, scipy=scipy.__version__), indent=2))
        print(f'ngspice {ngspice},', len(defaults), 'numeric BSIM4 defaults', flush=True)
        if not args.defaults_only:
            from models.fit.log.hvt.n.solve import run
            return 0 if run(sim, defaults, output) else 1
    finally:
        (output / 'python-reads.json').write_text(json.dumps(sorted(reads), indent=2))


if __name__ == '__main__':
    raise SystemExit(main())
