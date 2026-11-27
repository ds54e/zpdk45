# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Archived input identities and controls for the current HVT bootstraps."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

# Earlier rounds pinned these versions. Their original bytes are absent from the tree.
# Keep checking their original digests when reading the archived inventories.
ARCHIVED_INPUT_DIGESTS = {
    'generators/pcells/contracts.py': '68e8a9d8144ccbf14a18737bb578468d3587147fd5c38523fc22aae062c32935',
    'generators/pcells/hvt_rules.py': 'a99c72616936b20b5f9990721689f528629ce3e9acdebf2dce585ed921746e56',
    'generators/pcells/mos.py': 'd185704e035f20ab0290ef8aab57ac6473a853c0867c801ab4639d3f48e7dfe6',
    'generators/pcells/tapvia.py': 'a164c2a2654f05a9619a10f63f026246d28b42f25dda14ea6b08b7c15ed6ebdb',
    'models/fit/hvt/__main__.py': '3fa0f4719b449ab0490c11d23ce339c16bf443074e78e8b5fac28eeb5109387e',
    'models/fit/hvt/inputs.py': '905338e9a56677b2518aaf3fefd362d6aa57046652797278d2bfeeb26187fff9',
    'models/fit/spice.py': 'a9c4d089c1da5c8115197b80bdc1525a310f5249620fb6c9a37ae7097f3a6cb3',
    'tech/layers.json': 'dbc676dc2784b55fc593b6fc7ab77ed73417a6a64bf9c58760619aa840e616e9',
    'tech/rules.json': '4ca26413f99d0ec16a96168db05e0c1cb57228a91697fb4f7b085e843ad81370',
}


BOOTSTRAP_PROBE = """
import os
import sys

launcher, polarity = sys.argv[1:]
sys.argv[1:] = []

def reject_early_import(event, args):
    if event == 'import' and args[0] in (
            'argparse', 'pathlib', 'tempfile', 'shutil', 'bz2', 'lzma', 'numpy', 'scipy'):
        raise AssertionError('optional import before Landlock: ' + args[0])

sys.addaudithook(reject_early_import)
scope = {'__file__': launcher, '__name__': 'bootstrap_probe'}
with open(launcher, 'rb') as handle:
    exec(compile(handle.read(), launcher, 'exec'), scope)
restrict = scope['restrict']

def check_restriction(files, output, *args):
    assert os.stat(output).st_mode & 0o777 == 0o700, output
    if polarity == 'p':
        # Stand in for the bind mount. Landlock still confines the real scratch path.
        mount = os.environ['HVT_PRIVATE_TMP']
        os.path.samefile = lambda left, right: (left, right) == (mount, '/tmp')
    restrict(files, output, *args)
    sys.path.insert(0, os.getcwd())
    try:
        import unlisted_hvt_probe
    except PermissionError:
        raise SystemExit(0)
    raise AssertionError('unlisted import succeeded')

scope['restrict'] = check_restriction
if polarity == 'n':
    scope['main']()
else:
    with open(os.path.join(os.path.dirname(launcher), 'inputs.json'), 'rb') as handle:
        scope['main'](scope['json'].load(handle))
raise AssertionError('bootstrap exited before the Landlock probe')
"""


def probe_bootstrap(directory, launcher, *, cache_prefix='/dev/null',
                    python=sys.executable):
    root = Path(directory)
    polarity = launcher.parent.name
    relative = Path('models/fit/log/hvt') / polarity / launcher.name
    target = root / relative
    target.parent.mkdir(parents=True)
    source = launcher.read_bytes()
    target.write_bytes(source)
    (root / 'unlisted_hvt_probe.py').write_text('value = 4\n')
    environment = {**os.environ, 'TOOLS_PREFIX': str(root)}
    launcher_digest = hashlib.sha256(source).hexdigest()
    # Both manifests keep the original binary digests. Copy a simulator
    # with different bytes and use the real strict preflight up to Landlock.
    original = root / 'original-simulator'
    original.write_bytes(b'#!/bin/sh\necho ngspice-44.2\n')
    executable = root / 'bin/ngspice'
    executable.parent.mkdir()
    executable.write_bytes(original.read_bytes() + b'# other build\n')
    executable.chmod(0o755)
    sim_digest = hashlib.sha256(original.read_bytes()).hexdigest()
    interpreter_digest = '0' * 64
    if polarity == 'n':
        shim = root / 'probe-shim.so'
        shim.write_bytes(b'bootstrap fixture, never loaded')
        environment['ZPDK45_TMPFILE_SHIM'] = str(shim)
        linker = root / 'ld-linux-probe'
        linker.touch()
        (target.parent / 'inputs.toml').write_text(
            f'[repo]\n"{relative}" = "{launcher_digest}"\n'
            f'[system]\n"usr/bin/python3.12" = "{interpreter_digest}"\n'
            f'[prefix]\n"bin/ngspice" = "{sim_digest}"\n"{linker.name}" = "{hashlib.sha256(b"").hexdigest()}"\n'
            f'[runtime]\n"{shim.name}" = "{hashlib.sha256(shim.read_bytes()).hexdigest()}"\n')
    else:
        scratch = root / 'build/model-fit/hvt/p/scratch'
        scratch.mkdir(parents=True)
        environment['HVT_PRIVATE_TMP'] = str(scratch)
        (target.parent / 'inputs.json').write_text(
            json.dumps({'sha256': {str(relative): launcher_digest, '$TOOLS_PREFIX/bin/ngspice': sim_digest,
                                   '$SYSTEM/usr/bin/python3.12': interpreter_digest}}))
    arguments = ['-c', BOOTSTRAP_PROBE, str(target), polarity]
    return subprocess.run(
        [python, '-ISB', '-X', f'pycache_prefix={cache_prefix}', *arguments], cwd=root, env=environment,
        text=True, capture_output=True, timeout=10)
