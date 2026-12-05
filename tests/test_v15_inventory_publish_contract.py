# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Synthetic release exports and controls for the publication verifier."""
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

# Isolated discovery adds the start directory in both modes, depending on -t.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from checks.digital.v15_inventory_publish_contract import PublishVerdict, verify
from generators.digital import library


CELLS14 = '''
INV_X1 NAND2_X1 DFF_X1 TAPCELL_X1 NOR2_X1 AOI21_X1 OAI21_X1 TIEHI TIELO
FILL_X1 FILL_X2 FILL_X4 BUF_X1 AND2_X1 OR2_X1 XOR2_X1 MUX2_X1 NAND3_X1
NOR3_X1 AOI22_X1 OAI22_X1 INV_X2 INV_X4 BUF_X2 BUF_X4 NAND2_X2 NOR2_X2
DFFR_X1 DLH_X1 CLKBUF_X1 CLKBUF_X2 NAND4_X1 NOR4_X1 AND3_X1 OR3_X1
XNOR2_X1 AOI211_X1 OAI211_X1 NAND2B_X1 NOR2B_X1 AOI31_X1 OAI31_X1
OAI221_X1 AOI221_X1 NOR4_X2 DFFR_X2 DFF_X2 DFF_X4 INV_X8 BUF_X8
NAND2_X4 NOR2_X4 SDFF_X1
'''.split()
DRIVER = 'CLKBUF_SRAM_X1'
MACRO_A, MACRO_B = 'ZPDK45_SRAM_4X2', 'ZPDK45_SRAM_8X2'
PHYSICAL = ['TAPCELL_X1', 'FILL_X1', 'FILL_X2', 'FILL_X4']
TAGS = {'tt': 'tt_1p00V_27C', 'ss': 'ss_0p90V_125C', 'ff': 'ff_1p10V_m40C'}
FILES = {f'zpdk45_std__{tag}__{view}.lib': corner
         for corner, tag in TAGS.items() for view in ('min', 'max')}
TT_MIN, TT_MAX, SS_MIN = list(FILES)[:3]
FF_MAX = next(reversed(FILES))
STD = 'libs.ref/zpdk45_std'
LIB = f'{STD}/liberty'
RECORD = f'{LIB}/record.json'
KIT = 'tech/kit.json'
COMBINED_LEF = f'{STD}/lef/zpdk45_std.lef'
DRIVER_LEF = f'{STD}/lef/{DRIVER}.lef'
SRAM_LIB = 'libs.ref/zpdk45_sram/liberty'
SRAM_RECORD = f'{SRAM_LIB}/record.json'
SCAN_GROUP = {'D': 'input', 'CLK': 'rising_edge', 'SI': 'test_scan_in',
              'SE': 'test_scan_enable_high', 'Q': 'test_scan_out_IQ', 'next_state': 'D'}
FAULT_MODEL = 'stuck-at-0 and stuck-at-1 in the scan fixture'
EXIT = 'separate SRAM-equipped controller post-layout checks'
WATTS = {'internal': 4e-6, 'switching': 2e-6, 'leakage': 1e-6, 'total': 7e-6}
POWER_BANDS = {key: {'absolute_w': 1e-9, 'relative': 0.05} for key in WATTS}
TOOL_LOCK = sha256(b'synthetic approved tool lock').hexdigest()
BAD = 'a' * 64
DELETE = object()


def identity(value):
    # Encode the fixture independently of the verifier's serializers.
    message = json.dumps(value, ensure_ascii=False, separators=(',', ':'), sort_keys=True)
    return sha256(message.encode()).hexdigest()


def file_id(seed):
    return sha256(seed.encode()).hexdigest()


def edges(rise, fall):
    return {'rise': rise, 'fall': fall}


def installed_file(bundle, version, path):
    return next(row for row in bundle['installs'][version]['files'] if row['path'] == path)


def liberty_record(publication):
    files = {name: dict(corner=FILES[name], view=name.removesuffix('.lib').rsplit('__', 1)[1], sha256=digest)
             for name, digest in publication['files'].items()}
    return dict(schema=4, cell_set=dict(name='final', cells=publication['cells'].copy()),
                grid=dict(name='final', **deepcopy(publication['grids']['base'])), views=['min', 'max'], files=files)


def record_json(record):
    return json.dumps(record, indent=2) + '\n'


def capture_current_record(bundle, record):
    raw = record_json(record)
    digest = file_id(raw)
    bundle['installs']['1.5']['record_json'] = raw
    bundle['plan']['current']['install_files'][RECORD] = digest
    installed_file(bundle, '1.5', RECORD)['sha256'] = digest
    for view in bundle['reports']['library']['data']['views'].values():
        view['record_sha256'] = digest


def seal(bundle):
    """Refresh enclosing evidence identities without repairing an inner defect."""
    digest = identity(bundle['publication'])
    installs = {version: identity(receipt) for version, receipt in bundle['installs'].items()}
    report_ids = {}
    for name, report in bundle['reports'].items():
        report['install_sha256'] = installs['1.4' if name == 'previous_library' else '1.5']
        report.pop('sha256', None)
        report['sha256'] = report_ids[name] = identity(report)
    bundle['status'] = dict(version='1.5', install_sha256=installs['1.5'], reports=report_ids,
                            publication_sha256=digest,
                            switch=[installs[version] for version in ('1.4', '1.5', '1.4', '1.5')])


def clock_data(controller, macro_files):
    macros, branches = {}, {}
    for name, scalar in ((MACRO_A, 20), (MACRO_B, 24)):
        macros[name] = {}
        branches[name] = {}
        for corner, budget in controller.items():
            macros[name][corner] = dict(
                name='CLK', scalar_ff=scalar, period_min_ps=200, high_min_ps=75, low_min_ps=85,
                rise=dict(cap_ff=scalar + 1, slew_min_ps=2, slew_max_ps=100),
                fall=dict(cap_ff=scalar - 1, slew_min_ps=3, slew_max_ps=110))
            wire, fanout = budget['wire_ff'], budget['fanout']
            branches[name][corner] = dict(
                load_ff=edges((scalar + 1) * fanout + wire, scalar * fanout + wire),
                source_slew_ps=deepcopy(budget['source_slew_ps']), slew_ps=edges(51, 55),
                high_ps=145, low_ps=155, period_ps=300, non_inverting=True)
    return dict(macro_files=macro_files, macros=macros, branches=branches,
                driver={corner: dict(rating_ff=54, input_ff=edges(3, 4)) for corner in TAGS},
                legacy={cell: {corner: dict(load_ff=20, rating_ff=16, refused=True) for corner in TAGS}
                        for cell in ('BUF_X8', 'CLKBUF_X2')})


