# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""The kit's interpreter requirement; keep this helper compatible with Python 3.6."""
import sys


def require_python(version=None):
    """Refuse before loading kit code; an explicit version supports fast controls."""
    version = sys.version_info if version is None else version
    if tuple(version[:2]) < (3, 12):
        found = '.'.join(str(part) for part in version[:3])
        sys.stderr.write(
            'Python ' + found + ' was found; Python 3.12 or later is required; '
            'select the tool prefix\'s Python with TOOLS_PREFIX or PYTHON, '
            'or use the container.\n')
        raise SystemExit(2)


if __name__ == '__main__':
    require_python()
