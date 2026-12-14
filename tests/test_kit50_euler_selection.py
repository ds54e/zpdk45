# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Standard-cell profile selection, the flow wiring and the cold-start receipt, on staged kits."""
import ast
from decimal import Decimal
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import struct
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from checks.evidence_schema import validate_receipt
from checks.kit import cold_start_ux as ux
from generators.digital import library
from generators.digital.flow import kit_select, run as flow_run
from generators.digital.library import EULER_AXES, EULER_GRID, EULER_TEMPLATES, LibraryError, check_euler_timing
from generators.digital.stdcells.euler_v2 import NAMES as EULER_NAMES
from generators.digital.stdcells.generate import ALL_NAMES
from generators.digital.stdcells.gds import _real

ROOT = Path(__file__).resolve().parents[1]
LIBRARY = Path('libs.ref/zpdk45_std')
NEW_CELLS = ('FA_X1', 'SDFFR_X1')
EULER_ONLY = ('CLKBUF_X4', *NEW_CELLS)         # the cells the 5.0 inventory adds to the 4.5 one
PIN_MACRO = (
    'MACRO INV_X1\n  CLASS CORE ;\n  ORIGIN 0 0 ;\n  SIZE 0.76 BY 1.4 ;\n  SITE core ;\n  PIN A\n'
    '    DIRECTION INPUT ;\n    USE SIGNAL ;\n    PORT\n      LAYER metal1 ;\n      RECT 0.1 0.2 0.3 0.4 ;\n    END\n'
    '  END A\n  PIN Y\n  END Y\n  OBS\n    LAYER metal1 ;\n    RECT 0 0 0.1 0.1 ;\n  END\nEND INV_X1\n')
SITE_LEF = 'SITE zpdk45_core\n  CLASS CORE ;\n  SIZE 0.76 BY 1.4 ;\nEND zpdk45_core\n'
TECH_LEF = (
    'VERSION 5.8 ;\nBUSBITCHARS "[]" ;\nDIVIDERCHAR "/" ;\nUNITS\n  DATABASE MICRONS 1000 ;\nEND UNITS\n'
    'MANUFACTURINGGRID 0.005 ;\nLAYER metal1\n  TYPE ROUTING ;\n  DIRECTION HORIZONTAL ;\n  PITCH 0.2 ;\n'
    '  WIDTH 0.1 ;\nEND metal1\nSITE core\n  CLASS CORE ;\n  SIZE 0.76 BY 1.4 ;\nEND core\n')
LEGACY_CELLS = tuple(ALL_NAMES)
EULER_CELLS = tuple(dict.fromkeys((*ALL_NAMES, *EULER_NAMES)))
CORNER_TAGS = ('tt', 'ss', 'ff')
CLI_FILES = ('tools/zpdk45_cli.py', 'tools/code_budget_gate.py', 'tools/strict_io.py',
             'env/python_requirement.py', 'checks/evidence_schema.py', 'models/capabilities.json', 'docs/limits.md',
             'generators/zprobe/__init__.py', 'generators/zprobe/schema.py')
SIX = ('capabilities_clean', 'profile_newer', 'profile_older', 'older_has_no_newer_only_files',
       'round_trip_identical', 'profile_newer_again')
SET_VERSION = (
    "import json, sys\nfrom pathlib import Path\n"
    "marker = Path('tech/kit.json')\nconfig = json.loads(marker.read_text())\n"
    "config['version'] = sys.argv[1]\n"
    "marker.write_text(json.dumps(config, indent=2, sort_keys=True) + '\\n')\n")
PDK = (       # builds into an existing directory, like `make pdk`; `prune` removes later-release outputs
    "import json, shutil, sys\nfrom pathlib import Path\n"
    "out = Path(sys.argv[sys.argv.index('--out') + 1])\n"
    "tag = json.loads(Path('tech/kit.json').read_text())['version']\n"
    "shutil.copytree(Path('.staged')/tag, out, dirs_exist_ok=True)\n"
    "mine = {p.relative_to(Path('.staged')/tag) for p in (Path('.staged')/tag).rglob('*') if p.is_file()}\n"
    "for other in Path('.staged').iterdir():\n"
    "    for p in other.rglob('*'):\n"
    "        r = p.relative_to(other)\n"
    "        if PRUNE and p.is_file() and r not in mine:\n            (out/r).unlink(missing_ok=True)\n"
    "(out/'tech').mkdir(exist_ok=True)\n(out/'tech/kit.json').write_text(json.dumps({'version': tag}))\n")


def record(kind, form, body=b''):
    return struct.pack('>HBB', 4 + len(body), kind, form) + body


def gds_text(value):
    data = value.encode()
    return data + b'\0' * (len(data) % 2)


def gds(tag, cell, element=True):
    """A small, drawable GDSII stream (one structure with one box) that defines `cell`; the flow's loader reads it."""
    box = struct.pack('>10i', 0, 0, 100, 0, 100, 100, 0, 100, 0, 0)
    drawing = (record(8, 0), record(13, 2, b'\x00\x01'), record(14, 2, b'\x00\x00'), record(16, 3, box),
               record(17, 0)) if element else ()
    return b''.join((record(0, 2, b'\x00\x03'), record(1, 2, bytes(24)), record(2, 6, gds_text(tag)),
                     record(3, 5, _real(0.001) + _real(1e-9)), record(5, 2, bytes(24)),
                     record(6, 6, gds_text(cell)), *drawing, record(7, 0), record(4, 0)))


def lef_macro(cell):
    """A macro with the pins A and Y, the ports of the fixture's CDL definition."""
    return f'MACRO {cell}\n  SIZE 0.76 BY 1.4 ;\n  PIN A\n  END A\n  PIN Y\n  END Y\nEND {cell}\n'


def liberty(cells, tag, corner='tt'):
    """A Liberty text that states its corner's nominal voltage and temperature, like the generator's files."""
    from generators.digital.liberty.config import CORNERS
    volts, celsius, _ = CORNERS[corner]
    scales = ('  time_unit : "1ns";\n  capacitive_load_unit (1, pf);\n  voltage_unit : "1V";\n'
              + ''.join(map(template, EULER_TEMPLATES)))
    return (f'library ("{tag}") {{\n  nom_voltage : {volts:g};\n  nom_temperature : {celsius};\n' + scales
            + ''.join(f'  cell ({c}) {{\n    area : 1.064;\n  }}\n' for c in cells) + '}\n').encode()


def template(name):
    """One shared table template of a 5.0 timing file."""
    lines = []
    for i, variable in enumerate(EULER_TEMPLATES[name], 1):
        points = ', '.join(str(Decimal(str(point)).scaleb(-3)) for point in EULER_GRID[EULER_AXES[variable]])
        lines.append(f'    variable_{i} : {variable};\n    index_{i} ("{points}");\n')
    kind = 'power_lut_template' if name.startswith('power') else 'lu_table_template'
    return f'  {kind} ({name}) {{\n' + ''.join(lines) + '  }\n'


def cell_files(cells, tag):
    """The four views of a library as {relative path: bytes}; the Liberty record lists exactly `cells`."""
    libs = {f'zpdk45_std__{corner}.lib': liberty(cells, f'{tag} {corner}', corner) for corner in CORNER_TAGS}
    from generators.digital.liberty.characterize.config import GRIDS
    grid = GRIDS['final']
    record_json = {'schema': 4, 'cell_set': {'name': 'final', 'cells': list(cells)}, 'views': ['default'],
                   'grid': {'name': 'final', 'slews_ps': list(grid.slews_ps), 'loads_ff': list(grid.loads_ff)},
                   'files': {name: {'corner': name.split('__')[1][:2], 'view': 'default',
                                    'sha256': hashlib.sha256(data).hexdigest()} for name, data in libs.items()}}
    files = {LIBRARY/'lef/zpdk45_std.lef': (SITE_LEF + ''.join(lef_macro(c) for c in cells)).encode(),
             LIBRARY/'cdl/zpdk45_std.cdl': ''.join(f'.SUBCKT {c} A Y\n.ENDS\n' for c in cells).encode(),
             LIBRARY/'liberty/record.json': json.dumps(record_json).encode()}
    files.update({LIBRARY/'liberty'/name: data for name, data in libs.items()})
    files.update({LIBRARY/'gds'/(c + '.gds'): gds(tag, c) for c in cells})
    return files


def add_cli(root):
    """Give a kit its own capabilities command and registry, copied from this checkout."""
    for name in CLI_FILES:
        (Path(root)/name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT/name, Path(root)/name)
    return root


def stage_kit(root, active='5.0', pair=('4.5', '5.0'), cli=True, installed_only=False, declare=None):
    """Write a staged kit: the active views, one overlay per version and a marker."""
    root = Path(root)
    for tag, cells in (('4.5', LEGACY_CELLS), ('5.0', EULER_CELLS)):
        for relative, data in cell_files(cells, tag).items():
            for base in (root/ux.VARIANTS/tag, root if tag == active and not installed_only else None):
                if base is not None:
                    (base/relative).parent.mkdir(parents=True, exist_ok=True)
                    (base/relative).write_bytes(data)
    only = declare or sorted(p.as_posix() for p in (LIBRARY/'gds'/(c + '.gds') for c in NEW_CELLS))
    ux.write_marker(root, {'version': active, 'selectable_versions': list(pair),
                           'components': [{'release': '4.5', 'files': ['libs.ref']},
                                          {'release': '5.0', 'installed': only}]})
    return add_cli(root) if cli else root


def liberty_of(directory, cells, tag='x'):
    """Write a Liberty release record and its files for `cells` into `directory`."""
    for relative, data in cell_files(cells, tag).items():
        if relative.parent.name == 'liberty':
            (Path(directory)/relative.name).write_bytes(data)


def rewrite_liberty(base, name, change, refresh=True):
    """Apply `change` (bytes -> bytes) to a timing file of a staged kit's views; keep or break the recorded hash."""
    directory = Path(base)/LIBRARY/'liberty'
    path = directory/name
    path.write_bytes(change(path.read_bytes()))
    if refresh:
        record_path = directory/'record.json'
        table = json.loads(record_path.read_text())
        table['files'][name]['sha256'] = hashlib.sha256(path.read_bytes()).hexdigest()
        record_path.write_text(json.dumps(table))


def with_comma(data):
    """The same Liberty text with a stray comma ahead of the INV_X1 group (a syntax error for every consumer)."""
    return data.replace(b'cell (INV_X1)', b', cell (INV_X1)', 1)


def with_orphan(data):
    """The same Liberty text with one more cell group that no layout view has."""
    return data.rsplit(b'}', 1)[0] + b'  cell (ORPHAN_X1) {\n  }\n}\n'


def as_min_max(base, tag, cells, swap=False):
    """Rewrite the Liberty views under `base` as a min and max release; `swap` exchanges the ss min and max labels."""
    directory = Path(base)/LIBRARY/'liberty'
    for old in directory.glob('*.lib'):
        old.unlink()
    files = {}
    for corner in CORNER_TAGS:
        for view in ('min', 'max'):
            name = f'zpdk45_std__{corner}__{view}.lib'
            data = liberty(cells, f'{tag} {corner}__{view}', corner)
            (directory/name).write_bytes(data)
            label = {'min': 'max', 'max': 'min'}[view] if swap and corner == 'ss' else view
            files[name] = {'corner': corner, 'view': label, 'sha256': hashlib.sha256(data).hexdigest()}
    table = json.loads((directory/'record.json').read_text())
    (directory/'record.json').write_text(json.dumps({**table, 'views': ['min', 'max'], 'files': files}))


def without_cell(base, cells, cell, tag):
    """The views of `base` for `cells` minus `cell`, removed coherently from LEF, CDL, GDS and Liberty."""
    short = tuple(c for c in cells if c != cell)
    for relative, data in cell_files(short, tag).items():
        if relative.parent.name != 'gds':
            (Path(base)/relative).write_bytes(data)
    (Path(base)/LIBRARY/'gds'/(cell + '.gds')).unlink()


def without_arc_rule(test):
    """The staged cells have no pins or timing groups; `ShippedTiming` holds that rule to the shipped files."""
    test.enterContext(patch.object(library, 'check_euler_arcs'))


