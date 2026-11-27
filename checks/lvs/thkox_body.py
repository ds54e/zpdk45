# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Hand-drawn mixed MOS hierarchies against the independent body-coupon CDL."""
from collections import Counter
import subprocess
import sys

from checks.common import ROOT
from checks.drc.fixtures import tile_size
from checks.drc.thkox import body_cases
from checks.lvs.devices import hvt
from generators.klayout.generate import load_tech
from generators.klayout.manifest import executable
from generators.klayout.release import selected_body_modes
from tools import zpdk45_lvs as cli


CDL = ROOT/'checks/drc/thkox_body.cdl'
BANK = """\
.subckt BANK DN GN DP GP LO_MIRROR_IN HI_MIRROR_OUT VSS VDDIO VCORE
XN1 DN GN LO_MIRROR_IN VSS body_n_gate
XN2 DN GN LO_MIRROR_IN VSS body_n_gate
XP1 DP GP HI_MIRROR_OUT VDDIO body_p_gate
XP2 DP GP HI_MIRROR_OUT VDDIO body_p_gate
XNT DN GN VSS body_n_tied
XPT DP GP VDDIO body_p_tied
XC DN GN LO_MIRROR_IN VCORE FOUR
.ends BANK
.subckt MIXED DN GN DP GP LO_MIRROR_IN HI_MIRROR_OUT VSS VDDIO VCORE
XB DN GN DP GP LO_MIRROR_IN HI_MIRROR_OUT VSS VDDIO VCORE BANK
.ends MIXED
"""


class Masks:
    def __init__(self, doc):
        import klayout.db as db
        self.db = db
        self.layout = db.Layout()
        self.scale = doc['layers.json']['database_unit_nm']['value']
        self.layout.dbu = self.scale / 1000
        self.center = tile_size(doc)/2
        self.layers = {row['name']: row for row in doc['layers.json']['layers']}

    def shapes(self, cell, layer, purpose='drawing'):
        row = self.layers[layer]
        return cell.shapes(self.layout.layer(row['gds_layer'], row['purposes'][purpose]))

    def box(self, cell, layer, *coords):
        self.shapes(cell, layer).insert(self.db.Box(*(round(v/self.scale) for v in coords)))

    def label(self, cell, layer, name, point):
        self.shapes(cell, layer, 'label').insert(self.db.Text(name, point.x, point.y))

    def leaf(self, case, fault=None):
        db = self.db
        name = case['case_id']
        cell = self.layout.create_cell(name)
        child = self.layout.create_cell(name+'_WELL') if case['child_indices'] else None
        if child:
            cell.insert(db.CellInstArray(child.cell_index(), db.Trans()))
        rail = 'VSS' if name.startswith('body_n') else 'VDDIO'
        well, channel, body = (('pwell', 'nimplant', 'pimplant') if rail == 'VSS'
                               else ('nwell', 'pimplant', 'nimplant'))
        bx, by = case['ports'][rail]
        for i, (layer, *coords) in enumerate(case['shapes']):
            if i < case['background_count']:
                continue
            dest = child if i in case['child_indices'] else cell
            x1, y1, x2, y2 = [v-self.center for v in coords]
            on_tap = x1 <= bx <= x2 and y1 <= by <= y2
            if on_tap and (fault, layer) in (('cut', 'contact'), ('landing', 'metal1'), ('missing', 'active')):
                continue
            if fault in ('routed_strap', 'far_strap') and layer == 'metal1' and x1 == bx and x2 == -200:
                continue
            if layer == well and fault == 'well':
                layer = 'pwell' if well == 'nwell' else 'nwell'
            if layer == channel and fault == 'implant':
                x2 = 300  # leave only the drain extension outside the implant
            if layer == body and fault == 'partial_tap':
                x2 = bx + 50
            if layer == 'thkox' and fault == 'marker':
                x2 = 90  # clip the middle of the gate
            if layer == 'thkox' and fault == 'core':
                layer = 'vtg'
            if layer == 'poly' and fault == 'intermediate_length':
                x2 -= 2.5
            if layer == 'thkox' and fault == 'oxide_over_core':
                self.box(dest, 'vtg', x1, y1, x2, y2)
            self.box(dest, layer, x1, y1, x2, y2)

        if fault == 'bridge':
            self.box(cell, 'metal1', bx, by-60, -200, by+60)
        if fault == 'joined_diffusions':
            self.box(cell, 'metal1', -200, by-60, 380, by+60)
        if fault == 'foreign_active':
            self.box(cell, 'active', 700, 0, 1200, 500)
            self.box(cell, channel, 650, -50, 1250, 550)
        if fault in ('routed_strap', 'far_strap'):
            landing = 380 if fault == 'far_strap' else -200
            for x in (bx, landing):
                self.box(cell, 'metal1', x-60, -560, x+60, by+60)
            self.box(cell, 'metal1', bx-60, -560, landing+60, -440)
        if fault == 'shared_well':
            # Join both isolated wells of the same-rail coupon with one rectangle.
            _, y = case['ports']['D2']
            self.box(cell, well, 700, 1500, 1000, y)
        if fault in ('straddle', 'over_gate'):
            # Extend only the contacted tap's outline. All four paths to metal
            # are identical, including the supply landing on the original tap.
            end = 280 if fault == 'straddle' else 90
            for layer in ('active', body):
                self.box(cell, layer, bx-50, by, bx+50, 1700)
                self.box(cell, layer, bx-50, 1500, end, 1700)
        if fault in ('both_sides', 'same_side'):
            lo, hi = (850, 1050) if fault == 'both_sides' else (-700, -500)
            self.box(cell, 'active', lo, 1500, hi, 1700)
            self.box(cell, body, lo-50, 1450, hi+50, 1750)
            cx = (lo+hi)/2
            self.box(cell, 'contact', cx-32.5, 1567.5, cx+32.5, 1632.5)
            self.box(cell, 'metal1', cx-75, 1525, cx+75, 1675)
        ports = {pin: db.Point(round(x/self.scale), round(y/self.scale))
                 for pin, (x, y) in case['ports'].items()}
        if fault == 'far_strap':
            ports['D'] = db.Point(round(-200/self.scale), round(by/self.scale))
        return cell, ports


