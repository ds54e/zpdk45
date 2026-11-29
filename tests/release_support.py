# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Version inputs for tests of source and installed kits."""
from generators.klayout import release


_CONFIG = release.read(release.ROOT/'tech/kit.json')
OLDER, NEWER = SELECTABLE = tuple(release.selectable_versions(_CONFIG))
DEVELOPMENT = _CONFIG['version']
OLDER_NUMBER, NEWER_NUMBER = map(release.version, SELECTABLE)
SELECT_MESSAGE = f'Select {OLDER} or {NEWER}'

_old_major, _old_minor = OLDER_NUMBER
OBSOLETE = f'{_old_major}.{_old_minor - 1}' if _old_minor else f'{_old_major - 1}.0'
_new_major, _new_minor = NEWER_NUMBER
FUTURE = f'{_new_major}.{_new_minor + 1}'
NONCANONICAL_NEWER = f'{_new_major}.0{_new_minor}'
REFUSED_VERSIONS = (OBSOLETE, FUTURE, NONCANONICAL_NEWER, f'v{NEWER}')

# Historical oxide-free fixtures only. To select this release through the CLI,
# put it in the fixture's pair. The configured older release is OLDER.
THIN_RELEASE = '1.1'
THIN_NUMBER = release.version(THIN_RELEASE)