class Profiles(unittest.TestCase):
    def setUp(self):
        without_arc_rule(self)
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.root = Path(self.dir.name)

    def profile(self, tag, **kw):
        return kit_select.resolve_stdcell_profile({'version': tag}, kit_root=self.root, **kw)

    def test_versions_select_their_profile_with_exact_views(self):
        stage_kit(self.root, '5.0')
        euler = self.profile('5.0')
        self.assertEqual((euler['profile'], euler['verified']), ('euler_v2', True))
        self.assertEqual(euler['views']['lef'], self.root/LIBRARY/'lef/zpdk45_std.lef')
        self.assertEqual(euler['views']['spice'], self.root/LIBRARY/'cdl/zpdk45_std.cdl')
        self.assertEqual(set(euler['cells']), set(EULER_CELLS))
        for tag in ('4.5', '4.0'):
            ux.staged_switch(stage_kit(self.root), '4.5')
            ux.write_marker(self.root, {'version': tag})
            self.assertEqual(self.profile(tag)['profile'], 'legacy_v45')
        self.assertEqual(kit_select.resolve_stdcell_profile({'version': '3.0'})['views']['gds'],
                         LIBRARY/'gds')

    def test_missing_or_corrupt_euler_view_never_falls_back(self):
        stage_kit(self.root, '5.0')
        views = (LIBRARY/'lef/zpdk45_std.lef', LIBRARY/'cdl/zpdk45_std.cdl', LIBRARY/'gds/FA_X1.gds',
                 LIBRARY/'liberty/record.json', LIBRARY/'liberty/zpdk45_std__tt.lib')
        for view in views:
            with self.subTest(view=view.name):
                data = (self.root/view).read_bytes()
                (self.root/view).unlink()
                with self.assertRaisesRegex(ValueError, 'Euler v2|no cells'):
                    self.profile('5.0')
                (self.root/view).write_bytes(data)
        self.assertEqual(self.profile('5.0')['profile'], 'euler_v2')
        # Empty, truncated and altered views are as bad as missing ones.
        for view, bad in ((LIBRARY/'gds/FA_X1.gds', b''), (LIBRARY/'gds/FA_X1.gds', b'not a stream at all'),
                          (LIBRARY/'gds/INV_X1.gds', gds('5.0', 'INV_X1')[:-4]),
                          (LIBRARY/'gds/INV_X1.gds', gds('5.0', 'NAND2_X1')),
                          (LIBRARY/'liberty/zpdk45_std__tt.lib', b''),
                          (LIBRARY/'liberty/zpdk45_std__ss.lib', b'library (altered)\n'),
                          (LIBRARY/'lef/zpdk45_std.lef', b''), (LIBRARY/'cdl/zpdk45_std.cdl', b''),
                          (LIBRARY/'liberty/record.json', b'{}'), (LIBRARY/'liberty/record.json', b'[]')):
            with self.subTest(view=view.name, bad=bad[:8]):
                data = (self.root/view).read_bytes()
                (self.root/view).write_bytes(bad)
                with self.assertRaisesRegex(ValueError, 'Euler v2|no cells'):
                    self.profile('5.0')
                (self.root/view).write_bytes(data)
        # Legacy views under a 5.0 marker lack the Euler-only cells.
        for cell in NEW_CELLS:
            (self.root/LIBRARY/'gds'/(cell + '.gds')).unlink()
        (self.root/LIBRARY/'lef/zpdk45_std.lef').write_text(lef_macro('INV_X1'))
        with self.assertRaisesRegex(ValueError, 'lacks cells'):
            self.profile('5.0')

    def test_timing_inventory_must_match_the_selected_cells(self):
        stage_kit(self.root, '5.0')
        liberty_of(self.root/LIBRARY/'liberty', LEGACY_CELLS)       # legacy timing under Euler views
        with self.assertRaisesRegex(ValueError, 'inventory differs'):
            self.profile('5.0')
        liberty_of(self.root/LIBRARY/'liberty', (*EULER_CELLS, 'EXTRA_X1'))
        with self.assertRaisesRegex(ValueError, 'inventory differs'):
            self.profile('5.0')
        liberty_of(self.root/LIBRARY/'liberty', EULER_CELLS)
        self.assertTrue(kit_select.euler_libraries(self.profile('5.0')).timing('tt'))
        with self.assertRaisesRegex(ValueError, 'verified'):
            kit_select.euler_libraries(kit_select.resolve_stdcell_profile({'version': '5.0'}))

    def test_malformed_or_mismatched_input_fails_closed(self):
        stage_kit(self.root, '5.0')
        for tag in ('banana', '5', 'v5.0', '5.00', '05.0', '9.9', '', None, 5.0, float('nan')):
            with self.subTest(tag=tag), self.assertRaises(ValueError):
                kit_select.resolve_stdcell_profile({'version': tag}, kit_root=self.root)
        for bad in ({}, {'version': '5.0', 'x': float('inf')}, {'version': '5.0', 'x': [{'y': float('nan')}]}, []):
            with self.assertRaises(ValueError):
                kit_select.resolve_stdcell_profile(bad)
        with self.assertRaisesRegex(ValueError, 'does not match'):
            self.profile('4.5')                          # marker says 5.0
        with self.assertRaisesRegex(ValueError, 'unselectable'):
            kit_select.resolve_stdcell_profile({'version': '5.0', 'selectable_versions': ['4.0', '5.0']},
                                               requested_version='4.7')
        (self.root/'tech/kit.json').unlink()
        with self.assertRaisesRegex(ValueError, 'marker missing'):
            self.profile('5.0')
        (self.root/'tech').mkdir(exist_ok=True)
        (self.root/'tech/kit.json').write_text('{"version": NaN}')
        with self.assertRaisesRegex(ValueError, 'marker missing or unreadable'):
            self.profile('5.0')
        (self.root/'tech/kit.json').write_text('[]')
        with self.assertRaisesRegex(ValueError, 'not an object'):
            self.profile('5.0')

    def test_selection_metadata_is_validated(self):
        pair = ['4.5', '5.0']
        for config in ({'version': '4.99', 'selectable_versions': pair},       # not one of the pair
                       {'version': '4.5', 'selectable_versions': ['broken', '4.5']},
                       {'version': '4.5', 'selectable_versions': '4.5'},
                       {'version': '4.5', 'selectable_versions': []},
                       {'version': '4.5', 'selectable_versions': ['4.5', '4.5']},
                       {'version': '4.5', 'selectable_versions': [4.5, '4.5']}):
            with self.subTest(config=config), self.assertRaises(ValueError):
                kit_select.resolve_stdcell_profile(config)
        with self.assertRaises(ValueError):
            kit_select.resolve_stdcell_profile({'version': '4.5', 'selectable_versions': pair},
                                               requested_version='4.99')
        # One rule for the source selector and the installed flow: a release above `KNOWN` is refused
        # everywhere, also when the source pair offers it.
        offered = {'version': '5.1', 'selectable_versions': ['4.5', '5.1']}
        for kw in ({}, {'requested_version': '4.5'}):
            with self.assertRaisesRegex(ValueError, 'unknown'):
                kit_select.resolve_stdcell_profile(offered, **kw)
        with self.assertRaises(ValueError):                    # without a pair, 5.1 is unknown
            kit_select.resolve_stdcell_profile({'version': '5.1'})

    def test_the_required_inventory_is_the_generators_own(self):
        self.assertEqual(set(kit_select.required_cells()), {*EULER_NAMES, 'TAPCELL_X1'})   # the flow places the tap cell
        self.assertEqual(len(kit_select.required_cells()), len(set(kit_select.required_cells())))
        self.assertTrue({*NEW_CELLS, 'TAPCELL_X1'} <= set(kit_select.required_cells()))

    def test_gds_must_be_a_complete_stream_naming_its_cell(self):
        stage_kit(self.root, '5.0')
        path = self.root/LIBRARY/'gds/INV_X1.gds'
        good = path.read_bytes()
        pad = b'\0' * 8
        for bad in (good[:-1], good[:-4], good[:-6], good[:7], good + b'x', good[:-4] + record(7, 0) + record(4, 0),
                    good.replace(b'INV_X1', b'INV_X2'), good + pad + b'\1', record(4, 0) + good,
                    gds('5.0', 'INV_X1').replace(record(7, 0), b'')):
            with self.subTest(size=len(bad)):
                path.write_bytes(bad)
                with self.assertRaisesRegex(ValueError, 'GDSII stream'):
                    self.profile('5.0')
        path.write_bytes(good + pad)                      # padding after ENDLIB is legal
        self.assertEqual(self.profile('5.0')['profile'], 'euler_v2')

    def test_timing_views_need_the_cells_and_the_full_inventory(self):
        stage_kit(self.root, '5.0')
        liberty_dir = self.root/LIBRARY/'liberty'
        # The shipped legacy libraries relabelled as Euler timing: genuine hashes, a record that lists the cells.
        shutil.rmtree(liberty_dir)
        shutil.copytree(ROOT/'liberty', liberty_dir, ignore=shutil.ignore_patterns('v40', 'record.json'))
        files = {}
        for lib in sorted(liberty_dir.glob('*.lib')):
            corner = lib.name.split('__')[1][:2]
            files[lib.name] = {'corner': corner, 'view': lib.name.split('__')[2][:3],
                               'sha256': hashlib.sha256(lib.read_bytes()).hexdigest()}
        relabelled = {'schema': 4, 'cell_set': {'name': 'final', 'cells': list(EULER_CELLS)},
                      'views': ['min', 'max'], 'files': files}
        (liberty_dir/'record.json').write_text(json.dumps(relabelled))
        with self.assertRaisesRegex(ValueError, 'no cell group'):
            self.profile('5.0')
        # Every view agrees but a required cell (BUF_X1) is missing from all of them.
        shutil.rmtree(self.root)
        stage_kit(self.root, '5.0')
        short = tuple(c for c in EULER_CELLS if c != 'BUF_X1')
        for relative, data in cell_files(short, '5.0').items():
            (self.root/relative).write_bytes(data)
        with self.assertRaisesRegex(ValueError, 'lacks cells BUF_X1'):
            self.profile('5.0')

    def test_malformed_liberty_records_raise_value_error(self):
        stage_kit(self.root, '5.0')
        path = self.root/LIBRARY/'liberty/record.json'
        good = json.loads(path.read_text())
        for change in ({'files': []}, {'files': {}}, {'files': 'x'}, {'files': {'a.lib': []}},
                       {'files': {'zpdk45_std__tt.lib': {'corner': ['tt'], 'view': 'default', 'sha256': 'a'}}},
                       {'cell_set': []}, {'cell_set': {'cells': 'x'}}, {'cell_set': {'cells': [1, 2]}},
                       {'views': 'default'}, {'schema': True}, {'schema': 4.0}, {'schema': 'four'}):
            with self.subTest(change=str(change)[:60]):
                path.write_text(json.dumps({**good, **change}))
                with self.assertRaisesRegex(ValueError, 'Euler v2'):
                    self.profile('5.0')

    def test_marker_validation_is_the_same_at_every_entry(self):
        for pair in (['5.0', '4.5'], ['4.5'], ['4.5', '5.0', '5.1'], ['4.5', '4.5'], ['4.5', 5.0], 'x', None):
            with self.subTest(pair=pair), self.assertRaises(ValueError):
                kit_select.resolve_stdcell_profile({'version': '4.5', 'selectable_versions': pair})
        stage_kit(self.root, '4.5')
        for marker, message in (({'version': '4.5', 'selectable_versions': '4.5'}, 'at least two'),
                                ({'version': '4.5', 'selectable_versions': ['5.0', '4.5']}, 'increasing'),
                                ({'version': '4.5', 'selectable_versions': ['4.0', '5.0']}, 'differ'),
                                ({'version': '4.99'}, 'does not match|unknown')):
            ux.write_marker(self.root, marker)
            with self.subTest(marker=marker):
                with self.assertRaisesRegex(ValueError, message):
                    kit_select.resolve_stdcell_profile({'version': '4.5', 'selectable_versions': ['4.5', '5.0']},
                                                       kit_root=self.root)
        # A projected marker (no pair) must name a known release, on every route.
        ux.write_marker(self.root, {'version': '4.99'})
        with self.assertRaisesRegex(ValueError, 'unknown'):
            kit_select.installed_profile(self.root)
        with self.assertRaisesRegex(ValueError, 'unknown'):
            kit_select.resolve_stdcell_profile({'version': '4.99'}, kit_root=self.root)
        ux.write_marker(self.root, {'version': '4.5'})
        self.assertEqual(kit_select.installed_profile(self.root)['profile'], 'legacy_v45')
        ux.write_marker(self.root, {'version': '5.1'})
        with self.assertRaisesRegex(ValueError, 'unknown'):
            kit_select.installed_profile(self.root)                    # an installed 5.1 cannot name its pair
        offered = {'version': '5.1', 'selectable_versions': ['4.5', '5.1']}
        with self.assertRaisesRegex(ValueError, 'unknown'):            # source and installed refuse alike
            kit_select.resolve_stdcell_profile(offered, kit_root=self.root)

    def test_legacy_view_inventory_is_usable_or_refused(self):
        stage_kit(self.root, '4.5')
        views = kit_select.view_paths(self.root)
        self.assertEqual(set(kit_select.legacy_cells(views)), set(LEGACY_CELLS))
        (self.root/'tech/kit.json').unlink()                           # nothing but the marker would be left
        shutil.rmtree(self.root/'libs.ref')
        with self.assertRaisesRegex(ValueError, 'legacy view missing'):
            kit_select.legacy_cells(views)
        stage_kit(self.root, '4.5')
        path = self.root/LIBRARY/'gds/INV_X1.gds'
        path.write_bytes(path.read_bytes()[:-1])
        with self.assertRaisesRegex(ValueError, 'GDSII'):
            kit_select.legacy_cells(views)
        stage_kit(self.root, '5.0')                                    # Euler-only cells under a legacy label
        with self.assertRaisesRegex(ValueError, 'later-release cells FA_X1'):
            kit_select.legacy_cells(views)

    def test_gds_records_follow_the_library_grammar_and_load_in_klayout(self):
        from generators.digital.flow.physical import load_master
        stage_kit(self.root, '5.0')
        path = self.root/LIBRARY/'gds/INV_X1.gds'
        good = path.read_bytes()
        layout, top = load_master(path, 'INV_X1')                           # the fixture is a drawable master
        self.assertEqual(top.name, 'INV_X1')
        records, position = [], 0
        while position < len(good):
            length, kind, _ = struct.unpack('>HBB', good[position:position + 4])
            records.append((kind, good[position:position + length]))
            position += length

        def joined(items):
            return b''.join(data for _, data in items)
        units = next(i for i, (kind, _) in enumerate(records) if kind == 3)
        begin = next(i for i, (kind, _) in enumerate(records) if kind == 5)
        mutations = {
            'UNITS record type changed to BGNLIB': joined(records[:units]) + records[units][1][:2] + b'\x01'
                                                   + records[units][1][3:] + joined(records[units + 1:]),
            'STRNAME before BGNSTR': joined(records[:begin] + [records[begin + 1], records[begin]] + records[begin + 2:]),
            'structure that draws nothing': gds('5.0', 'INV_X1', element=False),
            'a record with the wrong data type': good.replace(record(13, 2, b'\x00\x01'), record(13, 3, b'\0\0\0\1')),
            'no UNITS': joined(records[:units] + records[units + 1:]),
            'an element left open': good.replace(record(17, 0), b''),
            'an unknown record type': good.replace(record(14, 2, b'\x00\x00'), record(0x7F, 0)),
            'a reference to an undefined structure': good.replace(
                record(8, 0), record(10, 0) + record(18, 6, gds_text('GONE')) + record(16, 3, bytes(8)) + record(17, 0) + record(8, 0), 1),
        }
        for label, bad in mutations.items():
            with self.subTest(label), self.assertRaisesRegex(ValueError, 'GDSII stream'):
                path.write_bytes(bad)
                self.profile('5.0')
        path.write_bytes(mutations['STRNAME before BGNSTR'])               # KLayout agrees that it is unreadable
        del layout, top
        with self.assertRaises(Exception):
            load_master(path, 'INV_X1')

    def test_gds_library_preamble_records_are_the_ones_klayout_reads_with_exact_sizes(self):
        from generators.digital.flow.physical import load_master
        stage_kit(self.root, '5.0')
        path = self.root/LIBRARY/'gds/INV_X1.gds'
        good = path.read_bytes()
        cut = len(record(0, 2, b'\x00\x03') + record(1, 2, bytes(24)) + record(2, 6, gds_text('5.0')))   # just before UNITS
        refused = {'an empty TAPENUM': record(0x32, 2), 'a two-byte STRCLASS': record(0x34, 1, b'\0\0'),
                   'an empty GENERATIONS': record(0x22, 2), 'a long FORMAT': record(0x36, 2, bytes(4)),
                   'an empty FONTS': record(0x20, 6)}
        accepted = {'a GENERATIONS of one value': record(0x22, 2, b'\0\3'), 'a FORMAT': record(0x36, 2, b'\0\0'),
                    'a FONTS name': record(0x20, 6, gds_text('FONT'))}
        path.write_bytes(good)
        self.assertEqual(self.profile('5.0')['profile'], kit_select.EULER_V2)            # the unmodified master
        for label, extra in accepted.items():
            with self.subTest(label):
                path.write_bytes(good[:cut] + extra + good[cut:])
                self.assertEqual(self.profile('5.0')['profile'], kit_select.EULER_V2)
                load_master(path, 'INV_X1')
        for label, extra in refused.items():
            with self.subTest(label):
                path.write_bytes(good[:cut] + extra + good[cut:])
                with self.assertRaisesRegex(ValueError, 'GDSII stream'):
                    self.profile('5.0')
        for extra in (refused['an empty TAPENUM'], refused['a two-byte STRCLASS']):      # KLayout refuses these two itself
            path.write_bytes(good[:cut] + extra + good[cut:])
            with self.assertRaises(Exception):
                load_master(path, 'INV_X1')

        name = cut - len(record(2, 6, gds_text('5.0')))                                  # just before LIBNAME
        size, srf = record(0x39, 2, b'\0\1'), record(0x3A, 6, gds_text('RULES'))
        for extra in (size, srf, size + srf):
            path.write_bytes(good[:name] + extra + good[name:])
            self.assertEqual(self.profile('5.0')['profile'], kit_select.EULER_V2)
            load_master(path, 'INV_X1')
        for extra in (record(0x39, 2), record(0x39, 2, bytes(4)), record(0x3A, 6), refused['an empty TAPENUM']):
            path.write_bytes(good[:name] + extra + good[name:])
            with self.assertRaisesRegex(ValueError, 'GDSII stream'):
                self.profile('5.0')
        path.write_bytes(good[:name] + size + good[cut:])                                 # LIBNAME stays required
        with self.assertRaisesRegex(ValueError, 'GDSII stream'):
            self.profile('5.0')

    def test_gds_references_need_exact_points_and_no_cycle_like_klayout(self):
        from generators.digital.flow.physical import load_master
        stage_kit(self.root, '5.0')
        path = self.root/LIBRARY/'gds/INV_X1.gds'

        def stream(kind, points=1, child=b'', placed=b''):    # INV_X1 references the structure CH, which holds `child`
            point = record(16, 3, struct.pack('>%di' % (2 * points), *range(2 * points)))
            colrow = record(19, 2, struct.pack('>2h', 1, 1)) if kind == 11 else b''
            made = record(kind, 0) + record(18, 6, gds_text('CH')) + placed + colrow + point + record(17, 0)
            data = gds('5.0', 'INV_X1').replace(record(8, 0), made + record(8, 0), 1)
            return data[:-4] + record(5, 2, bytes(24)) + record(6, 6, gds_text('CH')) + child + record(7, 0) + data[-4:]

        def ref(name):
            return record(10, 0) + record(18, 6, gds_text(name)) + record(16, 3, bytes(8)) + record(17, 0)
        for label, data, usable in (('one SREF point', stream(10), True), ('one AREF point', stream(11), False),
                                    ('two AREF points', stream(11, 2), False), ('two SREF points', stream(10, 2), False),
                                    ('three AREF points', stream(11, 3), True),
                                    ('an 8-byte MAG', stream(10, placed=record(27, 5, _real(1.0))), True),
                                    ('an empty MAG', stream(10, placed=record(27, 5)), False),
                                    ('an empty ANGLE', stream(10, placed=record(28, 5)), False),
                                    ('an empty STRANS', stream(10, placed=record(26, 1)), False),
                                    ('a structure that references itself', stream(10, child=ref('CH')), False),
                                    ('a child that references its parent', stream(10, child=ref('INV_X1')), False)):
            path.write_bytes(data)
            with self.subTest(label):
                if usable:
                    self.assertEqual(self.profile('5.0')['profile'], 'euler_v2')
                else:
                    with self.assertRaisesRegex(ValueError, 'GDSII stream'):
                        self.profile('5.0')
                    if 'AREF' in label or 'itself' in label or 'empty' in label:
                        with self.assertRaises(Exception):                # pinned KLayout refuses these as well
                            load_master(path, 'INV_X1')

    def test_the_site_statements_are_those_the_floorplan_and_openroad_read(self):
        from generators.digital.flow import scripts
        stage_kit(self.root, '5.0')
        path = self.root/LIBRARY/'lef/zpdk45_std.lef'
        good, platform = path.read_text(), self.root/'platform'
        platform.mkdir()
        (platform/'floorplan.tcl').write_text('initialize_floorplan -site zpdk45_core -die_area {0 0 9 9} '
                                              '-core_area {1 1 8 8}\n[$row getOrient] ne "MY"\n')
        (platform/'config.mk').write_text('export TAP_CELL_NAME = TAPCELL_X1\n')
        self.assertIn('set block', scripts.floorplan(platform, good))
        path.write_text(good.replace('MACRO INV_X1\n', 'MACRO INV_X1\n  SITE zpdk45_core ;\n'))
        self.assertEqual(self.profile('5.0')['profile'], 'euler_v2')
        for label, newline in (('CRLF', '\r\n'), ('a lone CR', '\r')):             # Path.read_text folds both to \n
            path.write_text(good.replace('\n', newline))
            with self.subTest(label):
                self.assertEqual(self.profile('5.0')['profile'], 'euler_v2')
                self.assertIn('set block', scripts.floorplan(platform, path.read_text()))
        for label, bad, floorplan in (('a trailing space', good.replace('SITE zpdk45_core\n', 'SITE zpdk45_core \n', 1), True),
                                      ('an extra macro word', good.replace('MACRO INV_X1\n', 'MACRO INV_X1\n  SITE zpdk45_core BAD ;\n'), False)):
            path.write_text(bad)
            with self.subTest(label), self.assertRaisesRegex(ValueError, 'LEF is malformed'):
                self.profile('5.0')
            if floorplan:
                with self.assertRaises(AttributeError):               # the untouched flow script cannot read it either
                    scripts.floorplan(platform, bad)

    def test_installed_lists_must_be_relative_path_lists_at_every_release(self):
        stage_kit(self.root, '5.0')
        marker = ux.read_marker(self.root)
        for value in (None, 'libs.ref', ['libs.ref', 7], [''], ['/libs.ref'], {'a': 1}):
            ux.write_marker(self.root, {**marker, 'components': [{'release': '4.5', 'installed': value}, *marker['components'][1:]]})
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, 'installed must be a list'):
                kit_select.resolve_stdcell_profile({'version': '5.0', 'selectable_versions': ['4.5', '5.0']}, kit_root=self.root)
        for item in ({'release': '4.5', 'required': True}, {'release': '5.0', 'required': True, 'files': ['a']}):
            ux.write_marker(self.root, {**marker, 'components': [item, *marker['components'][1:]]})     # no `installed` key
            with self.subTest(item=item), self.assertRaisesRegex(ValueError, 'installed must be a list'):
                kit_select.resolve_stdcell_profile({'version': '5.0', 'selectable_versions': ['4.5', '5.0']}, kit_root=self.root)
        ux.write_marker(self.root, {**marker, 'components': [{'release': '4.5'}, *marker['components'][1:]]})
        self.assertEqual(self.profile('5.0')['profile'], 'euler_v2')            # optional components may omit it
        ux.write_marker(self.root, marker)
        self.assertEqual(self.profile('5.0')['profile'], 'euler_v2')
        ux.write_marker(self.root, {**marker, 'components': [{'release': '4.5', 'installed': None}, *marker['components'][1:]]})
        receipt = ux.run_cold_start(self.root)
        self.assertEqual(receipt['verdict'], 'FAIL')
        self.assertIn('installed must be a list', receipt['summary'])
        for value in (None, 'a', [7]):                                          # an inherited row is read the same way
            ux.write_marker(self.root, {**marker, 'inherited': [{'files': ['a/__pycache__/b'], 'installed': value}]})
            with self.subTest(inherited=value):
                self.assertIn('a/__pycache__/b', ux._explicit(self.root, ()))
                with self.assertRaisesRegex(ValueError, 'inherited installed must be a list'):
                    self.profile('5.0')
                self.assertIn('inherited installed must be a list', ux.run_cold_start(self.root)['summary'])
        ux.write_marker(self.root, {**marker, 'inherited': [{'files': ['a'], 'required': True}]})
        self.assertEqual(self.profile('5.0')['profile'], 'euler_v2')   # only a required component needs `installed`
        self.assertEqual(ux.run_cold_start(self.root)['verdict'], 'PASS')

    def test_a_required_inherited_row_is_judged_as_the_release_reader_judges_it(self):
        from generators.klayout import release
        owners = release.checkout_ownership()
        for record in ('corners-v50.toml', 'currents-v50.toml'):
            path = f'examples/mixed/converter/{record}'
            self.assertEqual([owners.includes(path, tag) for tag in ((5, 0), (4, 5), (4, 0))],
                             [True, False, False], path)
        shipped = json.loads((Path(release.__file__).parents[2]/'tech/kit.json').read_text())
        edited = json.loads(json.dumps(shipped))
        self.assertNotIn('installed', edited['inherited'][0])
        edited['inherited'][0]['required'] = True
        found = []
        for name, config in (('shipped', shipped), ('edited', edited)):
            (self.root/name).mkdir(parents=True)
            (self.root/name/'kit.json').write_text(json.dumps(config))
            kit_select.selectable(config)
            found.append(release.Ownership(self.root/name).required_installed(release.version(config['version'])))
        self.assertTrue(found[0])
        self.assertEqual(found[0], found[1])

    def test_liberty_cell_groups_must_be_active_groups(self):
        text = liberty(('A_X1', 'B_X1'), 'x').decode()
        self.assertEqual(kit_select.liberty_cells(text), {'A_X1', 'B_X1'})
        for hidden in ('/*' + text.split('\n', 1)[1].rsplit('}', 1)[0] + '*/',        # inside a block comment
                       '// cell (A_X1) {\n'):
            self.assertEqual(kit_select.liberty_cells('library (x) {\n' + hidden + '\n}\n'), set())
        self.assertEqual(kit_select.liberty_cells('library (x) { cell (A_X1) { } /* cell (B_X1) { } */ }'), {'A_X1'})
        self.assertEqual(kit_select.liberty_cells('library (x) { a : "cell (B_X1) {" ; cell ("C_X1") { } }'), {'C_X1'})
        self.assertEqual(kit_select.liberty_cells('library (x) { cell (A_X1) { cell (N_X1) { } } }'), {'A_X1'})
        for bad in ('', 'library (x) { cell (A_X1) { }', 'library (x) { } }', 'library (x) { /* open',
                    'library (x) { a : "open }', 'library (x) { cell (A) { } cell (A) { } }',
                    'cell (A) { }', 'library (x) { } library (y) { }'):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                kit_select.liberty_cells(bad)

    def test_euler_timing_with_commented_cells_is_refused_with_a_matching_hash(self):
        stage_kit(self.root, '5.0')
        liberty_dir = self.root/LIBRARY/'liberty'
        tt = liberty_dir/'zpdk45_std__tt.lib'
        tt.write_bytes(b'library (x) {\n  nom_voltage : 1;\n  nom_temperature : 27;\n/*'
                       + tt.read_bytes().split(b'\n', 3)[3].rsplit(b'}', 1)[0] + b'*/\n}\n')
        record_path = liberty_dir/'record.json'
        table = json.loads(record_path.read_text())
        table['files'][tt.name]['sha256'] = hashlib.sha256(tt.read_bytes()).hexdigest()
        record_path.write_text(json.dumps(table))
        with self.assertRaisesRegex(ValueError, 'no cell group'):
            self.profile('5.0')

    def test_legacy_timing_is_read_by_the_flows_own_reader(self):
        stage_kit(self.root, '4.5')
        views = kit_select.view_paths(self.root)
        liberty_dir = self.root/LIBRARY/'liberty'
        record_path = liberty_dir/'record.json'
        good = record_path.read_text()
        self.assertEqual(set(kit_select.legacy_cells(views)), set(LEGACY_CELLS))
        (liberty_dir/'zpdk45_std__ss.lib').unlink()                     # one corner file is gone, the record stays
        with self.assertRaisesRegex(ValueError, 'Liberty'):
            kit_select.legacy_cells(views)
        stage_kit(self.root, '4.5')
        for bad in ('null', '[]', '{}', '{"schema": 4, "files": []}'):
            record_path.write_text(bad)
            with self.subTest(record=bad), self.assertRaisesRegex(ValueError, 'Liberty|record'):
                kit_select.legacy_cells(views)
        record_path.write_text(good)
        lib = liberty_dir/'zpdk45_std__tt.lib'
        rewrite_liberty(self.root, lib.name, lambda data: b'library (x) {\n/*' + data.split(b'\n', 1)[1].rsplit(
            b'}', 1)[0] + b'*/\n}\n', refresh=False)
        with self.assertRaisesRegex(ValueError, 'recorded digest'):      # the hash is checked first
            kit_select.legacy_cells(views)
        rewrite_liberty(self.root, lib.name, lambda data: data)           # recorded again: the cells are judged
        with self.assertRaisesRegex(ValueError, 'does not match'):
            kit_select.legacy_cells(views)

    def test_gds_boundary_without_a_layer_record_is_refused_like_klayout(self):
        from generators.digital.flow.physical import load_master
        stage_kit(self.root, '5.0')
        path = self.root/LIBRARY/'gds/INV_X1.gds'
        good = path.read_bytes()
        layer, datatype = record(13, 2, b'\x00\x01'), record(14, 2, b'\x00\x00')
        coordinates = record(16, 3, struct.pack('>10i', 0, 0, 100, 0, 100, 100, 0, 100, 0, 0))
        wrong = {
            'LAYER type byte changed to DATATYPE': good.replace(layer, record(14, 2, b'\x00\x01')),
            'LAYER record dropped': good.replace(layer, b''),
            'DATATYPE record dropped': good.replace(datatype, b''),
            'XY record dropped': good.replace(coordinates, b''),
            'LAYER after DATATYPE': good.replace(layer + datatype, datatype + layer),
            'a repeated XY record': good.replace(coordinates, coordinates + coordinates),
            'a stray TEXTTYPE in a boundary': good.replace(datatype, datatype + record(0x16, 2, b'\0\0')),
            'a LAYER record of the wrong size': good.replace(layer, record(13, 2, b'\0\1\0\1')),
            'odd coordinates': good.replace(coordinates, record(16, 3, bytes(12))),
        }
        for label, bad in wrong.items():
            path.write_bytes(bad)
            with self.subTest(label), self.assertRaisesRegex(ValueError, 'GDSII stream'):
                self.profile('5.0')
        path.write_bytes(wrong['LAYER type byte changed to DATATYPE'])
        with self.assertRaises(Exception):                                # pinned KLayout: "LAYER record expected"
            load_master(path, 'INV_X1')
        path.write_bytes(good.replace(record(8, 0), record(8, 0) + record(0x26, 1, b'\0\0')).replace(
            coordinates, coordinates + record(0x2B, 2, b'\0\1') + record(0x2C, 6, b'ab')))   # legal optional records
        self.assertEqual(self.profile('5.0')['profile'], 'euler_v2')

    def test_liberty_syntax_follows_the_statement_grammar(self):
        for lib in sorted((ROOT/'liberty').glob('*.lib')):                # every shipped timing file is well formed
            with self.subTest(lib.name):
                self.assertEqual(kit_select.liberty_cells(lib.read_text()), set(LEGACY_CELLS))
        tt = (ROOT/'liberty/zpdk45_std__tt_1p00V_27C__max.lib').read_text()
        self.assertEqual(len(kit_select.liberty_cells(with_orphan(tt.encode()).decode())), len(LEGACY_CELLS) + 1)
        for label, bad in {
                'comma before a group': tt.replace('cell (INV_X1)', ', cell (INV_X1)', 1),
                'comma after a group': tt.replace('cell (INV_X1)', 'cell (INV_X1) ,', 1),
                'a stray semicolon': 'library (x) { cell (A_X1) { } ; }',
                'attribute without a value': 'library (x) { a : ; }',
                'attribute without a semicolon': 'library (x) { a : 1 }',
                'a colon in an argument list': 'library (x) { a (1 : 2) ; }',
                'a doubled comma in arguments': 'library (x) { a (1,, 2) ; }',
                'a trailing comma in arguments': 'library (x) { a (1, 2,) ; }',
                'a cell with two names': 'library (x) { cell (A_X1, B_X1) { } }',
                'a bare word': 'library (x) { a }',
                'a group outside the library': 'library (x) { } cell (A_X1) { }',
                'a stray backslash': 'library (x) { a : 1 \\ b ; }'}.items():
            with self.subTest(label), self.assertRaises(ValueError):
                kit_select.liberty_cells(bad)
        self.assertEqual(kit_select.liberty_cells('library (x) { v ("1, 2", \\\n "3") ; cell (A_X1) { a : "}" ; } }'),
                         {'A_X1'})                                       # continuations and quoted braces are fine

    def test_malformed_liberty_syntax_is_refused_even_with_a_matching_hash(self):
        stage_kit(self.root, '5.0')
        for refresh in (True, False):
            rewrite_liberty(self.root, 'zpdk45_std__tt.lib', with_comma, refresh=refresh)
            with self.subTest(refresh=refresh), self.assertRaisesRegex(ValueError, 'Liberty'):
                self.profile('5.0')
            stage_kit(self.root, '5.0')
        stage_kit(self.root, '4.5')                                      # the legacy leg: hash and syntax both judged
        views = kit_select.view_paths(self.root)
        rewrite_liberty(self.root, 'zpdk45_std__tt.lib', with_comma, refresh=False)
        with self.assertRaisesRegex(ValueError, 'recorded digest'):
            kit_select.legacy_cells(views)
        rewrite_liberty(self.root, 'zpdk45_std__tt.lib', lambda data: data)      # recorded: now the syntax counts
        with self.assertRaisesRegex(ValueError, 'not valid Liberty'):
            kit_select.legacy_cells(views)

    def test_legacy_timing_digests_are_verified_against_the_record(self):
        stage_kit(self.root, '4.5')
        views = kit_select.view_paths(self.root)
        record_path = self.root/LIBRARY/'liberty/record.json'
        good = record_path.read_text()
        name = 'zpdk45_std__tt.lib'
        self.assertEqual(set(kit_select.legacy_cells(views)), set(LEGACY_CELLS))
        (self.root/LIBRARY/'liberty'/name).write_bytes((self.root/LIBRARY/'liberty'/name).read_bytes() + b'\n/* x */\n')
        with self.assertRaisesRegex(ValueError, 'recorded digest'):             # genuine record, altered file
            kit_select.legacy_cells(views)
        stage_kit(self.root, '4.5')
        table = json.loads(good)
        for label, digest in (('NaN', float('nan')), ('null', None), ('a number', 7), ('another digest', '0' * 64)):
            table['files'][name]['sha256'] = digest
            record_path.write_text(json.dumps(table))
            with self.subTest(label), self.assertRaises(ValueError):
                kit_select.legacy_cells(views)
        record_path.write_text(good.replace(f'"sha256": "{json.loads(good)["files"][name]["sha256"]}"', '"sha256": NaN'))
        with self.assertRaisesRegex(ValueError, 'NaN'):
            kit_select.legacy_cells(views)

    def test_cdl_definitions_must_be_complete_like_the_reference_reader(self):
        from generators.klayout import netlist_ref
        good = cell_files(EULER_CELLS, '5.0')[LIBRARY/'cdl/zpdk45_std.cdl'].decode()
        self.assertEqual(kit_select.spice_subcircuits(good), set(EULER_CELLS))
        self.assertEqual(set(netlist_ref.subcircuits(good)[0]), {name.lower() for name in EULER_CELLS})
        mutations = {
            '.ENDS changed to .ENDX': good.replace('.ENDS', '.ENDX', 1),
            '.ENDS turned into a comment': good.replace('.SUBCKT FA_X1 A Y\n.ENDS', '.SUBCKT FA_X1 A Y\n*ENDS', 1),
            'no final .ENDS': good.rstrip().rsplit('\n', 1)[0] + '\n',
            '.ENDS of another definition': good.replace('.SUBCKT INV_X1 A Y\n.ENDS', '.SUBCKT INV_X1 A Y\n.ENDS FA_X1', 1),
            'a repeated definition': good + '.SUBCKT INV_X1 A Y\n.ENDS\n',
            'a repeated port': good.replace('.SUBCKT INV_X1 A Y', '.SUBCKT INV_X1 A A', 1),
            'a card outside a definition': good.replace('.SUBCKT INV_X1', 'RL1 a b 1\n.SUBCKT INV_X1', 1),
            'an invalid name': good.replace('.SUBCKT INV_X1', '.SUBCKT 1INV_X1', 1),
            'a params marker as a port': good.replace('.SUBCKT INV_X1 A Y', '.SUBCKT INV_X1 A Y params:', 1),
            'an upper case marker in the ports': good.replace('.SUBCKT INV_X1 A Y', '.SUBCKT INV_X1 A PARAMS:', 1),
            'a parameter assignment': good.replace('.SUBCKT INV_X1 A Y', '.SUBCKT INV_X1 A W=1', 1),
        }
        for label, bad in mutations.items():
            with self.subTest(label):
                with self.assertRaises(ValueError):
                    netlist_ref.subcircuits(bad)                          # the reference reader refuses it
                with self.assertRaises(ValueError):
                    kit_select.spice_subcircuits(bad)
        for label in ('.ENDS changed to .ENDX', '.ENDS turned into a comment', 'no final .ENDS'):
            for tag, cells in (('5.0', EULER_CELLS), ('4.5', LEGACY_CELLS)):
                stage_kit(self.root, tag)
                (self.root/LIBRARY/'cdl/zpdk45_std.cdl').write_text(mutations[label])
                with self.subTest(label, tag=tag), self.assertRaisesRegex(ValueError, 'SPICE view is malformed'):
                    if tag == '5.0':
                        self.profile(tag)
                    else:
                        kit_select.legacy_cells(kit_select.view_paths(self.root))
                shutil.rmtree(self.root)
                self.root.mkdir()

    def test_lef_macros_must_be_well_formed_down_to_their_pins(self):
        self.assertEqual(kit_select.lef_macros(PIN_MACRO), ['INV_X1'])
        from generators.digital.stdcells.generate import build
        from generators.digital.stdcells.lef import generate
        self.assertEqual(kit_select.lef_macros(generate((build('INV_X1'),))), ['INV_X1'])     # the generator's own text
        mutations = {
            'a misspelled keyword inside a pin': PIN_MACRO.replace('DIRECTION', 'D!RECTION'),
            'an unknown direction': PIN_MACRO.replace('INPUT', 'INPUTS'),
            'an unknown use': PIN_MACRO.replace('SIGNAL', 'SIGNALS'),
            'a pin statement without its semicolon': PIN_MACRO.replace('USE SIGNAL ;', 'USE SIGNAL'),
            'a pin closed by another name': PIN_MACRO.replace('END A', 'END B'),
            'a macro closed by another name': PIN_MACRO.replace('END INV_X1', 'END INV_X2'),
            'a macro that is never closed': PIN_MACRO.rsplit('END INV_X1', 1)[0],
            'a port that is never closed': PIN_MACRO.replace('    END\n  END A', '  END A'),
            'a rectangle with three numbers': PIN_MACRO.replace('RECT 0.1 0.2 0.3 0.4', 'RECT 0.1 0.2 0.3'),
            'a rectangle with a word for a number': PIN_MACRO.replace('0.2', 'x'),
            'an unknown geometry keyword': PIN_MACRO.replace('RECT 0.1', 'RECTS 0.1'),
            'a size without BY': PIN_MACRO.replace('0.76 BY 1.4', '0.76 1.4'),
            'a statement outside a macro': 'FOO 1 ;\n' + PIN_MACRO,
            'an unterminated string': 'BUSBITCHARS "[] ;\n' + PIN_MACRO,
            'text after END LIBRARY': PIN_MACRO + 'END LIBRARY\nMACRO X\nEND X\n',
            'an END that closes nothing': PIN_MACRO + 'END\n',
        }
        for label, text in mutations.items():
            with self.subTest(label), self.assertRaises(ValueError):
                kit_select.lef_macros(text)

    def test_a_corrupt_pin_or_exchanged_macro_terminator_is_refused_by_both_profiles(self):
        def exchanged(text, first, second):
            return text.replace(f'END {first}', 'END @').replace(f'END {second}', f'END {first}').replace('END @', f'END {second}')
        for label in ('a pin keyword', 'exchanged terminators'):
            for tag in ('5.0', '4.5'):
                pair = NEW_CELLS if tag == '5.0' else ('INV_X1', 'NAND2_X1')      # two cells of that release
                change = (lambda text: text.replace(lef_macro('INV_X1'), PIN_MACRO.replace(
                    'DIRECTION', 'D!RECTION'))) if label == 'a pin keyword' else (lambda text: exchanged(text, *pair))
                stage_kit(self.root, tag)
                path = self.root/LIBRARY/'lef/zpdk45_std.lef'
                path.write_text(change(path.read_text()))
                with self.subTest(label, tag=tag), self.assertRaisesRegex(ValueError, 'LEF is malformed|not closed'):
                    if tag == '5.0':
                        self.profile(tag)
                    else:
                        kit_select.legacy_cells(kit_select.view_paths(self.root))
                shutil.rmtree(self.root)
                self.root.mkdir()
        stage_kit(self.root, '5.0')                                      # the unchanged file still passes
        self.assertEqual(self.profile('5.0')['profile'], 'euler_v2')

    def test_a_legacy_timing_cell_without_a_physical_master_is_refused(self):
        for name in ('zpdk45_std__tt.lib', 'zpdk45_std__ff.lib'):
            stage_kit(self.root, '4.5')
            rewrite_liberty(self.root, name, with_orphan)                  # the recorded hash is refreshed
            with self.subTest(name), self.assertRaisesRegex(ValueError, 'does not match the legacy cells: ORPHAN_X1'):
                kit_select.legacy_cells(kit_select.view_paths(self.root))
        stage_kit(self.root, '4.5')                                        # a later-release cell is the same defect
        rewrite_liberty(self.root, 'zpdk45_std__tt.lib', lambda data: data.replace(b'INV_X1', b'FA_X1', 1))
        with self.assertRaisesRegex(ValueError, 'does not match the legacy cells'):
            kit_select.legacy_cells(kit_select.view_paths(self.root))

    def test_every_timing_cell_needs_a_physical_master(self):
        stage_kit(self.root, '5.0')
        self.assertEqual(self.profile('5.0')['profile'], 'euler_v2')
        for name in ('zpdk45_std__tt.lib', 'zpdk45_std__ss.lib'):
            stage_kit(self.root, '5.0')
            rewrite_liberty(self.root, name, with_orphan)                    # the recorded hash is refreshed
            with self.subTest(name), self.assertRaisesRegex(ValueError, 'ORPHAN_X1'):
                self.profile('5.0')
        stage_kit(self.root, '5.0')
        rewrite_liberty(self.root, 'zpdk45_std__tt.lib', with_orphan)
        profile = {'profile': 'euler_v2', 'verified': True, 'views': kit_select.view_paths(self.root),
                   'cells': EULER_CELLS}
        with self.assertRaisesRegex(ValueError, 'without a physical master'):
            kit_select.euler_libraries(profile)

    def test_json_nesting_keeps_the_fixed_bound_and_cycles_are_value_errors(self):
        import sys
        from tools import strict_io
        self.assertEqual(kit_select.MAX_DEPTH, strict_io.MAX_JSON_DEPTH)
        deep = ('[' * 1000 + ']' * 1000).encode()
        shallow = ('[' * 900 + ']' * 900).encode()
        previous = sys.getrecursionlimit()
        sys.setrecursionlimit(3000)
        try:
            for reader in (kit_select.parse_strict_json, strict_io.parse_strict_json):
                with self.subTest(reader=reader.__module__), self.assertRaises(ValueError):
                    reader(deep, 'marker')
                self.assertTrue(reader(shallow, 'marker'))
        finally:
            sys.setrecursionlimit(previous)
        cycle = {'version': '5.0'}
        cycle['loop'] = cycle
        with self.assertRaisesRegex(ValueError, 'cyclic'):
            kit_select.resolve_stdcell_profile(cycle)
        chain = {'version': '5.0'}
        for _ in range(1200):
            chain = {'version': '5.0', 'next': chain}
        with self.assertRaisesRegex(ValueError, 'nesting'):
            kit_select.resolve_stdcell_profile(chain)
        for bad in ({'version': '5.0', 'x': (float('nan'),)}, {'version': '5.0', 'x': {'y': [float('inf')]}}):
            with self.assertRaisesRegex(ValueError, 'non-finite'):
                kit_select.resolve_stdcell_profile(bad)

    def test_macro_classes_are_the_supported_values_the_openroad_reader_accepts(self):
        accepted = ('CORE', 'CORE TIEHIGH', 'CORE SPACER', 'CORE WELLTAP', 'BLOCK', 'BLOCK BLACKBOX', 'PAD INPUT',
                    'COVER', 'COVER BUMP', 'RING', 'ENDCAP PRE', 'ENDCAP TOPLEFT')
        refused = ('CORF', 'BORE', 'CORE BOGUS', 'CORE CORE', 'RING PRE', 'ENDCAP', 'COVER SOFT')
        macros = {f'M{number}': value for number, value in enumerate((*accepted, *refused))}
        texts = {name: PIN_MACRO.replace('INV_X1', name).replace('CLASS CORE', f'CLASS {value}')
                 for name, value in macros.items()}
        for name, value in macros.items():
            with self.subTest(value=value):
                if value in accepted:
                    self.assertEqual(kit_select.lef_macros(texts[name]), [name])
                else:
                    with self.assertRaisesRegex(ValueError, 'unsupported or unterminated LEF statement'):
                        kit_select.lef_macros(texts[name])
        site = 'SITE core\n  CLASS {}\n  SIZE 0.2 BY 1.4 ;\nEND core\n'
        self.assertEqual(kit_select.lef_macros(site.format('CORE ;')), [])
        with self.assertRaises(ValueError):
            kit_select.lef_macros(site.format('BORE ;'))
        if shutil.which('openroad') is None:
            self.skipTest('openroad is not on PATH')
        (self.root/'tech.lef').write_text(TECH_LEF)
        script = ['read_lef tech.lef']
        for name, text in texts.items():          # one reader run: each file is read inside its own catch
            (self.root/(name + '.lef')).write_text(text)
            script.append(f'puts [expr {{[catch {{read_lef {name}.lef}}] ? "REFUSED {name}" : "ACCEPTED {name}"}}]')
        (self.root/'read.tcl').write_text('\n'.join([*script, 'exit', '']))
        result = subprocess.run(['openroad', '-no_splash', '-exit', 'read.tcl'], cwd=self.root, text=True,
                                capture_output=True, timeout=120)
        verdicts = dict(line.split()[::-1] for line in result.stdout.splitlines() if line.startswith(('ACC', 'REF')))
        for name, value in macros.items():
            self.assertEqual(verdicts.get(name), 'ACCEPTED' if value in accepted else 'REFUSED', value)

    def test_a_misspelled_macro_class_is_refused_by_both_profiles(self):
        for tag in ('4.5', '5.0'):
            stage_kit(self.root, tag)
            path = self.root/LIBRARY/'lef/zpdk45_std.lef'
            path.write_text(path.read_text().replace(lef_macro('INV_X1'), PIN_MACRO.replace('CLASS CORE', 'CLASS CORF')))
            with self.subTest(tag), self.assertRaisesRegex(ValueError, 'LEF is malformed'):
                self.profile(tag)
                kit_select.legacy_cells(kit_select.view_paths(self.root))

    def test_cdl_ports_must_be_the_physical_pins_like_the_merge_requires(self):
        from generators.digital.flow import physical
        stage_kit(self.root)
        views = kit_select.view_paths(self.root)
        cdl = views['spice']
        good = cdl.read_text()
        pins = dict.fromkeys(dict(kit_select.lef_interfaces(views['lef'].read_text()))['INV_X1'], 'n')

        def merge(text):
            cdl.write_text(text)
            names = iter(('a', 'b'))
            return physical.write_cdl('top', {'u1': 'INV_X1'}, {'u1': {pin: next(names) for pin in pins}}, [],
                                      cdl.parent.parent, self.root/'routed.cdl')
        self.assertTrue(merge(good))
        self.assertEqual(self.profile('5.0')['verified'], True)
        mutations = {'a renamed port': '.SUBCKT INV_X1 A Z', 'an extra port': '.SUBCKT INV_X1 A Y VDD',
                     'a missing port': '.SUBCKT INV_X1 A'}
        for label, header in mutations.items():
            with self.subTest(label):
                text = good.replace('.SUBCKT INV_X1 A Y', header, 1)
                with self.assertRaisesRegex(ValueError, 'Physical pins differ'):
                    merge(text)
                cdl.write_text(text)
                with self.assertRaisesRegex(ValueError, 'SPICE ports of INV_X1 differ from its LEF pins'):
                    self.profile('5.0')
        cdl.write_text(good.replace('.SUBCKT INV_X1 A Y', '.SUBCKT INV_X1 Y A', 1))    # the order is the CDL's own
        self.assertEqual(self.profile('5.0')['verified'], True)
        stage_kit(self.root, '4.5')
        cdl.write_text(good.replace('.SUBCKT INV_X1 A Y', '.SUBCKT INV_X1 A Z', 1))
        with self.assertRaisesRegex(ValueError, 'SPICE ports of INV_X1'):
            kit_select.legacy_cells(views)

    def test_a_timing_file_must_be_characterized_at_the_corner_that_selects_it(self):
        stage_kit(self.root)
        libraries = kit_select.euler_libraries(self.profile('5.0'))
        self.assertEqual(kit_select.liberty_conditions(libraries.path('ss').read_text()), (0.9, 125.0))
        self.assertEqual(kit_select.liberty_conditions(libraries.path('ff').read_text()), (1.1, -40.0))
        record_path = self.root/LIBRARY/'liberty/record.json'
        table = json.loads(record_path.read_text())
        files = table['files']
        files['zpdk45_std__ss.lib']['corner'], files['zpdk45_std__ff.lib']['corner'] = 'ff', 'ss'
        record_path.write_text(json.dumps(table))          # the bytes and their digests are untouched
        with self.assertRaisesRegex(ValueError, 'is not characterized at the ff corner'):
            self.profile('5.0')
        files['zpdk45_std__ss.lib']['corner'], files['zpdk45_std__ff.lib']['corner'] = 'ss', 'ff'
        record_path.write_text(json.dumps(table))
        self.assertEqual(kit_select.euler_libraries(self.profile('5.0')).path('ss').name, 'zpdk45_std__ss.lib')
        for label, change in (('no conditions', lambda data: data.replace(b'  nom_voltage : 0.9;\n', b'')),
                              ('another voltage', lambda data: data.replace(b'nom_voltage : 0.9', b'nom_voltage : 1.1')),
                              ('another temperature', lambda data: data.replace(b'nom_temperature : 125', b'nom_temperature : -40')),
                              ('a repeated attribute', lambda data: data.replace(b'  nom_voltage', b'  nom_voltage : 0.9;\n  nom_voltage'))):
            with self.subTest(label):
                rewrite_liberty(self.root, 'zpdk45_std__ss.lib', change)
                with self.assertRaisesRegex(ValueError, 'ss corner|nominal voltage|repeated'):
                    self.profile('5.0')
                rewrite_liberty(self.root, 'zpdk45_std__ss.lib', lambda data: liberty(EULER_CELLS, '5.0 ss', 'ss'))
                self.assertEqual(self.profile('5.0')['verified'], True)

    def test_a_marker_with_components_needs_its_selectable_pair_at_every_entry(self):
        from generators.klayout import release
        stage_kit(self.root)
        source = {'version': '5.0', 'components': [{'release': '5.0', 'files': ['libs.ref']}]}
        with self.assertRaisesRegex(ValueError, 'components without selectable_versions'):
            kit_select.resolve_stdcell_profile(source)
        ux.write_marker(self.root, source)
        with self.assertRaisesRegex(ValueError, 'components without selectable_versions'):
            kit_select.installed_profile(self.root)
        with self.assertRaises(ValueError):                  # the release reader refuses the same file
            release.kit_version(self.root/'tech')
        with self.assertRaisesRegex(ValueError, 'components without selectable_versions'):
            ux.run_cold_start(self.root) if False else kit_select.resolve_stdcell_profile(source, kit_root=self.root)
        ux.write_marker(self.root, {'version': '5.0'})        # the projected marker is version only
        self.assertEqual(kit_select.installed_profile(self.root)['profile'], 'euler_v2')
        self.assertEqual(release.kit_version(self.root/'tech'), (5, 0))

    def test_the_cdl_master_must_be_spelled_as_the_merge_looks_it_up(self):
        from generators.digital.flow import physical
        stage_kit(self.root)
        views = kit_select.view_paths(self.root)
        cdl = views['spice']
        good = cdl.read_text()

        def merge():
            return physical.write_cdl('top', {'u1': 'INV_X1'}, {'u1': {'A': 'a', 'Y': 'b'}}, [], cdl.parent.parent,
                                      self.root/'routed.cdl')
        self.assertTrue(merge())
        for spelling in ('iNV_X1', 'inv_x1', 'INV_x1'):
            cdl.write_text(good.replace('.SUBCKT INV_X1 A Y', f'.SUBCKT {spelling} A Y', 1))
            with self.subTest(spelling, profile='5.0'):
                with self.assertRaises(KeyError):              # what the flow's own merge does with the same bytes
                    merge()
                with self.assertRaisesRegex(ValueError, 'spells INV_X1 differently'):
                    self.profile('5.0')
            with self.subTest(spelling, profile='4.5'), self.assertRaisesRegex(ValueError, 'spells INV_X1 differently'):
                kit_select.legacy_cells(views)
        cdl.write_text(good)
        self.assertEqual(self.profile('5.0')['verified'], True)
        cdl.write_text(good.replace('.SUBCKT INV_X1 A Y', '.subckt INV_X1 A Y', 1))    # the card keyword is free
        self.assertEqual(self.profile('5.0')['verified'], True)

    def test_a_lef_mask_number_is_a_whole_number_the_openroad_reader_accepts(self):
        shapes = {'a rectangle': 'RECT {} 0.1 0.2 0.3 0.4 ;', 'a polygon': 'POLYGON {} 0 0 1 0 1 1 ;',
                  'a path': 'PATH {} 0 0 1 0 ;'}
        cases = ('MASK 1', 'MASK 2', 'MASK E', 'MASK -1', 'MASK 1.5', 'MASK 0x1', 'MASK')
        for label, shape in shapes.items():
            text = PIN_MACRO.replace('RECT 0.1 0.2 0.3 0.4 ;', shape)
            self.assertEqual(kit_select.lef_macros(text.replace('{}', '')), ['INV_X1'])
            for case in cases:
                with self.subTest(label, case=case):
                    masked = text.replace('{}', case)
                    if case in ('MASK 1', 'MASK 2'):
                        self.assertEqual(kit_select.lef_macros(masked), ['INV_X1'])
                    else:
                        with self.assertRaisesRegex(ValueError, 'unsupported or unterminated LEF statement'):
                            kit_select.lef_macros(masked)
        stage_kit(self.root)
        path = self.root/LIBRARY/'lef/zpdk45_std.lef'
        good = path.read_text()
        path.write_text(good.replace(lef_macro('INV_X1'), PIN_MACRO.replace('RECT 0.1', 'RECT MASK E 0.1')))
        with self.assertRaisesRegex(ValueError, 'LEF is malformed'):
            self.profile('5.0')
        path.write_text(good.replace(lef_macro('INV_X1'), PIN_MACRO.replace('RECT 0.1', 'RECT MASK 1 0.1')))
        self.assertEqual(self.profile('5.0')['verified'], True)
        if shutil.which('openroad') is None:
            self.skipTest('openroad is not on PATH')
        (self.root/'tech.lef').write_text(TECH_LEF)
        script = ['read_lef tech.lef']
        for name, mask in (('GOOD', 'MASK 1'), ('BAD', 'MASK E')):
            (self.root/(name + '.lef')).write_text(PIN_MACRO.replace('INV_X1', name).replace('RECT 0.1', f'RECT {mask} 0.1'))
            script.append(f'puts [expr {{[catch {{read_lef {name}.lef}}] ? "REFUSED {name}" : "ACCEPTED {name}"}}]')
        (self.root/'read.tcl').write_text('\n'.join([*script, 'exit', '']))
        result = subprocess.run(['openroad', '-no_splash', '-exit', 'read.tcl'], cwd=self.root, text=True,
                                capture_output=True, timeout=120)
        verdicts = dict(line.split()[::-1] for line in result.stdout.splitlines() if line.startswith(('ACC', 'REF')))
        self.assertEqual(verdicts, {'GOOD': 'ACCEPTED', 'BAD': 'REFUSED'}, result.stdout[-300:])

    def test_declared_components_must_be_a_list_of_objects_at_every_entry(self):
        stage_kit(self.root)
        pair = ['4.5', '5.0']
        for field in ('components', 'inherited'):
            for bad in (None, 42, 'text', {}, [1], [[]], ['x']):
                source = {'version': '5.0', 'selectable_versions': pair, 'components': [], field: bad}
                with self.subTest(field, bad=bad):
                    with self.assertRaisesRegex(ValueError, f'{field} must be a list of objects'):
                        kit_select.resolve_stdcell_profile(source)
                    ux.write_marker(self.root, source)
                    with self.assertRaisesRegex(ValueError, f'{field} must be a list of objects'):
                        kit_select.installed_profile(self.root)
                    with self.assertRaisesRegex(ValueError, f'{field} must be a list of objects'):
                        kit_select.resolve_stdcell_profile({'version': '5.0'}, kit_root=self.root)
        good = {'version': '5.0', 'selectable_versions': pair, 'components': [{'release': '5.0', 'files': []}],
                'inherited': []}
        ux.write_marker(self.root, good)
        self.assertEqual(kit_select.installed_profile(self.root)['profile'], 'euler_v2')
        ux.write_marker(self.root, {'version': '5.0'})        # a projected marker states no declarations
        self.assertEqual(kit_select.installed_profile(self.root)['profile'], 'euler_v2')

    def test_a_legacy_timing_file_must_sit_at_the_corner_the_record_gives_it(self):
        stage_kit(self.root, '4.5')
        views = kit_select.view_paths(self.root)
        record_path = self.root/LIBRARY/'liberty/record.json'
        table = json.loads(record_path.read_text())
        self.assertEqual(set(kit_select.legacy_cells(views)), set(LEGACY_CELLS))
        files = table['files']
        files['zpdk45_std__ss.lib']['corner'], files['zpdk45_std__ff.lib']['corner'] = 'ff', 'ss'
        record_path.write_text(json.dumps(table))              # every digest and cell name still matches
        from generators.digital.library import read
        self.assertEqual(kit_select.liberty_conditions(read(views['liberty']).path('ss').read_text()),
                         (1.1, -40.0))                         # the flow now takes FF conditions for SS
        with self.assertRaisesRegex(ValueError, 'is not characterized at the (ss|ff) corner'):
            kit_select.legacy_cells(views)
        files['zpdk45_std__ss.lib']['corner'], files['zpdk45_std__ff.lib']['corner'] = 'ss', 'ff'
        record_path.write_text(json.dumps(table))
        self.assertEqual(set(kit_select.legacy_cells(views)), set(LEGACY_CELLS))
        rewrite_liberty(self.root, 'zpdk45_std__ss.lib', lambda data: data.replace(b'nom_temperature : 125', b'nom_temperature : 85'))
        with self.assertRaisesRegex(ValueError, 'zpdk45_std__ss.lib is not characterized at the ss corner'):
            kit_select.legacy_cells(views)

    def test_timing_templates_must_name_every_table_axis_once_and_in_order(self):
        stage_kit(self.root)
        name = 'zpdk45_std__ss.lib'
        path = self.root/LIBRARY/'liberty'/name
        good = path.read_bytes()
        self.assertEqual(kit_select.installed_profile(self.root)['profile'], 'euler_v2')

        def swap(data):
            old = template('constraint')
            new = (old.replace('constrained_pin', 'swapped_pin').replace('related_pin', 'constrained_pin')
                   .replace('swapped_pin', 'related_pin'))
            return data.replace(old.encode(), new.encode())

        def drop(group):
            old = template(group)
            return lambda data: data.replace(old.encode(), (old[:old.index('    variable_2')] + '  }\n').encode())

        def repeat(attribute):
            line = next(line for line in template('delay').splitlines(True) if attribute in line).encode()
            return lambda data: data.replace(line, line + line, 1)

        row = '"' + ', '.join('1' * 7) + '"'
        full = f'values ({", ".join([row] * 7)});'
        caps = 'capacitance : 1; rise_capacitance : 1; fall_capacitance : 1;'
        pins = (f'    pin (A) {{ direction : input; {caps} internal_power () {{ rise_power (power_input) {{ values ({row}); }} }} }}\n'
                f'    pin (Y) {{ direction : output; timing () {{ cell_rise (delay) {{ {full} }}\n'
                f'      rise_transition (delay) {{ {full} }} rise_constraint (constraint) {{ {full} }} }}\n'
                f'      internal_power () {{ fall_power (power_output) {{ {full} }} }} }}\n').encode()
        good = good.replace(b'area : 1.064;\n', b'area : 1.064;\n' + pins, 1)

        def edit(old, new):
            return lambda data: data.replace(old.encode(), new.encode(), 1)

        rewrite_liberty(self.root, name, lambda data: good)
        self.assertEqual(kit_select.installed_profile(self.root)['profile'], 'euler_v2')
        for label, change, reason in (
                *((f'{old} as {new}', edit(old, new), 'is not the declaration') for old, new in (
                    ('lu_table_template (constraint)', 'power_lut_template (constraint)'),
                    ('power_lut_template (power_input)', 'lu_table_template (power_input)'))),
                ('empty second declaration', edit('  cell (', '  lu_table_template (delay) { }\n  cell ('),
                 'is not the declaration'),
                *((f'{old} as {new}', edit(old, new), 'table template') for old, new in (
                    ('rise_constraint (constraint)', 'rise_constraint (delay)'),
                    ('cell_rise (delay)', 'cell_rise (constraint)'),
                    ('rise_power (power_input)', 'rise_power (power_output)'),
                    ('fall_power (power_output)', 'fall_power (power_input)'))),
                ('swapped constraint axes', swap, 'axis 1 of constraint is not constrained_pin_transition'),
                ('delay without its second axis', drop('delay'), 'axis count of delay'),
                ('constraint without its second axis', drop('constraint'), 'axis count of constraint'),
                ('repeated variable', repeat('variable_1'), 'repeated variable_1 of the delay'),
                ('repeated index', repeat('index_2'), 'repeated index_2 of the delay'),
                *((label, edit(old, new), 'rows of 7 values') for label, old, new in (
                    ('one sample short', f'({row}, {row}', f'({row}, {row[:-4]}"'), ('one row short', f', {row});', ');'),
                    ('one row extra', f'{row});', f'{row}, {row});'), ('sample not a number', '"1, ', '"nan, '),
                    ('no values', full, ''), ('repeated values', full, full + full))),
                ('no delay table', edit(f'cell_rise (delay) {{ {full} }}', ''), 'lacks the delay or the transition'),
                ('no transition table', edit(f'rise_transition (delay) {{ {full} }}', ''), 'lacks the delay or')):
            with self.subTest(label):
                self.assertNotEqual(change(good), good)
                rewrite_liberty(self.root, name, change)               # with a fresh recorded hash
                with self.assertRaisesRegex(LibraryError, reason):
                    check_euler_timing(path.read_text())
                with self.assertRaisesRegex(LibraryError, reason):
                    kit_select.installed_profile(self.root)
                rewrite_liberty(self.root, name, lambda data: good)
        self.assertEqual(kit_select.installed_profile(self.root)['profile'], 'euler_v2')

    def test_the_tap_cell_is_a_required_euler_master_in_every_view(self):
        stage_kit(self.root, '5.0')
        self.assertIn('TAPCELL_X1', self.profile('5.0')['cells'])
        without_cell(self.root, EULER_CELLS, 'TAPCELL_X1', '5.0')       # all five views agree on the shorter inventory
        with self.assertRaisesRegex(ValueError, 'lacks cells TAPCELL_X1'):
            self.profile('5.0')
        stage_kit(self.root, '5.0')                                    # one view alone is refused too
        for view in ('gds/TAPCELL_X1.gds', 'cdl/zpdk45_std.cdl'):
            path = self.root/LIBRARY/view
            data = path.read_bytes()
            path.unlink() if view.endswith('.gds') else path.write_bytes(data.replace(b'.SUBCKT TAPCELL_X1 A Y\n.ENDS\n', b''))
            with self.subTest(view=view), self.assertRaises(ValueError):
                self.profile('5.0')
            path.write_bytes(data)

    def test_a_cdl_header_must_be_the_single_line_the_merge_reads(self):
        good = '.SUBCKT INV_X1 A Y\n'
        for tag, cells in (('5.0', EULER_CELLS), ('4.5', LEGACY_CELLS)):
            for bad in ('.SUBCKT\tINV_X1 A Y\n', '.SUBCKT INV_X1 A\n+ Y\n', '.SUBCKT INV_X1\n+ A Y\n',
                        ' .SUBCKT INV_X1 A Y\n'):
                stage_kit(self.root, tag)
                path = self.root/LIBRARY/'cdl/zpdk45_std.cdl'
                path.write_text(path.read_text().replace(good, bad, 1))
                views = kit_select.view_paths(self.root)
                with self.subTest(tag=tag, header=bad), self.assertRaisesRegex(ValueError, 'single-line|SUBCKT'):
                    self.profile(tag) if tag == '5.0' else kit_select.legacy_cells(views)
        stage_kit(self.root, '5.0')
        self.assertEqual(self.profile('5.0')['profile'], 'euler_v2')

    def test_a_required_view_that_is_a_pipe_or_a_link_is_refused_without_opening_it(self):
        stage_kit(self.root, '5.0')

        def expire(*_):
            raise AssertionError('the selector waited for a pipe')
        previous = signal.signal(signal.SIGALRM, expire)
        signal.alarm(60)
        try:
            for view in ('lef/zpdk45_std.lef', 'cdl/zpdk45_std.cdl', 'gds/INV_X1.gds', 'liberty/record.json',
                         'liberty/zpdk45_std__tt.lib'):
                path = self.root/LIBRARY/view
                data = path.read_bytes()
                path.unlink()
                os.mkfifo(path)
                with self.subTest(view=view), self.assertRaises(ValueError):
                    self.profile('5.0')
                path.unlink()
                path.write_bytes(data)
            path = self.root/'tech/kit.json'
            data = path.read_bytes()
            path.unlink()
            os.mkfifo(path)
            with self.assertRaisesRegex(ValueError, 'marker missing or unreadable'):
                self.profile('5.0')
            path.unlink()
            path.write_bytes(data)
            lef = self.root/LIBRARY/'lef/zpdk45_std.lef'
            shutil.move(lef, self.root/'lef.copy')                      # a link to a regular file is no view either
            os.symlink(self.root/'lef.copy', lef)
            with self.assertRaisesRegex(ValueError, 'unreadable'):
                self.profile('5.0')
            stage_kit(self.root, '4.5')
            record_path = self.root/LIBRARY/'liberty/record.json'
            record_path.unlink()
            os.mkfifo(record_path)
            with self.assertRaises(ValueError):
                kit_select.legacy_cells(kit_select.view_paths(self.root))
        finally:
            signal.alarm(0)
            signal.signal(signal.SIGALRM, previous)

    def test_declared_marker_fields_are_validated_at_selector_entry(self):
        pair = ['4.5', '5.0']
        for devices in (None, 'x', {}, [1], ['Bad-Name'], [['a']]):
            for marker in ({'version': '4.5', 'selectable_versions': pair, 'non_mos_devices': devices},
                           {'version': '4.5', 'non_mos_devices': devices}):
                with self.subTest(devices=devices, marker=sorted(marker)), self.assertRaisesRegex(
                        ValueError, 'non_mos_devices'):
                    kit_select.resolve_stdcell_profile(marker)
        for release in ('bad', 4.5, None, '4', 'x4.5', ['4.5']):
            with self.subTest(release=release), self.assertRaisesRegex(ValueError, 'release'):
                kit_select.resolve_stdcell_profile({'version': '4.5', 'selectable_versions': pair,
                                                    'components': [{'release': release}]})
        stage_kit(self.root, '4.5')
        for field, bad in (('non_mos_devices', None), ('components', [{'release': 'bad'}]),
                           ('inherited', [{'release': 'bad'}])):
            ux.write_marker(self.root, {'version': '4.5', field: bad})   # the installed marker is judged alike
            with self.subTest(field=field), self.assertRaises(ValueError):
                kit_select.installed_profile(self.root)
        ux.write_marker(self.root, {'version': '4.5', 'non_mos_devices': ['res_poly', 'cap_mim']})
        self.assertEqual(kit_select.installed_profile(self.root)['profile'], 'legacy_v45')
        self.assertEqual(kit_select.selectable({'version': '4.5', 'selectable_versions': pair,
                                                'components': [{'release': 'v4.5'}, {'release': '5.0'}, {}]}), pair)

    def test_a_liberty_view_label_must_match_the_published_file_and_library_name(self):
        for tag, cells in (('5.0', EULER_CELLS), ('4.5', LEGACY_CELLS)):
            def judge():
                if tag == '5.0':
                    return self.profile('5.0')['profile']
                return kit_select.legacy_cells(kit_select.view_paths(self.root))
            stage_kit(self.root, tag)
            as_min_max(self.root, tag, cells)
            judge()                                                     # the honest min and max release is accepted
            as_min_max(self.root, tag, cells, swap=True)
            with self.subTest(tag=tag, swapped='record'), self.assertRaisesRegex(ValueError, 'view library'):
                judge()
            as_min_max(self.root, tag, cells)                           # a library named for the other view
            rewrite_liberty(self.root, 'zpdk45_std__ss__min.lib', lambda data: data.replace(b'__min"', b'__max"'))
            with self.subTest(tag=tag, swapped='library'), self.assertRaisesRegex(ValueError, 'view library'):
                judge()

    def test_gds_units_must_be_finite_and_positive(self):
        good = record(3, 5, _real(0.001) + _real(1e-9))
        for label, units in (('zero', bytes(16)), ('first zero', bytes(8) + _real(1e-9)), ('second zero', _real(0.001) + bytes(8)),
                             ('negative', bytes([_real(0.001)[0] | 0x80]) + _real(0.001)[1:] + _real(1e-9))):
            for tag in ('5.0', '4.5'):
                stage_kit(self.root, tag)
                path = self.root/LIBRARY/'gds/INV_X1.gds'
                self.assertIn(good, path.read_bytes())
                path.write_bytes(path.read_bytes().replace(good, record(3, 5, units)))     # the record stays 16 bytes long
                with self.subTest(case=(label, tag)), self.assertRaisesRegex(ValueError, 'UNITS'):
                    self.profile(tag)
                    kit_select.legacy_cells(kit_select.view_paths(self.root))

    def test_lef_symmetry_takes_only_the_tokens_openroad_reads(self):
        text = lambda value: PIN_MACRO.replace('  SITE core ;', f'  SYMMETRY {value} ;\n  SITE core ;')
        quarter = 'R' + str(90)
        for value in ('X', 'Y', quarter, f'X Y {quarter}'):
            self.assertEqual(kit_select.lef_macros(text(value)), ['INV_X1'], value)
        for value in (*(f'R{angle}' for angle in (91, 0, 180)), f'X R{91}', 'x', 'XY'):
            with self.subTest(value), self.assertRaisesRegex(ValueError, 'unsupported or unterminated LEF statement'):
                kit_select.lef_macros(text(value))

    def test_a_legacy_cdl_with_later_release_masters_is_refused_but_helpers_stay_allowed(self):
        stage_kit(self.root, '4.5')
        views = kit_select.view_paths(self.root)
        cdl = views['spice']
        good = cdl.read_text()
        cdl.write_text(good + '.SUBCKT BUFFER_HELPER A Y\n.ENDS\n')
        self.assertEqual(set(kit_select.legacy_cells(views)), set(LEGACY_CELLS))
        for master in EULER_ONLY:
            cdl.write_text(good + f'.SUBCKT {master} A Y\n.ENDS\n')
            with self.subTest(master), self.assertRaisesRegex(ValueError, f'later-release masters {master}'):
                kit_select.legacy_cells(views)

    def test_projected_marker_fields_are_validated_when_present(self):
        stage_kit(self.root, '4.5')
        for field, good, bad in (('thkox_body_modes', (['tied'], ['tied', 'separate']),
                                  (None, 'tied', [], ['separate'], ['tied', 'tied'], ['tied', 'other'])),
                                 ('extended_reader_from', ('4.5', 'v4.5', None), ('bad', 4.5, [], '4', '4.5.1'))):
            for value in good:
                ux.write_marker(self.root, {'version': '4.5', field: value})
                with self.subTest(case=(field, value)):
                    self.assertEqual(kit_select.installed_profile(self.root)['profile'], 'legacy_v45')
            for value in bad:
                for marker in ({'version': '4.5', field: value},
                               {'version': '4.5', 'selectable_versions': ['4.5', '5.0'], field: value}):
                    ux.write_marker(self.root, marker)
                    with self.subTest(case=(field, value, sorted(marker))), self.assertRaisesRegex(ValueError, field):
                        kit_select.installed_profile(self.root)
                    with self.assertRaisesRegex(ValueError, field):
                        kit_select.resolve_stdcell_profile(marker)
        ux.write_marker(self.root, {'version': '4.5'})                # omission stays valid
        self.assertEqual(kit_select.installed_profile(self.root)['profile'], 'legacy_v45')

    def views(self, tag):
        """Check the installed views of `tag` as the selector (5.0) or the legacy reader (4.5) does."""
        return self.profile(tag) if tag == '5.0' else kit_select.legacy_cells(kit_select.view_paths(self.root))

    def test_an_aref_colrow_record_needs_two_positive_counts_and_a_lef_number_must_be_finite(self):
        box = struct.pack('>10i', 0, 0, 100, 0, 100, 100, 0, 100, 0, 0)
        child = (record(5, 2, bytes(24)) + record(6, 6, gds_text('CHILD')) + record(8, 0) + record(13, 2, b'\x00\x01')
                 + record(14, 2, b'\x00\x00') + record(16, 3, box) + record(17, 0) + record(7, 0))
        for tag in ('4.5', '5.0'):
            stage_kit(self.root, tag)
            path = self.root/LIBRARY/'gds/INV_X1.gds'
            good, tail = path.read_bytes(), record(7, 0) + record(4, 0)
            for colrow, valid in ((b'\x00\x01\x00\x02', True), (b'\x00\x01', False), (b'\x00\x01\x00\x00', False),
                                  (b'\x00\x00\x00\x01', False), (b'\xff\xff\x00\x01', False),
                                  (b'\x00\x01\x00\x02\x00\x00', False)):
                aref = (record(11, 0) + record(18, 6, gds_text('CHILD')) + record(19, 2, colrow)
                        + record(16, 3, struct.pack('>6i', 0, 0, 200, 0, 0, 200)) + record(17, 0))
                path.write_bytes(good[:-len(tail)] + aref + tail[:-4] + child + tail[-4:])
                with self.subTest(tag, colrow=colrow):
                    if valid:
                        self.views(tag)
                    else:
                        with self.assertRaisesRegex(ValueError, 'COLROW'):
                            self.views(tag)
            path.write_bytes(good)
            lef = self.root/LIBRARY/'lef/zpdk45_std.lef'
            text = lef.read_text()
            for statement, valid in (('SIZE 1e3 BY 1.4 ;', True), ('FOREIGN INV_X1 ;', True), ('FOREIGN INV_X1 0 1 N ;', True),
                                     ('SIZE 1e309 BY 1.4 ;', False), ('SIZE 1.4 BY -1e309 ;', False),
                                     ('FOREIGN INV_X1 1 ;', False), ('FOREIGN INV_X1 1 2 3 ;', False),
                                     ('FOREIGN INV_X1 1 2 N X ;', False), ('FOREIGN INV_X1 1e309 2 ;', False)):
                lef.write_text(text.replace('MACRO INV_X1\n', f'MACRO INV_X1\n  {statement}\n', 1))
                with self.subTest(tag, statement=statement):
                    if valid:
                        self.views(tag)
                    else:
                        with self.assertRaisesRegex(ValueError, 'LEF is malformed'):
                            self.views(tag)
            lef.write_text(text)

    def test_the_lef_must_define_the_platform_site_with_a_positive_size(self):
        for tag in ('4.5', '5.0'):
            stage_kit(self.root, tag)
            lef = self.root/LIBRARY/'lef/zpdk45_std.lef'
            text = lef.read_text()
            for label, bad in (('renamed', text.replace('zpdk45_core', 'zpdk45_corf')),
                               ('absent', text.replace(SITE_LEF, '')),
                               ('flat', text.replace('SIZE 0.76 BY 1.4', 'SIZE 0 BY 1.4', 1)),
                               ('unsized', text.replace('  SIZE 0.76 BY 1.4 ;\n', '', 1))):
                lef.write_text(bad)
                with self.subTest(f'{tag} {label}'), self.assertRaisesRegex(ValueError, 'SITE zpdk45_core'):
                    self.views(tag)
            lef.write_text(text)
            self.views(tag)

    def test_explicit_component_files_are_a_list_of_relative_paths_at_selector_entry(self):
        pair = ['4.5', '5.0']
        for bad in (None, 'libs.ref', {}, [None], [''], [1], ['/abs/path']):
            source = {'version': '5.0', 'selectable_versions': pair, 'components': [{'release': '4.5', 'files': bad}]}
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, 'files must be a list of relative path strings'):
                kit_select.resolve_stdcell_profile(source)
        good = {'version': '5.0', 'selectable_versions': pair, 'components': [{'release': '4.5', 'files': ['a/b']}]}
        self.assertEqual(kit_select.resolve_stdcell_profile(good)['profile'], 'euler_v2')

    def test_python_39_syntax(self):
        for name in ('generators/digital/flow/kit_select.py', 'checks/kit/cold_start_ux.py'):
            ast.parse((ROOT/name).read_text(), feature_version=(3, 9))

    def flow_pdk(self):
        pdk = self.root/'pdk'
        (pdk/'libs.tech/openroad').mkdir(parents=True, exist_ok=True)
        (pdk/'libs.tech/openroad/config.mk').write_text('')
        return pdk

    def test_flow_run_uses_the_profile_and_refuses_an_incomplete_euler_kit(self):
        pdk = self.flow_pdk()
        self.assertIsNone(kit_select.installed_profile(pdk))      # no marker: legacy behaviour
        ux.write_marker(pdk, {'version': '5.0'})
        source = self.root/'a.v'
        source.write_text('')
        with self.assertRaisesRegex(ValueError, 'Euler v2'):
            flow_run.run('top', [source], source, self.root/'out', pdk, 1)
        ux.write_marker(pdk, {'version': '4.5'})
        seen = []
        with patch.object(flow_run, 'read', side_effect=lambda path: seen.append(path) or (_ for _ in ()).throw(KeyError)):
            with self.assertRaises(KeyError):
                flow_run.run('top', [source], source, self.root/'out', pdk, 1)
        self.assertEqual(seen, [pdk/'libs.ref/zpdk45_std/liberty'])

    def test_flow_entry_binds_timing_to_the_selected_profile(self):
        pdk = self.flow_pdk()
        source = self.root/'a.v'
        source.write_text('')
        stage_kit(pdk, '5.0', cli=False)
        shutil.rmtree(pdk/ux.VARIANTS)
        reached = []

        def runner(*args, **kw):
            reached.append(args)
            raise KeyError('runner')
        with patch.object(flow_run, 'Runner', side_effect=runner):
            with self.assertRaisesRegex(KeyError, 'runner'):            # a matching 5.0 inventory
                flow_run.run('top', [source], source, self.root/'out', pdk, 1)
            self.assertEqual(len(reached), 1)
            shutil.rmtree(pdk/LIBRARY/'liberty')                         # the shipped legacy timing set
            shutil.copytree(ROOT/'liberty', pdk/LIBRARY/'liberty', ignore=shutil.ignore_patterns('v40'))
            with self.assertRaisesRegex(ValueError, 'inventory differs'):
                flow_run.run('top', [source], source, self.root/'out', pdk, 1)
            self.assertEqual(len(reached), 1)                            # never reached the first stage
            (pdk/'tech/kit.json').unlink()
            (pdk/'tech/kit.json').mkdir()                                # a marker that is not a file
            with self.assertRaisesRegex(ValueError, 'marker'):
                flow_run.run('top', [source], source, self.root/'out', pdk, 1)
            self.assertEqual(len(reached), 1)
            (pdk/'tech/kit.json').rmdir()
            ux.write_marker(pdk, {'version': '4.5'})                     # the shipped legacy set under 4.5
            with self.assertRaisesRegex(KeyError, 'runner'):
                flow_run.run('top', [source], source, self.root/'out', pdk, 1)
            self.assertEqual(len(reached), 2)


