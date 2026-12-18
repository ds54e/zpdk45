# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Bounded flat rectangular GDS adapter for the greedy fill engine.

Native geometry is imported only in the isolated command process. Policies
below are project resource limits, not physical rule values.
"""
from decimal import Decimal
from fractions import Fraction
import json
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from env.python_requirement import require_python
if __name__ == '__main__':
    require_python()

from generators.fill import FillEngine, MAX_INPUT_RECTS, _number
from generators.klayout.generate import load_tech
from generators.klayout.manifest import check_python, check_version, validate_manifest

MAX_SIDE_NM = 100_000
MAX_FILE_BYTES = 16 * 1024 * 1024
MAX_SHAPES = 100_000

# Only these fixed tokens cross the isolated reader's diagnostic boundary.
REFUSALS = {
    'FILE_SIZE': 'Layout exceeds the supported file size',
    'DATABASE_UNIT': 'Layout database unit differs from technology',
    'HIERARCHY': 'Fill requires one flat cell',
    'TOP_CELL': 'Top cell does not match',
    'SHAPE_COUNT': 'Layout exceeds the supported shape count',
    'UNKNOWN_PURPOSE': 'Layout contains an unknown layer or purpose',
    'EXISTING_FILL': 'Layout already contains fill',
    'RECTANGLE': 'Fill requires rectangular geometry',
    'BOUNDARY': 'Layout needs a nonempty drawing boundary',
    'EXTENT': 'Layout exceeds the supported extent',
    'KEEPOUTS': 'Keepouts must be on-grid rectangles in nm',
    'INPUT_COUNT': 'Layout exceeds the supported input rectangle count',
    'OFF_GRID': 'Selected metal coordinates must lie on GRID.1',
    'ZERO_AREA': 'Selected metal rectangles must have positive area',
    'READER_FAILURE': 'Fill reader could not process input within its contract',
}


class ReaderRefusal(ValueError):
    pass


class PlacementBounds(tuple):
    """Grid-aligned placement bounds and the exact density boundary in DBU."""

    def __new__(cls, drawing, grid):
        x0, y0, x1, y1 = drawing
        bounds = super().__new__(cls, (-(-x0 // grid) * grid, -(-y0 // grid) * grid,
                                       (x1 // grid) * grid, (y1 // grid) * grid))
        bounds.drawing = drawing
        return bounds


class GdsFillEngine(FillEngine):
    """Use database units for exact areas while retaining the metal grid."""

    def __init__(self, unit):
        super().__init__()
        unit_pm = unit * 1000
        if unit_pm.denominator != 1 or unit_pm <= 0 or self.grid_pm % unit_pm:
            raise ReaderRefusal('DATABASE_UNIT')
        self.metal_grid_dbu = self.grid_pm // unit_pm
        self.grid_pm = int(unit_pm)

    def _units(self, value, name, positive=False):
        units = super()._units(value, name, positive)
        if units % self.metal_grid_dbu:
            raise ValueError(f'{name}: off GRID.1')
        return units

    def _rectangle(self, rect, name):
        if name == 'die' and isinstance(rect, PlacementBounds):
            return rect
        return super()._rectangle(rect, name)

    def _windows(self, die, size, step):
        return super()._windows(die.drawing, size, step)


def layer_selection(names, doc):
    available = {l['name']: l for l in doc['layers.json']['layers']
                 if l['name'].startswith('metal') and 'fill' in l['purposes']}
    if not names or len(set(names)) != len(names) or any(n not in available for n in names):
        raise ValueError('Select distinct supported metal layers')
    return [available[n] for n in names]


def validate_region(engine, region, unit=None):
    if not isinstance(region, (list, tuple)) or len(region) != 4:
        raise ReaderRefusal('BOUNDARY')
    if unit is None:
        unit = Fraction(str(load_tech()['layers.json']['database_unit_nm']['value']))
    dbu_nm = Decimal(unit.numerator) / unit.denominator
    try:
        coordinates = tuple(_number(value, 'region') for value in region)
    except ValueError:
        raise ReaderRefusal('BOUNDARY') from None
    if coordinates[0] >= coordinates[2] or coordinates[1] >= coordinates[3]:
        raise ReaderRefusal('BOUNDARY')
    try:
        if any(coordinates[i+2] - coordinates[i] > MAX_SIDE_NM for i in (0, 1)):
            raise ReaderRefusal('EXTENT')
        counts = tuple(value // dbu_nm for value in coordinates)
    except ArithmeticError:
        raise ReaderRefusal('EXTENT') from None
    if any(count * dbu_nm != value for count, value in zip(counts, coordinates)):
        raise ReaderRefusal('BOUNDARY')
    return PlacementBounds(tuple(map(int, counts)), engine.grid_pm // (unit * 1000))


def validate_metal(engine, rect):
    if rect[0] == rect[2] or rect[1] == rect[3]:
        raise ReaderRefusal('ZERO_AREA')
    try:
        engine._rectangle(rect, 'metal')
    except ValueError:
        raise ReaderRefusal('OFF_GRID') from None


def add_fill(job):
    import importlib.metadata
    manifest = validate_manifest()
    check_python(manifest)
    check_version(importlib.metadata.version('klayout'), manifest['tools']['klayout']['version'])
    import klayout.db as db
    source = Path(job['layout'])
    if source.stat().st_size > MAX_FILE_BYTES:
        raise ReaderRefusal('FILE_SIZE')
    doc = load_tech()
    selected = layer_selection(job['layers'], doc)
    ly = db.Layout(); ly.read(str(source))
    unit = Fraction(str(ly.dbu))*1000
    if unit != Fraction(str(doc['layers.json']['database_unit_nm']['value'])):
        raise ReaderRefusal('DATABASE_UNIT')
    tops = list(ly.top_cells())
    if len(tops) != 1 or ly.cells() != 1 or tops[0].child_cells():
        raise ReaderRefusal('HIERARCHY')
    cell = tops[0]
    if job['top'] is not None and job['top'] != cell.name:
        raise ReaderRefusal('TOP_CELL')
    definitions = doc['layers.json']['layers']
    known = {(l['gds_layer'], dt) for l in definitions for dt in l['purposes'].values()}
    drawings = {(l['gds_layer'], l['purposes']['drawing']) for l in definitions}
    fill_pairs = {(l['gds_layer'], l['purposes']['fill']) for l in definitions if 'fill' in l['purposes']}
    metal_pairs = {(l['gds_layer'], l['purposes']['drawing']): l['name'] for l in selected}
    rects = {l['name']: [] for l in selected}
    bbox = None
    shapes = 0
    for index in ly.layer_indexes():
        info = ly.get_info(index); pair = (info.layer, info.datatype)
        for shape in cell.shapes(index).each():
            shapes += 1
            if shapes > MAX_SHAPES:
                raise ReaderRefusal('SHAPE_COUNT')
            if pair not in known:
                raise ReaderRefusal('UNKNOWN_PURPOSE')
            if pair in fill_pairs:
                raise ReaderRefusal('EXISTING_FILL')
            if shape.is_text():
                continue
            if not shape.is_box() and not (shape.is_polygon() and shape.polygon.is_box()):
                raise ReaderRefusal('RECTANGLE')
            box = shape.bbox()
            if pair in drawings and box.width() > 0 and box.height() > 0:
                bbox = box if bbox is None else bbox + box
            if pair in metal_pairs:
                rects[metal_pairs[pair]].append([float(v*unit) for v in (box.left,box.bottom,box.right,box.top)])
    if bbox is None or bbox.empty():
        raise ReaderRefusal('BOUNDARY')
    region = [float(v*unit) for v in (bbox.left,bbox.bottom,bbox.right,bbox.top)]
    metal_engine = FillEngine()
    engine = GdsFillEngine(unit)
    bounds = validate_region(metal_engine, region, unit)
    keepouts = job['keepouts']
    if not isinstance(keepouts, list):
        raise ReaderRefusal('KEEPOUTS')
    if sum(map(len,rects.values())) + len(keepouts) > MAX_INPUT_RECTS:
        raise ReaderRefusal('INPUT_COUNT')
    for rect in keepouts:
        try:
            metal_engine._rectangle(rect, 'keepout')
        except (ValueError, ArithmeticError):
            raise ReaderRefusal('KEEPOUTS') from None
    for rectangles in rects.values():
        for rect in rectangles:
            validate_metal(metal_engine, rect)
    records = []
    for layer in selected:
        name = layer['name']; ranges = metal_engine.parameter_ranges(name)
        before = engine.density(name, rects[name], bounds)
        tiles, after = engine.fill(name, rects[name], bounds,
                                  ranges['tile_nm'][1], ranges['gap_nm'][0], keepouts=keepouts)
        # Never claim that a greedy deficit proves impossibility. Show exactly
        # the affected windows and which explicit keepouts intersect them.
        for entry in after:
            w = entry['window_nm']
            entry['keepouts_nm'] = [r for r in keepouts if r[0]<w[2] and r[2]>w[0] and r[1]<w[3] and r[3]>w[1]]
            if entry['below_minimum'] and any(r[0]<=w[0] and r[1]<=w[1] and r[2]>=w[2] and r[3]>=w[3] for r in keepouts):
                entry['fill_status'] = 'explicit_keepout_covers_window'
        index = ly.layer(layer['gds_layer'], layer['purposes']['fill'])
        for tile in tiles:
            cell.shapes(index).insert(db.Box(*(int(Fraction(str(v))/unit) for v in tile)))
        records.append(dict(layer=name, input_rectangles=len(rects[name]), fill_shapes=len(tiles), before=before, after=after))
    report = dict(region_nm=region, method='greedy geometric rectangle fill', layers=records)
    options = db.SaveLayoutOptions(); options.gds2_write_timestamps = False
    ly.write(job['output'], options)
    Path(job['report']).write_text(json.dumps(report, indent=2, sort_keys=True, allow_nan=False)+'\n')


if __name__ == '__main__':
    try:
        add_fill(json.loads(Path(sys.argv[1]).read_text()))
    except ReaderRefusal as error:
        print(str(error), file=sys.stderr)
        raise SystemExit(2) from None
    except (ValueError, OSError, RuntimeError, KeyError, TypeError, ImportError):
        # No tool output, path or GDS text crosses the public diagnostic boundary.
        print('READER_FAILURE', file=sys.stderr)
        raise SystemExit(2) from None
