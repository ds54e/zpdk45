# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Standalone physical checks for individual SRAM masters and their hierarchy."""
from collections import Counter
from functools import cache
from hashlib import sha256

from checks.common import BUILD
from checks.sram.array.check import physical_array
from checks.sram.core.reference import REFERENCE, reference_cdl, swap_upper_decode
from generators.klayout.manifest import executable
from generators.klayout.netlist_ref import flatten, subcircuits
from generators.sram.contract import resolve_member
from generators.sram.core.layout import Core, OUTLINE_LAYER
from generators.sram.core.schematic import write_cdl
from tools import zpdk45_lvs as lvs


def decoder_truth(text, master):
    """Evaluate the CDL gates driving each WL over both ACCESS levels."""
    defs, _ = subcircuits(text)
    drivers = {}
    for instance, *nodes, cell in defs[master.lower()][2]:
        if cell in ('INV_X1', 'INV_X2', 'INV_X4', 'AND2_X1', 'AND3_X1', 'NAND2_X2'):
            *inputs, output, _, _ = nodes
            assert output not in drivers, f'Multiple drivers on {output}'
            drivers[output] = (cell, inputs)
    rows = sorted(net for net in drivers if net.startswith('WL'))
    width = (len(rows) - 1).bit_length()

    def selected(access, address):
        values = {'ACCESS': access, **{f'A{b}_Q': bool(address & 1 << b) for b in range(width)}}

        @cache
        def value(net):
            if net in values:
                return values[net]
            cell, inputs = drivers[net]
            levels = tuple(map(value, inputs))
            if cell.startswith('INV'):
                return not levels[0]
            return not all(levels) if cell == 'NAND2_X2' else all(levels)

        return [row for row in rows if value(row)]

    return [[selected(access, address) for address in range(len(rows))] for access in (False, True)]


def verify_decoder(text, contract):
    table = decoder_truth(text, contract.data['master'])
    words = contract.data['words']
    assert table == [[[] for _ in range(words)], [[f'WL{r}'] for r in range(words)]], (
        f'Access/address wordline truth table differs: {table}')
    return table


def connectivity(database, words, bits):
    """Probe the flattened devices behind each named wordline and sense pair."""
    circuit = database.netlist().top_circuit()
    devices = []
    for device in circuit.each_device():
        cls = device.device_class()
        nets = {t.name: device.net_for_terminal(t.id()).name for t in cls.terminal_definitions()}
        devices.append((cls.name, nets['G'], {nets['S'], nets['D']}))
    accesses = Counter((gate, line) for model, gate, diffusion in devices if model == 'nfet_core'
                       and gate.startswith('WL') for line in diffusion if line.startswith('BL'))
    lines = [line for b in range(bits) for line in (f'BL{b}', f'BLB{b}')]
    expected = {f'WL{r}': lines for r in range(words)}
    assert accesses == Counter((wl, line) for wl, columns in expected.items() for line in columns), (
        f'Extracted access devices differ: {accesses}')
    sense_pairs = {}
    for b in range(bits):
        inputs = (f'BL{b}', f'BLB{b}')
        outputs = (f'SO{b}', f'SOB{b}')
        left, right = ([diffusion for model, gate, diffusion in devices
                        if model == 'nfet_core' and gate == net] for net in inputs)
        assert len(left) == len(right) == 1, f'Column {b} sense inputs differ'
        tail, = left[0] & right[0]
        assert left[0] != right[0] and ('nfet_core', 'SENSE', {tail, 'VSS'}) in devices, (
            f'Column {b} sense pair lacks its enabled tail')
        for net in outputs:
            assert sum(gate == net for _, gate, _ in devices) == 4, f'{net} sense/hold fanout differs'
        sense_pairs[str(b)] = dict(inputs=inputs, enable='SENSE', outputs=outputs,
                                   hold=f'DOUT[{b}]')
    # The native report combines equal MOS in parallel and keeps their count in M.
    drawn_mos = sum(int(device.parameter('M')) for device in circuit.each_device())
    return drawn_mos, expected, sense_pairs


