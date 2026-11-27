# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check installed schematic inputs against their source views."""
from pathlib import Path
from stat import S_ISDIR, S_ISREG

from generators.klayout import release
from generators.symbols import generate as symbols, schematic
from models.fit.hvt import library

LIBRARIES = Path('libs.tech/ngspice')
SYMBOLS = Path('libs.tech/xschem/zpdk45')
BENCHES = LIBRARIES/'testbench/zpdk45'
REQUIRED_LIBRARIES = (
    library.DIRECT, library.GUARDED, 'zpdk45.lib', 'zpdk45_corner.lib',
    'zpdk45_inductor.lib', 'zpdk45_mc.lib', 'zpdk45_passive.lib',
    'zpdk45_thkox.lib', 'zpdk45_varactor.lib',
)


def installed_kit(root):
    missing_kit = 'Missing installed kit at build/pdk (run make pdk)'
    try:
        kit = (root/'build/pdk').resolve(strict=True)
        if not S_ISDIR(kit.stat().st_mode):
            raise AssertionError(missing_kit)
    except (FileNotFoundError, NotADirectoryError) as exc:
        raise AssertionError(missing_kit) from exc
    except (OSError, RuntimeError) as exc:
        raise AssertionError('Cannot inspect installed kit at build/pdk') from exc
    return kit


def validate_file(kit, relative, source, *, copy_to=None):
    path = kit/relative
    label = 'build/pdk/' + relative.as_posix()
    missing = 'Missing installed kit file: ' + label
    try:
        resolved = path.resolve(strict=True)
        if not resolved.is_relative_to(kit):
            raise AssertionError('Installed kit file resolves outside kit: ' + label)
        if not S_ISREG(resolved.stat().st_mode):
            raise AssertionError(missing)
        data = resolved.read_bytes()
    except (FileNotFoundError, NotADirectoryError) as exc:
        raise AssertionError(missing) from exc
    except (OSError, RuntimeError) as exc:
        raise AssertionError('Cannot read installed kit file: ' + label) from exc
    try:
        expected = source.read_bytes()
    except OSError as exc:
        raise AssertionError('Cannot read source view for installed kit file: ' + label) from exc
    if data != expected:
        raise AssertionError('Installed kit file differs from source: ' + label)
    if copy_to is not None:
        # Stage the bytes just checked so consumers use the verified input.
        destination = copy_to/relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(data)


def validate_kit(root, work, *, copy_to=None):
    kit = installed_kit(root)

    # Check required libraries before deriving cases from the source inventory.
    source_dir = root/'models/lib'
    names = set(REQUIRED_LIBRARIES) | {source.name for source in source_dir.glob('*.lib')}
    selected = release.kit_version(root/'tech')
    for name in sorted(names):
        if not release.includes('models/lib/'+name, selected):
            continue
        validate_file(kit, LIBRARIES/name, source_dir/name, copy_to=copy_to)

    expected = work/'expected'
    expected_symbols = symbols.generate(expected, root)
    (expected_symbols/'net_label.sym').write_text(schematic.label_symbol())
    benches = schematic.bench_cases(expected_symbols, root)
    for source in sorted(expected_symbols.iterdir()):
        validate_file(kit, SYMBOLS/source.name, source, copy_to=copy_to)
    expected_benches = expected/BENCHES
    expected_benches.mkdir(parents=True)
    for case, _, command in benches:
        source = expected_benches/case['file']
        source.write_text(schematic.schematic(case, expected_symbols, root, command))
        validate_file(kit, BENCHES/source.name, source, copy_to=copy_to)
    return benches
