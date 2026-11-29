# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Resolve the timing views of the installed standard-cell release."""
from dataclasses import dataclass
import json
from pathlib import Path
import re

from generators.digital.liberty.config import ALL_NAMES as SHIPPED_CELLS, CORNERS
from generators.digital.stdcells.generate import ALL_NAMES

LIBERTY_PATH = Path('libs.ref/zpdk45_std/liberty')
PUBLISH = ('python -m generators.digital.liberty.characterize --grid final --cell-set final '
           '--out build/timing-final --publish-final --view default (or --view min --view max)')


class LibraryError(ValueError):
    """The installed or publishable release cannot supply the requested views."""


@dataclass(frozen=True)
class Libraries:
    directory: Path
    record: dict
    files: dict

    def path(self, corner, view='max'):
        if corner not in CORNERS or view not in ('min', 'max'):
            raise ValueError('Unknown Liberty corner or timing mode')
        selected = 'default' if self.record['views'] == ['default'] else view
        return self.directory/self.files[corner, selected]

    def timing(self, corner):
        late = self.path(corner, 'max')
        early = self.path(corner, 'min')
        return (late,) if early == late else (early, late)


def _unique_fields(pairs):
    fields = {}
    for key, value in pairs:
        if key in fields:
            raise LibraryError(f'Duplicate JSON key {key!r} in the Liberty release record.')
        fields[key] = value
    return fields


def _read_inventory(directory):
    try:
        receipt = json.loads((directory/'record.json').read_text(), object_pairs_hook=_unique_fields)
    except FileNotFoundError:
        raise LibraryError(f'Missing Liberty release record. Publish with {PUBLISH}, then run make pdk.') from None
    except LibraryError:
        raise
    except (OSError, ValueError) as exc:
        raise LibraryError('Cannot read the Liberty release record.') from exc
    try:
        schema = receipt['schema']
        names = SHIPPED_CELLS if schema == 2 else tuple(receipt['cell_set']['cells'])
        if names != ALL_NAMES:
            if len(names) == len(ALL_NAMES) and set(names) == set(ALL_NAMES):
                raise LibraryError(
                    'Liberty release inventory and standard-cell views contain the same '
                    f'{len(names)} cells in a different order. Publish with {PUBLISH}.')
            missing = ', '.join(n for n in ALL_NAMES if n not in names) or 'none'
            extra = ', '.join(n for n in names if n not in ALL_NAMES) or 'none'
            raise LibraryError(
                f'Liberty release inventory ({len(names)} cells) differs from standard-cell views '
                f'({len(ALL_NAMES)} cells). Missing from Liberty: {missing}. '
                f'Extra in Liberty: {extra}. Publish with {PUBLISH}.')
    except LibraryError:
        raise
    except (KeyError, TypeError, ValueError) as exc:
        raise LibraryError(f'Invalid Liberty release record: {exc}.') from exc
    return receipt


def install(out, *, root):
    """Check cell order before the generator verifies and installs the release."""
    from generators.digital.liberty import record

    _read_inventory(Path(root)/'liberty')
    try:
        return record.install(out, root=root)
    except ValueError as exc:
        if str(exc) != record.STALE:
            raise
        raise LibraryError(f'{exc} Publish with {PUBLISH}.') from exc


def read(directory):
    """Read and validate the inventory and file map before a consumer starts."""
    directory = Path(directory)
    receipt = _read_inventory(directory)
    try:
        views = receipt['views']
        if (receipt['schema'] != 4 or receipt['cell_set']['name'] != 'final'
                or views not in (['default'], ['min', 'max'])):
            raise ValueError('Unsupported release schema or views')
        from generators.digital.liberty.characterize.config import GRIDS
        grid = GRIDS['final']
        if receipt['grid'] != dict(name='final', slews_ps=list(grid.slews_ps), loads_ff=list(grid.loads_ff)):
            raise ValueError('Invalid final grid')
        files = {}
        for name, entry in receipt['files'].items():
            key = entry['corner'], entry['view']
            if (key in files or not re.fullmatch(r'[A-Za-z0-9_.-]+\.lib', name)
                    or not (directory/name).is_file()):
                raise ValueError('Duplicate, unsafe or missing library file')
            files[key] = name
        if files.keys() != {(corner, view) for corner in CORNERS for view in views}:
            raise ValueError('Incomplete corner and view inventory')
    except (KeyError, TypeError, ValueError) as exc:
        raise LibraryError(f'Invalid Liberty release record: {exc}.') from exc
    return Libraries(directory, receipt, files)