def member_work(master):
    return 'sram/core-physical/' + master.removeprefix('ZPDK45_SRAM_').lower()


def check_member(work, master):
    import klayout.db as db

    from checks.sram.core.check import physical

    contract = resolve_member(master)
    words, bits = contract.data['words'], contract.data['bits_per_word']
    core = Core(contract)
    intent = reference_cdl(master)
    reference = REFERENCE
    if words == 8:
        reference = work/'reference.cdl'
        reference.write_text(intent)
    database, density, controls = physical(core, work, reference, faults_from_disk=True)
    storage_mos, swapped_lvs = physical_array(core.array, work, reference)
    controls['swapped_wordline_labels'] = swapped_lvs
    cdl = (work/'core.cdl').read_text()
    table = verify_decoder(cdl, contract)
    assert table == verify_decoder(intent, contract)
    if words == 8:
        wrong = swap_upper_decode(intent)
        faulty_reference = work/'swapped_upper_address.cdl'
        faulty_reference.write_text(wrong)
        wrong_table = decoder_truth(wrong, master)
        assert wrong_table[0] == table[0] and wrong_table[1] == table[1][4:] + table[1][:4], (
            'Upper address swap did not exchange the lower and upper wordline groups')
        verdict = lvs.run_mixed(work/'core.gds', faulty_reference, work/'swapped_upper_address.lvsdb',
                                executable('klayout'), master)
        assert verdict == 1, 'Upper address swap escaped physical LVS'
        controls['swapped_upper_address'] = dict(lvs_exit=verdict, enabled_wordlines=wrong_table[1])

    mos, wordlines, sense_pairs = connectivity(database, words, bits)
    flat, _ = flatten(intent, master)
    assert mos == len(flat.splitlines()) - 2, 'Extracted MOS count differs from independent intent'
    layout = db.Layout()
    layout.read(str(work/'core.gds'))
    top = layout.top_cell()
    assert top.name == master
    array, = (inst.cell for inst in top.each_inst() if inst.cell.name == core.array.master)
    sites = list(array.each_inst())
    assert len(sites)*6 == storage_mos and all(inst.cell.name == 'SITE' for inst in sites), (
        'Persisted core array has a different site inventory')
    outline, = top.shapes(layout.layer(*OUTLINE_LAYER)).each()
    bounds = outline.box
    corners = [round(coord*layout.dbu, 9) for coord in
               (bounds.left, bounds.bottom, bounds.right, bounds.top)]
    repeat = Core(contract)
    repeat.write_gds(work/'core-repeat.gds')
    repeat.array.write_gds(work/'array-repeat.gds')
    write_cdl(work/'core-repeat.cdl', contract)
    digests = {}
    for stem, suffix in (('core', 'gds'), ('array', 'gds'), ('core', 'cdl')):
        filename = f'{stem}.{suffix}'
        data = (work/filename).read_bytes()
        assert (work/f'{stem}-repeat.{suffix}').read_bytes() == data, f'{filename} changed on regeneration'
        digests[filename] = sha256(data).hexdigest()

    return dict(counts=dict(sites=len(sites), storage_mos=storage_mos, total_mos=mos,
                            drc_violations=0, density_warnings=sum(density.values())),
                measurements=dict(master=master, array_master=array.name,
                                  outline_um=corners, area_um2=round(bounds.area()*layout.dbu**2, 9),
                                  ordered_ports=contract.terminals, decoder_truth=table,
                                  wordline_access=wordlines, sense_pairs=sense_pairs,
                                  density=density, controls=controls, sha256=digests),
                tool_versions=dict(klayout=db.__version__))


