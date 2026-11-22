# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Tool identities derived from the shared environment lock; no native imports."""
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]


def executable(name):
    prefix = Path(os.environ.get('TOOLS_PREFIX', ROOT/'build/tools'))
    # Preserve the entry point: resolving a virtual-environment Python symlink
    # changes its package search path and loses the pinned KLayout wheel.
    return str((prefix/'bin'/name).absolute())


def validate_manifest(root=ROOT):
    from env.lock import load_lock
    pins = {p['name']: p for p in load_lock(Path(root)/'env/tools.lock.json')}
    wheel = {k: pins['klayout-python'][k] for k in ('filename', 'sha256')}
    return {'schema_version': 1, 'tools': {
        'python': {'version': pins['python']['version'], 'version_match': 'major.minor'},
        'klayout': {'version': pins['klayout']['version'], 'wheel': wheel,
                    'application': {'version': pins['klayout']['version']}},
        'netgen': {'version': pins['netgen']['version'], 'binary': executable('netgen')},
    }}


def check_version(actual, expected):
    if actual.strip() != expected:
        raise ValueError('Tool version mismatch: expected ' + expected + ', got ' + actual.strip())


def check_python(data, actual=None):
    actual = actual or '.'.join(map(str, sys.version_info[:3]))
    pin = data['tools']['python']
    if pin.get('version_match') == 'major.minor':
        actual = '.'.join(actual.split('.')[:2])
    check_version(actual, pin['version'])
