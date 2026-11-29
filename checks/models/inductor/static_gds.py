# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Keep the saved spiral hierarchy independent of the registered library."""


class LiveSpiralCellError(AssertionError):
    def __init__(self, path, cell_name):
        self.cell_name = cell_name
        super().__init__(f'{path}: GDS restored live spiral cell {cell_name!r}')


def write_static_gds(db, layout, path):
    options = db.SaveLayoutOptions()
    options.write_context_info = False
    layout.write(str(path), options)


def read_static_gds(db, path):
    layout = db.Layout()
    layout.read(str(path))
    for cell in layout.each_cell():
        if cell.is_pcell_variant() or cell.is_library_cell():
            raise LiveSpiralCellError(path, cell.name)
    return layout