def layout_cells(layout):
    """Identify persisted shapes and placements independently of cell indices."""
    definitions = {}
    for cell in layout.each_cell():
        shapes = {}
        for index in layout.layer_indexes():
            layer = layout.get_info(index)
            items = sorted(shape.to_s() for shape in cell.shapes(index).each())
            if items:
                shapes[layer.layer, layer.datatype] = items
        instances = sorted((inst.cell.name, inst.cplx_trans.to_s(),
                            inst.a.to_s(), inst.b.to_s(), inst.na, inst.nb)
                           for inst in cell.each_inst())
        definitions[cell.name] = (shapes, instances)
    return definitions


def join_layouts(paths):
    import klayout.db as db

    combined = db.Layout()
    definitions = {}
    options = db.LoadLayoutOptions()
    options.cell_conflict_resolution = db.LoadLayoutOptions.SkipNewCell
    for path in paths:
        member = db.Layout()
        member.read(str(path))
        if definitions and member.dbu != combined.dbu:
            raise ValueError('GDS database units differ')
        for name, definition in layout_cells(member).items():
            if definitions.setdefault(name, definition) != definition:
                raise ValueError(f'Conflicting GDS cell {name}')
        combined.read(str(path), options)
    assert layout_cells(combined) == definitions, 'GDS load changed a cell definition'
    return combined


def join_cdls(paths):
    definitions = {}
    for path in paths:
        cells, ignored = subcircuits(path.read_text())
        assert not ignored, 'Unexpected external card in family CDL'
        for key, definition in cells.items():
            if definitions.setdefault(key, definition) != definition:
                raise ValueError(f'Conflicting CDL cell {definition[0]}')
    lines = []
    for name, pins, body in definitions.values():
        lines.extend([f'.subckt {name} ' + ' '.join(pins),
                      *(' '.join(card) for card in body), f'.ends {name}'])
    return '\n'.join([*lines, ''])


def check_family(work):
    import klayout.db as db

    masters = ('ZPDK45_SRAM_8X2', 'ZPDK45_SRAM_8X4')
    members = [BUILD/member_work(master) for master in masters]
    layouts = [path/'core.gds' for path in members]
    cdls = [path/'core.cdl' for path in members]
    combined = join_layouts([*layouts, *(path/'array.gds' for path in members)])
    assert sorted(cell.name for cell in combined.top_cells()) == list(masters), 'Wrong family top cells'
    options = db.SaveLayoutOptions()
    options.gds2_write_timestamps = False
    gds = work/'family.gds'
    combined.write(str(gds), options)
    reread = db.Layout()
    reread.read(str(gds))
    assert layout_cells(reread) == layout_cells(combined), 'Persisted family GDS differs'
    cdl = work/'family.cdl'
    cdl.write_text(join_cdls(cdls))
    for master, source in zip(masters, cdls, strict=True):
        assert flatten(cdl.read_text(), master) == flatten(source.read_text(), master), (
            f'Combined CDL changed {master}')

    # Deliberately reuse the smaller array's name for the larger definition
    # in both formats. Validate before the reader can discard the collision.
    smaller, larger = 'SRAM_ARRAY_8X2', 'SRAM_ARRAY_8X4'
    alias_gds = work/'aliased_array.gds'
    alias = db.Layout()
    alias.read(str(layouts[1]))
    alias.cell(larger).name = smaller
    alias.write(str(alias_gds), options)
    alias_cdl = work/'aliased_array.cdl'
    alias_cdl.write_text(cdls[1].read_text().replace(larger, smaller))
    for join, first, second, format_name in ((join_layouts, layouts[0], alias_gds, 'GDS'),
                                              (join_cdls, cdls[0], alias_cdl, 'CDL')):
        try:
            join([first, second])
        except ValueError as exc:
            assert str(exc) == f'Conflicting {format_name} cell {smaller}', str(exc)
        else:
            raise AssertionError(f'{format_name} array alias escaped the family check')
    return dict(counts=dict(masters=len(masters), negative_controls=2),
                measurements=dict(masters=masters, array_masters=[smaller, larger],
                                  controls={'GDS': smaller, 'CDL': smaller}),
                tool_versions=dict(klayout=db.__version__))