class ShippedTiming(unittest.TestCase):
    """The shipped 5.0 timing files in a staged kit, judged by the installed selector."""
    TT = 'zpdk45_v50_tt_1p00V_27C.lib'

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        stage_kit(self.root, cli=False)
        directory = self.root/LIBRARY/'liberty'
        shutil.copytree(ROOT/'liberty/v50', directory, dirs_exist_ok=True)
        self.good = (directory/self.TT).read_text()
        areas = re.findall(r'cell \((\w+)\) \{\s+area : ([0-9.]+);', self.good)
        (self.root/LIBRARY/'lef/zpdk45_std.lef').write_text(SITE_LEF + ''.join(
            lef_macro(cell).replace('0.76 BY 1.4', f'{area} BY 1') for cell, area in areas))

    def edited(self, cell, pattern, new):
        start = self.good.index(f'cell ({cell}) {{') if cell else 0
        tail, count = re.subn(pattern, new, self.good[start:], count=1, flags=re.M)
        self.assertEqual(count, 1, pattern)
        return (self.good[:start] + tail).encode()

    def test_a_missing_arc_or_a_number_opensta_drops_is_refused_with_a_fresh_hash(self):
        self.assertTrue(kit_select.installed_profile(self.root)['verified'])        # all three shipped corners
        arcs, number = 'differ from the Euler v2 arcs', 'rows of 7 values'
        for label, cell, pattern, new, reason in (
                ('no rising delay and transition', 'INV_X1', r'^ +cell_rise .*\n +rise_transition .*\n', '', arcs),
                ('no rising-data setup', 'DFF_X1', r'(setup_rising;\n) +rise_constraint .*\n', r'\1', arcs),
                ('no timing group', 'INV_X1', r'^ +timing \(\) \{\n(?: {8}.*\n)+ +\}\n', '', arcs),
                ('other sense', 'INV_X1', 'negative_unate', 'positive_unate', arcs),
                *((new, 'INV_X1', r'0\.9903373', new, number) for new in ('1e48', '1e-50', '+0.99', '0.99_0', '\t0.99')),
                ('axis value', 'INV_X1', r'\A', '', 'recorded grid'),
                ('pin capacitance', 'INV_X1', r'( capacitance : )[0-9.e-]+', r'\g<1>1e48', 'not a 32-bit float')):
            data = (self.good.replace('0.0005,', '+0.0005,', 1).encode() if label == 'axis value'
                    else self.edited(cell, pattern, new))
            with self.subTest(label):
                self.assertNotEqual(data, self.good.encode())
                rewrite_liberty(self.root, self.TT, lambda _: data)
                self.assertRaisesRegex(LibraryError, reason, kit_select.installed_profile, self.root)

    def test_an_input_pin_without_three_positive_capacitances_is_refused_with_a_fresh_hash(self):
        self.assertTrue(kit_select.installed_profile(self.root)['verified'])        # all three shipped corners
        lines = r'(?:^ +(?:rise_|fall_)?capacitance : .*\n)'
        block = re.search(lines + '{3}', self.good[self.good.index('cell (INV_X1) {'):], re.M)[0]
        for label, pattern, new, reason in (
                ('absent', lines + '{3}', '', 'lacks one of its three'),
                ('one absent', lines, '', 'lacks one of its three'),
                ('repeated', f'({lines})', r'\1\1', 'repeated rise_capacitance'),
                ('negative', lines + '{3}', block.replace(': ', ': -'), 'above zero'),
                ('no direction either', r'^ +direction : input;\n' + lines + '{3}', '', 'not declared as input'),
                ('second group', r'(?=^ +pin \(Y\))', 'pin (A) { direction : input; }\n', 'pin is repeated'),
                ('range', f'({lines})', r'\1rise_capacitance_range (0, 0);\n', 'unsupported rise_capacitance_range'),
                *((value, r'( capacitance : )[0-9.e-]+', rf'\g<1>{value}', 'above zero') for value in ('0', '-0'))):
            data = self.edited('INV_X1', pattern, new)
            with self.subTest(label):
                rewrite_liberty(self.root, self.TT, lambda _: data)
                self.assertRaisesRegex(LibraryError, reason, kit_select.installed_profile, self.root)

    def test_pins_other_than_the_cell_ports_are_refused_with_a_fresh_hash(self):
        from generators.digital.stdcells.euler_v2 import RAILS, source_cell
        ports = sorted((name, pin, 'output' if pin in source_cell(name).outputs else 'input')
                       for name in EULER_NAMES for pin in source_cell(name).ports if pin not in RAILS)
        self.assertEqual(hashlib.sha256(repr(ports).encode()).hexdigest(), library.EULER_PORTS_SHA256)
        for pattern, new, reason in (
                ('direction : input;', 'direction : output;', 'differ from the Euler v2 cell ports'),   # INV_X1.A
                ('direction : output;', 'direction : input;', 'lacks one of its three'),                # INV_X1.Y
                (r'(?=^ +pin \(Y\))', 'pin (B) { direction : output; }\n', 'Euler v2 cell ports'),
                (r'^ +pin \(A\) \{\n(?: {6}.*\n)+ +\}\n', '', 'Euler v2 cell ports'),
                (r'(?=^ +pin \(Y\))', 'pg_pin (A) { pg_type : primary_power; }\n', r'unsupported pg_pin \(A\)'),
                (r'(?=^ +pin \(Y\))', 'bundle (Z) { members (A); direction : output; }\n', 'unsupported bundle')):
            data = self.edited('INV_X1', pattern, new)
            with self.subTest(new or 'no pin A'):
                rewrite_liberty(self.root, self.TT, lambda _: data)
                self.assertRaisesRegex(LibraryError, reason, kit_select.installed_profile, self.root)

    def test_changed_logic_or_attributes_are_refused_at_build_and_in_the_kit(self):
        source = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (source/'liberty').mkdir()
        (source/'liberty/v40').symlink_to(ROOT/'liberty/v40')
        shutil.copytree(self.root/LIBRARY/'liberty', source/'liberty/v50')
        library.install(source/'out', root=source, selected=(5, 0))      # all three shipped corners
        number = 'is not one 32-bit float'
        for cell, pattern, new, *reason in (
                ('INV_X1', r'function : "\(!A\)";', 'function : "(A)";'),
                ('INV_X1', r'(?=^    \}\n  \}\n)', 'function : "A"\n'),                  # no semicolon before the brace
                ('INV_X1', r'( value : [0-9.]+);', r'\1/*;'),                             # a value that is not a number
                ('DFF_X1', 'clocked_on : "CLK"', 'clocked_on : "!CLK"'),
                ('DFF_X1', 'next_state : "D"', 'next_state : "!D"'),
                ('DFF_X1', 'clock : true;', 'clock : false;'),
                ('DFF_X1', r'(?=^ +pin \(D\))', 'dont_use : true;\n'),
                (None, '_conditions : tt;', '_conditions : ss;', 'operating condition names differ'),
                (None, 'process : 1; voltage : 1;', 'process : 1; voltage : 0.1;', 'differ from the tt corner'),
                *(('INV_X1', r'value : 3\.73078;', f'value : {bad};', number) for bad in ('broken', 'nan', 'inf', '1e48')),
                ('INV_X1', r'value : 3\.73078;', 'value : -1;', 'out of range'),
                ('INV_X1', 'area : 0.532;', 'area : 0;', 'out of range'),
                *(('INV_X1', r'max_capacitance : 0\.128;', f'max_capacitance : {load};', 'INV_X1/Y is not the largest load')
                  for load in ('0.256', '0.064')),                                       # widened and narrowed limit
                *(('INV_X1', rf'({edge}_transition [^"]*"[^"]*?){sample}', rf'\g<1>{bad}', 'not above zero')
                  for edge, sample in (('rise', r'0\.1798733'), ('fall', r'0\.08031532'))
                  for bad in ('-0.1798733', '0.0'))):
            data, refusal = self.edited(cell, pattern, new), (reason or ['logic functions or other'])[0]
            with self.subTest(new):
                rewrite_liberty(self.root, self.TT, lambda _: data)
                shutil.copytree(self.root/LIBRARY/'liberty', source/'liberty/v50', dirs_exist_ok=True)
                self.assertRaisesRegex(     # the kit's cell reader refuses the missing semicolon before the digest
                    *((ValueError, 'malformed Liberty') if new.endswith('"A"\n') else (LibraryError, refusal)),
                    kit_select.installed_profile, self.root)
                self.assertRaisesRegex(LibraryError, refusal, library.install,
                                       source/'out', root=source, selected=(5, 0))

    def test_the_accepted_arcs_are_those_of_the_liberty_writer(self):
        from generators.digital.liberty.config import CONSTRAINT_TIMINGS, FINAL_CELLS, contracts
        from generators.digital.liberty.parse import parse
        from generators.digital.liberty.writer import arcs
        names = tuple(name for name in EULER_CELLS if name in FINAL_CELLS)
        self.assertEqual(set(EULER_CELLS) - set(names), set(EULER_ONLY))     # these three rest on the digest alone
        expected = sorted(
            (name, arc['target'], arc['source'], arc['timing'], arc['when'], sorted(
                kind for edge in arc['edges'] for kind in (
                    [edge + '_constraint'] if arc['timing'] in CONSTRAINT_TIMINGS
                    else ['cell_' + edge, edge + '_transition'])))
            for name, spec in contracts(names).items() for arc in arcs(spec))
        found = sorted(
            (cell.args[0], pin.args[0], arc.attrs['related_pin'], arc.attrs['timing_type'], arc.attrs.get('when', ''),
             sorted(table.name for table in arc.groups))
            for cell in parse(self.good).children('cell') if cell.args[0] in names
            for pin in cell.children('pin') for arc in pin.children('timing'))
        self.assertEqual(found, expected)
        self.assertEqual(
            {(cell.args[0], pin.args[0], pin.attrs['function']) for cell in parse(self.good).children('cell')
             if cell.args[0] in names for pin in cell.children('pin') if 'function' in pin.attrs},
            {(name, spec['output'], spec['function']) for name, spec in contracts(names).items() if spec['output']})