def coupon(path, doc, case, fault=None, *, well_label=False):
    masks = Masks(doc)
    cell, ports = masks.leaf(case, fault)
    for name, point in ports.items():
        masks.label(cell, 'metal1', name, point)
    # A body label on the well alone cannot repair a missing contact.
    rail = 'VSS' if case['case_id'].startswith('body_n') else 'VDDIO'
    well = 'pwell' if rail == 'VSS' else 'nwell'
    if well_label:
        masks.shapes(cell, well).insert(masks.db.Text(rail, 0, 0))
    masks.layout.write(str(path))


def bank(path, doc, cases, *, rotation=0, mirror=False, flat=False, wrong=None):
    masks = Masks(doc)
    db, layout = masks.db, masks.layout
    bank_cell = layout.create_cell('BANK')
    buses = ['DN', 'GN', 'DP', 'GP', 'LO_MIRROR_IN', 'HI_MIRROR_OUT', 'VSS', 'VDDIO', 'VCORE']
    heights = {name: 5000+i*500 for i, name in enumerate(buses)}
    # All drops reach all the rails. Moving one via2 changes only the selected rail.
    def drop(x, y, net):
        masks.box(bank_cell, 'via1', x-30, y-30, x+30, y+30)
        masks.box(bank_cell, 'metal2', x-40, y-40, x+40, max(heights.values())+40)
        h = heights[net]
        masks.box(bank_cell, 'via2', x-30, h-30, x+30, h+30)

    leaves = {}
    for index, (pol, mode) in enumerate((('n', 'gate'), ('n', 'gate'), ('p', 'gate'),
                                         ('p', 'gate'), ('n', 'tied'), ('p', 'tied'))):
        key = 'body_'+pol+'_'+mode
        if key not in leaves:
            leaves[key] = masks.leaf(cases[key])
        cell, pins = leaves[key]
        dx = index*4000
        bank_cell.insert(db.CellInstArray(cell.cell_index(), db.Trans(round(dx/masks.scale), 0)))
        for pin, point in pins.items():
            net = pin + pol.upper() if pin in ('D', 'G') else pin
            if wrong and index == wrong[0] and pin in ('VDDIO', 'VSS'):
                net = wrong[1]
            drop(dx+point.x*masks.scale, point.y*masks.scale, net)
    thin = hvt.hand_coupon()
    cell = layout.create_cell(thin['name'])
    for r in thin['shapes']:
        cell.shapes(layout.layer(r.layer, r.datatype)).insert(db.Box(r.x1, r.y1, r.x2, r.y2))
    dx = 24000
    bank_cell.insert(db.CellInstArray(cell.cell_index(), db.Trans(round(dx/masks.scale), 0)))
    for _, pin, x, y in thin['labels']:
        drop(dx+x*masks.scale, y*masks.scale, dict(D='DN', G='GN', S='LO_MIRROR_IN', B='VCORE')[pin])
    top = layout.create_cell('MIXED')
    place = db.Trans(rotation, mirror, 700, -1500)
    top.insert(db.CellInstArray(bank_cell.cell_index(), place))
    for net, y in heights.items():
        masks.box(bank_cell, 'metal3', -1500, y-45, dx+1500, y+45)
        masks.label(top, 'metal3', net, place * db.Point(0, round(y/masks.scale)))
    if flat:
        top.flatten(True)
    layout.write(str(path))


