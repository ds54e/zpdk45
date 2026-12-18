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