class ColdStart(unittest.TestCase):
    def setUp(self):
        without_arc_rule(self)
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.root = Path(self.dir.name)/'kit'
        self.scratch = Path(self.dir.name)/'tmp'
        self.scratch.mkdir()
        patcher = patch('tempfile.tempdir', str(self.scratch))
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_ux(self, **kw):
        receipt = ux.run_cold_start(self.root, **kw)
        validate_receipt(receipt)
        self.assertEqual(receipt['consumer_gate'], 'v50-rc-ux-gate')
        self.assertEqual(list(self.scratch.iterdir()), [], 'temporary files left behind')
        self.assertEqual((receipt['metrics']['leftover_bytes'], receipt['metrics']['leftover_entries']), (0, 0))
        return receipt

    def failing(self, summary=None, **kw):
        receipt = self.run_ux(**kw)
        self.assertEqual(receipt['verdict'], 'FAIL', receipt['summary'])
        if summary:
            self.assertIn(summary, receipt['summary'])
        return receipt

    def test_round_trip_is_identical_and_excludes_newer_only_files(self):
        stage_kit(self.root)
        before = ux.digest(self.root)
        receipt = self.run_ux()
        self.assertEqual(receipt['verdict'], 'PASS', receipt['summary'])
        self.assertEqual(receipt['metrics']['newer_only_files'], 3)
        self.assertGreater(receipt['metrics']['checked_files'], 0)
        self.assertEqual({k: v for k, v in receipt['metrics'].items() if k.startswith('check.')},
                         {f'check.{n}': 1 for n in (*SIX, 'entry_unchanged', 'source_follows_switch')})
        self.assertEqual(ux.digest(self.root), before)             # the caller's tree is untouched
        copy = Path(self.dir.name)/'copy'
        copy.mkdir()
        ux.staged_switch(stage_kit(copy), '4.5')
        self.assertFalse((copy/LIBRARY/'gds/FA_X1.gds').exists())
        self.assertTrue((copy/LIBRARY/'gds/INV_X1.gds').exists())

    def test_one_corrupted_byte_after_the_round_trip_fails(self):
        stage_kit(self.root)
        calls = []

        def corrupting(tree, tag):
            ux.staged_switch(tree, tag)
            calls.append(tag)
            if len(calls) == 3:
                path = tree/LIBRARY/'gds/INV_X1.gds'
                path.write_bytes(path.read_bytes().replace(b'5.0', b'5.1'))
        receipt = self.run_ux(switch=corrupting)
        self.assertEqual(calls, ['5.0', '4.5', '5.0'])
        self.assertEqual((receipt['verdict'], receipt['metrics']['check.round_trip_identical']), ('FAIL', 0))
        self.assertIn(LIBRARY.as_posix() + '/gds/INV_X1.gds', receipt['summary'])

    def test_a_switch_that_keeps_newer_only_files_fails(self):
        stage_kit(self.root)

        def lazy(tree, tag):
            ux.staged_switch(tree, tag)
            if tag == '4.5':
                (tree/LIBRARY/'gds/FA_X1.gds').write_bytes(b'left over')
        receipt = self.run_ux(switch=lazy)
        self.assertEqual(receipt['verdict'], 'FAIL')
        self.assertEqual(receipt['metrics']['check.older_has_no_newer_only_files'], 0)

    def test_vacuous_empty_or_unknown_input_never_passes(self):
        self.root.mkdir()
        self.assertEqual(self.run_ux()['verdict'], 'FAIL')              # empty kit root
        missing = Path(self.dir.name)/'absent'
        self.assertEqual(ux.run_cold_start(missing)['verdict'], 'FAIL')
        stage_kit(self.root)
        for versions in ({'newer': 'banana'}, {'older': 'x.y'}, {'older': '5.0'}, {'older': '4.5', 'newer': '4.5'}):
            self.assertEqual(self.run_ux(**versions)['verdict'], 'FAIL', versions)
        self.assertEqual(self.run_ux(newer='9.9')['verdict'], 'UNSUPPORTED')   # a canonical version the kit lacks
        marker = ux.read_marker(self.root)
        marker['components'] = [{'release': '4.5', 'files': ['x']}]      # no newer-only declaration
        ux.write_marker(self.root, marker)
        self.assertEqual(self.run_ux()['verdict'], 'FAIL')
        marker.update(components=[], selectable_versions=['4.0', '4.5'], version='4.5')
        ux.write_marker(self.root, marker)
        unsupported = self.run_ux()
        self.assertEqual(unsupported['verdict'], 'UNSUPPORTED')
        self.assertTrue(unsupported['levers'])

    def test_missing_or_zeroed_euler_view_in_the_kit_fails_the_gate(self):
        stage_kit(self.root)
        (self.root/ux.VARIANTS/'5.0'/LIBRARY/'cdl/zpdk45_std.cdl').unlink()
        (self.root/LIBRARY/'cdl/zpdk45_std.cdl').unlink()
        self.failing('Euler v2')
        for relative in (LIBRARY/'gds/FA_X1.gds', LIBRARY/'liberty/zpdk45_std__tt.lib'):
            stage_kit(self.root)
            for base in (self.root, self.root/ux.VARIANTS/'5.0'):       # both copies are empty
                (base/relative).write_bytes(b'')
            with self.subTest(view=relative.name):
                self.failing('Euler v2')

    def test_the_kit_as_received_is_judged_before_any_switch_repairs_it(self):
        stage_kit(self.root)
        path = self.root/LIBRARY/'gds/INV_X1.gds'                     # one byte differs, the overlay is intact
        path.write_bytes(path.read_bytes().replace(b'5.0', b'5.1'))
        receipt = self.failing()
        self.assertEqual(receipt['metrics'].get('check.entry_unchanged'), 0)
        stage_kit(self.root)
        marker = ux.read_marker(self.root)
        marker['version'] = 'banana'
        ux.write_marker(self.root, marker)
        self.failing('banana')
        marker['version'] = '4.0'                                      # real, but not one of the pair
        ux.write_marker(self.root, marker)
        self.failing('not one of its selectable')
        shutil.rmtree(self.root)
        stage_kit(self.root, active='4.5')                             # a 4.5 entry is judged too
        (self.root/LIBRARY/'gds/INV_X1.gds').write_bytes(b'')
        self.failing()
        shutil.rmtree(self.root)
        stage_kit(self.root, active='4.5')
        self.assertEqual(self.run_ux()['verdict'], 'PASS')

    def test_newer_only_declarations_are_resolved_against_the_installed_files(self):
        stage_kit(self.root, declare=[(LIBRARY/'gds/FA_*.gds').as_posix(), (LIBRARY/'gds/SDFFR_X1.gds').as_posix()])
        receipt = self.run_ux()
        self.assertEqual((receipt['verdict'], receipt['metrics']['newer_only_files']), ('PASS', 3), receipt['summary'])

        def keeps(tree, tag):
            ux.staged_switch(tree, tag)
            if tag == '4.5':
                (tree/LIBRARY/'gds/FA_X1.gds').write_bytes(b'left over')
        self.assertEqual(self.run_ux(switch=keeps)['metrics']['check.older_has_no_newer_only_files'], 0)
        for declare in ([(LIBRARY/'gds/ABSENT_*.gds').as_posix()], ['libs.ref/zpdk45_std/gds/NOPE.gds'],
                        [(LIBRARY/'gds/FA_X1.gds').as_posix(), 'libs.ref/zpdk45_std/gds/NOPE.gds']):
            stage_kit(self.root, declare=declare)
            with self.subTest(declare=declare):
                self.failing('match no installed file')

    def test_capabilities_are_the_kits_own(self):
        stage_kit(self.root)
        self.assertEqual(self.run_ux()['verdict'], 'PASS')
        (self.root/'models/capabilities.json').write_text('{not json')    # the review tree's registry is fine
        receipt = self.failing()
        self.assertEqual(receipt['metrics'].get('check.capabilities_clean'), 0)
        stage_kit(self.root, cli=False)
        shutil.rmtree(self.root/'tools')
        self.failing('capability inputs')
        add_cli(self.root)
        (self.root/'docs/limits.md').write_text('# Limits\n')
        self.assertEqual(self.failing()['metrics'].get('check.capabilities_clean'), 0)

    def test_malformed_markers_give_a_failed_receipt(self):
        stage_kit(self.root)
        marker = ux.read_marker(self.root)
        for change in ({'components': [None]}, {'components': 'x'}, {'components': [{'release': 'zz'}]},
                       {'components': [{'release': '5.0', 'installed': 'a'}]}, {'components': [{}]},
                       {'selectable_versions': 'x'}, {'selectable_versions': ['broken', '4.5']},
                       {'selectable_versions': [None, '5.0']}):
            ux.write_marker(self.root, {**marker, **change})
            with self.subTest(change=change):
                self.failing()
        (self.root/'tech/kit.json').write_text('[]')
        self.failing('not an object')
        (self.root/'tech/kit.json').unlink()
        (self.root/'tech/kit.json').mkdir()
        self.failing('marker')

    def test_a_truncated_stream_or_a_relabelled_timing_set_fails_the_gate(self):
        for relative in (LIBRARY/'gds/INV_X1.gds', LIBRARY/'gds/FA_X1.gds'):
            stage_kit(self.root)
            for base in (self.root, self.root/ux.VARIANTS/'5.0'):
                (base/relative).write_bytes((base/relative).read_bytes()[:-1])
            with self.subTest(view=relative.name):
                self.failing('GDSII')
        stage_kit(self.root)
        for base in (self.root, self.root/ux.VARIANTS/'5.0'):          # the legacy libraries under Euler views
            for lib in (base/LIBRARY/'liberty').glob('*.lib'):
                lib.write_bytes(liberty(LEGACY_CELLS, 'legacy'))
        self.failing()

    def test_the_older_leg_needs_legacy_views(self):
        switch, install = self.installed_only_kit()

        def marker_only(tree, tag):
            out = install(tree, tag)
            if tag == '4.5':
                shutil.rmtree(out/'libs.ref')
            return out
        receipt = self.failing(switch=switch, install=marker_only)
        self.assertNotIn('check.profile_older', receipt['metrics'])
        self.assertIn('legacy', receipt['summary'])

    def test_the_exclusion_list_covers_known_and_marker_declared_files(self):
        def keeps(name):
            def lazy(tree, tag):
                ux.staged_switch(tree, tag)
                if tag == '4.5':
                    (tree/LIBRARY/'gds'/name).write_bytes(b'left over')
            return lazy
        for retained in ('FA_X1.gds', 'SDFFR_X1.gds'):
            stage_kit(self.root)
            for five_only in ([(LIBRARY/'gds/FA_X1.gds').as_posix()], [(LIBRARY/'gds/SDFFR_X1.gds').as_posix()]):
                with self.subTest(retained=retained, five_only=five_only):
                    receipt = self.run_ux(switch=keeps(retained), five_only=five_only)
                    self.assertEqual(receipt['metrics']['check.older_has_no_newer_only_files'], 0)
        # Only one file is declared by the marker; the other Euler-only cell is still known.
        stage_kit(self.root, declare=[(LIBRARY/'gds/FA_X1.gds').as_posix()])
        self.assertEqual(self.run_ux(switch=keeps('SDFFR_X1.gds'))['verdict'], 'FAIL')
        stage_kit(self.root, declare=[(LIBRARY/'gds/FA_X1.gds').as_posix()])
        self.assertEqual(self.run_ux()['verdict'], 'PASS')

    def test_components_owned_by_a_technology_declaration_are_resolved(self):
        extra = LIBRARY/'extra/five.txt'
        for owner, tech, tag in (('policy.json', ('policy.json', {'release': '5.0'}), '5.0'),
                                 ('layer', ('layers.json', {'layers': [{'name': 'layer', 'release': 'v5.0'}]}), '5.0')):
            stage_kit(self.root)
            for base in (self.root, self.root/ux.VARIANTS/'5.0'):
                (base/extra).parent.mkdir(parents=True, exist_ok=True)
                (base/extra).write_text('x')
            (self.root/'tech').mkdir(exist_ok=True)
            (self.root/'tech'/tech[0]).write_text(json.dumps(tech[1]))
            marker = ux.read_marker(self.root)
            marker['components'] = [{'technology': owner, 'installed': [extra.as_posix()]}]
            ux.write_marker(self.root, marker)
            with self.subTest(owner=owner):
                self.assertEqual(self.run_ux()['verdict'], 'PASS')   # the known Euler-only cells are excluded too

                def keeps(tree, tag):
                    ux.staged_switch(tree, tag)
                    if tag == '4.5':
                        (tree/extra).parent.mkdir(parents=True, exist_ok=True)
                        (tree/extra).write_text('x')
                receipt = self.run_ux(switch=keeps)
                self.assertEqual(receipt['metrics']['check.older_has_no_newer_only_files'], 0)
        marker['components'] = [{'technology': 'absent', 'installed': ['x']}]    # unresolvable: fail closed
        ux.write_marker(self.root, marker)
        self.failing('absent')
        marker['components'] = [{'technology': 'layer', 'release': '5.0', 'installed': ['x']}]
        ux.write_marker(self.root, marker)
        (self.root/'tech/layers.json').write_text(json.dumps({'layers': [{'name': 'layer', 'release': 'v1.x'}]}))
        self.failing('MAJOR.MINOR')

    def test_a_directory_link_added_on_return_is_a_difference(self):
        stage_kit(self.root)
        table = ux.digest(self.root)
        os.symlink('gds', self.root/LIBRARY/'alias')
        self.assertTrue(ux.digest(self.root)[(LIBRARY/'alias').as_posix()].startswith('link:gds:'))
        self.assertEqual(len(ux.digest(self.root)), len(table) + 1)
        shutil.rmtree(self.root)
        stage_kit(self.root)
        calls = []

        def linking(tree, tag):
            ux.staged_switch(tree, tag)
            calls.append(tag)
            if len(calls) == 3:
                os.symlink('gds', tree/LIBRARY/'alias')
        receipt = self.failing(switch=linking)
        self.assertEqual(receipt['metrics']['changed_files'], 1)
        self.assertIn('alias', receipt['summary'])

    def test_a_malformed_capability_report_is_not_clean(self):
        stage_kit(self.root)
        stub = ("import sys\nsys.stdout.write(%r)\n")
        good = '{"missing_limit_ids": [], "unmapped_limit_sections": [], "registry_errors": []}'
        for text, clean in ((good, 1), ('{"missing_limit_ids": null, "unmapped_limit_sections": false, "registry_errors": 0}', 0),
                            ('{"missing_limit_ids": {}, "unmapped_limit_sections": "", "registry_errors": []}', 0),
                            ('{"missing_limit_ids": [], "unmapped_limit_sections": [], "registry_errors": [1]}', 0),
                            ('{"missing_limit_ids": [], "unmapped_limit_sections": []}', 0), ('[]', 0), ('', 0)):
            (self.root/'tools/zpdk45_cli.py').write_text(stub % text)
            with self.subTest(report=text[:50]):
                receipt = self.run_ux()
                self.assertEqual(receipt['metrics']['check.capabilities_clean'], clean, receipt['summary'])
                self.assertEqual(receipt['verdict'], 'PASS' if clean else 'FAIL')

    def test_a_read_only_copied_directory_is_still_removed(self):
        stage_kit(self.root)
        folder = self.root/'extra'
        folder.mkdir()
        (folder/'note.txt').write_bytes(b'abc')
        folder.chmod(0o500)
        self.addCleanup(folder.chmod, 0o700)
        receipt = self.run_ux()                  # run_ux asserts that the scratch directory is gone
        self.assertEqual(receipt['verdict'], 'PASS', receipt['summary'])

    def test_a_link_leaving_the_kit_is_refused(self):
        stage_kit(self.root)
        outside = Path(self.dir.name)/'outside.txt'
        outside.write_text('x')
        os.symlink(outside, self.root/'escape')
        self.failing('link leaves')

    def test_a_switch_that_leaves_the_source_unchanged_fails(self):
        switch, install = self.installed_only_kit()
        receipt = self.failing('left the source marker', switch=lambda tree, tag: None, install=install)
        self.assertEqual(receipt['metrics']['check.source_follows_switch'], 0)
        # Only the 4.5 leg is a no-op: the source marker still reads 5.0 although the installer builds 4.5.
        def stuck(tree, tag):
            if tag != '4.5':
                switch(tree, tag)
        receipt = self.failing('left the source marker', switch=stuck, install=install)
        self.assertEqual(receipt['metrics']['check.source_follows_switch'], 0)
        self.assertEqual(self.run_ux(switch=switch, install=install)['metrics']['check.source_follows_switch'], 1)

    def test_files_introduced_between_the_selected_releases_must_leave_with_the_downgrade(self):
        early = 'share/early-feature.txt'
        for base in (self.root, ):
            stage_kit(base)
        for variant in (self.root, self.root/ux.VARIANTS/'5.0'):
            (variant/early).parent.mkdir(parents=True, exist_ok=True)
            (variant/early).write_text('x')
        marker = ux.read_marker(self.root)
        marker['components'].append({'release': '4.6', 'installed': [early]})
        ux.write_marker(self.root, marker)
        self.assertEqual(self.run_ux()['verdict'], 'PASS')              # the downgrade removes it

        def keeps(tree, tag):
            ux.staged_switch(tree, tag)
            if tag == '4.5':
                (tree/early).write_text('x')
        receipt = self.run_ux(switch=keeps)
        self.assertEqual((receipt['verdict'], receipt['metrics']['check.older_has_no_newer_only_files']), ('FAIL', 0))

    def test_gds_without_a_layer_record_fails_the_gate_in_both_views(self):
        stage_kit(self.root)
        layer = record(13, 2, b'\x00\x01')
        for base in (self.root, self.root/ux.VARIANTS/'5.0'):
            path = base/LIBRARY/'gds/INV_X1.gds'
            path.write_bytes(path.read_bytes().replace(layer, record(14, 2, b'\x00\x01')))
        self.failing('GDSII')

    def test_malformed_liberty_or_an_orphan_cell_fails_the_gate_with_matching_hashes(self):
        for label, change, text in (('comma', with_comma, 'Liberty'), ('orphan', with_orphan, 'ORPHAN_X1')):
            stage_kit(self.root)
            for base in (self.root, self.root/ux.VARIANTS/'5.0'):
                rewrite_liberty(base, 'zpdk45_std__tt.lib', change)
            with self.subTest(label):
                self.failing(text)
        for refresh in (True, False):                                   # the older leg reads the 4.5 overlay
            stage_kit(self.root)
            rewrite_liberty(self.root/ux.VARIANTS/'4.5', 'zpdk45_std__tt.lib', with_comma, refresh=refresh)
            with self.subTest(older_refresh=refresh):
                receipt = self.failing('legacy')
                self.assertNotIn('check.profile_older', receipt['metrics'])
        stage_kit(self.root)
        rewrite_liberty(self.root/ux.VARIANTS/'4.5', 'zpdk45_std__tt.lib', lambda data: data + b'\n/* x */\n',
                        refresh=False)
        self.failing('recorded digest')                                  # a genuine record over an altered file

    def test_malformed_cdl_fails_the_gate(self):
        for label, old, new in (('endx', '.ENDS', '.ENDX'), ('comment', '.SUBCKT FA_X1 A Y\n.ENDS',
                                                                '.SUBCKT FA_X1 A Y\n*ENDS')):
            stage_kit(self.root)
            for base in (self.root, self.root/ux.VARIANTS/'5.0'):
                path = base/LIBRARY/'cdl/zpdk45_std.cdl'
                path.write_text(path.read_text().replace(old, new, 1))
            with self.subTest(label):
                self.failing('SPICE view is malformed')
        stage_kit(self.root)
        path = self.root/ux.VARIANTS/'4.5'/LIBRARY/'cdl/zpdk45_std.cdl'
        path.write_text(path.read_text().replace('.ENDS', '.ENDX', 1))
        self.failing('SPICE view is malformed')                          # the older leg is judged alike
        for header in ('.SUBCKT FA_X1 A Y params:', '.SUBCKT FA_X1 A PARAMS:'):
            stage_kit(self.root)
            for base in (self.root, self.root/ux.VARIANTS/'5.0'):
                path = base/LIBRARY/'cdl/zpdk45_std.cdl'
                path.write_text(path.read_text().replace('.SUBCKT FA_X1 A Y', header, 1))
            with self.subTest(header):
                self.failing('invalid ports of .SUBCKT FA_X1')

    def test_a_corrupt_pin_or_exchanged_macro_terminators_fail_the_gate_with_the_views_otherwise_intact(self):
        def exchanged(text):
            return text.replace('END FA_X1', 'END @').replace('END SDFFR_X1', 'END FA_X1').replace('END @', 'END SDFFR_X1')
        for label, change in (('pin keyword', lambda text: text.replace(lef_macro('INV_X1'), PIN_MACRO.replace(
                'DIRECTION', 'D!RECTION'))), ('terminators', exchanged)):
            stage_kit(self.root)
            for base in (self.root, self.root/ux.VARIANTS/'5.0'):
                path = base/LIBRARY/'lef/zpdk45_std.lef'
                path.write_text(change(path.read_text()))
            with self.subTest(label):
                self.failing('LEF is malformed')
        stage_kit(self.root)
        path = self.root/ux.VARIANTS/'4.5'/LIBRARY/'lef/zpdk45_std.lef'
        path.write_text(path.read_text().replace(lef_macro('INV_X1'), PIN_MACRO.replace('DIRECTION', 'D!RECTION')))
        self.failing('legacy')                                                   # the older leg is judged alike

    def test_a_legacy_timing_cell_without_a_physical_master_fails_the_gate_with_matching_hashes(self):
        stage_kit(self.root)
        rewrite_liberty(self.root/ux.VARIANTS/'4.5', 'zpdk45_std__tt.lib', with_orphan)
        receipt = self.failing('ORPHAN_X1')
        self.assertNotIn('check.profile_older', receipt['metrics'])

    def test_a_newer_only_path_behind_a_directory_link_is_found_whatever_the_first_inventory_held(self):
        declared = 'share/feature/*.tbl'
        stage_kit(self.root)
        self.add_five('share/feature/timing.tbl', b'table')

        def relink(tree, tag, number):
            if tag == '4.5':                                  # the switch removed the file; the bytes stay behind a link
                (tree/'share/kept').mkdir()
                (tree/'share/kept/kept.tbl').write_bytes(b'table')
                os.symlink('../kept', tree/'share/feature/older_link')
        receipt = self.run_ux(switch=self.switching(relink), five_only=[declared])
        self.assertEqual((receipt['verdict'], receipt['metrics']['check.older_has_no_newer_only_files']),
                         ('FAIL', 0))
        shutil.rmtree(self.root)
        stage_kit(self.root)
        self.add_five('share/feature/timing.tbl', b'table')
        self.assertEqual(self.run_ux(five_only=[declared])['verdict'], 'PASS')

    def test_the_reachable_inventory_enters_links_and_refuses_a_cycle(self):
        top = Path(self.dir.name)/'tree'
        (top/'a/inner').mkdir(parents=True)
        (top/'a/inner/file.txt').write_text('x')
        os.symlink('inner', top/'a/twin')                     # a second path to the same folder
        os.symlink('../b', top/'a/b_link')
        (top/'b').mkdir()
        (top/'b/leaf').write_text('y')
        names = ux.reachable_paths(top, ())
        self.assertLessEqual({'a/inner/file.txt', 'a/twin/file.txt', 'a/b_link/leaf'}, names)
        self.assertEqual(ux.inventory(top, ()) & {'a/twin/file.txt'}, set())     # the plain inventory never enters
        for label, link, target in (('an ancestor', 'a/inner/up', '..'), ('the tree itself', 'a/self', '.'),
                                    ('a cycle through two links', 'b/a_link', '../a')):
            os.symlink(target, top/link)
            with self.subTest(label), self.assertRaisesRegex(ValueError, 'directory link back to an ancestor'):
                ux.reachable_paths(top, ())
            (top/link).unlink()
        self.assertEqual(ux.reachable_paths(top, ()), names)
        with patch.object(ux.os, 'listdir', side_effect=PermissionError):
            with self.assertRaises(OSError):
                ux.reachable_paths(top, ())

    def test_a_timing_file_only_the_newer_record_selects_must_leave_with_the_downgrade(self):
        stage_kit(self.root)
        old, new = 'zpdk45_std__tt.lib', 'zpdk45_euler__tt.lib'
        for base in (self.root, self.root/ux.VARIANTS/'5.0'):
            directory = base/LIBRARY/'liberty'
            (directory/old).rename(directory/new)
            table = json.loads((directory/'record.json').read_text())
            table['files'][new] = table['files'].pop(old)
            (directory/'record.json').write_text(json.dumps(table))
        stale = (self.root/ux.VARIANTS/'5.0'/LIBRARY/'liberty'/new).read_bytes()

        def keeping(tree, tag, number):
            if tag == '4.5':                                  # a complete 4.5 timing set, and the extra library
                (tree/LIBRARY/'liberty'/new).write_bytes(stale)
        receipt = self.run_ux(switch=self.switching(keeping))
        self.assertEqual((receipt['verdict'], receipt['metrics']['check.older_has_no_newer_only_files']),
                         ('FAIL', 0))
        self.assertEqual(receipt['metrics']['newer_only_files'], 4)
        self.assertEqual(self.run_ux()['verdict'], 'PASS')

    def test_the_executable_bit_is_part_of_the_round_trip_digest(self):
        stage_kit(self.root)
        cli = self.root/'tools/zpdk45_cli.py'
        cli.chmod(0o755)

        def dropping(tree, tag, number):
            if number == 3:
                (tree/'tools/zpdk45_cli.py').chmod(0o644)
        receipt = self.run_ux(switch=self.switching(dropping))
        self.assertEqual((receipt['verdict'], receipt['metrics']['check.round_trip_identical']), ('FAIL', 0))
        self.assertIn('tools/zpdk45_cli.py', receipt['summary'])
        before = ux.digest(self.root)
        cli.chmod(0o644)
        self.assertNotEqual(ux.digest(self.root)['tools/zpdk45_cli.py'], before['tools/zpdk45_cli.py'])
        self.assertEqual(self.run_ux()['verdict'], 'PASS')

    def test_a_special_file_in_the_installed_tree_fails_at_once_instead_of_blocking(self):
        stage_kit(self.root)

        def fifo(tree, tag, number):
            if number == 1:
                os.mkfifo(tree/'share_pipe')

        def expire(*_):
            raise AssertionError('the inventory waited for a pipe')
        previous = signal.signal(signal.SIGALRM, expire)
        signal.alarm(60)
        try:
            receipt = self.failing('unsupported special file', switch=self.switching(fifo))
            pipe = Path(self.dir.name)/'pipe'
            os.mkfifo(pipe)
            with self.assertRaises(ValueError):
                ux._readable(pipe)
            os.symlink(pipe, Path(self.dir.name)/'pipe_link')
            with self.assertRaises(ValueError):
                ux._readable(Path(self.dir.name)/'pipe_link')
            self.assertFalse(ux._readable(self.dir.name))                           # a folder is no file
            self.assertFalse(ux._readable(Path(self.dir.name)/'absent'))
        finally:
            signal.alarm(0)
            signal.signal(signal.SIGALRM, previous)
        self.assertNotIn('check.profile_older', receipt['metrics'])

    def test_compiled_modules_of_a_removed_source_stay_visible_to_the_downgrade_check(self):
        import importlib.util
        source = 'share/euler.py'
        for label, leftover in (('beside the source', 'share/euler.pyc'),
                                ('in a cache folder', importlib.util.cache_from_source(source))):
            stage_kit(self.root)
            for base in (self.root, self.root/ux.VARIANTS/'5.0'):
                (base/source).parent.mkdir(parents=True, exist_ok=True)
                (base/source).write_text('x = 1\n')

            def compiling(tree, tag):
                ux.staged_switch(tree, tag)
                if tag == '4.5':
                    (tree/leftover).parent.mkdir(parents=True, exist_ok=True)
                    (tree/leftover).write_bytes(b'\0bytecode')
            with self.subTest(label):
                self.assertEqual(ux.module_path(leftover), source)
                receipt = self.run_ux(switch=compiling, five_only=[source])
                self.assertEqual((receipt['verdict'], receipt['metrics']['check.older_has_no_newer_only_files']),
                                 ('FAIL', 0))
            shutil.rmtree(self.root)
        stage_kit(self.root)                                              # the same declaration passes without bytecode
        for base in (self.root, self.root/ux.VARIANTS/'5.0'):
            (base/source).parent.mkdir(parents=True, exist_ok=True)
            (base/source).write_text('x = 1\n')
        self.assertEqual(self.run_ux(five_only=[source])['verdict'], 'PASS')

    def test_a_directory_link_keeps_a_newer_only_file_reachable_after_the_downgrade(self):
        declared = 'share/only/timing.tbl'
        stage_kit(self.root)
        for base in (self.root, self.root/ux.VARIANTS/'5.0'):
            (base/declared).parent.mkdir(parents=True, exist_ok=True)
            (base/declared).write_text('table')

        def relocating(tree, tag):
            ux.staged_switch(tree, tag)
            if tag == '4.5':                                              # the file moves, its folder becomes a link
                (tree/'share/retained').mkdir()
                (tree/'share/retained/timing.tbl').write_text('table')
                shutil.rmtree(tree/'share/only')
                os.symlink('retained', tree/'share/only')
        receipt = self.run_ux(switch=relocating, five_only=[declared])
        self.assertEqual((receipt['verdict'], receipt['metrics']['check.older_has_no_newer_only_files']),
                         ('FAIL', 0))
        shutil.rmtree(self.root)
        stage_kit(self.root)
        for base in (self.root, self.root/ux.VARIANTS/'5.0'):
            (base/declared).parent.mkdir(parents=True, exist_ok=True)
            (base/declared).write_text('table')
        self.assertEqual(self.run_ux(five_only=[declared])['verdict'], 'PASS')

    def add_five(self, relative, data=b'x'):
        """A file that exists in the 5.0 views of the kit and in its 5.0 overlay."""
        for base in (self.root, self.root/ux.VARIANTS/'5.0'):
            (base/relative).parent.mkdir(parents=True, exist_ok=True)
            (base/relative).write_bytes(data)

    def switching(self, after):
        """A staged switch that calls `after(tree, tag, number)` once the switch of the `number`th leg is done."""
        calls = []

        def switch(tree, tag):
            ux.staged_switch(tree, tag)
            calls.append(tag)
            after(tree, tag, len(calls))
        return switch

    def test_a_link_made_by_the_switch_or_the_install_must_stay_inside_the_kit(self):
        outside = Path(self.dir.name)/'outside.gds'
        stage_kit(self.root)
        outside.write_bytes((self.root/LIBRARY/'gds/INV_X1.gds').read_bytes())

        def linking(tree, tag, number):
            if tag == '5.0':                                    # the link appears only after the first copy was checked
                target = tree/LIBRARY/'gds/INV_X1.gds'
                target.unlink()
                os.symlink(outside, target)
        self.failing('link leaves', switch=self.switching(linking))
        switch, install = self.installed_only_kit()

        def installing(tree, tag):
            out = install(tree, tag)
            if tag == '5.0':
                (out/LIBRARY/'gds/INV_X1.gds').unlink()
                os.symlink(outside, out/LIBRARY/'gds/INV_X1.gds')
            return out
        self.failing('link leaves', switch=switch, install=installing)
        self.assertEqual(self.run_ux(switch=switch, install=install)['verdict'], 'PASS')     # the same adapter, no link

    def test_the_manifest_covers_the_bytes_behind_a_link(self):
        stage_kit(self.root)
        extra = LIBRARY/'doc/notes.txt'
        self.add_five(extra, b'notes')
        target = self.root/extra
        shutil.copyfile(target, self.root/'copy.txt')
        target.unlink()
        os.symlink('../../../copy.txt', target)
        first = ux.digest(self.root)[extra.as_posix()]
        (self.root/'copy.txt').write_bytes(b'other bytes')
        self.assertNotEqual(ux.digest(self.root)[extra.as_posix()], first)
        # A link whose target sits where the manifest does not look (the overlay folder) is still read through.
        stage_kit(self.root)
        self.add_five(extra, b'notes')

        def retarget(tree, tag, number):
            if tag == '5.0':
                view = tree/ux.VARIANTS/'5.0'/extra
                (tree/extra).unlink(missing_ok=True)
                os.symlink(os.path.relpath(view, tree/extra.parent), tree/extra)
                if number == 3:
                    view.write_bytes(b'other notes')                                 # same name, other bytes
        receipt = self.failing(switch=self.switching(retarget))
        self.assertEqual(receipt['metrics']['check.round_trip_identical'], 0, receipt['summary'])
        self.assertIn('notes.txt', receipt['summary'])

    def test_scratch_names_are_excluded_only_at_the_top_of_the_copy(self):
        stage_kit(self.root)
        for relative in ('build/pdk/x.txt', 'share/build/y.txt', '.git/config', 'share/.git/z.txt'):
            (self.root/relative).parent.mkdir(parents=True, exist_ok=True)
            (self.root/relative).write_text('x')
        table = ux.digest(self.root)
        self.assertFalse({'build/pdk/x.txt', '.git/config'} & set(table))
        self.assertLessEqual({'share/build/y.txt', 'share/.git/z.txt'}, set(table))
        self.assertLessEqual({'share/build/y.txt', 'share/.git/z.txt'}, ux.inventory(self.root))
        self.assertFalse({'build/pdk/x.txt', '.git/config'} & ux.inventory(self.root))
        copy = Path(self.dir.name)/'copy'
        shutil.copytree(self.root, copy, symlinks=True, ignore=ux._ignored(self.root))
        self.assertFalse((copy/'build').exists() or (copy/'.git').exists())
        self.assertTrue((copy/'share/build/y.txt').is_file() and (copy/'share/.git/z.txt').is_file())
        self.assertEqual(sorted(p.name for p in copy.rglob('*') if p.name == 'build'), ['build'])

    def test_a_declared_file_moved_into_a_nested_build_folder_is_still_a_leftover(self):
        declared = 'share/feature/timing.tbl'
        stage_kit(self.root)
        self.add_five(declared, b'table')

        def moving(tree, tag, number):
            if tag == '4.5':
                (tree/'share/feature/build').mkdir()
                (tree/'share/feature/build/timing.tbl').write_bytes(b'table')
        receipt = self.run_ux(switch=self.switching(moving), five_only=['share/feature/*.tbl'])
        self.assertEqual((receipt['verdict'], receipt['metrics']['check.older_has_no_newer_only_files']), ('FAIL', 0))
        self.assertEqual(self.run_ux(five_only=['share/feature/*.tbl'])['verdict'], 'PASS')    # removed for real

    def test_a_per_cell_file_of_a_cell_only_the_euler_inventory_has_must_leave_with_the_downgrade(self):
        from generators.digital.stdcells.euler_v2 import NAMES
        self.assertEqual(sorted(set(NAMES) - set(LEGACY_CELLS)), sorted(EULER_ONLY))
        stage_kit(self.root)
        for name in EULER_ONLY:
            def keeping(tree, tag, number, name=name):
                if tag == '4.5':
                    (tree/LIBRARY/'gds'/(name + '.gds')).write_bytes(b'left over')
            with self.subTest(name):
                receipt = self.run_ux(switch=self.switching(keeping))
                self.assertEqual((receipt['verdict'], receipt['metrics']['check.older_has_no_newer_only_files']),
                                 ('FAIL', 0))
        self.assertEqual(self.run_ux()['verdict'], 'PASS')

    def test_the_round_trip_digest_covers_installed_bytecode(self):
        source, compiled = 'share/model_release.py', 'share/model_release.pyc'
        stage_kit(self.root)
        self.add_five(source, b'RELEASE = 5.0\n')
        self.add_five(compiled, b'\0compiled 5.0')

        def corrupting(tree, tag, number):
            if tag == '5.0' and number == 3:
                (tree/compiled).write_bytes(b'\0compiled 4.0')
        receipt = self.run_ux(switch=self.switching(corrupting), five_only=[source])
        self.assertEqual((receipt['verdict'], receipt['metrics']['check.round_trip_identical']), ('FAIL', 0))
        self.assertIn('model_release.pyc', receipt['summary'])
        self.assertEqual(self.run_ux(five_only=[source])['verdict'], 'PASS')
        cache = 'share/__pycache__/model_release.cpython-312.pyc'
        self.add_five(cache, b'\0cached')
        self.assertLessEqual({compiled, cache}, set(ux.digest(self.root)))        # bytecode and cache folders are listed

    def test_a_root_cache_folder_and_an_explicit_bytecode_declaration_follow_their_modules(self):
        import importlib.util
        source, leftover = 'release_module.py', importlib.util.cache_from_source('release_module.py')
        self.assertEqual(ux.module_path(leftover), source)           # the cache folder at the root has no slash before it
        self.assertEqual(ux.module_path('a/__pycache__/m.cpython-312.pyc'), 'a/m.py')
        stage_kit(self.root)
        self.add_five(source, b'x = 1\n')

        def compiling(tree, tag, number):
            if number == 2:
                (tree/leftover).parent.mkdir(exist_ok=True)
                (tree/leftover).write_bytes(b'\0bytecode')
            elif number == 3:
                (tree/leftover).unlink()
        receipt = self.failing(switch=self.switching(compiling), five_only=[source])
        self.assertEqual(receipt['metrics']['check.older_has_no_newer_only_files'], 0)
        compiled = 'share/kit_util.pyc'                              # declared as the file it is, not as a module
        self.add_five(compiled, b'\0bytecode')
        receipt = self.run_ux(five_only=[compiled])
        self.assertEqual(receipt['verdict'], 'PASS', receipt['summary'])
        kept = lambda tree, tag, number: (tree/compiled).write_bytes(b'\0bytecode') if number == 2 else None
        self.assertEqual(self.failing(switch=self.switching(kept), five_only=[compiled])
                         ['metrics']['check.older_has_no_newer_only_files'], 0)

    def test_an_explicit_cache_folder_payload_is_staged_and_an_undeclared_cache_is_not(self):
        stage_kit(self.root)
        cache = 'share/__pycache__/payload.cpython-312.pyc'
        self.add_five(cache, b'\0payload')
        self.add_five('share/__pycache__/other.cpython-312.pyc', b'\0cache')
        copy = Path(self.dir.name)/'copy'
        shutil.copytree(self.root, copy, symlinks=True, ignore=ux._ignored(self.root, ux._explicit(self.root, [cache])))
        self.assertEqual(sorted(path.name for path in (copy/'share/__pycache__').iterdir()), ['payload.cpython-312.pyc'])
        self.assertTrue((copy/ux.VARIANTS/'5.0'/cache).is_file())
        self.assertEqual(self.run_ux(five_only=[cache])['verdict'], 'PASS')

    def test_cache_payloads_are_kept_by_the_inventory_rules_of_every_declaration(self):
        stage_kit(self.root)
        cache = 'share/__pycache__/'
        self.add_five(cache + 'payload.cpython-312.pyc', b'\0payload')
        self.add_five(cache + 'other.cpython-312.pyc', b'\0cache')

        def copied(keep):
            copy = Path(self.dir.name)/'copy'
            shutil.rmtree(copy, ignore_errors=True)
            shutil.copytree(self.root, copy, symlinks=True, ignore=ux._ignored(self.root, keep))
            return sorted(path.name for path in (copy/'share/__pycache__').iterdir()) \
                if (copy/'share/__pycache__').exists() else []
        for declared in (cache + 'payload.cpython-*.pyc', 'share/payload.py'):          # a glob; the module of the bytecode
            with self.subTest(declared):
                self.assertEqual(copied(ux._explicit(self.root, [declared])), ['payload.cpython-312.pyc'])
                self.assertEqual(self.run_ux(five_only=[declared])['verdict'], 'PASS')
        self.assertEqual(copied(ux._explicit(self.root, [])), [])
        shared = self.root/cache/'shared.dat'                                            # kept by an inherited entry
        shared.write_bytes(b'shared')
        config = ux.read_marker(self.root)
        ux.write_marker(self.root, {**config, 'inherited': [{'files': [cache + 'shared.dat']}]})
        self.assertEqual(copied(ux._explicit(self.root, [])), ['shared.dat'])
        self.assertEqual(self.run_ux()['verdict'], 'PASS')
        nested = cache + 'sub/__pycache__/payload.cpython-312.pyc'          # the module sits beside the inner cache
        self.add_five(nested, b'\0nested')

        def corrupting(tree, tag, number):
            if number == 3 and (tree/nested).exists():        # a pruned payload would pass unseen
                (tree/nested).write_bytes(b'\0other')
        for declared in (nested, cache + 'sub/payload.py', 'share/*.pyc', 'share/**'):
            ux.write_marker(self.root, {**config, 'inherited': [{'files': [declared]}]})
            with self.subTest(declared):
                self.assertIn('payload.cpython-312.pyc', self.failing(switch=self.switching(corrupting))['summary'])

    def test_a_declaration_iterator_is_read_once(self):
        stage_kit(self.root)
        self.failing('match no installed file', five_only=iter(['share/absent.index']))

    def test_an_unrelated_cache_folder_is_not_listed(self):
        if os.geteuid() == 0:
            self.skipTest('a privileged user can list any folder')
        stage_kit(self.root)
        (self.root/'random/__pycache__').mkdir(parents=True)
        (self.root/'random/__pycache__/x.cpython-312.pyc').write_bytes(b'\0x')
        (self.root/'random/__pycache__').chmod(0)
        (self.root/'random/data').mkdir()
        self.add_five('random/data/t.index', b'index')
        self.add_five('share/__pycache__/p.cpython-312.pyc', b'\0p')
        self.add_five('random/table.index', b'index')
        try:
            self.assertEqual(self.run_ux()['verdict'], 'PASS')
            for declared in ('[s]hare/__pycache__/p.cpython-*.pyc', 'random/data/*.index', 'random/data/t.inde?',
                             'random/table.index', 'random/table.inde[x]', 'random/table.inde?'):
                with self.subTest(declared):
                    self.assertEqual(self.run_ux(five_only=[declared])['verdict'], 'PASS')
            for declared in ('random/__pycache__/x.dat', '[r]andom/x.py', 'random/*.dat',     # reachable: still read
                             'random/x.p?', 'random/x.p[y]'):
                with self.subTest(declared):
                    self.failing('Permission denied', five_only=[declared])
        finally:
            (self.root/'random/__pycache__').chmod(0o755)

    def test_a_cache_is_reached_only_by_a_pattern_that_can_match_a_file_in_it_or_its_module(self):
        cache = 'random/__pycache__'
        for pattern in ('random/x.py', 'random/x.p?', 'random/x.p[y]', 'random/x.?y', 'random/x[.]py', 'random/x?py',
                        'random/[!/]*[y]', 'random/?.py', '*.py', 'random/[,-0].py', 'random/__pycache__/x.dat'):
            with self.subTest(reached=pattern):
                self.assertTrue(ux._reaches(pattern, cache))
        for pattern in ('random/table.index', 'random/table.inde[x]', 'random/table.inde?', 'random/x.p[x]',
                        'random/a.b.py', 'random/[.].py', 'random/[/]x.py', 'random/sub/x.p?', 'random/x.pyc'):
            with self.subTest(unreached=pattern):             # `a.b.<tag>.pyc` never stands for `a.b.py`
                self.assertFalse(ux._reaches(pattern, cache))
        self.assertTrue(ux._reaches('x.p?', '__pycache__'))
        self.assertFalse(ux._reaches('x.inde?', '__pycache__'))

    def test_an_unreadable_regular_file_on_the_downgraded_leg_fails(self):
        if os.geteuid() == 0:
            self.skipTest('a privileged user can read any file')
        stage_kit(self.root)
        (self.root/'share').mkdir(exist_ok=True)
        (self.root/'share/shared.txt').write_text('x\n')

        def locked(mode):
            def switch(tree, tag, number):
                if number in (2, 3):
                    (tree/'share/shared.txt').chmod(mode if number == 2 else 0o644)
            return self.switching(switch)
        self.assertEqual(self.run_ux(switch=locked(0o644))['verdict'], 'PASS')
        try:
            self.failing('PermissionError', switch=locked(0))
        finally:
            (self.root/'share/shared.txt').chmod(0o644)

    def test_a_special_file_on_the_downgraded_leg_fails_at_once(self):
        stage_kit(self.root)

        def fifo(tree, tag, number):
            if number == 2:
                os.mkfifo(tree/'share_pipe')
            elif number == 3:
                (tree/'share_pipe').unlink()                         # the round trip alone would not notice it

        def expire(*_):
            raise AssertionError('the inventory waited for a pipe')
        previous = signal.signal(signal.SIGALRM, expire)
        signal.alarm(60)
        try:
            self.failing('unsupported special file', switch=self.switching(fifo))
        finally:
            signal.alarm(0)
            signal.signal(signal.SIGALRM, previous)

    def test_a_declared_file_must_resolve_to_an_installed_file_not_a_folder(self):
        declared = 'share/euler/timing.tbl'

        def folder(tree, tag, number):
            if tag == '5.0':
                (tree/declared).mkdir(parents=True, exist_ok=True)
            elif (tree/declared).is_dir():
                (tree/declared).rmdir()                          # it disappears on the downgrade
        stage_kit(self.root)
        receipt = self.failing('match no installed file', switch=self.switching(folder), five_only=[declared])
        self.assertIn(declared, receipt['summary'])
        self.assertNotIn('check.older_has_no_newer_only_files', receipt['metrics'])
        self.assertTrue(ux._readable(self.root/LIBRARY/'gds/INV_X1.gds'))
        self.assertFalse(ux._readable(self.root/LIBRARY))                        # a folder
        os.symlink('absent', self.root/'dangling')
        self.assertFalse(ux._readable(self.root/'dangling'))
        self.add_five(declared)                                                 # the same declaration with a file passes
        self.assertEqual(self.run_ux(five_only=[declared])['verdict'], 'PASS')

    def test_the_gate_applies_the_installed_flows_version_rule(self):
        stage_kit(self.root, '5.0', pair=('4.5', '5.0'))
        marker = ux.read_marker(self.root)
        ux.write_marker(self.root, {**marker, 'version': '5.1', 'selectable_versions': ['4.5', '5.1']})
        for newer in ('5.1', '5.0'):
            self.failing(newer=newer)
        switch, install = self.installed_only_kit()                    # a projected marker above 5.0 is refused alike
        with self.assertRaisesRegex(ValueError, 'unknown'):
            kit_select.installed_profile(self.root_of_projected(install, '5.1'))

    def root_of_projected(self, install, tag):
        out = Path(self.dir.name)/'projected'
        out.mkdir()
        ux.write_marker(out, {'version': tag})
        return out

    def test_the_gate_judges_the_installed_marker_as_the_flow_does(self):
        switch, install = self.installed_only_kit()

        def wrong(tree, tag):
            out = install(tree, tag)
            (out/'tech/kit.json').write_text(json.dumps({'version': '4.99'}))
            return out
        self.failing(switch=switch, install=wrong)

    def test_an_unlistable_directory_fails_the_inventory_and_is_still_cleaned_up(self):
        stage_kit(self.root)
        real_scandir = os.scandir
        blocked = []

        def unlistable(path='.'):
            if blocked and str(path).endswith(blocked[0]):
                raise PermissionError(13, 'denied', str(path))
            return real_scandir(path)
        nested = (LIBRARY/'gds').as_posix()

        def lister(tree, tag):
            ux.staged_switch(tree, tag)
            if tag == '4.5':
                blocked.append(nested)
        with patch('os.scandir', unlistable):
            receipt = self.failing('PermissionError', switch=lister)
        self.assertNotIn('check.older_has_no_newer_only_files', receipt['metrics'])
        self.assertNotIn('check.profile_older', receipt['metrics'])       # the walk of the installed tree fails first
        with patch('os.scandir', unlistable):
            blocked[:] = ['gds']
            with self.assertRaises(PermissionError):
                ux.digest(self.root)
            with self.assertRaises(PermissionError):
                ux._files(self.root)
        if os.geteuid() == 0:
            self.skipTest('a privileged user can list any directory')
        folder = self.root/LIBRARY/'gds'
        folder.chmod(0)
        self.addCleanup(folder.chmod, 0o700)
        with self.assertRaises(PermissionError):
            ux.digest(self.root)
        folder.chmod(0o700)

    def installed_only_kit(self):
        """Source tree with the marker only; each install builds `build/pdk` from the overlay of its version."""
        stage_kit(self.root, installed_only=True)

        def switch(tree, tag):                                      # like set_version.py: the marker only
            config = ux.read_marker(tree)
            config['version'] = tag
            ux.write_marker(tree, config)

        def install(tree, tag, built=None):
            out = Path(tree)/'build/pdk'
            ux._force_remove(out)
            shutil.copytree(Path(tree)/ux.VARIANTS/(built or tag), out)
            (out/'tech').mkdir(exist_ok=True)
            (out/'tech/kit.json').write_text(json.dumps({'version': built or tag}))   # projected marker
            return out
        return switch, install

    def test_installed_views_are_built_and_compared_after_each_switch(self):
        switch, install = self.installed_only_kit()
        receipt = self.run_ux(switch=switch, install=install)
        self.assertEqual(receipt['verdict'], 'PASS', receipt['summary'])
        self.assertEqual(receipt['metrics']['newer_only_files'], 3)
        # An install that ignores the selection is caught.
        self.failing(switch=switch, install=lambda tree, tag: install(tree, tag, built='5.0'))
        # An install that produces nothing is caught.
        self.failing('produced no directory', switch=switch, install=lambda tree, tag: Path(tree)/'absent')
        # An install whose result changes between two builds of the same version is caught.
        count = []

        def drifting(tree, tag):
            out = install(tree, tag)
            count.append(tag)
            if tag == '5.0' and count.count('5.0') == 2:
                (out/LIBRARY/'gds/INV_X1.gds').write_bytes(b'drift')
            return out
        self.assertEqual(self.run_ux(switch=switch, install=drifting)['verdict'], 'FAIL')

    def test_a_kit_marker_without_selectable_versions_is_unsupported(self):
        stage_kit(self.root)
        ux.write_marker(self.root, {'version': '5.0'})               # the marker an installation carries
        self.assertEqual(self.run_ux()['verdict'], 'UNSUPPORTED')

    def test_a_cdl_master_spelled_differently_from_its_macro_fails_the_gate_in_both_views(self):
        stage_kit(self.root)
        for base in (self.root, self.root/ux.VARIANTS/'5.0'):
            path = base/LIBRARY/'cdl/zpdk45_std.cdl'
            path.write_text(path.read_text().replace('.SUBCKT INV_X1 A Y', '.SUBCKT iNV_X1 A Y', 1))
        self.failing('spells INV_X1 differently')
        stage_kit(self.root)
        path = self.root/ux.VARIANTS/'4.5'/LIBRARY/'cdl/zpdk45_std.cdl'
        path.write_text(path.read_text().replace('.SUBCKT INV_X1 A Y', '.SUBCKT iNV_X1 A Y', 1))
        receipt = self.failing('legacy SPICE view spells INV_X1 differently')
        self.assertNotIn('check.profile_older', receipt['metrics'])

    def test_an_invalid_lef_mask_fails_the_gate_in_both_views(self):
        broken = PIN_MACRO.replace('RECT 0.1', 'RECT MASK E 0.1')
        stage_kit(self.root)
        for base in (self.root, self.root/ux.VARIANTS/'5.0'):
            path = base/LIBRARY/'lef/zpdk45_std.lef'
            path.write_text(path.read_text().replace(lef_macro('INV_X1'), broken))
        self.failing('LEF is malformed')
        stage_kit(self.root)
        path = self.root/ux.VARIANTS/'4.5'/LIBRARY/'lef/zpdk45_std.lef'
        path.write_text(path.read_text().replace(lef_macro('INV_X1'), broken))
        self.failing('legacy LEF is malformed')

    def test_a_marker_component_list_that_turns_malformed_on_the_downgrade_leg_fails(self):
        stage_kit(self.root)

        def malformed(tree, tag, number):
            if tag == '4.5':
                config = ux.read_marker(tree)
                config['components'] = 42
                ux.write_marker(tree, config)
        receipt = self.failing('components must be a list of objects', switch=self.switching(malformed))
        self.assertNotIn('check.profile_older', receipt['metrics'])
        self.assertEqual(self.run_ux()['verdict'], 'PASS')

    def test_a_directory_link_back_to_an_ancestor_cannot_hide_a_retained_file(self):
        stage_kit(self.root)
        self.add_five('share/feature/older_link/genuine.tbl', b'table')

        def hiding(tree, tag, number):
            if number == 2:                                   # under 4.5 the bytes stay, under another name
                (tree/'share/feature/kept.tbl').write_bytes(b'table')
                (tree/'share/feature/older_link').rmdir()
                os.symlink('.', tree/'share/feature/older_link')
        receipt = self.failing('directory link back to an ancestor', switch=self.switching(hiding),
                               five_only=['share/feature/older_link/*.tbl'])
        self.assertNotEqual(receipt['metrics'].get('check.older_has_no_newer_only_files'), 1)
        shutil.rmtree(self.root)
        stage_kit(self.root)
        self.add_five('share/feature/older_link/genuine.tbl', b'table')
        self.assertEqual(self.run_ux(five_only=['share/feature/older_link/*.tbl'])['verdict'], 'PASS')

    def test_a_release_specific_output_without_a_declaration_must_leave_with_the_downgrade(self):
        extra = 'share/zpdk45/euler-v2-manifest.json'
        stage_kit(self.root)
        self.add_five(extra, b'{}')
        stock = self.run_ux()
        self.assertEqual((stock['verdict'], stock['metrics']['newer_only_files']), ('PASS', 4), stock['summary'])

        def restoring(tree, tag, number):
            if number == 2:                                   # the downgrade restores the same bytes under 4.5
                (tree/extra).parent.mkdir(parents=True, exist_ok=True)
                (tree/extra).write_bytes(b'{}')
        receipt = self.failing('older_has_no_newer_only_files', switch=self.switching(restoring))
        self.assertEqual(receipt['metrics']['check.older_has_no_newer_only_files'], 0)

    def test_a_clean_older_install_decides_what_an_unstaged_downgrade_may_keep(self):
        extra = 'share/zpdk45/euler-v2-manifest.json'
        stage_kit(self.root, installed_only=True)
        (self.root/ux.VARIANTS).rename(self.root/'.variants')         # no overlays: the gate must install again
        for relative in (extra, 'share/zpdk45/other.json'):
            (self.root/'.variants/5.0'/relative).parent.mkdir(parents=True, exist_ok=True)
            (self.root/'.variants/5.0'/relative).write_bytes(b'{}')

        def switch(tree, tag):
            config = ux.read_marker(tree)
            config['version'] = tag
            ux.write_marker(tree, config)

        def installing(forgotten):
            def install(tree, tag):                           # keeps its destination, like `make pdk`
                out = tree/'build/pdk'
                shutil.copytree(tree/'.variants'/tag, out, dirs_exist_ok=True)
                mine = ux._files(tree/'.variants'/tag)
                for relative in ux._files(tree/'.variants/5.0') - mine:
                    if relative.as_posix() != forgotten:
                        (out/relative).unlink(missing_ok=True)
                (out/'tech').mkdir(exist_ok=True)
                (out/'tech/kit.json').write_text(json.dumps({'version': tag}))
                return out
            return install
        receipt = self.run_ux(switch=switch, install=installing(None))
        self.assertEqual(receipt['verdict'], 'PASS', receipt['summary'])
        receipt = self.failing('older_has_no_newer_only_files', switch=switch, install=installing(extra))
        self.assertEqual(receipt['metrics']['check.older_has_no_newer_only_files'], 0)

    def test_a_staged_switch_keeps_the_executable_bit_of_a_script_that_returns(self):
        script = 'bin/euler-report'
        stage_kit(self.root)
        self.add_five(script, b'#!/bin/sh\n')
        for base in (self.root, self.root/ux.VARIANTS/'5.0'):
            (base/script).chmod(0o755)
        for tag in ('4.5', '5.0'):
            ux.staged_switch(self.root, tag)
        self.assertEqual((self.root/script).stat().st_mode & 0o777, 0o755)
        receipt = self.run_ux(five_only=[script])
        self.assertEqual(receipt['verdict'], 'PASS', receipt['summary'])
        self.assertEqual(receipt['metrics']['check.round_trip_identical'], 1)

    def test_a_declaration_through_a_directory_link_matches_on_the_first_leg(self):
        stage_kit(self.root)
        (self.root/'share/real').mkdir(parents=True)
        (self.root/'share/real/terms.tbl').write_bytes(b'terms')
        os.symlink('real', self.root/'share/euler')

        def relink(tree, tag, number):
            link = tree/'share/euler'
            if number == 2:                                   # the downgrade removes the link
                link.unlink()
            elif number == 3 and not link.is_symlink():       # the return restores it
                os.symlink('real', link)
        receipt = self.run_ux(switch=self.switching(relink), five_only=['share/euler/terms.tbl'])
        self.assertEqual(receipt['verdict'], 'PASS', receipt['summary'])
        self.assertGreaterEqual(receipt['metrics']['newer_only_files'], 1)
        self.failing('match no installed file', five_only=['share/euler/absent.tbl'])      # a regular file is still required
        (self.root/'share/real/terms.tbl').unlink()
        (self.root/'share/real/terms.tbl').mkdir()                                       # a folder is no file
        self.failing('match no installed file', switch=self.switching(relink), five_only=['share/euler/terms.tbl'])

    def test_a_legacy_leg_with_swapped_timing_corners_fails_the_gate(self):
        stage_kit(self.root)
        path = self.root/ux.VARIANTS/'4.5'/LIBRARY/'liberty/record.json'
        table = json.loads(path.read_text())
        files = table['files']
        files['zpdk45_std__ss.lib']['corner'], files['zpdk45_std__ff.lib']['corner'] = 'ff', 'ss'
        path.write_text(json.dumps(table))
        receipt = self.failing('is not characterized at the')
        self.assertNotIn('check.profile_older', receipt['metrics'])

    def breaking(self, tag, change):
        """A switch that applies `change(config)` to the marker once it has switched to `tag`."""
        def after(tree, current, number):
            if current == tag:
                config = ux.read_marker(tree)
                change(config)
                ux.write_marker(tree, config)
        return self.switching(after)

    def test_the_tap_cell_missing_from_every_euler_view_fails_the_gate(self):
        stage_kit(self.root)
        self.assertEqual(self.run_ux()['verdict'], 'PASS')
        for base in (self.root, self.root/ux.VARIANTS/'5.0'):
            without_cell(base, EULER_CELLS, 'TAPCELL_X1', '5.0')
        self.failing('lacks cells TAPCELL_X1')

    def test_a_cdl_header_the_merge_cannot_read_fails_the_gate_on_both_legs(self):
        good = '.SUBCKT INV_X1 A Y\n'
        for bad in ('.SUBCKT\tINV_X1 A Y\n', '.SUBCKT INV_X1 A\n+ Y\n'):
            for tag in ('4.5', '5.0'):
                stage_kit(self.root)
                paths = [self.root/ux.VARIANTS/tag/LIBRARY/'cdl/zpdk45_std.cdl']
                paths += [self.root/LIBRARY/'cdl/zpdk45_std.cdl'] * (tag == '5.0')
                for path in paths:
                    path.write_text(path.read_text().replace(good, bad, 1))
                with self.subTest(header=bad, tag=tag):
                    receipt = self.failing('single-line form')
                    self.assertNotIn('check.profile_newer_again', receipt['metrics'])
                shutil.rmtree(self.root)

    def test_a_required_view_replaced_by_a_pipe_fails_at_once_on_the_downgrade_leg(self):
        stage_kit(self.root)

        def pipe(tree, tag, number):
            if tag == '4.5':
                lef = tree/LIBRARY/'lef/zpdk45_std.lef'
                lef.unlink()
                os.mkfifo(lef)

        def expire(*_):
            raise AssertionError('the gate waited for a pipe')
        previous = signal.signal(signal.SIGALRM, expire)
        signal.alarm(60)
        try:
            receipt = self.failing('legacy view missing or unreadable', switch=self.switching(pipe))     # leftovers are 0
        finally:
            signal.alarm(0)
            signal.signal(signal.SIGALRM, previous)
        self.assertNotIn('check.profile_older', receipt['metrics'])

    def test_the_marker_as_received_binds_every_leg_and_its_declared_fields_are_validated(self):
        stage_kit(self.root)
        original = ux.read_marker(self.root)
        cases = (('differ from the config', lambda c: c.update(selectable_versions=['3.0', '4.5'])),
                 ('non_mos_devices', lambda c: c.update(non_mos_devices=None)),
                 ('release', lambda c: c['components'][0].update(release='bad')))
        for message, change in cases:
            with self.subTest(message=message, leg='downgrade'):
                receipt = self.failing(message, switch=self.breaking('4.5', change))
                self.assertNotIn('check.profile_older', receipt['metrics'])
            if message != 'differ from the config':
                config = json.loads(json.dumps(original))              # the marker as received is judged at selection
                change(config)
                ux.write_marker(self.root, config)
                with self.subTest(message=message, leg='entry'):
                    self.failing(message)
                ux.write_marker(self.root, original)
        self.assertEqual(self.run_ux()['verdict'], 'PASS')

    def installing_extra(self, retained):
        """An installer that keeps its destination, like `make pdk`, and writes an index no overlay names on 5.0."""
        extra = 'share/euler-v2-index.json'

        def install(tree, tag):
            out = tree/'build/pdk'
            shutil.copytree(tree/ux.VARIANTS/tag, out, dirs_exist_ok=True)
            for relative in ux._files(tree/ux.VARIANTS/'5.0') - ux._files(tree/ux.VARIANTS/tag):
                (out/relative).unlink(missing_ok=True)
            if tag == '5.0':
                (out/extra).parent.mkdir(parents=True, exist_ok=True)
                (out/extra).write_bytes(b'{}')
            elif not retained:
                (out/extra).unlink(missing_ok=True)
            (out/'tech').mkdir(exist_ok=True)
            (out/'tech/kit.json').write_text(json.dumps({'version': tag}))
            return out
        return install

    def test_an_output_of_the_installer_that_no_overlay_names_must_leave_with_the_downgrade(self):
        switch, _ = self.installed_only_kit()                          # overlays present; the installer writes the rest
        receipt = self.run_ux(switch=switch, install=self.installing_extra(retained=False))
        self.assertEqual(receipt['verdict'], 'PASS', receipt['summary'])
        receipt = self.failing('older_has_no_newer_only_files', switch=switch, install=self.installing_extra(retained=True))
        self.assertEqual(receipt['metrics']['check.older_has_no_newer_only_files'], 0)

    def test_gds_units_of_zero_fail_the_gate_in_both_views(self):
        good = record(3, 5, _real(0.001) + _real(1e-9))
        stage_kit(self.root)
        for base in (self.root, self.root/ux.VARIANTS/'5.0'):
            path = base/LIBRARY/'gds/INV_X1.gds'
            path.write_bytes(path.read_bytes().replace(good, record(3, 5, bytes(16))))
        self.failing('UNITS')
        stage_kit(self.root)
        path = self.root/ux.VARIANTS/'4.5'/LIBRARY/'gds/INV_X1.gds'
        path.write_bytes(path.read_bytes().replace(good, record(3, 5, bytes(16))))
        self.failing('UNITS')

    def test_an_unreadable_lef_symmetry_fails_the_gate_in_both_views(self):
        broken = lef_macro('INV_X1').replace('  PIN A', f'  SYMMETRY R{91} ;\n  PIN A')
        stage_kit(self.root)
        for base in (self.root, self.root/ux.VARIANTS/'5.0'):
            path = base/LIBRARY/'lef/zpdk45_std.lef'
            path.write_text(path.read_text().replace(lef_macro('INV_X1'), broken))
        self.failing('LEF is malformed')
        stage_kit(self.root)
        path = self.root/ux.VARIANTS/'4.5'/LIBRARY/'lef/zpdk45_std.lef'
        path.write_text(path.read_text().replace(lef_macro('INV_X1'), broken))
        self.failing('legacy LEF is malformed')

    def test_the_euler_cdl_under_a_legacy_leg_fails_the_gate(self):
        stage_kit(self.root)
        cdl = LIBRARY/'cdl/zpdk45_std.cdl'
        (self.root/ux.VARIANTS/'4.5'/cdl).write_bytes((self.root/ux.VARIANTS/'5.0'/cdl).read_bytes())
        receipt = self.failing('later-release masters')
        self.assertNotIn('check.profile_older', receipt['metrics'])

    def test_declared_projected_marker_fields_fail_the_gate_unless_valid_or_omitted(self):
        switch, install = self.installed_only_kit()

        def projecting(extra):
            def build(tree, tag):
                out = install(tree, tag)
                (out/'tech/kit.json').write_text(json.dumps({'version': tag, **extra}))
                return out
            return build
        for extra in ({'thkox_body_modes': None}, {'extended_reader_from': 'bad'}, {'thkox_body_modes': ['separate']}):
            with self.subTest(extra):
                self.failing(next(iter(extra)), switch=switch, install=projecting(extra))
        for extra in ({}, {'thkox_body_modes': ['tied']}, {'extended_reader_from': '4.5'}):
            with self.subTest(extra):
                receipt = self.run_ux(switch=switch, install=projecting(extra))
                self.assertEqual(receipt['verdict'], 'PASS', receipt['summary'])
        for change in (lambda c: c.update(thkox_body_modes=None), lambda c: c.update(extended_reader_from='bad')):
            self.failing(switch=self.breaking('4.5', change))      # a source marker is judged alike

    def test_the_source_pair_is_validated_on_every_leg_even_with_a_version_only_installed_marker(self):
        switch, install = self.installed_only_kit()
        self.assertEqual(self.run_ux(switch=switch, install=install)['verdict'], 'PASS')
        for leg in ('4.5', '5.0'):
            def mutating(tree, tag):
                switch(tree, tag)
                if tag == leg and tree.name != 'clean':
                    config = ux.read_marker(tree)
                    config['selectable_versions'] = ['3.0', leg]
                    ux.write_marker(tree, config)
            with self.subTest(leg):
                self.failing('differ from the config', switch=mutating, install=install)

    def test_the_clean_reference_install_must_itself_be_the_older_release(self):
        switch, _ = self.installed_only_kit()
        install = self.installing_extra(retained=True)               # 5.0 writes an index, and the downgrade keeps it
        stuck = lambda tree, tag: None if tree.name == 'clean' else switch(tree, tag)     # the reference stays at 5.0
        self.failing('left the source marker at', switch=stuck, install=install)

        def wrong_pair(tree, tag):
            switch(tree, tag)
            if tree.name == 'clean':
                config = ux.read_marker(tree)
                config['selectable_versions'] = ['3.0', '4.5']
                ux.write_marker(tree, config)
        self.failing('differ from the config', switch=wrong_pair, install=install)
        newer_install = lambda tree, tag: install(tree, '5.0' if tree.name == 'clean' else tag)   # builds the 5.0 views
        self.failing('does not match', switch=switch, install=newer_install)

    def test_exact_installed_names_decide_before_module_names(self):
        switch, _ = self.installed_only_kit()

        def installing(retained):
            def install(tree, tag):
                out = tree/'build/pdk'
                shutil.copytree(tree/ux.VARIANTS/tag, out, dirs_exist_ok=True)
                for relative in ux._files(tree/ux.VARIANTS/'5.0') - ux._files(tree/ux.VARIANTS/tag):
                    (out/relative).unlink(missing_ok=True)
                (out/'share').mkdir(exist_ok=True)
                (out/'share/kit_util.py').write_text('x = 1\n')       # both releases ship the source
                if tag == '5.0':
                    (out/'share/kit_util.pyc').write_bytes(b'\0bytecode')     # only 5.0 compiles it
                elif not retained:
                    (out/'share/kit_util.pyc').unlink(missing_ok=True)
                (out/'tech').mkdir(exist_ok=True)
                (out/'tech/kit.json').write_text(json.dumps({'version': tag}))
                return out
            return install
        receipt = self.run_ux(switch=switch, install=installing(retained=False))
        self.assertEqual(receipt['verdict'], 'PASS', receipt['summary'])
        receipt = self.failing('older_has_no_newer_only_files', switch=switch, install=installing(retained=True))
        self.assertEqual(receipt['metrics']['check.older_has_no_newer_only_files'], 0)

    def test_a_broken_gds_colrow_lef_number_site_or_files_list_fails_the_gate(self):
        tail = record(7, 0) + record(4, 0)
        aref = (record(11, 0) + record(18, 6, gds_text('INV_X1')) + record(19, 2, b'\x00\x01')
                + record(16, 3, struct.pack('>6i', 0, 0, 200, 0, 0, 200)) + record(17, 0))
        macro = b'MACRO INV_X1\n'
        for label, path, change, text in (
                ('truncated COLROW', 'gds/INV_X1.gds', lambda d: d[:-len(tail)] + aref + tail, 'COLROW'),
                ('infinite SIZE', 'lef/zpdk45_std.lef', lambda d: d.replace(macro, macro + b'  SIZE 1e309 BY 1.4 ;\n'),
                 'LEF is malformed'),
                ('partial FOREIGN', 'lef/zpdk45_std.lef', lambda d: d.replace(macro, macro + b'  FOREIGN INV_X1 1 ;\n'),
                 'LEF is malformed'),
                ('renamed SITE', 'lef/zpdk45_std.lef', lambda d: d.replace(b'zpdk45_core', b'zpdk45_corf'), 'SITE zpdk45_core')):
            for bases in ((self.root, self.root/ux.VARIANTS/'5.0'), (self.root/ux.VARIANTS/'4.5',)):
                stage_kit(self.root)
                for base in bases:
                    (base/LIBRARY/path).write_bytes(change((base/LIBRARY/path).read_bytes()))
                with self.subTest(f'{label} {bases[-1].name}'):
                    self.failing(text)
                shutil.rmtree(self.root)
        stage_kit(self.root)
        config = ux.read_marker(self.root)
        config['components'][0]['files'] = None
        ux.write_marker(self.root, config)
        self.failing('files must be a list of relative path strings')

    def test_a_failed_negative_control_gives_a_failed_receipt_not_a_crash(self):
        stage_kit(self.root)
        control = {'control_id': 'byte-corruption', 'expected': 'FAIL', 'observed': 'PASS', 'passed': False}
        receipt = self.failing(negative_controls=[control])
        self.assertEqual(receipt['negative_controls'], [control])
        self.assertIn('negative control', receipt['summary'])

    def source_beside_bytecode(self, installed, retain):
        """5.0 ships `share/kit_util.py`, 4.5 only `share/kit_util.pyc`; `retain` keeps the source on the downgrade."""
        if installed:
            switch, install = self.installed_only_kit()
        else:
            stage_kit(self.root)
            switch, install = ux.staged_switch, ux.staged_install
        for tag, name in (('5.0', 'kit_util.py'), ('4.5', 'kit_util.pyc')):
            for base in (self.root/ux.VARIANTS/tag, *([self.root] if tag == '5.0' and not installed else [])):
                (base/'share').mkdir(parents=True, exist_ok=True)
                (base/'share'/name).write_bytes(b'x = 1\n' if name.endswith('.py') else b'\0bytecode')
        inner_switch, inner_install = switch, install
        if retain:
            def switch(tree, tag):
                inner_switch(tree, tag)
                if tag == '4.5' and not installed:
                    (tree/'share/kit_util.py').write_bytes(b'x = 1\n')

            def install(tree, tag):
                out = Path(inner_install(tree, tag))
                if tag == '4.5' and installed and tree.name != 'clean':      # the clean reference stays correct
                    (out/'share/kit_util.py').write_bytes(b'x = 1\n')
                return out
        return switch, install

    def test_an_exact_source_path_only_the_newer_release_ships_must_leave_beside_a_kept_bytecode(self):
        for installed in (False, True):
            for retain, verdict in ((False, 'PASS'), (True, 'FAIL')):
                with self.subTest(installed=installed, retain=retain):
                    switch, install = self.source_beside_bytecode(installed, retain)
                    receipt = self.run_ux(switch=switch, install=install)
                    self.assertEqual(receipt['verdict'], verdict, receipt['summary'])
                    if retain:
                        self.assertEqual(receipt['metrics']['check.older_has_no_newer_only_files'], 0)
                shutil.rmtree(self.root)

    def min_max(self, swap_in=None):
        """Give every view of the staged kit (both overlays and the active views) a min and max Liberty release."""
        for base, tag, cells in ((self.root/ux.VARIANTS/'4.5', '4.5', LEGACY_CELLS),
                                 (self.root/ux.VARIANTS/'5.0', '5.0', EULER_CELLS), (self.root, '5.0', EULER_CELLS)):
            as_min_max(base, tag, cells, swap=tag == swap_in)

    def test_swapped_min_and_max_views_fail_the_gate_in_both_libraries(self):
        stage_kit(self.root)
        self.min_max()
        self.assertEqual(self.run_ux()['verdict'], 'PASS')
        for tag, leg in (('4.5', 'check.profile_older'), ('5.0', 'check.profile_newer')):
            shutil.rmtree(self.root)
            stage_kit(self.root)
            self.min_max(swap_in=tag)
            with self.subTest(tag=tag):
                receipt = self.failing('view library')
                self.assertNotIn(leg, receipt['metrics'])

    def test_real_switch_and_install_commands_run_in_the_copied_tree(self):
        stage_kit(self.root, installed_only=True)
        for relative, text in (('generators/klayout/set_version.py', SET_VERSION),
                               ('generators/klayout/pdk.py', 'PRUNE = True\n' + PDK)):
            (self.root/relative).parent.mkdir(parents=True, exist_ok=True)
            (self.root/relative).write_text(text)
        receipt = self.run_ux(switch=ux.real_switch, install=ux.real_install)
        self.assertEqual(receipt['verdict'], 'PASS', receipt['summary'])
        self.assertFalse((self.root/'build').exists())                   # the caller's tree is untouched
        # The destination is reused, so a builder that forgets to prune later-release files is caught.
        (self.root/'generators/klayout/pdk.py').write_text('PRUNE = False\n' + PDK)
        lazy = self.failing(switch=ux.real_switch, install=ux.real_install)
        self.assertEqual(lazy['metrics']['check.older_has_no_newer_only_files'], 0)

    def test_a_child_that_times_out_is_killed_with_its_group(self):
        pid_file = Path(self.dir.name)/'pid'
        code = ("import subprocess,sys,time;"
                "c=subprocess.Popen([sys.executable,'-c','import time;time.sleep(60)']);"
                f"open({str(pid_file)!r},'w').write(str(c.pid));time.sleep(60)")
        with patch.object(ux, 'TIMEOUT', 2), self.assertRaises(ux.subprocess.TimeoutExpired):
            ux._child([ux.sys.executable, '-c', code], self.dir.name)
        pid = int(pid_file.read_text())
        for _ in range(100):                                # up to 10 s, for a loaded host
            if not self._alive(pid):
                break
            ux.time.sleep(0.1)
        else:
            self.fail('grandchild still running')

    @staticmethod
    def _alive(pid):
        """True while the process runs; gone only when it is absent or a confirmed zombie.

        A status that cannot be read or parsed is indeterminate and raises: it never counts as termination.
        """
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        text = Path(f'/proc/{pid}/stat').read_text()
        fields = text.rsplit(')', 1)[1].split()
        if not fields or len(fields[0]) != 1 or not fields[0].isalpha():
            raise AssertionError(f'unparsable process status for {pid}: {text[:80]!r}')
        return fields[0] != 'Z'

    def test_an_unreadable_process_status_is_indeterminate(self):
        self.assertTrue(self._alive(os.getpid()))
        with patch.object(Path, 'read_text', side_effect=PermissionError(13, 'denied')):
            with self.assertRaises(PermissionError):
                self._alive(os.getpid())
        with patch.object(Path, 'read_text', return_value='1 (x)'):
            with self.assertRaises(AssertionError):
                self._alive(os.getpid())