def fixture():
    baseline_files = {name: file_id('older ' + name) for name in FILES}
    new_files = {name: file_id('new ' + name) for name in FILES}
    cells = [*CELLS14, DRIVER]
    active = [cell for cell in cells if cell not in PHYSICAL]
    grids = dict(base=dict(slews_ps=[2, 5, 10, 20, 40, 80, 160], loads_ff=[0.25, 0.5, 1, 2, 4, 8, 16]),
                 driver=dict(slews_ps=[2, 10, 40, 160], loads_ff=[0.25, 16, 24, 32, 48, 56]))
    inputs = {kind: file_id(kind + ' input inventory') for kind in ('timing', 'power')}
    pieces, piece_ids = {}, {}
    for kind, names in (('timing', cells), ('power', active)):
        measurements = {cell: {corner: file_id(f'{kind} {cell} {corner}') for corner in TAGS} for cell in names}
        piece_ids[kind] = identity(measurements)
        pieces[kind] = {cell: {corner: dict(sha256=digest, input_sha256=inputs[kind],
                                           grid_sha256=identity(grids['driver' if cell == DRIVER else 'base']))
                               for corner, digest in corners.items()} for cell, corners in measurements.items()}

    controller = {corner: dict(fanout=2 if corner == 'ss' else 1, wire_ff=2, upstream_rating_ff=edges(5, 6),
                               source_slew_ps=edges(20, 40), period_ps=300) for corner in TAGS}
    scan_plan = dict(chain=['ff0', 'ff3', 'ff1', 'ff2'], shift_bits='1101', capture_bits='0110',
                     faults=['ff1/sa0', 'ff2/sa1'])
    activity = dict(convention='both-edge transition density', source='read_vcd', scope='fixture/µctrl',
                    window_s=1e-7, toggles={'clk': 200, 'q': 42, 'quiet': 0},
                    duty_cycles={'clk': 0.5, 'q': 0.4, 'quiet': 0})
    scope = dict(standard_cells=['clock_buffer', 'data_gate', 'scan_flop'], sram_macros=['mem0'])
    plan = dict(checkout='/example/source', tool_lock_sha256=TOOL_LOCK,
                baseline=dict(cells=CELLS14.copy(), files=baseline_files.copy(), limits_sha256=file_id('older limits')),
                current=dict(files=new_files.copy(), limits_sha256=file_id('current limits')),
                driver=DRIVER, physical_only=PHYSICAL.copy(), inputs=deepcopy(inputs), piece_sha256=piece_ids,
                grids=deepcopy(grids), macros=[MACRO_A, MACRO_B], controller=controller, legacy_overload_ff=20,
                scan=scan_plan, power=dict(activity=activity, bands=deepcopy(POWER_BANDS), energy_scope=scope,
                                          references_w={corner: WATTS.copy() for corner in TAGS}, rounding_w=1e-12))
    publication = dict(version='1.5', cells=cells, physical_only=PHYSICAL.copy(), driver_pins=['A', 'Y', 'VDD', 'VSS'],
                       inputs=inputs, grids=grids, pieces=pieces, files=new_files)

    installs, reports = {}, {}
    current_json = record_json(liberty_record(publication))
    macro_files = {f'{SRAM_LIB}/{name.replace("std", "sram")}' for name in FILES} | {SRAM_RECORD}
    macro_files = {name: file_id(name) for name in sorted(macro_files)}
    for version, version_cells, lib_files, report in (
            ('1.4', CELLS14, baseline_files, 'previous_library'), ('1.5', cells, new_files, 'library')):
        earlier = version == '1.4'
        source = plan['baseline' if earlier else 'current']
        record = file_id('older manifest' if earlier else current_json)
        release_files = {RECORD: record, KIT: file_id('kit marker ' + version)}
        for path in ('lef/zpdk45_std.lef', 'cdl/zpdk45_std.cdl', 'verilog/zpdk45_std.v'):
            release_files[f'{STD}/{path}'] = file_id(f'{version} {path}')
        if not earlier:
            release_files.update(macro_files)
        source['install_files'] = release_files
        source['power_payload_sha256'] = {name: file_id(f'{version} {corner} table readback')
                                          for name, corner in FILES.items()}
        files = {f'{LIB}/{name}': digest for name, digest in lib_files.items()} | release_files
        documents = {'limits': source['limits_sha256']}
        if not earlier:
            for view in ('cdl', 'gds', 'lef'):
                files[f'{STD}/{view}/{DRIVER}.{view}'] = file_id(f'{DRIVER} {view}')
            documents['guide'] = file_id('current guide')
        installs[version] = dict(
            version=version, command=['make', 'pdk'], root='/example/export', loader_root='/example/export',
            exit_code=0, tool_lock_sha256=TOOL_LOCK, documents=documents,
            files=[dict(path=path, sha256=digest) for path, digest in files.items()])
        if not earlier:
            installs[version]['record_json'] = current_json
        views = {}
        for name in FILES:
            view_active = [cell for cell in version_cells if cell not in PHYSICAL]
            internal = [cell for cell in view_active if cell not in ('TIEHI', 'TIELO')]
            views[name] = dict(
                library=name[:-4], version=version, sha256=lib_files[name], record_sha256=record,
                cells=version_cells.copy(), scan_groups={} if earlier else {'SDFF_X1': SCAN_GROUP.copy()},
                internal_power_cells=[] if earlier else internal,
                leakage_cells=view_active, power_payload_sha256=source['power_payload_sha256'][name])
        reports[report] = dict(physical_cells=version_cells.copy(), views=views)

    reports['clock'] = clock_data(controller, macro_files)
    reports['scan'] = dict(chain=scan_plan['chain'].copy(), replacements=4, shift_bits='1101', capture_bits='0110',
                           fault_bits={'ff1/sa0': '0010', 'ff2/sa1': '0111'})
    reports['power'] = dict(unit='W', activity=deepcopy(activity), energy_scope=deepcopy(scope),
                            macro_energy_included=False,
                            watts={corner: {view: WATTS.copy() for view in ('min', 'max')} for corner in TAGS})
    reports['documents'] = dict(previous_limits_sha256=plan['baseline']['limits_sha256'])
    for name, digest in installs['1.5']['documents'].items():
        reports['documents'][name] = dict(sha256=digest, version='1.5', fault_model=FAULT_MODEL,
                                         predictive_bands=deepcopy(POWER_BANDS), release_exit=EXIT)
    bundle = dict(schema=1, plan=plan, publication=publication, installs=installs,
                  reports={name: dict(data=data, exit_code=0, tool_lock_sha256=TOOL_LOCK)
                           for name, data in reports.items()})
    seal(bundle)
    return bundle


P = ('plan',)
PUB = ('publication',)
OLD = ('installs', '1.4')
NEW = ('installs', '1.5')
STATUS = ('status',)
CLOCK = ('reports', 'clock', 'data')
SCAN = ('reports', 'scan', 'data')
POWER = ('reports', 'power', 'data')
DOC = ('reports', 'documents', 'data')
OLD_LIB = ('reports', 'previous_library', 'data')
NEW_LIB = ('reports', 'library', 'data')
OLD_VIEW = (*OLD_LIB, 'views', TT_MIN)
VIEW = (*NEW_LIB, 'views', TT_MIN)
BRANCH = (*CLOCK, 'branches', MACRO_B, 'ss')
PIN = (*CLOCK, 'macros', MACRO_B, 'ss')
CLOCK_REPORT = ('reports', 'clock')
POWER_REPORT = ('reports', 'power')


def edit(bundle, path, value):
    target = bundle
    for name in path[:-1]:
        target = target[name]
    if value is DELETE:
        del target[path[-1]]
    else:
        target[path[-1]] = deepcopy(value)


def alter(path, value):
    return lambda bundle: edit(bundle, path, value)


def swap_inventory(bundle):
    names = bundle['publication']['cells']
    names[0], names[1] = names[1], names[0]


def library_change(version, name, change):
    def apply(bundle):
        report = 'previous_library' if version == '1.4' else 'library'
        views = bundle['reports'][report]['data']['views']
        change(views[name])
        digest = file_id(f'fresh {version} {name}')
        views[name]['sha256'] = digest
        installed_file(bundle, version, f'{LIB}/{name}')['sha256'] = digest
        if version == '1.5':
            bundle['publication']['files'][name] = digest
            bundle['plan']['current']['files'][name] = digest
            capture_current_record(bundle, liberty_record(bundle['publication']))
    return apply


def replace_view(bundle, replacement, version):
    source = 'previous_library' if version == '1.4' else 'library'
    copy = deepcopy(bundle['reports'][source]['data']['views'][replacement])
    bundle['reports']['library']['data']['views'][TT_MIN] = copy
    installed_file(bundle, '1.5', f'{LIB}/{TT_MIN}')['sha256'] = copy['sha256']


def previous_version_in_record(bundle):
    replace_view(bundle, TT_MIN, '1.4')
    bundle['publication']['files'][TT_MIN] = bundle['plan']['baseline']['files'][TT_MIN]


def corner_substitution_in_record(bundle):
    replace_view(bundle, SS_MIN, '1.5')
    bundle['publication']['files'][TT_MIN] = bundle['publication']['files'][SS_MIN]


def published_file_mismatch(bundle):
    bundle['reports']['library']['data']['views'][TT_MIN]['sha256'] = BAD
    installed_file(bundle, '1.5', f'{LIB}/{TT_MIN}')['sha256'] = BAD


