<!--
SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
SPDX-License-Identifier: Apache-2.0
-->

# Bootstrap used for the refit

The Python block preserves the exact source from the completed run. The read inventory records its digest.

<!-- REUSE-IgnoreStart -->

```python
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Verify the input inventory and confine the fit and all ngspice children."""
import sys
from pathlib import Path

import argparse
import ctypes
import hashlib
import json
import os
import tempfile
import tomllib

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[4]


def restrict(files, writable, executable):
    """Linux Landlock ABI 3, read and execute by inode, writes only in a fresh run."""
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
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--polarity', choices=['n'], required=True)
    parser.add_argument('--defaults-only', action='store_true')
    args = parser.parse_args()
    if not (sys.flags.isolated and sys.flags.no_site and sys.dont_write_bytecode):
        parser.error('invoke the pinned interpreter with -ISB')
    prefix = Path(os.environ['TOOLS_PREFIX']).resolve()
    bases = {'repo': ROOT, 'prefix': prefix, 'system': Path('/')}
    manifest = tomllib.loads((HERE / 'inputs.toml').read_text())
    shim = Path(os.environ['ZPDK45_TMPFILE_SHIM']).resolve()
    files = {shim: 'runtime/' + shim.name}
    if hashlib.sha256(shim.read_bytes()).hexdigest() != manifest['runtime'][shim.name]:
        raise ValueError('changed temporary-file adapter')
    for label, base in bases.items():
        for name, expected in manifest[label].items():
            path = base / name
            if path.resolve() != path or not path.is_relative_to(base):
                raise ValueError(f'noncanonical {label} input {name}')
            if hashlib.sha256(path.read_bytes()).hexdigest() != expected:
                raise ValueError(f'changed {label} input {name}')
            files[path] = label + '/' + name
    interpreter_path = Path(sys.executable).resolve()
    if files.get(interpreter_path) != 'system/usr/bin/python3.12':
        raise ValueError('an inventoried Python 3.12 interpreter is required')

    parent = ROOT / 'build/model-fit/hvt/n'
    if parent.resolve() != parent:
        raise ValueError('noncanonical HVT build root')
    parent.mkdir(parents=True, exist_ok=True)
    output = Path(tempfile.mkdtemp(dir=parent, prefix='nominal-'))
    executable = prefix / 'bin/ngspice'
    # ELF execution also requires execute permission on the dynamic linker.
    interpreter = next(p for p in files if p.name.startswith('ld-linux'))
    restrict(files, output, {executable, interpreter})
    print(output.relative_to(ROOT), flush=True)
    os.chdir(output)
    os.environ.clear()
    os.environ.update(LC_ALL='C', OPENBLAS_NUM_THREADS='1', OMP_NUM_THREADS='1',
                      TMPDIR=str(output), LD_PRELOAD=str(shim), SPICE_LIB_DIR=str(output))
    sys.path[:0] = [str(ROOT), str(prefix / 'lib/python3.12/site-packages')]
    # Avoid timestamp caches entirely, even for the standard library.
    sys.pycache_prefix = str(output / 'empty-cache')
    reads = set()

    def audit(event, data):
        if event == 'open' and isinstance(data[0], (bytes, str)):
            path = Path(os.fsdecode(data[0])).resolve()
            if path in files:
                reads.add(files[path])
        elif event == 'subprocess.Popen' and data[0] != str(executable):
            raise PermissionError('only the pinned simulator may be executed')

    sys.addaudithook(audit)
    try:
        from env.python_requirement import require_python
        require_python()
        import numpy as np
        import scipy
        from models.fit.hvt import inputs
        from models.fit.spice import Simulator
        repo = manifest['repo']
        if inputs.inventory(inputs.declared('n'), 'n') != {
                k: v for k, v in repo.items() if not k.startswith('models/fit/log/hvt/n/')}:
            raise ValueError('repository inputs differ from the HVT boundary')
        sim = Simulator(option='hvt', scratch=output, execution_log=output / 'executions.jsonl')
        sim.executable = str(executable)
        version = sim.version()
        defaults, raw = sim.defaults('n', deck_path=output / 'default.cir')
        (output / 'showmod.log').write_text(raw)
        (output / 'defaults.json').write_text(json.dumps(defaults, indent=2))
        (output / 'versions.json').write_text(json.dumps(
            dict(ngspice='44.2', banner=version, python=sys.version.split()[0],
                 numpy=np.__version__, scipy=scipy.__version__), indent=2))
        print('ngspice 44.2,', len(defaults), 'numeric BSIM4 defaults', flush=True)
        if not args.defaults_only:
            from models.fit.log.hvt.n.solve import run
            return 0 if run(sim, defaults, output) else 1
    finally:
        (output / 'python-reads.json').write_text(json.dumps(sorted(reads), indent=2))


if __name__ == '__main__':
    raise SystemExit(main())
```

<!-- REUSE-IgnoreEnd -->