def records(circuit):
    result = Counter()
    for device in circuit.each_device():
        kind = device.device_class().name
        d, g, s, b = (device.net_for_terminal(t).name for t in 'DGSB')
        if not kind.endswith('_thkox'):
            d, s = sorted((d, s))
        parameters = tuple(device.parameter(k) for k in ('W', 'L', 'NF', 'M'))
        result[(kind, *parameters, d, g, s, b)] += 1
    return result


def run_public(path, source, cell, report, log):
    report.unlink(missing_ok=True)
    result = subprocess.run([sys.executable, str(ROOT/'tools/zpdk45_lvs.py'), '--layout', str(path),
                             '--mixed-netlist', str(source), '--cell', cell, '--report', str(report)],
                            capture_output=True, text=True)
    log.write_text(result.stdout+'\n'+result.stderr)
    return result


def check_public_refusal(result, report):
    diagnostic = 'Error: KLayout application failed'
    assert result.returncode == 2, f'{report.name}: expected exit 2, got {result.returncode}'
    assert diagnostic in result.stderr.splitlines(), (
        f'{report.name}: expected {diagnostic!r} on stderr, got {result.stderr!r}')
    assert not (report.exists() or report.is_symlink()), f'{report.name}: unexpected report on refusal'


def compare(path, name, text, cell, code=0, cause=None):
    import klayout.db as db
    source = path.with_name(name+'.cdl')
    source.write_text(text)
    report = path.with_name(name+'.lvsdb')
    log = path.with_name(name+'.log')
    if cause and cause.startswith(('IO_', 'UNSUPPORTED_', 'GATE_', 'OUT_OF_RANGE_')):
        report.unlink(missing_ok=True)
        # The CLI abbreviates tool failures. Read the native cause from the same
        # mixed entry point, which runs the public normalizer and reference helper.
        try:
            cli.run_mixed(path, source, report, executable('klayout'), cell)
        except cli.CLIError as error:
            native = error.__cause__
            assert isinstance(native, subprocess.CalledProcessError), (name, error)
            log.write_text(native.stderr)
            assert [s for s in native.stderr.splitlines() if s.startswith('MOS_CAUSE ')] == [
                'MOS_CAUSE '+cause], (name, native.stderr)
            assert not report.exists(), name
            return
        raise AssertionError('Compared invalid mask '+name)
    result = run_public(path, source, cell, report, log)
    assert result.returncode == code, (name, code, result.stdout, result.stderr)
    if cause:
        assert cause in result.stderr and not report.exists(), (name, result.stderr)
        return
    dbs = db.LayoutVsSchematic()
    dbs.read(str(report))
    actual, expected = dbs.netlist().top_circuit(), dbs.reference.top_circuit()
    if cell == 'body_p_seam_open':
        for circuit in (actual, expected):
            assert circuit.net_by_name('VCORE').terminal_count() == 0
            assert circuit.net_by_name('VCORE').pin_count() == 1
            assert circuit.net_by_name('VDDIO').terminal_count() == 1
    a, e = records(actual), records(expected)
    assert (a == e) == (code == 0), (name, a, e)
    return a, e


def changed(text, old, new):
    assert text.count(old) == 1, old
    return text.replace(old, new)