def stale_file_readback(bundle):
    installed_file(bundle, '1.5', f'{LIB}/{TT_MIN}')['sha256'] = BAD


def transpose_current_views(bundle):
    files = bundle['publication']['files']
    files[TT_MIN], files[FF_MAX] = files[FF_MAX], files[TT_MIN]
    for name in (TT_MIN, FF_MAX):
        installed_file(bundle, '1.5', f'{LIB}/{name}')['sha256'] = files[name]
        edit(bundle, (*NEW_LIB, 'views', name, 'sha256'), files[name])
    capture_current_record(bundle, liberty_record(bundle['publication']))


def substitute_preserved_power(bundle):
    digest = bundle['plan']['baseline']['power_payload_sha256'][TT_MIN]
    for name in (TT_MIN, TT_MAX):
        edit(bundle, (*NEW_LIB, 'views', name, 'power_payload_sha256'), digest)


def substitute_previous_view(bundle, source, name):
    digest = bundle['plan'][source]['files'][name]
    installed_file(bundle, '1.4', f'{LIB}/{TT_MIN}')['sha256'] = digest
    edit(bundle, (*OLD_VIEW, 'sha256'), digest)
    edit(bundle, (*OLD_VIEW, 'internal_power_cells'), ['INV_X1'])


def substitute_release_file(bundle, version, other, path):
    digest = installed_file(bundle, other, path)['sha256']
    installed_file(bundle, version, path)['sha256'] = digest
    if path == RECORD:
        for view in bundle['reports']['previous_library']['data']['views'].values():
            view['record_sha256'] = digest


def duplicate_sram_corner(bundle):
    path, other = (f'{SRAM_LIB}/{name.replace("std", "sram")}' for name in (SS_MIN, FF_MAX))
    digest = installed_file(bundle, '1.5', other)['sha256']
    installed_file(bundle, '1.5', path)['sha256'] = digest
    edit(bundle, (*CLOCK, 'macro_files', path), digest)


def record_change(path, value):
    def apply(bundle):
        record = liberty_record(bundle['publication'])
        edit(record, path, value)
        capture_current_record(bundle, record)
    return apply


def wrong_grid(bundle):
    bundle['publication']['pieces']['power'][DRIVER]['ss']['grid_sha256'] = identity(
        bundle['plan']['grids']['base'])


def unsupported_base_grid(bundle):
    for section in ('plan', 'publication'):
        bundle[section]['grids']['base']['slews_ps'][1] = 6
    publication = bundle['publication']
    digest = identity(publication['grids']['base'])
    for pieces in publication['pieces'].values():
        for cell, corners in pieces.items():
            if cell != DRIVER:
                for piece in corners.values():
                    piece['grid_sha256'] = digest
    capture_current_record(bundle, liberty_record(publication))


def capture_slow_sram_files(bundle):
    for path in (SRAM_RECORD, f'{SRAM_LIB}/zpdk45_sram__{TAGS["ss"]}__min.lib',
                 f'{SRAM_LIB}/zpdk45_sram__{TAGS["ss"]}__max.lib'):
        digest = file_id('fresh slow macro pin data ' + path)
        installed_file(bundle, '1.5', path)['sha256'] = digest
        edit(bundle, (*CLOCK, 'macro_files', path), digest)
        edit(bundle, (*P, 'current', 'install_files', path), digest)


def fresh_overload(bundle):
    edit(bundle, (*PIN, 'fall', 'cap_ff'), 35)
    edit(bundle, (*BRANCH, 'load_ff', 'fall'), 72)
    capture_slow_sram_files(bundle)


def fresh_small_load(bundle, rise_ff, scalar_ff=0.05):
    edit(bundle, (*P, 'controller', 'ss', 'wire_ff'), 0)
    edit(bundle, (*CLOCK, 'branches', MACRO_A, 'ss', 'load_ff'), edges(42, 40))
    edit(bundle, (*PIN, 'scalar_ff'), scalar_ff)
    edit(bundle, (*PIN, 'rise', 'cap_ff'), rise_ff)
    edit(bundle, (*PIN, 'fall', 'cap_ff'), 0.04)
    edit(bundle, (*BRANCH, 'load_ff'), edges(2 * rise_ff, 2 * scalar_ff))
    capture_slow_sram_files(bundle)


def document_change(name, key, value):
    def apply(bundle):
        edit(bundle, (*DOC, name, *key), value)
        digest = file_id(f'fresh {name}')
        edit(bundle, (*DOC, name, 'sha256'), digest)
        edit(bundle, (*NEW, 'documents', name), digest)
        if name == 'limits':
            edit(bundle, (*P, 'current', 'limits_sha256'), digest)
    return apply


def drop_installed(bundle):
    bundle['installs']['1.5']['files'].pop(0)


def drop_driver_file(bundle):
    rows = bundle['installs']['1.5']['files']
    rows.remove(installed_file(bundle, '1.5', DRIVER_LEF))


def extra_liberty(bundle):
    bundle['installs']['1.5']['files'].append(dict(path=f'{LIB}/extra.lib', sha256=BAD))


def duplicate_installed(bundle, *, conflicting):
    copy = installed_file(bundle, '1.5', f'{LIB}/{TT_MIN}').copy()
    if conflicting:
        copy['sha256'] = BAD
    bundle['installs']['1.5']['files'].append(copy)


def collide_installed_paths(bundle, *, before):
    files = bundle['installs']['1.5']['files']
    files.insert(0 if before else len(files), dict(path=LIB, sha256=BAD))


def closure_with_cycle(bundle):
    bundle['reports']['clock']['data']['nested'] = bundle


