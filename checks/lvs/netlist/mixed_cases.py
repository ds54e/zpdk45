# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Two copies of a MOS block share two top wires, with independent local nets."""
import subprocess
import sys

from checks.common import ROOT
from checks.lvs.devices import dio_fixtures, mom_fixtures, res_fixtures
from checks.lvs.netlist.guarded_cases import circuit
from generators.pcells.tapvia import Inputs


REFERENCE = """\
.subckt STAGE drive[0] ret out
M1 mid drive[0] ret ret nfet_core W=1000n L=100n NF=1
XM2 out mid ret ret nfet_core_x W=1500n L=100n NF=1 M=1
.ends
.subckt IO an ca
XD an ca dio_np W=1000 L=2000
.ends
.subckt TOP data[2] LOUT ROUT AN CA RA RB PA PB
Xleft data[2] common LOUT STAGE
Xright data[2] common ROUT STAGE
Xpad AN CA IO
XR RA RB res_poly W=1000 L=1000
XC PA PB cap_mom bottom=1 top=3 fingers=8 L=1000
.ends
"""


def write_layout(path, fault=None):
    import klayout.db as db
    inputs = Inputs()
    layout = db.Layout()
    layout.dbu = float(inputs.dbu_nm / 1000)
    top = layout.create_cell('TOP')

    def label(cell, metal, name, x, y):
        layer = inputs.layers[metal]
        cell.shapes(layout.layer(layer['gds_layer'], layer['purposes']['label'])).insert(
            db.Text(name, x, y))

    def block(case):
        cell = layout.create_cell(case['name'])
        for rect in case['shapes']:
            cell.shapes(layout.layer(rect.layer, rect.datatype)).insert(
                db.Box(rect.x1, rect.y1, rect.x2, rect.y2))
        for metal, name, x, y in case['labels']:
            label(cell, metal, name, x, y)
        return cell

    case = circuit('STAGE', [
        ('nfet_core', 1000, 100, 1, 1, ('mid', 'drive[0]', 'ret', 'ret')),
        ('nfet_core', 1500, 100, 1, 1, ('out', 'mid', 'ret', 'ret'))])
    stage = block(case)
    pins = {name: (x, y) for _, name, x, y in case['labels']}
    gap = int(2000 / inputs.dbu_nm)
    pitch = stage.bbox().width() + 4*gap
    for dx in (0, pitch):
        top.insert(db.CellInstArray(stage.cell_index(), db.Trans(dx, 0)))
    for local, name, dx in [('drive[0]', 'data[2]', 0), ('ret', 'common', 0),
                             ('out', 'LOUT', 0), ('out', 'ROUT', pitch)]:
        if name == 'common' and fault == 'missing_top_label':
            continue
        x, y = pins[local]
        label(top, 'metal5', name, x+dx, y)
    if fault == 'duplicate_label':
        label(top, 'metal5', 'data[2]', *pins['mid'])
    if fault == 'child_label':
        label(stage, 'metal5', 'data[2]', *pins['mid'])
    metal = inputs.layers['metal5']
    routes = top.shapes(layout.layer(metal['gds_layer'], metal['purposes']['drawing']))
    width = int(inputs.rule('METAL5.1'))
    for net in ('drive[0]', 'ret'):
        x, y = pins[net]
        if net != 'drive[0]' or fault != 'open':
            routes.insert(db.Box(x, y, x+pitch+width, y+width))
    if fault in ('short', 'internal_short'):
        # The neighbouring M5 rails belong to different physical nets. Extend
        # just the selected pair into the gap between the two instances.
        x = stage.bbox().right+gap
        names = ('drive[0]', 'mid' if fault == 'internal_short' else 'ret')
        ys = []
        for name in names:
            left, y = pins[name]
            routes.insert(db.Box(left, y, x+width, y+width))
            ys.append(y)
        routes.insert(db.Box(x, min(ys), x+width, max(ys)+width))

    # The passive PCells exercise top primitives and a nested asymmetric diode.
    for index, (device, names) in enumerate([
            (dio_fixtures.single(), ('AN', 'CA')), (res_fixtures.single(), ('RA', 'RB')),
            (mom_fixtures.single(), ('PA', 'PB'))], start=2):
        leaf = block(device)
        top.insert(db.CellInstArray(leaf.cell_index(), db.Trans(index*pitch, 0)))
        for (metal, _, x, y), name in zip(device['labels'], names, strict=True):
            label(top, metal, name, index*pitch+x, y)
    if fault == 'spare_on_own_wire':
        y = top.bbox().top + gap
        routes.insert(db.Box(0, y, 20*width, y+width))
        label(top, 'metal5', 'spare', int(inputs.grid), y+int(inputs.grid))
    elif fault == 'spare_on_private_net':
        label(top, 'metal5', 'spare', *pins['mid'])
    if fault == 'flat':
        # Remove local text as a block assembler would before writing flat GDS.
        for cell in layout.each_cell():
            if cell != top:
                for layer in layout.layer_indexes():
                    for shape in list(cell.shapes(layer).each()):
                        if shape.is_text():
                            shape.delete()
        top.flatten(True)
    layout.write(str(path))


