# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check installed schematic and spiral DC bench inputs against their source views."""
from pathlib import Path
from stat import S_ISDIR, S_ISREG

from generators.klayout import release
from generators.symbols import generate as symbols, schematic, testbench
from models.fit.hvt import library
from models.mc import generate as mc_generate
from models.passive import generate as passive_generate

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


def _installed_version(kit):
    marker = kit/'tech/kit.json'
    unreadable = 'Cannot read installed kit file: build/pdk/tech/kit.json'
    try:
        if not marker.resolve().is_relative_to(kit):
            raise AssertionError('Installed kit file resolves outside kit: build/pdk/tech/kit.json')
        if marker.parent.is_symlink() and not marker.parent.is_dir():
            raise AssertionError(unreadable)
        mode = marker.lstat().st_mode
    except FileNotFoundError:
        # Only an absent marker permits raw comparison. kit_version would use the checkout.
        return None
    except (OSError, RuntimeError) as exc:
        raise AssertionError(unreadable) from exc
    if not S_ISREG(mode):
        raise AssertionError(unreadable)
    return release.kit_version(marker.parent)


def _library_bytes(kit, source, selected):
    """Use the checkout selection for a whole kit and the installed release for a single file."""
    # Renderers can reconstruct the library even when its source view is missing.
    raw = source.read_bytes()
    if selected is None:
        selected = _installed_version(kit)
    if selected is not None and selected >= (6, 0):
        root = source.parents[2]
        if source.name == library.DIRECT:
            return library.render(root, kit_version=selected)[source.name].encode('ascii')
        if source.name == 'zpdk45_mc.lib':
            return mc_generate.render(root=root, kit_version=selected).encode('ascii')
        if source.name == 'zpdk45_passive.lib':
            return passive_generate.render(root=root, kit_version=selected).encode('ascii')
    return raw


def validate_file(kit, relative, source, *, copy_to=None):
    """Compare an installed file with a source path or rendered bytes."""
    _validate_file(kit, relative, source, copy_to=copy_to, selected=None)


def _validate_file(kit, relative, source, *, copy_to, selected):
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
    unreadable = 'Cannot read source view for installed kit file: ' + label
    try:
        if isinstance(source, bytes):
            expected = source
        elif not source.is_file():
            raise AssertionError(unreadable)
        elif (relative.parent == LIBRARIES
              and source.parent.name == 'lib' and source.parent.parent.name == 'models'):
            expected = _library_bytes(kit, source, selected)
        else:
            expected = source.read_bytes()
    except OSError as exc:
        raise AssertionError(unreadable) from exc
    if data != expected:
        raise AssertionError('Installed kit file differs from source: ' + label)
    if copy_to is not None:
        # Stage the bytes just checked so consumers use the verified input.
        destination = copy_to/relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(data)


def check_spiral_deck_exchange(kit, control, expected, default, maximum):
    for relative in (default, maximum):
        validate_file(kit, relative, expected/relative, copy_to=control)
    path = control/default
    original = path.read_bytes()
    diagnosis = 'Installed kit file differs from source: build/pdk/' + default.as_posix()
    try:
        path.write_bytes((control/maximum).read_bytes())
        try:
            validate_file(control, default, expected/default)
        except AssertionError as exc:
            if str(exc) != diagnosis:
                raise
        else:
            raise AssertionError('Spiral deck exchange escaped detection: ' + default.as_posix())
    finally:
        path.write_bytes(original)
    validate_file(control, default, expected/default)
    print(f'{diagnosis} (exchange control), restored and verified')


def validate_spiral_decks(root, kit, expected, benches, *, copy_to=None):
    cases = [(case['section'], meta['geometry_label'], case)
             for case, meta, _ in benches if meta['contract'] == 'ind_spiral']
    required = {(section, geometry) for section in ('typ', 'high', 'low')
                for geometry in ('default', 'maximum_span_turns')}
    identities = [(section, geometry) for section, geometry, _ in cases]
    if len(identities) != len(required) or set(identities) != required:
        raise AssertionError(f'Expected one spiral DC case per section and geometry, got {identities}')

    contract = symbols.all_contracts(root)['ind_spiral']
    library_path = (LIBRARIES/'zpdk45_inductor.lib').as_posix()
    paths = {}
    for section, geometry, case in cases:
        # Render the standalone deck directly for its installed name and library operand.
        relative = BENCHES/f'ind_spiral__{section}__{geometry}__dc_current.cir'
        values = case['instances'][0]['values']
        deck, _ = testbench.passive_deck(contract, values, library_path, section, root)
        source = expected/relative
        source.write_bytes(deck.encode('ascii'))
        validate_file(kit, relative, source, copy_to=copy_to)
        paths[section, geometry] = relative
    check_spiral_deck_exchange(kit, expected.parent/'spiral-deck-control', expected,
                               paths['typ', 'default'], paths['typ', 'maximum_span_turns'])


def validate_kit(root, work, *, copy_to=None):
    kit = installed_kit(root)

    # Check required libraries before deriving cases from the source inventory.
    source_dir = root/'models/lib'
    names = set(REQUIRED_LIBRARIES) | {source.name for source in source_dir.glob('*.lib')}
    selected = release.kit_version(root/'tech')
    for name in sorted(names):
        if not release.includes('models/lib/'+name, selected):
            continue
        source = schematic.thkox_library_source(root) if name == 'zpdk45_thkox.lib' else source_dir/name
        if name == 'zpdk45_thkox.lib' and source.parent != source_dir:
            if release.read(kit/'tech/kit.json')['version'] != release.read(root/'tech/kit.json')['version']:
                raise AssertionError('Installed thick-oxide kit release differs from the selection')
            validate_file(kit, Path(release.AC_RANGE), root/release.AC_RANGE)
        _validate_file(kit, LIBRARIES/name, source, copy_to=copy_to, selected=selected)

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
    if release.includes('devices/ind_spiral.json', selected):
        validate_spiral_decks(root, kit, expected, benches, copy_to=copy_to)
    return benches