SEMANTIC = (
    ('driver file in previous install', lambda bundle: bundle['installs']['1.4']['files'].append(
        dict(path=DRIVER_LEF, sha256=BAD)), '1.4 isolation violation'),
    ('later physical master', alter((*OLD_LIB, 'physical_cells'), [*CELLS14, DRIVER]), '1.4 isolation violation'),
    ('later Liberty master', library_change('1.4', TT_MIN, lambda view: view['cells'].append(DRIVER)),
     '1.4 isolation violation'),
    ('later power group', library_change('1.4', TT_MIN, lambda view: view['internal_power_cells'].append('INV_X1')),
     '1.4 isolation violation'),
    ('later scan group', library_change('1.4', TT_MIN,
                                      lambda view: view['scan_groups'].update(SDFF_X1=SCAN_GROUP.copy())),
     '1.4 isolation violation'),
    ('same-name macro overload', fresh_overload,
     f'{MACRO_B}/CLK ss fall: clock load exceeds driver envelope (72 > 54 fF)'),
    ('both clock loads below grid', lambda bundle: fresh_small_load(bundle, 0.06),
     f'{MACRO_B}/CLK ss rise: clock load below driver grid (0.12 < 0.25 fF)'),
    ('fall clock load below grid', lambda bundle: fresh_small_load(bundle, 0.125),
     f'{MACRO_B}/CLK ss fall: clock load below driver grid (0.1 < 0.25 fF)'),
    ('scalar load', alter((*PIN, 'scalar_ff'), 30), f'{MACRO_B}/CLK ss rise: clock load exceeds driver envelope'),
    ('upstream load', alter((*CLOCK, 'driver', 'ss', 'input_ff', 'fall'), 8),
     f'{MACRO_A}/CLK ss fall: driver input exceeds upstream load rating'),
    ('loaded branch', alter((*BRANCH, 'load_ff', 'fall'), 48),
     f'{MACRO_B}/CLK ss fall: clock branch load does not match fanout and wire budget'),
    ('different source slew', alter((*BRANCH, 'source_slew_ps', 'fall'), 45),
     f'{MACRO_B}/CLK ss fall: measured source slew does not match controller budget'),
    ('source slew outside grid', lambda bundle: (
        edit(bundle, (*P, 'controller', 'ss', 'source_slew_ps', 'fall'), 200),
        edit(bundle, (*CLOCK, 'branches', MACRO_A, 'ss', 'source_slew_ps', 'fall'), 200)),
     f'{MACRO_A}/CLK ss fall: source slew outside driver grid'),
    ('receiver slew above maximum', alter((*BRANCH, 'slew_ps', 'rise'), 101),
     f'{MACRO_B}/CLK ss rise: receiver slew outside macro CLK bounds'),
    ('receiver slew below minimum', alter((*BRANCH, 'slew_ps', 'fall'), 2),
     f'{MACRO_B}/CLK ss fall: receiver slew outside macro CLK bounds'),
    ('high pulse', alter((*PIN, 'high_min_ps'), 146), f'{MACRO_B}/CLK ss: clock pulse, period or polarity violation'),
    ('low pulse', alter((*PIN, 'low_min_ps'), 156), f'{MACRO_B}/CLK ss: clock pulse, period or polarity violation'),
    ('macro period', alter((*PIN,
     'period_min_ps'), 301), f'{MACRO_B}/CLK ss: clock pulse, period or polarity violation'),
    ('controller period', alter((*BRANCH, 'period_ps'), 301),
     f'{MACRO_B}/CLK ss: clock pulse, period or polarity violation'),
    ('pulse sum', alter((*BRANCH, 'low_ps'), 154), f'{MACRO_B}/CLK ss: clock pulse, period or polarity violation'),
    ('inverting driver', alter((*BRANCH, 'non_inverting'), False),
     f'{MACRO_B}/CLK ss: clock pulse, period or polarity violation'),
    ('old driver accepts', alter((*CLOCK, 'legacy', 'CLKBUF_X2', 'ff', 'refused'), False),
     'CLKBUF_X2 ff: old standard cell failed overload refusal'),
    ('old driver relabeled', alter((*CLOCK, 'legacy', 'BUF_X8', 'tt', 'rating_ff'), 19),
     'BUF_X8 tt: old standard cell failed overload refusal'),
    ('wrong old applied load', alter((*CLOCK, 'legacy', 'BUF_X8', 'tt', 'load_ff'), 19),
     'BUF_X8 tt: old standard cell failed overload refusal'),
    ('old test within rating', lambda bundle: (
        edit(bundle, (*P, 'legacy_overload_ff'), 16),
        edit(bundle, (*CLOCK, 'legacy', 'BUF_X8', 'tt', 'load_ff'), 16)),
     'BUF_X8 tt: old standard cell failed overload refusal'),
    ('missing scan group', library_change('1.5', TT_MIN, lambda view: view['scan_groups'].clear()),
     f'{TT_MIN}: missing or incorrect scan group'),
    ('wrong scan role', library_change('1.5', SS_MIN, lambda view: view['scan_groups']['SDFF_X1'].update(SI='input')),
     f'{SS_MIN}: missing or incorrect scan group'),
    ('broken scan chain', alter((*SCAN, 'chain'), ['ff0', 'ff1', 'ff3', 'ff2']), 'broken scan chain'),
    ('zero replacements', alter((*SCAN, 'replacements'), 0), 'replacement count mismatch'),
    ('bad shift', alter((*SCAN, 'shift_bits'), '0101'), 'scan shift or capture mismatch'),
    ('bad capture', alter((*SCAN, 'capture_bits'), '1111'), 'scan shift or capture mismatch'),
    ('missing fault', alter((*SCAN, 'fault_bits', 'ff1/sa0'), DELETE), 'scan stuck-at fault was not observed'),
    ('undetected fault', alter((*SCAN, 'fault_bits', 'ff2/sa1'), '0110'), 'scan stuck-at fault was not observed'),
    ('short fault sample', alter((*SCAN, 'fault_bits', 'ff2/sa1'), '011'), 'scan stuck-at fault was not observed'),
    ('missing measured power', library_change('1.5', TT_MIN, lambda view: view['internal_power_cells'].remove(DRIVER)),
     f'{TT_MIN}: installed Liberty power coverage mismatch'),
    ('missing tie leakage', library_change('1.5', TT_MAX, lambda view: view['leakage_cells'].remove('TIELO')),
     f'{TT_MAX}: installed Liberty power coverage mismatch'),
    ('units', alter((*POWER, 'unit'), 'mW'), 'power report unit mismatch'),
    ('activity convention', alter((*POWER, 'activity', 'convention'), 'rising edges'),
     'power activity convention or annotation mismatch'),
    ('activity substituted from defaults', alter((*POWER, 'activity', 'source'), 'default'),
     'power activity convention or annotation mismatch'),
    ('activity scope', alter((*POWER, 'activity', 'scope'), 'different'),
     'power activity convention or annotation mismatch'),
    ('activity window', alter((*POWER, 'activity', 'window_s'), 1e-6),
     'power activity convention or annotation mismatch'),
    ('activity toggle coverage', alter((*POWER, 'activity', 'toggles', 'clk'), DELETE),
     'power activity convention or annotation mismatch'),
    ('activity duty changed', alter((*POWER, 'activity', 'duty_cycles', 'q'), 0.8),
     'power activity convention or annotation mismatch'),
    ('double counted macro', alter((*POWER, 'macro_energy_included'), True),
     'standard-cell and SRAM macro energy double-counting'),
    ('overlapping ledgers', alter((*POWER, 'energy_scope', 'standard_cells'), ['clock_buffer', 'mem0']),
     'standard-cell and SRAM macro energy double-counting'),
    ('missing instance', alter((*POWER, 'energy_scope', 'standard_cells'), ['clock_buffer']),
     'power instance energy coverage mismatch'),
    ('bad total', alter((*POWER, 'watts', 'ff', 'max', 'total'), 8e-6), 'ff/max: power components do not reconcile'),
    ('bad band', alter((*POWER, 'watts', 'ss', 'min'),
                      dict(internal=3e-6, switching=3e-6, leakage=1e-6, total=7e-6)),
     'ss/min: internal watts outside predictive band'),
    ('inconsistent early and late power', alter((*POWER, 'watts', 'tt', 'min'),
                                               dict(internal=4.01e-6, switching=1.99e-6, leakage=1e-6, total=7e-6)),
     'tt: min/max power payload differs'),
    ('wrong scan model in limits', document_change('limits', ('fault_model',), 'all faults'),
     'limits: publication scope'),
    ('wrong bands in guide', document_change('guide', ('predictive_bands', 'total', 'relative'), 0.10),
     'guide: publication scope'),
    ('omitted downstream exit', document_change('guide', ('release_exit',), 'controller exit complete'),
     'guide: publication scope'),
    ('wrong limits version', document_change('limits', ('version',), '1.4'), 'limits: publication scope'),
)