def run(out):
    import klayout.db as db
    out.mkdir(exist_ok=True)
    counts = dict(mixed_matches=0, mixed_mismatches=0)

    def compare(name, layout, text, expected):
        source = out/(name+'.cdl')
        source.write_text(text)
        report = out/(name+'.lvsdb')
        report.unlink(missing_ok=True)
        result = subprocess.run([sys.executable, str(ROOT/'tools/zpdk45_lvs.py'),
            '--layout', str(layout), '--mixed-netlist', str(source), '--cell', 'TOP',
            '--report', str(report)], capture_output=True, text=True)
        (out/(name+'.log')).write_text(result.stdout+'\n'+result.stderr)
        assert result.returncode == expected and report.is_file() and report.stat().st_size, (
            'Mixed LVS '+name+' expected exit '+str(expected)+', got '+str(result.returncode))
        database = db.LayoutVsSchematic()
        database.read(str(report))
        physical = database.netlist().top_circuit()
        schematic = database.reference.top_circuit()
        # Each wire mutation splits or joins exactly one net, without changing
        # device count. Missing and extra device controls retain all top wires.
        physical_nets = {'open': 13, 'short': 11, 'internal_short': 11, 'spare_on_own_wire': 13}
        assert len(list(physical.each_net())) == physical_nets.get(name, 12)
        spare = name in ('spare_on_own_wire', 'spare_on_private_net')
        assert len(list(schematic.each_net())) == (13 if spare else 12)
        assert len(list(physical.each_device())) == 7
        assert len(list(schematic.each_device())) == {'missing_device': 8, 'extra_device': 6}.get(name, 7)
        if spare:
            assert schematic.net_by_name('spare').terminal_count() == 0
            # The private mid net connects the drain of M1 to the gate of M2.
            terminals = 0 if name == 'spare_on_own_wire' else 2
            assert physical.net_by_name('spare').terminal_count() == terminals
        if expected == 0 or spare:
            pins = {'data[2]', 'common', 'LOUT', 'ROUT', 'AN', 'CA', 'RA', 'RB', 'PA', 'PB'}
            if spare:
                pins.add('spare')
            for circuit in (schematic, physical):
                assert sorted(pin.name() for pin in circuit.each_pin()) == sorted(pins)
        counts['mixed_matches' if expected == 0 else 'mixed_mismatches'] += 1

    # A wire to an unused block pin has no device terminals, but still needs
    # its own physical net. Both layouts carry exactly the same top labels.
    spare_reference = REFERENCE.replace('.subckt TOP', '.subckt STUB p\n.ends\n.subckt TOP').replace(
        'Xpad AN CA IO', 'Xs spare STUB\nXpad AN CA IO')
    for name, expected in [('spare_on_own_wire', 0), ('spare_on_private_net', 1)]:
        layout = out/(name+'.gds')
        write_layout(layout, name)
        compare(name, layout, spare_reference, expected)
    for name in ('hierarchy', 'flat', 'child_label', 'open', 'short', 'internal_short',
                 'missing_top_label', 'duplicate_label'):
        layout = out/(name+'.gds')
        write_layout(layout, name)
        compare(name, layout, REFERENCE, 0 if name in ('hierarchy', 'flat', 'child_label') else 1)
    diode = 'XD an ca dio_np W=1000 L=2000'
    changes = [
        ('missing_device', diode, diode+'\nXD2 an ca dio_np W=1000 L=2000'),
        ('extra_device', diode, ''),
        ('block_pins', 'Xright data[2] common', 'Xright common data[2]'),
        ('diode_pins', 'Xpad AN CA IO', 'Xpad CA AN IO'),
        ('mos_width', 'W=1000n', 'W=1002.5n'),
        ('mos_length', 'L=100n', 'L=102.5n'),
        ('mos_fingers', 'W=1000n L=100n NF=1', 'W=2000n L=100n NF=2'),
        ('diode_area', diode, diode.replace('L=2000', 'L=2002.5')),
    ]
    for name, original, changed in changes:
        assert original in REFERENCE
        compare(name, out/'hierarchy.gds', REFERENCE.replace(original, changed, 1), 1)
    # Same device and parameter inventory, different assignment within each block.
    exchanged = REFERENCE.replace('1000n', 'TEMP').replace('1500n', '1000n').replace('TEMP', '1500n')
    compare('exchanged_widths', out/'hierarchy.gds', exchanged, 1)
    return counts