def run(out):
    out.mkdir(exist_ok=True, parents=True)
    doc = load_tech()
    rules = {r['id']: r for r in doc['rules.json']['rules']}
    cases = {c['case_id']: c for c in body_cases(doc, False, rules)}
    text = CDL.read_text()
    counts = Counter()
    public_faults = ('cut', 'over_gate', 'far_strap', 'shared_well')
    public_refusals = {}
    separate = 'separate' in selected_body_modes(ROOT/'build/pdk/tech')

    def compare_fault(path, reference, cell, fault, cause):
        rows = compare(path, path.stem, reference, cell, code=1, cause=cause)
        if separate and fault in public_faults:
            report = path.with_suffix('.public.lvsdb')
            result = run_public(path, path.with_suffix('.cdl'), cell, report, path.with_suffix('.public.log'))
            check_public_refusal(result, report)
            assert path.stem not in public_refusals, f'{path.stem}: repeated public refusal'
            public_refusals[path.stem] = cause
        return rows

    for name, case in cases.items():
        if not separate and not name.endswith(('_tied', '_gate')):
            continue
        path = out/(name+'.gds')
        coupon(path, doc, case)
        cause = 'IO_CONFLICTING_BODY_PORTS VCORE,VDDIO' if name.endswith('seam_short') else None
        if not separate and name.endswith('_gate'):
            cause = 'IO_BODY_MODE_UNAVAILABLE separate'
        compare(path, name, text, name, cause=cause)
        counts['refused' if cause else 'matched'] += 1

    for pol, rail in [('n', 'VSS'), ('p', 'VDDIO')]:
        # Keep the well, implant, terminal wiring and dimensions identical.
        # The core baseline also supplies the CDL for oxide drawn on top of vtg.
        cell = 'body_'+pol+'_gate'
        model = pol+'fet_thkox'
        core_text = changed(text, ' '+model+' W=', ' '+pol+'fet_core W=')
        path = out/(pol+'_core.gds')
        coupon(path, doc, cases[cell], 'core')
        compare(path, pol+'_core', core_text, cell)
        actual, ref = compare(path, pol+'_mask_class', text, cell, 1)
        core, = actual.elements()
        io, = ref.elements()
        assert core[0] == pol+'fet_core' and io[0] == model and core[1:5] == io[1:5]
        counts['matched'] += 1
        counts['mismatched'] += 1
        for mode, variant, well_label in [('tied', 'routed_strap', False), ('gate', None, True)]:
            if mode == 'gate' and not separate:
                continue
            cell = 'body_'+pol+'_'+mode
            name = pol+'_'+(variant or 'well_label')
            path = out/(name+'.gds')
            coupon(path, doc, cases[cell], variant, well_label=well_label)
            compare(path, name, text, cell)
            counts['matched'] += 1
        # This reference would match if the strap could rename the far diffusion S.
        cell = 'body_'+pol+'_tied'
        path = out/(pol+'_far_strap.gds')
        coupon(path, doc, cases[cell], 'far_strap')
        compare_fault(path, text, cell, 'far_strap', 'IO_STRAP_OPPOSITE_TAP')
        counts['refused'] += 1
        for fault, cause in [('cut', 'IO_TAP_CONTACT'), ('landing', 'IO_TAP_METAL'), ('missing', 'IO_MISSING_TAP'),
                             ('both_sides', 'IO_TAPS_BOTH_SIDES'), ('same_side', 'IO_MULTIPLE_TAPS'),
                             ('straddle', 'IO_STRADDLING_TAP'), ('over_gate', 'IO_AMBIGUOUS_TAP_SIDE'),
                             ('joined_diffusions', 'IO_AMBIGUOUS_DIFFUSIONS'),
                             ('partial_tap', 'IO_PARTIAL_TAP'), ('foreign_active', 'IO_FOREIGN_ACTIVE'),
                             ('well', 'UNSUPPORTED_GATE_CLASS'), ('implant', 'IO_ACTIVE_IMPLANT'),
                             ('marker', 'IO_PARTIAL_MARKER'), ('oxide_over_core', 'UNSUPPORTED_THKOX'),
                             ('intermediate_length', 'OUT_OF_RANGE_L'),
                             ('shared_well', 'IO_SHARED_WELL'), ('bridge', None)]:
            # The bridge produces a tied mask even though its reference has distinct nets.
            if not separate and fault != 'bridge':
                continue
            cell = 'body_'+pol+('_same_rail' if fault == 'shared_well' else '_gate')
            name = pol+'_'+fault
            path = out/(name+'.gds')
            coupon(path, doc, cases[cell], fault, well_label=fault == 'cut')
            rows = compare_fault(path, core_text if fault == 'oxide_over_core' else text, cell, fault, cause)
            if fault == 'bridge':
                record, = rows[0]
                source = 'LO_MIRROR_IN' if pol == 'n' else 'HI_MIRROR_OUT'
                assert record[-2] == record[-1] and set(record[-1].split(',')) == {source, rail}
            counts['refused' if cause else 'mismatched'] += 1

    if not separate:
        return dict(counts)

    expected_refusals = {f'{pol}_{fault}' for pol in 'np' for fault in public_faults}
    assert public_refusals.keys() == expected_refusals, ('Incomplete public refusal matrix', public_refusals)

    text += hvt.HAND_CDL + BANK
    baseline = out/'bank.gds'
    for frame in range(8):
        path = out/f'frame{frame}.gds' if frame else baseline
        bank(path, doc, cases, rotation=frame % 4, mirror=frame >= 4, flat=frame in (2, 5))
        physical, _ = compare(path, path.stem, text, 'MIXED')
        assert sum(physical.values()) == 10
        for pol, d, g, s, b in [('n', 'DN', 'GN', 'LO_MIRROR_IN', 'VSS'),
                                ('p', 'DP', 'GP', 'HI_MIRROR_OUT', 'VDDIO')]:
            dims = (2000, 360, 1, 1)  # integer DBU in the independent native report
            assert physical[(pol+'fet_thkox', *dims, d, g, s, b)] == 2
            assert physical[(pol+'fet_thkox', *dims, d, g, b, b)] == 1
        counts['matched'] += 1

    reversed_thin = hvt.HAND_CDL.replace(' D G S B ', ' S G D B ')
    compare(baseline, 'thin_ds', changed(text, hvt.HAND_CDL, reversed_thin), 'MIXED')
    counts['matched'] += 1

    for index, wrong in [(0, 'VDDIO'), (2, 'VSS'), (2, 'VCORE')]:
        name = f'wrong_body_{index}_{wrong}'
        path = out/(name+'.gds')
        bank(path, doc, cases, wrong=(index, wrong))
        actual, ref = compare(path, name, text, 'MIXED', 1)
        delta, = (actual-ref).elements()
        old, = (ref-actual).elements()
        assert delta[:-1] == old[:-1] and delta[-1] == wrong
        counts['mismatched'] += 1

    for pol, rail, source in [('n', 'VSS', 'LO_MIRROR_IN'), ('p', 'VDDIO', 'HI_MIRROR_OUT')]:
        p = pol.upper()
        model = pol+'fet_thkox'
        unit = f'X{p}2 D{p} G{p} {source} {rail} body_{pol}_gate'
        prefix = f'X{p}2 '
        edits = [('swap_sb', unit, prefix+f'D{p} G{p} {rail} {source} body_{pol}_gate'),
                 ('swap_ds', unit, prefix+f'{source} G{p} D{p} {rail} body_{pol}_gate'),
                 ('omit', unit+'\n', '')]
        # Edit just this copy, leaving its parallel neighbour and the tied unit intact.
        card = f'M{p}2 D{p} G{p} {source} {rail} {model} W=1000n L=180n NF=1 M=1'
        direct = changed(text, unit, card)
        assert compare(baseline, pol+'_direct', direct, 'MIXED')[0] == physical
        counts['matched'] += 1
        for key, before, after in [('W', '1000n', '1250n'), ('L', '180n', '1800n'),
                                   ('class', model, pol+'fet_core'), ('NF', 'NF=1', 'NF=2'),
                                   ('M', 'M=1', 'M=2')]:
            cause = 'OUT_OF_RANGE: '+key if key in ('M', 'NF') else None
            rows = compare(baseline, pol+'_'+key, changed(direct, card, card.replace(before, after)),
                           'MIXED', 2 if cause else 1, cause)
            if not cause:
                old, = (rows[0]-rows[1]).elements()
                new, = (rows[1]-rows[0]).elements()
                expected = list(old)
                if key == 'class':
                    expected[0] = pol+'fet_core'
                    expected[-4], expected[-2] = sorted((expected[-4], expected[-2]))
                else:
                    expected[{'W': 1, 'L': 2}[key]] = {'W': 2500, 'L': 3600}[key]
                assert new == tuple(expected), (key, old, new)
            counts['refused' if cause else 'mismatched'] += 1
        for fault, before, after in edits:
            actual, ref = compare(baseline, pol+'_'+fault, changed(text, before, after), 'MIXED', 1)
            old, = (actual-ref).elements()
            assert old[-4:] == ('D'+p, 'G'+p, source, rail)
            if fault == 'omit':
                assert not (ref-actual) and actual[old] == 2 and ref[old] == 1
            else:
                pins = ('D'+p, 'G'+p, rail, source) if fault == 'swap_sb' else (source, 'G'+p, 'D'+p, rail)
                assert ref-actual == Counter({old[:-4]+pins: 1})
            counts['mismatched'] += 1
    return dict(counts, public_refusals=public_refusals)