INVALID = (
    ('bundle schema', alter(('schema',), True), 'unsupported bundle schema'),
    ('unknown top-level field', alter(('unknown',), 0), 'bundle: invalid fields'),
    ('missing plan', alter(P, DELETE), 'bundle: invalid fields'),
    ('uninitialized plan shape', alter(P, {}), 'release plan: invalid fields'),
    ('missing checkout', alter((*P, 'checkout'), DELETE), 'release plan: invalid fields'),
    ('relative checkout', alter((*P, 'checkout'), 'example/source'), 'checkout: expected canonical path'),
    ('ambiguous checkout', alter((*P, 'checkout'), '//example/source'), 'checkout: expected canonical path'),
    ('checkout at filesystem root', alter((*P, 'checkout'), '/'), 'checkout: expected canonical path'),
    ('bad approved tool lock', alter((*P, 'tool_lock_sha256'), 'wrong'), 'approved tool lock: invalid SHA-256'),
    ('short snapshot', alter((*P, 'baseline', 'cells'), CELLS14[:-1]), 'preserved inventory: invalid list'),
    ('oversized snapshot', alter((*P, 'baseline', 'cells'), [*CELLS14, 'OTHER_X1']),
     'preserved inventory: expected the 53 original cells'),
    ('duplicate baseline cell', alter((*P, 'baseline', 'cells', 1), CELLS14[0]), 'preserved inventory: duplicate name'),
    ('changed preserved special cell', alter((*P, 'baseline', 'cells', 3), 'UNKNOWN'),
     'preserved inventory: expected the 53 original cells'),
    ('earlier corner missing', alter((*P, 'baseline', 'files', TT_MIN), DELETE),
     'preserved Liberty hashes: invalid fields'),
    ('duplicate preserved hash', alter((*P, 'baseline', 'files', TT_MIN), file_id('older ' + TT_MAX)),
     'preserved Liberty hashes must be distinct'),
    ('bad preserved limits', alter((*P, 'baseline', 'limits_sha256'), False), 'preserved limits: invalid SHA-256'),
    ('invalid driver name', alter((*P, 'driver'), ''), 'qualified driver: invalid name'),
    ('driver reused', alter((*P, 'driver'), 'CLKBUF_X2'), 'qualified driver is already in preserved inventory'),
    ('missing plan exclusion', alter((*P, 'physical_only'), PHYSICAL[:-1]), 'incorrect physical-only exclusions'),
    ('bad input digest format', alter((*P, 'inputs', 'power'), 'not hex'), 'approved characterization inputs'),
    ('bad measurement digest', alter((*P, 'piece_sha256', 'power'), ''), 'approved characterization measurements'),
    ('no driver grid', alter((*P, 'grids', 'driver'), DELETE), 'approved grids: invalid fields'),
    ('grid axes', alter((*P, 'grids', 'base', 'loads_ff'), [16]), 'base grid: invalid axes'),
    ('out-of-order grid', alter((*P, 'grids', 'base', 'loads_ff'), [1, 1]), 'base grid: axes must increase'),
    ('unsupported base grid', unsupported_base_grid, 'base grid: axes differ from the supported final grid'),
    ('boolean grid', alter((*P, 'grids', 'driver', 'loads_ff', 0), True), 'driver grid: invalid number'),
    ('narrow driver grid', alter((*P, 'grids', 'driver', 'loads_ff'), [0.25, 16]), 'driver grid must extend'),
    ('empty macro plan', alter((*P, 'macros'), []), 'supported SRAM macros: invalid list'),
    ('missing controller corner', alter((*P, 'controller', 'ff'), DELETE), 'controller budget corners: invalid fields'),
    ('missing controller wire load', alter((*P, 'controller', 'ff', 'wire_ff'), DELETE),
     'controller budget: invalid fields'),
    ('boolean fanout', alter((*P, 'controller', 'ss', 'fanout'), True), 'controller fanout: invalid integer'),
    ('negative wire load', alter((*P, 'controller', 'ss', 'wire_ff'), -1), 'controller wire load: invalid number'),
    ('missing upstream edge', alter((*P, 'controller', 'ss', 'upstream_rating_ff', 'fall'), DELETE),
     'upstream_rating_ff: invalid fields'),
    ('zero period', alter((*P, 'controller', 'ss', 'period_ps'), 0), 'controller period: invalid number'),
    ('missing former overload', alter((*P, 'legacy_overload_ff'), None), 'former overload: invalid number'),
    ('missing scan plan field', alter((*P, 'scan', 'chain'), DELETE), 'scan plan: invalid fields'),
    ('too few scan instances', alter((*P, 'scan', 'chain'), ['ff0']), 'planned scan chain: invalid list'),
    ('bad planned capture bits', alter((*P, 'scan', 'capture_bits'), '011x'),
     'planned capture_bits: expected binary samples'),
    ('empty fault plan', alter((*P, 'scan', 'faults'), []), 'planned stuck-at faults: invalid list'),
    ('missing power plan', alter((*P, 'power', 'bands'), DELETE), 'power plan: invalid fields'),
    ('wrong activity plan', alter((*P, 'power', 'activity', 'convention'), 'rising'), 'power plan: missing explicit'),
    ('all zero activity', alter((*P, 'power', 'activity', 'toggles'), {'clk': 0}), 'power plan: missing explicit'),
    ('unsupported planned activity origin', alter((*P, 'power', 'activity', 'source'), 'default'),
     'power plan: incomplete explicit annotation'),
    ('missing planned duty scope', alter((*P, 'power', 'activity', 'duty_cycles', 'clk'), DELETE),
     'power plan: incomplete explicit annotation'),
    ('empty activity scope', alter((*P, 'power', 'activity', 'scope'), ''), 'activity scope: expected nonempty text'),
    ('invalid activity duration', alter((*P, 'power', 'activity', 'window_s'), 0), 'activity window: invalid number'),
    ('malformed activity toggles', alter((*P, 'power', 'activity', 'toggles'), []),
     'activity toggles: expected object'),
    ('duplicate energy instances', alter((*P, 'power', 'energy_scope', 'sram_macros'), ['mem0', 'mem0']),
     'energy scope: duplicate name'),
    ('overlapping approved scopes', alter((*P, 'power', 'energy_scope', 'standard_cells'), ['mem0']),
     'power plan: invalid energy boundary'),
    ('empty approved standard-cell scope', alter((*P, 'power', 'energy_scope', 'standard_cells'), []),
     'power plan: invalid energy boundary'),
    ('empty approved SRAM scope', alter((*P, 'power', 'energy_scope', 'sram_macros'), []),
     'power plan: invalid energy boundary'),
    ('missing power reference', alter((*P, 'power', 'references_w', 'ff'), DELETE),
     'independent power reference corners: invalid fields'),
    ('malformed power reference', alter((*P, 'power', 'references_w', 'ff', 'leakage'), -1),
     'independent watts reference: invalid number'),
    ('bad rounding', alter((*P, 'power', 'rounding_w'), 0), 'power report rounding: invalid number'),
    ('missing power band', alter((*P, 'power', 'bands', 'switching'), DELETE), 'power bands: invalid fields'),
    ('missing relative band', alter((*P, 'power', 'bands', 'switching', 'relative'), DELETE),
     'power band: invalid fields'),
    ('negative power band', alter((*P, 'power', 'bands', 'switching', 'relative'), -0.01),
     'power band: invalid number'),
    ('missing publication field', alter((*PUB, 'inputs'), DELETE), 'publication record: invalid fields'),
    ('publication version', alter((*PUB, 'version'), '1.4'), 'publication version mismatch'),
    ('permuted inventory', swap_inventory, 'publication cell inventory or order mismatch'),
    ('permuted installed inventory', alter((*NEW_LIB, 'physical_cells'), [DRIVER, *CELLS14]),
     '1.5 physical cell inventory or order mismatch'),
    ('permuted Liberty inventory', alter((*VIEW, 'cells'), [DRIVER, *CELLS14]), 'cell inventory or order mismatch'),
    ('incorrect exclusion', alter((*PUB, 'physical_only'), []), 'publication physical-only exclusions mismatch'),
    ('mixed driver pins', alter((*PUB, 'driver_pins'), ['Y', 'A', 'VDD', 'VSS']),
     'qualified driver pin order mismatch'),
    ('mutated timing input', alter((*PUB, 'inputs', 'timing'), BAD), 'stale timing input digest'),
    ('mutated power input', alter((*PUB, 'inputs', 'power'), BAD), 'stale power input digest'),
    ('missing published grid', alter((*PUB, 'grids', 'base'), DELETE), 'publication grids: invalid fields'),
    ('unapproved grid axes', alter((*PUB, 'grids', 'driver', 'slews_ps'), [3, 10, 40, 160]),
     'driver publication grid mismatch'),
    ('missing kind', alter((*PUB, 'pieces', 'timing'), DELETE), 'characterization pieces: invalid fields'),
    ('removed power piece', alter((*PUB, 'pieces', 'power', DRIVER), DELETE),
     'power piece cell inventory: invalid fields'),
    ('removed power piece corner', alter((*PUB, 'pieces', 'power', DRIVER, 'ff'), DELETE),
     f'power piece corner inventory for {DRIVER}'),
    ('missing piece field', alter((*PUB, 'pieces', 'power', DRIVER, 'tt', 'input_sha256'), DELETE),
     f'power piece {DRIVER} tt: invalid fields'),
    ('mixed driver grid', wrong_grid, f'power piece {DRIVER} ss: grid mismatch'),
    ('changed timing piece input', alter((*PUB, 'pieces', 'timing', DRIVER, 'tt', 'input_sha256'), BAD),
     f'timing piece {DRIVER} tt: input digest mismatch'),
    ('changed power piece content', alter((*PUB, 'pieces', 'power', DRIVER, 'tt', 'sha256'), BAD),
     'power qualified piece identities mismatch'),
    ('missing canonical Liberty file', alter((*PUB, 'files', TT_MIN), DELETE), 'publication Liberty file inventory'),
    ('previous corner', lambda bundle: replace_view(bundle, SS_MIN, '1.5'), 'substituted corner, view or version'),
    ('wrong early/late file', lambda bundle: replace_view(bundle, TT_MAX, '1.5'),
     'substituted corner, view or version'),
    ('previous version', lambda bundle: replace_view(bundle, TT_MIN, '1.4'), 'substituted corner, view or version'),
    ('previous version with updated record', previous_version_in_record,
     'publication contains a substituted Liberty file'),
    ('previous corner with updated record', corner_substitution_in_record,
     'publication contains a substituted Liberty file'),
    ('transposed qualified corner hashes', transpose_current_views, 'tt/min: publication differs from qualified'),
    ('different content', published_file_mismatch, 'tt/min: substituted Liberty file'),
    ('old file without later groups', library_change('1.4', TT_MIN, lambda view: None),
     'preserved Liberty hash mismatch'),
    ('inconsistent old file parse-back', alter((*OLD_VIEW, 'internal_power_cells'), ['INV_X1']),
     'preserved Liberty hash mismatch'),
    ('known wrong restored corner with later group',
     lambda bundle: substitute_previous_view(bundle, 'baseline', FF_MAX),
     '1.4 Liberty tt/min: substituted preserved file'),
    ('qualified wrong restored corner with later group',
     lambda bundle: substitute_previous_view(bundle, 'current', FF_MAX),
     '1.4 Liberty tt/min: substituted qualified corner or view'),
    ('missing installed record schema', record_change(('schema',), DELETE), 'installed Liberty record: invalid schema'),
    ('wrong installed record inventory', record_change(('cell_set', 'cells'), CELLS14),
     'installed Liberty record: publication cell inventory mismatch'),
    ('wrong installed record grid', record_change(('grid', 'name'), 'pilot'),
     'installed Liberty record: publication base grid mismatch'),
    ('missing installed record file', record_change(('files', TT_MIN), DELETE), 'installed Liberty record file map'),
    ('wrong installed record corner', record_change(('files', TT_MIN, 'corner'), 'ff'),
     'installed Liberty record: publication file mismatch for tt/min'),
    ('wrong installed record file digest', record_change(('files', TT_MIN, 'sha256'), BAD),
     'installed Liberty record: publication file mismatch for tt/min'),
    ('wrong install version', alter((*NEW, 'version'), '1.4'), '1.5 installed version mismatch'),
    ('no install inventory', alter((*NEW, 'files'), {}), '1.5 installed files: invalid list'),
    ('nonzero make exit', alter((*NEW, 'exit_code'), 1), '1.5 make pdk tool exit was nonzero'),
    ('boolean make exit', alter((*NEW, 'exit_code'), False), '1.5 make pdk exit code: invalid integer'),
    ('wrong install tool lock', alter((*NEW, 'tool_lock_sha256'), BAD), '1.5 install tool lock mismatch'),
    ('prepublication', alter((*NEW, 'command'), ['characterize']), 'requires relocated make pdk'),
    ('checkout default fallback', alter((*NEW, 'loader_root'), '/example/source/build/pdk'),
     'requires relocated make pdk'),
    ('relocated root inside checkout', lambda bundle: (
        edit(bundle, (*NEW, 'root'), '/example/source/build/pdk'),
        edit(bundle, (*NEW, 'loader_root'), '/example/source/build/pdk')), 'requires relocated make pdk'),
    ('noncanonical relocation', alter((*NEW, 'root'), '/example/source/../export'),
     'install root: expected canonical path'),
    ('noncanonical root spelling', alter((*NEW, 'root'), '/example//export'), 'install root: expected canonical path'),
    ('backslash in install root', alter((*NEW, 'root'), '/example\\export'), 'install root: expected canonical path'),
    ('relative consumer root', alter((*NEW, 'loader_root'), 'export'), 'loader root: expected canonical path'),
    ('control character in consumer root', alter((*NEW, 'loader_root'), '/example/\texport'),
     'loader root: expected canonical path'),
    ('checkout inside install', lambda bundle: (
        edit(bundle, (*NEW, 'root'), '/example'), edit(bundle, (*NEW, 'loader_root'), '/example')),
     'requires relocated'),
    ('unsafe installed file path', alter((*NEW, 'files', 0, 'path'), 'lib/../elsewhere'),
     'installed file: expected canonical path'),
    ('bad installed file fields', alter((*NEW, 'files', 0, 'sha256'), DELETE), 'installed file: invalid fields'),
    ('conflicting installed path', lambda bundle: duplicate_installed(bundle, conflicting=True),
     'conflicting installed path digests'),
    ('duplicate installed path', lambda bundle: duplicate_installed(bundle, conflicting=False),
     'duplicate installed path'),
    ('ancestor before installed child', lambda bundle: collide_installed_paths(bundle, before=True),
     'installed file path is an ancestor of another file'),
    ('ancestor after installed child', lambda bundle: collide_installed_paths(bundle, before=False),
     'installed file path is an ancestor of another file'),
    ('absent installed file', drop_installed, '1.5 missing installed files'),
    ('absent qualified driver layout', drop_driver_file, '1.5 missing installed files'),
    ('extra installed Liberty', extra_liberty, '1.5 installed Liberty directory mismatch'),
    ('preserved kit marker in current install', lambda bundle: substitute_release_file(bundle, '1.5', '1.4', KIT),
     f'1.5 installed {KIT}: release source digest mismatch'),
    ('current combined LEF in preserved install',
     lambda bundle: substitute_release_file(bundle, '1.4', '1.5', COMBINED_LEF),
     f'1.4 installed {COMBINED_LEF}: release source digest mismatch'),
    ('current record in preserved install', lambda bundle: substitute_release_file(bundle, '1.4', '1.5', RECORD),
     f'1.4 installed {RECORD}: release source digest mismatch'),
    ('wrong restored limits digest', alter((*OLD, 'documents', 'limits'), BAD), '1.4 installed limits hash mismatch'),
    ('preserved limits in current install and readback', lambda bundle: (
        edit(bundle, (*NEW, 'documents', 'limits'), bundle['plan']['baseline']['limits_sha256']),
        edit(bundle, (*DOC, 'limits', 'sha256'), bundle['plan']['baseline']['limits_sha256'])),
     '1.5 installed limits hash mismatch'),
    ('bad selected guide digest', alter((*NEW, 'documents', 'guide'), 'bad'), '1.5 document digests: invalid SHA-256'),
    ('invalid file readback set', alter((*NEW_LIB, 'views', TT_MAX), DELETE),
     '1.5 Liberty readback inventory: invalid fields'),
    ('malformed Liberty facts', alter((*VIEW, 'cells'), DELETE), '1.5 Liberty tt/min: invalid fields'),
    ('stale file readback', stale_file_readback, 'tt/min: installed file digest mismatch'),
    ('malformed scan description', alter((*VIEW, 'scan_groups', 'SDFF_X1'), []), 'invalid scan group description'),
    ('malformed scan group container', alter((*VIEW, 'scan_groups'), []), 'invalid scan groups'),
    ('non-text scan role', alter((*VIEW, 'scan_groups', 'SDFF_X1', 'CLK'), True), 'scan role: expected nonempty text'),
    ('power assigned to absent cell', alter((*VIEW, 'internal_power_cells'), ['NO_CELL']),
     'internal_power_cells names an absent cell'),
    ('different Liberty power tables', alter((*VIEW, 'power_payload_sha256'), BAD),
     'tt: inconsistent Liberty power payload across timing views'),
    ('preserved payload in both current views', substitute_preserved_power, '1.5 Liberty tt/min: qualified power'),
    ('changed preserved power payload', alter((*OLD_VIEW, 'power_payload_sha256'), BAD),
     '1.4 Liberty tt/min: preserved Liberty power payload mismatch'),
    ('stale macro source', alter((*CLOCK, 'macro_files', SRAM_RECORD), BAD), 'stale SRAM CLK source file binding'),
    ('duplicate SRAM corner bytes in install and readback', duplicate_sram_corner,
     f'1.5 installed {SRAM_LIB}/zpdk45_sram__{TAGS["ss"]}__min.lib: release source digest mismatch'),
    ('missing macro source', alter((*CLOCK, 'macro_files', SRAM_RECORD), DELETE),
     'SRAM CLK source files: invalid fields'),
    ('absent macro', alter((*CLOCK, 'macros', MACRO_A), DELETE), 'clock macros inventory: invalid fields'),
    ('absent branch corner', alter((*CLOCK, 'branches', MACRO_B, 'ss'), DELETE),
     'clock branches corners: invalid fields'),
    ('wrong macro pin', alter((*PIN, 'name'), 'WE'), 'SRAM clock record must describe CLK'),
    ('bad macro pin fields', alter((*PIN, 'rise'), DELETE), 'SRAM CLK pin: invalid fields'),
    ('bad edge fields', alter((*PIN, 'rise', 'cap_ff'), DELETE), 'SRAM CLK edge: invalid fields'),
    ('inverted slew range', alter((*PIN, 'rise', 'slew_min_ps'), 101), 'SRAM CLK slew range is inverted'),
    ('driver above measured grid', alter((*CLOCK, 'driver', 'tt', 'rating_ff'), 57),
     'tt: driver rating exceeds measured grid'),
    ('missing driver corner', alter((*CLOCK, 'driver', 'ff'), DELETE), 'driver corner inventory: invalid fields'),
    ('malformed driver input cap', alter((*CLOCK, 'driver', 'ff', 'input_ff', 'fall'), False),
     'driver input capacitance: invalid number'),
    ('missing branch field', alter((*BRANCH, 'period_ps'), DELETE), 'clock branch: invalid fields'),
    ('wrong edge set', alter((*BRANCH, 'slew_ps', 'fall'), DELETE), 'clock branch edges: invalid fields'),
    ('invalid clock polarity', alter((*BRANCH, 'non_inverting'), 1), 'clock polarity: expected boolean'),
    ('absent old driver', alter((*CLOCK, 'legacy', 'BUF_X8'), DELETE), 'old standard-cell overload inventory'),
    ('absent old driver corner', alter((*CLOCK, 'legacy', 'BUF_X8', 'ff'), DELETE),
     'old standard-cell overload corners'),
    ('wrong old refusal type', alter((*CLOCK, 'legacy', 'BUF_X8', 'ff', 'refused'), 1), 'refusal: expected boolean'),
    ('malformed scan bits', alter((*SCAN, 'shift_bits'), 'x01'), 'observed shift_bits: expected binary samples'),
    ('boolean replacement count', alter((*SCAN, 'replacements'), False), 'scan replacements: invalid integer'),
    ('malformed fault samples', alter((*SCAN, 'fault_bits', 'ff2/sa1'), 0),
     'scan fault samples: expected binary samples'),
    ('malformed fault report', alter((*SCAN, 'fault_bits'), []), 'scan faults: expected object'),
    ('malformed fault site', alter((*SCAN, 'fault_bits'), {'': '1101'}), 'scan fault site: invalid name'),
    ('malformed activity shape', alter((*POWER, 'activity', 'window_s'), DELETE), 'activity: invalid fields'),
    ('boolean activity toggles', alter((*POWER, 'activity', 'toggles', 'clk'), True),
     'activity toggles: invalid integer'),
    ('malformed duty cycles', alter((*POWER, 'activity', 'duty_cycles'), []), 'activity duty cycles: expected object'),
    ('invalid duty fraction', alter((*POWER, 'activity', 'duty_cycles', 'clk'), 2), 'activity duty cycle exceeds one'),
    ('malformed document scope type', alter((*DOC, 'guide', 'fault_model'), []),
     'guide scan fault model: expected nonempty text'),
    ('malformed document bands', alter((*DOC, 'limits', 'predictive_bands', 'total'), DELETE),
     'power bands: invalid fields'),
    ('missing document release claim', alter((*DOC, 'limits', 'release_exit'), DELETE),
     'limits readback: invalid fields'),
    ('missing documents report section', alter((*DOC, 'limits'), DELETE), 'document bindings: invalid fields'),
    ('stale preserved limits', alter((*DOC, 'previous_limits_sha256'), BAD), 'preserved limits hash mismatch'),
    ('stale current document', alter((*DOC, 'guide', 'sha256'), BAD), 'guide: stale document binding'),
    ('malformed energy scope', alter((*POWER, 'energy_scope', 'sram_macros'), DELETE), 'energy scope: invalid fields'),
    ('malformed macro energy flag', alter((*POWER, 'macro_energy_included'), 0), 'macro energy flag: expected boolean'),
    ('missing measured power corner', alter((*POWER, 'watts', 'ff'), DELETE), 'power readback corners: invalid fields'),
    ('missing measured power view', alter((*POWER, 'watts', 'ff', 'max'), DELETE),
     'power readback views: invalid fields'),
    ('missing measured component', alter((*POWER, 'watts', 'ff', 'max', 'total'), DELETE),
     'reported power components: invalid fields'),
    ('negative measured component', alter((*POWER, 'watts', 'ff', 'max', 'total'), -1),
     'reported power components: invalid number'),
    ('empty report', alter((*CLOCK_REPORT, 'data'), {}), 'clock report: empty or malformed data'),
    ('malformed report', alter((*CLOCK_REPORT, 'data'), [0]), 'clock report: empty or malformed data'),
    ('nonzero tool exit', alter((*POWER_REPORT, 'exit_code'), 1), 'power report: tool exit was nonzero'),
    ('boolean tool exit', alter((*POWER_REPORT, 'exit_code'), False), 'power report exit code: invalid integer'),
    ('wrong report lock', alter((*CLOCK_REPORT, 'tool_lock_sha256'), BAD), 'clock report: tool lock mismatch'),
)
STALE = (
    ('missing previous install', alter(OLD, DELETE), 'release installs: invalid fields'),
    ('report missing', alter(CLOCK_REPORT, DELETE), 'report inventory: invalid fields'),
    ('report missing digest', alter((*CLOCK_REPORT, 'sha256'), DELETE), 'clock report: invalid fields'),
    ('publication installed record mutation', lambda bundle: installed_file(bundle, '1.5', RECORD).update(sha256=BAD),
     f'1.5 installed {RECORD}: release source digest mismatch'),
    ('changed raw installed record bytes', lambda bundle: bundle['installs']['1.5'].update(
        record_json=bundle['installs']['1.5']['record_json'].rstrip()), 'installed Liberty record digest mismatch'),
    ('mixed record readback', alter((*VIEW, 'record_sha256'), BAD), 'inconsistent provenance record'),
    ('stale installed report', alter((*CLOCK_REPORT, 'install_sha256'), BAD), 'clock report: stale install binding'),
    ('stale power evidence', alter((*POWER, 'watts', 'tt', 'min', 'internal'), 1.2e-6),
     'power report: stale report digest'),
    ('stale status selection', alter((*STATUS, 'version'), '1.4'), 'stale status binding'),
    ('stale status install', alter((*STATUS, 'install_sha256'), BAD), 'stale status binding'),
    ('stale status publication', alter((*STATUS, 'publication_sha256'), BAD), 'stale status binding'),
    ('stale status reports', alter((*STATUS, 'reports', 'power'), BAD), 'stale status binding'),
    ('stale restoration', alter((*STATUS, 'switch', 2), BAD), 'stale version-switch restoration binding'),
    ('missing status field', alter((*STATUS, 'switch'), DELETE), 'status binding: invalid fields'),
)
HARDENING = (
    ('NaN', alter((*PIN, 'scalar_ff'), float('nan')), 'non-finite number'),
    ('infinity', alter((*PIN, 'scalar_ff'), float('inf')), 'non-finite number'),
    ('oversized integer', alter((*PIN, 'scalar_ff'), 10**4400), 'oversized integer'),
    ('uninitialized verdict', alter((*PIN, 'scalar_ff'), object.__new__(PublishVerdict)), 'unsupported evidence type'),
    ('cyclic input', closure_with_cycle, 'evidence nesting exceeds limit'),
    ('integer map key', lambda bundle: bundle['plan'].update({1: 'invalid'}), 'evidence keys must be strings'),
    ('too many items', alter((*CLOCK, 'ignored'), [None] * 300_000), 'oversized evidence'),
    ('invalid UTF-8 text', alter((*POWER, 'unit'), '\ud800'), 'evidence must be UTF-8'),
)


