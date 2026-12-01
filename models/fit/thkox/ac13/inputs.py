# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Independent frozen-input verification and the fit child's read boundary."""
from hashlib import sha256
from pathlib import Path
import re
from tempfile import mkdtemp

from models.fit.hvt.inputs import ROOT, guard_repository

PACKAGE = 'models/fit/thkox/ac13'
RUN_ROOT = Path('build/model-fit/thkox/ac13')
AC_ROOT = 'models/targets/thkox/ac13'
AC_MANIFEST = f'{AC_ROOT}/SHA256SUMS'
DC_MANIFEST = 'models/targets/thkox/SHA256SUMS'
AC_CRITERIA = 'checks/models/thkox/ac_criteria.py'
DC_CRITERIA = 'checks/models/thkox/criteria.py'
METHOD = f'{PACKAGE}/method.yaml'
LOCK = 'env/tools.lock.json'
MANIFEST_SHA256 = "2bc32c4972af8429cde38ceb2b10eddd3f55060fcdb9b11019e750f760dc8695"
DC_MANIFEST_SHA256 = 'e101dab16b6a47f81fae42b07020683a8db5d24c2c91e97624886317d57aaf8a'
COMMON = {
    AC_CRITERIA, 'checks/models/thkox/ac_grid.py', 'devices/thkox/ac_range.json',
    'devices/thkox/loaded_range.json', 'devices/thkox/nfet_thkox.json',
    'devices/thkox/pfet_thkox.json',
}
FROZEN = COMMON | {f'{AC_ROOT}/{p}-{use}.json' for p in 'np' for use in ('fit', 'holdout')}
SELF_PIN = re.compile(rb'^MANIFEST_SHA256 = "([0-9a-f]{64})"$', re.M)
GENERATORS = ('reference_row', 'reference_table', '_channel', '_calibrate', '_junction', 'JUNCTION')


def fit_table(polarity):
    if polarity not in ('n', 'p'):
        raise ValueError('expected n or p polarity')
    return f'{AC_ROOT}/{polarity}-fit.json'


def dc_table(polarity):
    return f'models/targets/thkox/{polarity}mos.json'


def declared(polarity, root=ROOT):
    packages = ('checks', 'checks/models', 'checks/models/thkox', 'models',
                'models/fit', 'models/fit/hvt', 'models/fit/thkox', PACKAGE, 'env')
    initializers = (f'{package}/__init__.py' for package in packages
                    if (root / package / '__init__.py').exists())
    return tuple(sorted(COMMON | {
        AC_MANIFEST, DC_MANIFEST, DC_CRITERIA, fit_table(polarity), dc_table(polarity),
        'devices/thkox/layout_option.json', 'tech/rules.json', LOCK, 'env/python_requirement.py',
        'models/fit/hvt/inputs.py', METHOD, *initializers,
        *(f'{PACKAGE}/{name}.py' for name in ('__main__', 'inputs', 'bench', 'search')),
    }))


def parse_manifest(content):
    entries = {}
    for line in content.decode('ascii').splitlines():
        match = re.fullmatch(r'([0-9a-f]{64})  (\S+)', line)
        if not match or match[2] in entries:
            raise ValueError('malformed or duplicate fit manifest entry')
        entries[match[2]] = match[1]
    return entries


def verify(polarity, root=ROOT):
    """Authenticate selected bytes without opening any of the other three tables."""
    manifest = (root / AC_MANIFEST).read_bytes()
    if sha256(manifest).hexdigest() != MANIFEST_SHA256:
        raise ValueError('AC manifest digest differs from the independent fit pin')
    ac_index = parse_manifest(manifest)
    if ac_index.keys() != FROZEN:
        raise ValueError('unexpected AC manifest file set')
    dc_manifest = (root / DC_MANIFEST).read_bytes()
    if sha256(dc_manifest).hexdigest() != DC_MANIFEST_SHA256:
        raise ValueError('DC manifest digest differs from the independent fit pin')
    dc_index = parse_manifest(dc_manifest)

    for name in sorted(COMMON | {fit_table(polarity), DC_CRITERIA, dc_table(polarity)}):
        data = (root / name).read_bytes()
        if name == AC_CRITERIA:
            pins = SELF_PIN.findall(data)
            if pins != [MANIFEST_SHA256.encode('ascii')]:
                raise ValueError('expected one matching embedded AC criteria pin')
            data = SELF_PIN.sub(b'MANIFEST_SHA256 = "' + b'0' * 64 + b'"', data)
        index = ac_index if name in ac_index else dc_index
        if sha256(data).hexdigest() != index.get(name):
            raise ValueError(f'frozen fit input digest differs: {name}')


def load(polarity):
    verify(polarity)
    from checks.models.thkox import ac_criteria
    rows, dc = ac_criteria.read_fit(polarity + 'mos')
    calls = []

    def refuse(name):
        def unavailable(*args, **kwargs):
            calls.append(name)
            raise RuntimeError(f'AC target generator is disabled: {name}')
        return unavailable

    for name in GENERATORS:
        setattr(ac_criteria, name, refuse(name))
    return rows, dc, calls


def new_run(mode, polarity):
    parent = ROOT / RUN_ROOT
    parent.mkdir(parents=True, exist_ok=True)
    if parent.resolve() != parent:
        raise ValueError('AC fit run root must be local and cannot traverse symlinks')
    return Path(mkdtemp(prefix=f'{mode}-{polarity}-', dir=parent))


def guard(polarity, output, executable):
    guard_repository(declared(polarity), output, executable)


def diagnostic(exc):
    return str(exc).replace('unlisted HVT fit input or output:', 'unlisted ac13 fit input or output:').replace(
        'symlink in HVT input list', 'symlink in ac13 input list')


def inventory(polarity):
    return {name: sha256((ROOT / name).read_bytes()).hexdigest() for name in declared(polarity)}
