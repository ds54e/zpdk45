# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Minimal schema-4 file inventories for script and path tests."""
import json

from generators.digital.liberty.characterize.config import GRIDS
from generators.digital.liberty.config import CORNERS, FINAL_CELLS


def file_inventory(directory, views=('default',)):
    directory.mkdir(parents=True, exist_ok=True)
    grid = GRIDS['final']
    files = {}
    for corner in CORNERS:
        for view in views:
            # Readers must use the file map, even with different file names.
            name = f'recorded-{corner}-{view}.lib'
            (directory/name).touch()
            files[name] = dict(corner=corner, view=view)
    record = dict(schema=4, cell_set=dict(name='final', cells=list(FINAL_CELLS)),
                  views=list(views), grid=dict(name='final', slews_ps=list(grid.slews_ps),
                                              loads_ff=list(grid.loads_ff)), files=files)
    (directory/'record.json').write_text(json.dumps(record))
    return record