class PublishContractTests(unittest.TestCase):
    def assert_verdict(self, bundle, status, diagnostic):
        result = verify(bundle)
        self.assertIs(type(result.status), int)
        self.assertEqual(result.status, status, result.diagnostic)
        self.assertIn(diagnostic, result.diagnostic)

    def with_semantic_failure(self):
        bundle = fixture()
        bundle['reports']['power']['data']['unit'] = 'mW'
        seal(bundle)
        return bundle

    def test_clean_passing_bundle(self):
        self.assertEqual(verify(fixture()), PublishVerdict(0, 'publication contract passed'))

    def test_accepted_installed_record_loads(self):
        bundle = fixture()
        self.assert_verdict(bundle, 0, 'publication contract passed')
        raw = bundle['installs']['1.5']['record_json'].encode('utf-8')
        digest = sha256(raw).hexdigest()
        self.assertEqual(digest, installed_file(bundle, '1.5', RECORD)['sha256'])
        self.assertNotEqual(digest, bundle['status']['publication_sha256'])
        with TemporaryDirectory() as directory:
            path = Path(directory)
            (path/'record.json').write_bytes(raw)
            for name in FILES:
                (path/name).write_bytes(f'new {name}'.encode())
            # Model the prospective generator inventory with the qualified driver present.
            with patch.object(library, 'ALL_NAMES', (*CELLS14, DRIVER)):
                installed = library.read(path)
            self.assertEqual(installed.record['cell_set']['cells'], bundle['publication']['cells'])
            self.assertEqual({name: entry['sha256'] for name, entry in installed.record['files'].items()},
                             bundle['publication']['files'])

    def test_clock_load_at_grid_minimum(self):
        bundle = fixture()
        fresh_small_load(bundle, 0.125, scalar_ff=0.125)
        seal(bundle)
        self.assert_verdict(bundle, 0, 'publication contract passed')

    def test_installed_file_path_prefix_without_ancestor(self):
        bundle = fixture()
        bundle['installs']['1.5']['files'].extend(
            dict(path=path, sha256=BAD) for path in ('examples/flow', 'examples/flow-extra/input'))
        seal(bundle)
        self.assert_verdict(bundle, 0, 'publication contract passed')

    def test_clean_restoration(self):
        bundle = fixture()
        clean = deepcopy(bundle)
        library_change('1.5', TT_MIN, lambda view: view['scan_groups'].clear())(bundle)
        seal(bundle)
        self.assert_verdict(bundle, 1, 'missing or incorrect scan group')
        bundle.clear()
        bundle.update(clean)
        self.assert_verdict(bundle, 0, 'publication contract passed')

    def test_json_and_utf8_round_trip(self):
        bundle = fixture()
        for text in (json.dumps(bundle, ensure_ascii=True), json.dumps(bundle, ensure_ascii=False)):
            with self.subTest(ascii=text.isascii()):
                self.assert_verdict(text, 0, 'publication contract passed')
                self.assert_verdict(text.encode(), 0, 'publication contract passed')

    def test_validation_preserves_caller_evidence(self):
        bundle = fixture()
        original = deepcopy(bundle)
        self.assert_verdict(bundle, 0, 'publication contract passed')
        self.assertEqual(bundle, original)

    def test_semantic_controls(self):
        for name, change, diagnostic in SEMANTIC:
            with self.subTest(name=name):
                bundle = fixture()
                change(bundle)
                seal(bundle)
                self.assert_verdict(bundle, 1, diagnostic)

    def test_invalid_controls_alone_and_with_semantic_defect(self):
        for paired in (False, True):
            for name, change, diagnostic in INVALID:
                with self.subTest(name=name, paired=paired):
                    bundle = self.with_semantic_failure() if paired else fixture()
                    change(bundle)
                    seal(bundle)
                    self.assert_verdict(bundle, 2, diagnostic)

    def test_stale_controls_alone_and_with_semantic_defect(self):
        for paired in (False, True):
            for name, change, diagnostic in STALE:
                with self.subTest(name=name, paired=paired):
                    bundle = self.with_semantic_failure() if paired else fixture()
                    change(bundle)
                    if name == 'mixed record readback':
                        seal(bundle)
                    self.assert_verdict(bundle, 2, diagnostic)

    def test_hardened_python_controls_alone_and_with_semantic_defect(self):
        for paired in (False, True):
            for name, change, diagnostic in HARDENING:
                with self.subTest(name=name, paired=paired):
                    bundle = self.with_semantic_failure() if paired else fixture()
                    change(bundle)
                    self.assert_verdict(bundle, 2, diagnostic)
            with self.subTest(name='deep object', paired=paired):
                nested = None
                for _ in range(12_000):
                    nested = [nested]
                bundle = self.with_semantic_failure() if paired else fixture()
                bundle['reports']['clock']['data']['extra'] = nested
                self.assert_verdict(bundle, 2, 'evidence nesting exceeds limit')
        self.assert_verdict(object.__new__(PublishVerdict), 2, 'unsupported evidence type')

    def test_hardened_json_controls_alone_and_with_semantic_defect(self):
        for paired in (False, True):
            bundle = self.with_semantic_failure() if paired else fixture()
            raw = json.dumps(bundle)[1:]
            for prefix, diagnostic in (
                    ('"schema": 1,', 'duplicate JSON key'),
                    ('"nested": {"key": 0, "key": 1},', 'duplicate JSON key'),
                    ('"bad": NaN,', 'non-finite number'),
                    ('"bad": Infinity,', 'non-finite number'),
                    ('"bad": 1e9999,', 'non-finite number'),
                    ('"bad": ' + '1' + '0' * 4400 + ',', 'oversized integer'),
                    ('"bad": ' + '[' * 12_000 + '0' + ']' * 12_000 + ',', 'evidence nesting exceeds limit'),
                    ('"bad": ,', 'malformed JSON evidence')):
                with self.subTest(diagnostic=diagnostic, paired=paired):
                    self.assert_verdict('{' + prefix + raw, 2, diagnostic)
            self.assert_verdict(b'{"bad":"\xff",' + raw.encode(), 2, 'evidence must be UTF-8')

    def test_brackets_and_escaped_quotes_inside_json_strings(self):
        bundle = fixture()
        scope = '"\\' + '[' * 12_000
        bundle['plan']['power']['activity']['scope'] = scope
        bundle['reports']['power']['data']['activity']['scope'] = scope
        seal(bundle)
        self.assert_verdict(json.dumps(bundle), 0, 'publication contract passed')

    def test_oversized_text_is_refused(self):
        text = ' ' * (32 * 1024 * 1024)
        self.assert_verdict(text + '{}', 2, 'oversized evidence')
        self.assert_verdict(text.encode() + b'{}', 2, 'oversized evidence')
        bundle = self.with_semantic_failure()
        bundle['reports']['clock']['data']['extra'] = text
        self.assert_verdict(bundle, 2, 'oversized evidence')

    def test_fresh_isolation_failure_does_not_hide_stale_status(self):
        bundle = fixture()
        library_change('1.4', TT_MIN, lambda view: view['internal_power_cells'].append('INV_X1'))(bundle)
        seal(bundle)
        bundle['status']['install_sha256'] = BAD
        self.assert_verdict(bundle, 2, 'stale status binding')
