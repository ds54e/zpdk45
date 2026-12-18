# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Compose the 64x32 (256 B, 2048 bit) SRAM macro from eight 32x8 tiles.
The netlist's logic makes A[5] select a tile row and multiplexes Q. The layout is
PLACEMENT ONLY (that logic and all wiring are not drawn): do not tape it out, and
a receipt whose checks all pass is UNSUPPORTED. Nothing from checks is imported
here; build_tile loads the tile compiler on first use, which loads checks.common.
"""
from contextlib import suppress
import ctypes
from fractions import Fraction
from hashlib import sha256
from math import inf
from operator import attrgetter
import os
from pathlib import Path
import re
import stat
import subprocess
from tempfile import TemporaryDirectory

from env.python_requirement import require_python
require_python()
from generators.digital.stdcells.generate import cdl
from generators.digital.stdcells.junction import decimal
from generators.klayout.manifest import executable
from generators.klayout.netlist_ref import subcircuits
from generators.pcells.tapvia import Inputs
from generators.sram.lef import rectangle_line
from generators.zprobe._runtime import single_thread_env
from generators.zprobe.schema import validate_receipt
from tools.strict_io import RENAME_NOREPLACE, _open_directory, canonical_json, parse_strict_json, safe_path

WORDS, BITS, TOTAL_BITS, CAPACITY_BYTES = 64, 32, 2048, 256
TILE_WORDS, TILE_BITS, TILE_ROWS, TILE_COLS = 32, 8, 2, 4
NAME, STEM, TILE = 'SRAM_64X32_256B', 'sram_64x32_256b', 'ZPDK45_SRAM_32X8'
LABEL, DIGEST_ERROR = '64x32_256B', 'Receipt body SHA-256 differs'
IDENTITY = dict(case_id='sram-64x32-phys-256b', domain='digital', words=WORDS, bits=BITS, honest_label=LABEL)
CHECKS = ('regenerated_views', 'abstract', 'manifest', 'placement', 'netlist', 'far_column_read_write')
FILES = {kind: f'{STEM}.{kind}' for kind in ('gds', 'cdl', 'lef', 'manifest.json')}
UNITS, HALO, PAD = 2000, 2000, 560  # Database units per um, 1 um between tiles, 0.28 um pads.
SITES = tuple((r, c) for r in range(TILE_ROWS) for c in range(TILE_COLS))
MODEL = Path(__file__).resolve().parents[2] / 'models/lib/zpdk45.lib'
_bounds = attrgetter('left', 'bottom', 'right', 'top')


def _verdict(ok):
    return 'PASS' if ok else 'FAIL'


def _bus(name, width, low=0):
    return [f'{name}[{low + i}]' for i in reversed(range(width))]


PORTS = ([(p, 'INPUT') for p in ('CLK', 'CS', 'WE', *_bus('A', 6), *_bus('D', BITS))]
         + [(p, 'OUTPUT') for p in _bus('Q', BITS)] + [('VDD', 'INOUT'), ('VSS', 'INOUT')])
PIN_NAMES = [pin for pin, _ in PORTS]
TILE_PORTS = ['CLK', 'CS', 'WE', *_bus('A', 5), *_bus('DIN', TILE_BITS), *_bus('DOUT', TILE_BITS), 'VDD', 'VSS']


def top_cards():  # Bank decode, eight tiles and the read multiplexer. RSEL keeps the last read bank.
    def gate(name, cell, *nets):
        return ' '.join([f'X{name}', *nets, 'VDD', 'VSS', cell])

    cards = [gate('a5_n', 'INV_X1', 'A[5]', 'A5_B'), gate('cs_r0', 'AND2_X1', 'CS', 'A5_B', 'CS_R0'),
             gate('cs_r1', 'AND2_X1', 'CS', 'A[5]', 'CS_R1'), gate('we_n', 'INV_X1', 'WE', 'WE_B'),
             gate('read', 'AND2_X1', 'CS', 'WE_B', 'READ'), gate('rsel', 'DFF_X1', 'RSEL_D', 'CLK', 'RSEL'),
             gate('rsel_hold', 'MUX2_X1', 'RSEL', 'A[5]', 'READ', 'RSEL_D')]
    cards += [gate(f'bank_r{r}_c{c}', TILE, 'CLK', f'CS_R{r}', 'WE', *_bus('A', 5), *_bus('D', TILE_BITS, 8*c),
                   *_bus(f'Q_R{r}', TILE_BITS, 8*c)) for r, c in SITES]
    return cards + [gate(f'qmux{b}', 'MUX2_X1', f'Q_R0[{b}]', f'Q_R1[{b}]', 'RSEL', f'Q[{b}]') for b in range(BITS)]


def check_netlist(text):
    defs = subcircuits(text)[0]
    _, ports, calls = defs.get(NAME.lower(), (None, [], []))
    tile_ports = list(defs.get(TILE.lower(), (None, [], []))[1])  # The tile cards connect by position.
    return _verdict(tile_ports == TILE_PORTS and list(ports) == PIN_NAMES and sum(c[-1] == TILE for c in calls) == 8
                    and [' '.join(c) for c in calls] == top_cards())


def check_placement(boxes):  # Eight equal tiles on the exact 2x4 pitch; any overlap breaks the pitch.
    boxes = sorted(boxes, key=lambda b: (b[1], b[0]))
    w, h = (boxes[0][2] - boxes[0][0], boxes[0][3] - boxes[0][1]) if boxes else (0, 0)
    expected = [(c*(w+HALO), r*(h+HALO), c*(w+HALO)+w, r*(h+HALO)+h) for r, c in SITES]
    return _verdict(w > 0 and h > 0 and boxes == expected)


def _open_gds(path):
    import klayout.db as db
    layout = db.Layout()
    layout.read(str(path))
    metal = Inputs().layers['metal5']
    return db, layout, {k: layout.layer(metal['gds_layer'], metal['purposes'][k]) for k in ('drawing', 'pin', 'label')}


def compose_gds(tile_gds, path, outline_layer):
    db, layout, layers = _open_gds(tile_gds)
    tile, top = layout.cell(TILE), layout.create_cell(NAME)
    box = tile.bbox()
    for r, c in SITES:
        shift = db.Trans(c*(box.width()+HALO) - box.left, r*(box.height()+HALO) - box.bottom)
        top.insert(db.CellInstArray(tile.cell_index(), shift))
    for i, pin in enumerate(PIN_NAMES):
        pad = db.Box(HALO + 2*PAD*i, 0, HALO + 2*PAD*i + PAD, PAD)
        top.shapes(layers['drawing']).insert(pad)
        top.shapes(layers['pin']).insert(pad)
        top.shapes(layers['label']).insert(db.Text(pin, db.Trans(pad.center().x, pad.center().y)))
    top.shapes(layout.layer(*outline_layer)).insert(top.bbox())
    options = db.SaveLayoutOptions()
    options.gds2_write_timestamps = False
    layout.write(str(path), options)


def read_gds(path):  # The macro bounds, tile boxes and labelled pin pads actually drawn.
    _, layout, layers = _open_gds(path)
    top = layout.top_cell()
    labels = [s.text for s in top.shapes(layers['label']).each()]
    pads = {t.string: _bounds(s.box) for s in top.shapes(layers['pin']).each()
            for t in labels if s.box.contains(t.trans.disp.to_p())}
    tiles = [_bounds(i.bbox()) for i in top.each_inst() if i.cell.name == TILE and not i.is_regular_array()]
    return _bounds(top.bbox()), tiles, pads


def render_lef(bounds, tiles, pads):
    left, bottom, right, top = (Fraction(v, UNITS) for v in bounds)
    out = ['# Placement-only abstract: the pin pads are not wired to the tiles.', 'VERSION 5.8 ;',
           'BUSBITCHARS "[]" ;', 'DIVIDERCHAR "/" ;', 'UNITS', f'  DATABASE MICRONS {UNITS} ;', 'END UNITS',
           f'MACRO {NAME}', '  CLASS BLOCK BLACKBOX ;', f'  ORIGIN {decimal(-left)} {decimal(-bottom)} ;',
           f'  SIZE {decimal(right-left)} BY {decimal(top-bottom)} ;']
    for pin, direction in PORTS:
        use = {'VDD': 'POWER', 'VSS': 'GROUND'}.get(pin, 'SIGNAL')
        out += [f'  PIN {pin}', f'    DIRECTION {direction} ;', f'    USE {use} ;', '    PORT',
                '      LAYER metal5 ;', rectangle_line(pads[pin], UNITS), '    END', f'  END {pin}']
    covered = [rectangle_line(b, UNITS) for b in sorted(tiles)]
    obs = [line for layer in range(1, 5) for line in (f'    LAYER metal{layer} ;', *covered)]
    return '\n'.join([*out, '  OBS', *obs, '  END', f'END {NAME}', 'END LIBRARY', ''])


def manifest_for(bounds, views):
    return dict(schema_version=1, macro=NAME, words=WORDS, bits=BITS, total_bits=TOTAL_BITS, address_bits=6,
                capacity_bytes=CAPACITY_BYTES, honest_label=LABEL, tile_geometry='32x8', bank_select='A[5]',
                tile_grid=[TILE_ROWS, TILE_COLS], top_level_routed=False, ports=PIN_NAMES,
                size_dbu=[bounds[2]-bounds[0], bounds[3]-bounds[1]],
                sha256={kind: sha256(raw).hexdigest() for kind, raw in views.items()})


def check_manifest(manifest, bounds, views):  # Exact match: extra or inflated capacity claims fail.
    return _verdict(canonical_json(manifest) == canonical_json(manifest_for(bounds, views)))


def build_tile(work):  # Only the 32x8 layout and netlist; the tile's other views are not used here.
    from tools.sram_tiled_compiler import TiledCore, macro_contract, render_tiled_cdl  # Loads checks.common.
    netlist = render_tiled_cdl(contract := macro_contract(TILE_WORDS, TILE_BITS))
    TiledCore(contract, netlist).write_gds(work / 'core.gds')
    (work / 'core.cdl').write_text(netlist)


def link_views(out, stage, files):  # Add all views to the open directory `out`, or none. A link never overwrites.
    try:
        for file in files:
            os.link(f'{stage}/views/{file}', file, src_dir_fd=out, dst_dir_fd=out, follow_symlinks=False)
    except BaseException:
        for file, raw in files.items():
            with suppress(OSError):  # What cannot be checked stays.
                take_back(out, f'{stage}/views/{file}', file, raw)
        raise


def take_back(out, staged, file, raw):
    """Unlink `file` only if it is still the regular file linked from `staged` and still holds the bytes `raw`.

    Anything else stays where it is. The name is looked up again after the read. There is no conditional unlink:
    a file renamed onto this name after that last look, or rewritten in place once read, is still removed.
    """
    def opener(name, flags):  # Follows no link and does not wait on a FIFO.
        return os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=out)

    mine, found = (os.lstat(name, dir_fd=out) for name in (staged, file))
    if stat.S_ISREG(found.st_mode) and os.path.samestat(mine, found):
        with open(file, 'rb', opener=opener) as view:
            if os.path.samestat(mine, os.fstat(view.fileno())) and view.read() == raw:
                with suppress(FileNotFoundError):  # The open file stays ours if the name is renamed over meanwhile.
                    if os.path.samestat(mine, os.lstat(file, dir_fd=out)):  # A link or a new file has its own inode.
                        os.unlink(file, dir_fd=out)


def publish(held, files, name=None):  # With a name: create that directory inside `held`. Without: fill `held` itself.
    with TemporaryDirectory(prefix='.stage-', dir=f'/proc/self/fd/{held}') as private:  # 0700; only this is removed.
        (views := Path(private) / 'views').mkdir()
        for file, raw in files.items():
            (views / file).write_bytes(raw)
        if name is None:  # An existing directory keeps its inode, mode, group and access list.
            link_views(held, Path(private).name, files)
        elif ctypes.CDLL(None, use_errno=True).renameat2(  # One step; replaces nothing, not even an empty directory.
                held, os.fsencode(views), held, os.fsencode(name), RENAME_NOREPLACE):
            raise OSError(ctypes.get_errno(), os.strerror(ctypes.get_errno()), name)


def build_macro(out_dir, *, tile_spec=None):  # Write the four views; no existing file is replaced.
    if tile_spec not in (None, (TILE_WORDS, TILE_BITS)):
        raise ValueError('Only the 32x8 tile can build the 64x32 macro')
    from generators.sram.core.layout import OUTLINE_LAYER, standard  # Loads checks.common, like the compiler.
    if '..' in Path(out_dir).parts:
        raise ValueError("'..' is not allowed in the output directory")
    (out := safe_path(out_dir, allow_missing=True)).parent.mkdir(parents=True, exist_ok=True)  # Refuses symlinks.
    if (existing := out.exists()) and any(os.path.lexists(out / file) for file in FILES.values()):
        raise FileExistsError('The output directory already holds a view of this macro')
    with _open_directory(out if existing else out.parent) as held, TemporaryDirectory() as temporary:  # Kept open.
        build_tile(work := Path(temporary))
        compose_gds(work / 'core.gds', work / 'macro.gds', OUTLINE_LAYER)
        gds, (bounds, tiles, pads) = (work / 'macro.gds').read_bytes(), read_gds(work / 'macro.gds')
        netlist = '\n'.join([(work / 'core.cdl').read_text().rstrip(), cdl(standard('MUX2_X1')).rstrip(),
                             ' '.join(['.subckt', NAME, *PIN_NAMES]), *top_cards(), f'.ends {NAME}', ''])
        views = {'gds': gds, 'cdl': netlist.encode(), 'lef': render_lef(bounds, tiles, pads).encode()}
        manifest = manifest_for(bounds, views)
        views['manifest.json'] = canonical_json(manifest)
        publish(held, {FILES[k]: v for k, v in views.items()}, None if existing else out.name)
    return manifest


def far_corner(netlist, column=TILE_COLS-1):  # Both banks, one column, row 31, tt 27 C 1 V, no wire RC.
    period, low = 4, column * TILE_BITS
    # Each cycle: (write, bank, data written, Q expected). Write both banks, read both, rewrite and reread one.
    ops = [(1, 1, 165, None), (1, 0, 90, None), (0, 1, 0, 165), (0, 0, 0, 90), (1, 1, 90, 90), (0, 1, 0, 90)]
    keep = [' '.join(c) for c in subcircuits(netlist)[0][NAME.lower()][2] if (c[-1] != TILE or c[0].endswith(
        f'_c{column}')) and (not c[0].startswith('Xqmux') or low <= int(c[0][5:]) < low + TILE_BITS)]

    def source(node, v):
        steps = ' '.join(f'{k*period}n {v[k-1]} {k*period+.02}n {v[k]}' for k in range(1, len(v)))
        return f'V{node} {node} 0 PWL(0 {v[0]} {steps})'
    clock = ' '.join(f'{k*period+1}n 0 {k*period+1.02}n 1 {k*period+3}n 1 {k*period+3.02}n 0' for k in range(len(ops)))
    stimuli = [f'Vclk CLK 0 PWL(0 0 {clock})', 'Vdd VDD 0 1', 'Vss VSS 0 0', 'Vcs CS 0 1',
               source('WE', [o[0] for o in ops]), source('A[5]', [o[1] for o in ops]),
               *(f'Va{i} A[{i}] 0 1' for i in range(5)),
               *(source(f'D[{low+b}]', [o[2] >> b & 1 for o in ops]) for b in range(TILE_BITS))]
    samples = [(f's{k}_{j}_{b}', low+b, k*period+at, o[3] >> b & 1) for k, o in enumerate(ops) if o[3] is not None
               for j, at in enumerate((2.95, 3.9)) for b in range(TILE_BITS)]
    deck = '\n'.join(['64x32 bank check', f'.lib "{MODEL}" tt', '.temp 27', '.options tnom=27', netlist, *keep,
                      *stimuli, '.control', 'set klu', 'save ' + ' '.join(f'v(Q[{low+b}])' for b in range(TILE_BITS)),
                      f'tran 100p {len(ops)*period}n',
                      *(f'meas tran {name} find v(Q[{bit}]) at={at:g}n' for name, bit, at, _ in samples),
                      'quit', '.endc', '.end', ''])
    with TemporaryDirectory() as work:  # No waveform is written or retained.
        Path(work, 'deck.cir').write_text(deck.replace('[', '_').replace(']', ''))
        run = subprocess.run([executable('ngspice'), '-n', '-Dno_spinit', '-b', 'deck.cir'], cwd=work,
                             env=single_thread_env(), capture_output=True, text=True, timeout=900)
    found = dict(re.findall(r'^(s\d+_\d+_\d+)\s*=\s*(\S+)', run.stdout, re.M))
    wrong = sum(not (.9 < v < inf if one else -inf < v < .1)  # Missing, NaN and infinite samples are wrong.
                for name, _, _, one in samples for v in [float(found.get(name, 'nan'))])
    return _verdict(run.returncode == 0 and not wrong), len(samples), wrong


def seal(body):  # The body digest is the harvest replay's: canonical JSON without the final newline.
    return {**validate_receipt(body), 'sha256': sha256(canonical_json(body)[:-1]).hexdigest()}


def load_receipt(raw, netlist=None):  # Without the macro netlist: reference data that certifies nothing here.
    record = dict(parse_strict_json(raw, 'receipt'))
    if record.get('sha256') != seal({k: v for k, v in record.items() if k != 'sha256'})['sha256']:  # And schema.
        raise ValueError(DIGEST_ERROR)
    if netlist is None:  # For example a single-bank RC run.
        return dict(scope='single_bank_rc_sensitivity_reference', receipt=record)
    # Macro evidence is, field for field, what verify_macro seals for a passing run on a fresh trusted build:
    # another netlist, scope, capacity or control result, or any added claim, is refused.
    good, bounds, tiles, _ = trusted_build()
    metrics = dict(drawn_metrics(bounds, tiles), q_samples=64, q_samples_wrong=0)
    passing = receipt_for(dict.fromkeys(CHECKS, 'PASS'), metrics, manifest_for(bounds, good)['sha256'],
                          good, bounds, tiles)
    same = netlist == good['cdl'] and canonical_json(record) == canonical_json(passing)
    if not same or passing['verdict'] != 'UNSUPPORTED':
        raise ValueError('Receipt is not electrical evidence for this macro')
    return record


def negative_controls(netlist, tiles, manifest, bounds, views, body):
    moved = sorted(tiles, key=lambda b: (b[1], b[0]))
    moved[TILE_COLS] = moved[0]  # Move r1_c0 onto r0_c0.
    sealed, dropped = seal(body), re.sub(r'(?m)^Xbank_r1_c3 .*\n', '', netlist)
    cases = dict(  # Check, intact input and edited input.
        overlapping_tiles_rejected=(check_placement, tiles, moved),
        missing_tile_instance_rejected=(check_netlist, netlist, dropped),
        capacity_mislabel_rejected=(lambda m: check_manifest(m, bounds, views), manifest,
                                    {**manifest, 'capacity_bytes': 1024}),
        tampered_receipt_rejected=(lambda raw: _verdict(load_receipt(raw)), canonical_json(sealed),
                                   canonical_json({**sealed, 'summary': 'edited'})))
    controls, measurements = [], {}
    for name, (check, intact, edited) in cases.items():
        accepted, observed = False, 'INCONCLUSIVE'
        try:
            if accepted := check(intact) == 'PASS':
                observed = check(edited)
            note = f'the edited input gave {observed}' if accepted else 'the intact input was not accepted'
        except Exception as error:  # A crash is not a rejection; only the digest mismatch is one.
            observed, note = 'FAIL' if accepted and str(error) == DIGEST_ERROR else observed, repr(error)
        controls.append(dict(control_id=name, expected='FAIL', observed=observed, passed=observed == 'FAIL'))
        measurements[name] = dict(measured=observed != 'INCONCLUSIVE', observation=note)
    return controls, measurements


def trusted_build():  # A fresh build: view bytes, then the macro bounds, tile boxes and pin pads drawn.
    with TemporaryDirectory() as temporary:
        build_macro(fresh := Path(temporary).resolve() / 'macro')  # Staging stays inside this directory.
        good = {kind: (fresh / FILES[kind]).read_bytes() for kind in ('gds', 'cdl', 'lef')}
        return (good, *read_gds(fresh / FILES['gds']))


def drawn_metrics(bounds, tiles):
    return dict(tiles=len(tiles), width_um=(bounds[2]-bounds[0])/UNITS, height_um=(bounds[3]-bounds[1])/UNITS)


def receipt_for(results, metrics, view_sha256, good, bounds, tiles):  # Run the controls and seal.
    failed = sorted(k for k, v in results.items() if v != 'PASS')
    body = dict(
        schema_version=1, **IDENTITY, verdict='FAIL' if failed else 'UNSUPPORTED',
        summary='Failed or not run: ' + ', '.join(failed) if failed else
        '64x32 (256 B) placement, netlist and schematic read/write checks pass; the layout is not routed.',
        metrics={'capacity_bytes': CAPACITY_BYTES, 'waveform_bytes_retained': 0, **metrics},
        limit_ids=['limit.layout-versus-schematic-lvs', 'limit.sram-read-timing'], indistinguishable_candidates=[],
        levers=['Milestone 2: draw the top-level bank-select and output-multiplexer layout, route signals and '
                'supplies, then run DRC and LVS on the whole macro.'],
        consumer_gate='Do not place and route or tape out: the layout is placement only.', next_best_probe=None,
        negative_controls=[], checks=results, view_sha256=view_sha256)
    body['negative_controls'], body['control_measurements'] = negative_controls(
        good['cdl'].decode(), tiles, manifest_for(bounds, good), bounds, good, body)
    if not all(c['passed'] for c in body['negative_controls']):
        body.update(verdict='FAIL', summary='A negative control did not reject its fault.')
    return seal(body)


def verify_macro(out_dir):  # Check the views on disk, simulate their netlist and return a sealed receipt.
    views = {kind: (Path(out_dir) / FILES[kind]).read_bytes() for kind in ('gds', 'cdl', 'lef')}
    good, bounds, tiles, pads = trusted_build()  # Views on disk are compared before any use.
    results = {**dict.fromkeys(CHECKS, 'NOT_RUN'), 'regenerated_views': _verdict(views == good), 'netlist': 'FAIL'}
    manifest, samples, wrong, metrics = None, 0, 0, {}
    with suppress(ValueError):  # An unreadable manifest or netlist is a failed check.
        manifest = parse_strict_json((Path(out_dir) / FILES['manifest.json']).read_bytes(), 'manifest')
    with suppress(ValueError):
        results['netlist'] = check_netlist(views['cdl'].decode())
    results['manifest'] = check_manifest(manifest, bounds, views)
    if views['gds'] == good['gds']:  # A GDS that differs is never opened: it may not even parse.
        abstract = set(pads) == set(PIN_NAMES) and views['lef'] == render_lef(bounds, tiles, pads).encode()
        results.update(placement=check_placement(tiles), abstract=_verdict(abstract))
        metrics.update(drawn_metrics(bounds, tiles))
    if results['regenerated_views'] == results['netlist'] == 'PASS':
        results['far_column_read_write'], samples, wrong = far_corner(views['cdl'].decode())
    return receipt_for(results, {**metrics, 'q_samples': samples, 'q_samples_wrong': wrong},
                       manifest_for(bounds, views)['sha256'], good, bounds, tiles)
