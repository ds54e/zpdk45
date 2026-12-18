#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Compile tiled synchronous SRAM views and capture physical verification evidence."""
from pathlib import Path
import sys

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from env.python_requirement import require_python
require_python()

import argparse
from collections import defaultdict
from contextlib import contextmanager, ExitStack
from dataclasses import replace
import grp
from itertools import islice
import os
import re
import struct
from tempfile import TemporaryDirectory
from threading import RLock
from types import MappingProxyType, SimpleNamespace
from unittest.mock import patch
from xml.etree.ElementTree import ParseError

from checks.common import single_thread_env
from examples.sram.tile.layout import Drawing, Site
from generators.digital.stdcells import generate as stdcells, rail
from generators.digital.stdcells.generate import cdl
from generators.klayout import generate as drc_deck
from generators.klayout import lvs as lvs_deck
from generators.klayout.manifest import check_version, executable, validate_manifest
from generators.klayout.netlist_ref import flatten, subcircuits
from generators.pcells.tapvia import Inputs
from generators.sram import contract as schema, lef, verilog
from generators.sram.core import layout, schematic
from generators.sram.core.array import Array, Placement
from generators.sram.core.layout import Core, OUTLINE_LAYER, signal_pins, standard
from generators.sram.core.schematic import READ_BUFFER, READ_DELAY_STAGES, render, storage_and_column
from generators.sram.family import Member
from tools import zpdk45_drc as drc, zpdk45_lvs as lvs
from tools.shard_plan import parse_json
from tools.release_closure import safe_path
from tools.sram_tile_invariance import (
    ARTIFACT_LIMIT, FROZEN_FIELDS, FROZEN_MEMBERS, RAIL_PROTRUSION, RECEIPT_LIMIT, Regression, canonical,
    clean_standard_cache, digest, drc_tech, fields, integer, make_private_directory, pinned_directory, rail_drc,
    read_file, receipt_directory, require_refusal, stage_output, sync_directory, write_private_file, write_receipt)

SHIPPED = ((4, 2), (8, 2), (8, 4))
EXTENDED = ((16, 4), (16, 8), (32, 4), (32, 8))
SHAPES = SHIPPED + EXTENDED
REFERENCE_TILE = 'ZPDK45_SRAM_8X4'
VIEWS = ('core.gds', 'core.cdl', 'macro.lef', 'macro.v', 'macro_bb.v', 'contract.json', 'contract.sha256')
SCHEMA = 1
PROCESS_SETTINGS = RLock()
CONTROL_NAMES = (
    'swapped_address_bit', 'injected_drc_fault', 'tampered_bitcell_tile',
    'unsupported_shape_refusal', 'hardening_probes',
)

def macro_contract(words, bits):
    if type(words) is not int or type(bits) is not int or (words, bits) not in SHAPES:
        raise ValueError(f'Unsupported SRAM shape {words!r}x{bits!r}')
    master = f'ZPDK45_SRAM_{words}X{bits}'
    if (words, bits) in SHIPPED: return schema.resolve_member(master)
    template = schema.resolve_member(REFERENCE_TILE)
    output = next(p for p in template.data['ports_in_order'] if p['role'] == 'read_data')
    member = Member(master, words, bits, f'libs.ref/zpdk45_sram_{words}x{bits}/', output['max_capacitance_ff'])
    data = schema._resolved_data(parse_json(template.raw), member)
    data['version'] = 3
    ports, port_bits, terminals = schema._ports(data)
    controls = (ports['select']['name'], ports['write_enable']['name'])
    modes = schema._modes(data, ports, controls)
    schema._timing(data, ports, port_bits, controls, modes)
    raw = schema._encode_resolved(data)
    return schema.MacroContract(schema._freeze(data), MappingProxyType(port_bits), terminals, digest(raw), raw)

def tile_digest(rectangles):
    return digest(canonical(sorted((r.layer, r.datatype, r.x1, r.y1, r.x2, r.y2) for r in rectangles)))

def check_tile(site):
    reference = Array(schema.resolve_member(REFERENCE_TILE)).site
    actual = tile_digest(site.rectangles)
    if actual != tile_digest(reference.rectangles):
        raise Regression('Bitcell tile rectangle digest differs from the shipped site')
    return actual

class TiledArray(Array):
    """Reuse the shipped tile and extend its wordline, bitline and supply terminations."""
    def __init__(self, contract):
        self.contract = contract
        self.master = schema.array_master(contract)
        rows, columns = contract.data['words'], contract.data['bits_per_word']
        self.tech = Inputs()
        self.site = site = Site(self.tech)
        self.tile_sha256 = check_tile(site)
        self.edges = Drawing(self.tech)
        self.pins = {}
        self.probes = {}
        self.placements = tuple(Placement(r, c, site.width, site.height)
                                for r in range(rows) for c in range(columns))
        width, height = columns * site.width, rows * site.height
        t = site.track

        for p in self.placements:
            for name, xy in zip(('Q', 'QB'), site.nodes, strict=True):
                self.probes[f'{name}{p.row}_{p.column}'] = ('metal1', *p.point(*xy))
            if p.column == 0:
                _, y = p.point(0, site.wordline)
                for edge, x in ((0, -t), (width, width + t)):
                    self.edges.wire('poly', (edge, y), (x, y))
                    self.edges.cut('poly', 'contact', 'metal1', (x, y))
                self.pins[f'WL{p.row}'] = ('metal1', -t, y)
            if p.row == 0:
                for net, bx in zip(('BL', 'BLB'), site.bitlines, strict=True):
                    x, _ = p.point(bx, 0)
                    for edge, y in ((0, -t), (height, height + t)):
                        self.edges.wire('metal2', (x, edge), (x, y))
                    self.pins[f'{net}{p.column}'] = ('metal2', x, -t)

        left = self.placements[::columns]
        for track, net in enumerate(('VSS', 'VDD'), start=1):
            ys = sorted({p.point(0, site.rails[net])[1] for p in left})
            for edge, sign in ((0, -1), (width, 1)):
                x = edge + sign * track * t
                self.edges.wire('metal2', (x, ys[0]), (x, ys[-1]))
                for y in ys:
                    self.edges.wire('metal3', (edge, y), (edge + sign * (5*t//2), y))
                    self.edges.vias((x, y), bottom=2)
            self.pins[net] = ('metal2', -track*t, ys[0])

def address_pin(address, bit):
    return f'A{bit}_Q' if address & (1 << bit) else f'A{bit}_B'

def render_tiled_cdl(contract):
    words, bits = contract.data['words'], contract.data['bits_per_word']
    rows, columns = range(words), range(bits)
    master = contract.data['master']
    top = [f'.subckt {master} ' + ' '.join(contract.terminals)]
    cells = set()

    def gate(name, cell, *nets):
        cells.add(cell)
        top.append(' '.join(['X' + name, *nets, 'VDD', 'VSS', cell]))

    def sample(name, pin, cell='DFF_X1'):
        gate(f'sample_{name}', cell, pin, 'CLK', f'{name}_Q')

    sample('CS', 'CS', 'DFF_X2')
    sample('WE', 'WE')
    gate('invert_WE', 'INV_X1', 'WE_Q', 'WE_B')
    for bus, stem, flop, inverter in (('A', 'A', 'DFF_X2', 'INV_X2'), ('DIN', 'D', 'DFF_X1', 'INV_X1')):
        for b, pin in enumerate(reversed(contract.port_bits[bus])):
            name = f'{stem}{b}'
            sample(name, pin, flop)
            gate(f'invert_{name}', inverter, f'{name}_Q', f'{name}_B')

    def delay(start, gate_prefix, net_prefix, stages):
        previous = start
        for i in range(1, stages + 1):
            output = f'{net_prefix}{i}'
            gate(f'{gate_prefix}{i}', 'CLKBUF_X1', previous, output)
            previous = output
        return previous

    # Let the sampled address settle before opening the decoder. Keep the
    # precharge release immediate, but defer its return past the deeper
    # decoder's falling edge. The taller bitlines also need more develop time.
    decode_levels = (words - 1).bit_length() - 3
    precharge = delay('CLK', 'phase', 'CK', 8 + 2*decode_levels)
    gate('release_precharge', 'OR2_X1', 'CLK', precharge, 'PRE_B')
    gate('write', 'AND3_X1', 'CS_Q', 'WE_Q', 'CK2', 'DRIVE')
    gate('select_gate', 'NAND3_X1', 'CLK', 'CK4', 'CS_Q', 'ACCESS_B')
    gate('select', 'INV_X4', 'ACCESS_B', 'ACCESS')
    gate('read_window', 'AND2_X1', 'ACCESS', 'WE_B', 'READ_WINDOW')
    sense_stages = READ_DELAY_STAGES + 3*decode_levels
    # The wider array adds wordline and bitline routing load.
    if bits == 8: sense_stages += decode_levels + 1
    read = delay('READ_WINDOW', 'sense_delay', 'READ_DELAY', sense_stages)
    gate('sense_gate', 'NAND2_X4', 'READ_WINDOW', read, 'SENSE_B')
    sense_nets = ('SENSE_L', 'SENSE_R') if bits == 8 else ('SENSE',)
    for sense in sense_nets:
        gate(f'evaluate_{sense}', 'INV_X8', 'SENSE_B', sense)

    def enable(net, cell, *inputs):
        gate(f'qualify_{net}', cell, *inputs, f'{net}_B')
        gate(f'enable_{net}', 'INV_X4', f'{net}_B', net)

    # Each local driver feeds just two banks (four decoder inputs per polarity).
    # Buffer both polarities of A0/A1 so neither extends the sampler's fanout.
    for pair in range(words // 8):
        for bit in (0, 1):
            for polarity in ('Q', 'B'):
                net = f'A{bit}_{polarity}'
                gate(f'buffer_{net}_{pair}', 'BUF_X2', net, f'{net}_{pair}')

    if words == 32:
        for quadrant in range(4):
            addr = quadrant << 3
            enable(f'QUAD_{quadrant}', 'NAND3_X1', 'ACCESS', address_pin(addr, 4), address_pin(addr, 3))
    for bank in range(words // 4):
        addr = bank << 2
        if words == 32: enable(f'ACCESS_B{bank}', 'NAND2_X2', f'QUAD_{bank >> 1}', address_pin(addr, 2))
        else:
            enable(f'ACCESS_B{bank}', 'NAND3_X1', 'ACCESS', address_pin(addr, 3), address_pin(addr, 2))
    wl = [f'WL{r}' for r in rows]
    for r in rows:
        a1, a0 = (f'{address_pin(r, bit)}_{r // 8}' for bit in (1, 0))
        gate(f'decode{r}', 'AND3_X1', f'ACCESS_B{r >> 2}', a1, a0, wl[r])

    array_master = schema.array_master(contract)
    array_nets = [*wl, *(f'{net}{b}' for b in columns for net in ('BL', 'BLB')), 'VDD', 'VSS']
    array = [' '.join(['.subckt', array_master, *array_nets])]
    for r in rows:
        for b in columns:
            array.append(f'Xsite{r}_{b} BL{b} BLB{b} WL{r} VDD VSS Q{r}_{b} QB{r}_{b} SRAM_BIT')
    array.append(f'.ends {array_master}')
    top.append(' '.join(['Xarray', *array_nets, array_master]))

    for b, output in enumerate(reversed(contract.port_bits['DOUT'])):
        gate(f'write_zero{b}', 'AND2_X1', 'DRIVE', f'D{b}_B', f'ZERO{b}')
        gate(f'write_one{b}', 'AND2_X1', 'DRIVE', f'D{b}_Q', f'ONE{b}')
        sense = sense_nets[b // 4]
        top.append(f'Xcolumn{b} BL{b} BLB{b} PRE_B ZERO{b} ONE{b} {sense} SO{b} SOB{b} VDD VSS SRAM_COLUMN')
        gate(f'set{b}', 'NAND2_X1', f'SOB{b}', f'DOUT_B{b}', f'HELD{b}')
        gate(f'reset{b}', 'NAND2_X1', f'SO{b}', f'HELD{b}', f'DOUT_B{b}')
        gate(f'output{b}', READ_BUFFER, f'HELD{b}', output)
    top.append('.ends ' + master)
    library = [cdl(standard(name)).rstrip() for name in sorted(cells)]
    return '\n'.join([f'* SRAM contract SHA-256: {contract.sha256}', *library,
                      *storage_and_column(), *array, *top, ''])

class TiledCore(Core):
    """Place tiled periphery and use the shipped M1–M4 escape and trunk router."""
    def __init__(self, contract, text=None):
        self.contract = contract
        self.array = TiledArray(contract)
        Drawing.__init__(self, self.array.tech)
        self.t = self.array.site.track
        self.legacy = False
        cut = int(self.tech.value('cut_size', 'via3'))
        pad = self.tech.landing('metal4', [('via3', (0, 0, cut, cut))])
        width = max(self.tech.value('width', 'metal4'), pad[2] - pad[0])
        self.pitch = self.track_span(width + self.tech.value('space', 'metal4'))
        self.labels = {}
        self.channel = defaultdict(list)
        self.rows = []
        self.fixed = defaultdict(list)
        self.wl_landings = {}
        self.contacts = {}
        self.logic = {}
        self.instances = []
        self.y = 0

        defs, _ = subcircuits(render_tiled_cdl(contract) if text is None else text)
        calls = defs[contract.data['master'].lower()][2]
        _, pins, devices = defs['sram_column']
        columns = [c for c in calls if c[-1] == 'SRAM_COLUMN']
        banks = defaultdict(list)
        for card in devices:
            sensing = card[0].startswith(('Mtail', 'Minput', 'Mlatch', 'Mreset'))
            banks[sensing, card[5]].append(card)
        words, bits = contract.data['words'], contract.data['bits_per_word']
        decoder = standard('AND3_X1')
        tapcell = standard('TAPCELL_X1')
        # Reserve vertical distance within the row as well as the tap width.
        self.tap_span = self.tech.rule('PRJ.WELL.TAP.1') - tapcell.height - tapcell.width

        shapes = [r for d in devices for r in self.device_geometry(d).rectangles]
        clearance = max(self.tech.value('space', 'metal1'), self.tech.value('space', 'active'))
        self.mos_pitch = self.track_span(max(r.x2 for r in shapes) - min(r.x1 for r in shapes) + clearance)
        bank_span = (max(map(len, banks.values())) + 1)*self.mos_pitch + 2*self.t
        hold_span = (2*standard('NAND2_X1').width + standard(READ_BUFFER).width +
                     tapcell.width + self.tech.rule('WELL.3'))
        self.column_pitch = self.track_span(max(
            self.array.site.width, bank_span, standard('AND2_X1').width + tapcell.width, hold_span))
        decoder_x = (len(signal_pins(decoder.name)) - 1)*self.pitch
        array_x = self.track_span(decoder_x + decoder.width + tapcell.width + 6*self.t)

        gates = {call[0][1:]: call for call in calls if not call[-1].startswith('SRAM_')}

        def place(names, x=0, **options):
            row = [gates.pop(name) for name in names]
            if row: self.place_logic(row, defs, x, **options)

        place(('sample_CS', 'sample_WE', 'invert_WE'))
        for bus, width in (('A', len(contract.port_bits['A'])), ('D', bits)):
            place(f'{op}_{bus}{b}' for b in range(width) for op in ('sample', 'invert'))
        for op in ('write_zero', 'write_one'):
            place((f'{op}{b}' for b in range(bits)), array_x, group_size=1, group_pitch=self.column_pitch)

        self.y += self.pitch
        for sensing in (False, True):
            if sensing:
                clock_taps = {net for call in gates.values() for net in call[1:-3]}
                for prefix in ('phase', 'sense_delay'):
                    place((name for name in tuple(gates) if name.startswith(prefix)), clock_taps=clock_taps)
                place(('write', 'select_gate', 'select', 'read_window', 'release_precharge', 'sense_gate',
                       *(name for name in tuple(gates) if name.startswith('evaluate_'))), decoder_x)
                # The MOS well extends one track below its placement origin.
                self.y += self.track_span(max(0, self.tech.rule('WELL.2') - self.t))
            for polarity in ('nfet_core', 'pfet_core'):
                for b, call in enumerate(columns):
                    self.mos_bank(call[0], dict(zip(pins, call[1:-1], strict=True)), banks[sensing, polarity],
                                  array_x + b*self.column_pitch)
                self.finish_row(self.y + 4*self.t)

        place((f'{op}{b}' for b in range(bits) for op in ('set', 'reset', 'output')), array_x,
              group_size=3, group_pitch=self.column_pitch)
        place((name for name in tuple(gates) if name.startswith('buffer_A')), decoder_x)
        for prefix in ('QUAD_', 'ACCESS_B'):
            place((name for name in tuple(gates)
                   if name.startswith((f'qualify_{prefix}', f'enable_{prefix}'))), decoder_x)

        self.array_origin = (array_x, self.y + (2*bits+3)*self.pitch)
        self.array_routes()
        for row in range(words):
            _, _, wy = self.array.pins[f'WL{row}']
            self.y = self.array_origin[1] + wy - signal_pins(decoder.name)['Y'][1]
            place((f'decode{row}',), decoder_x)
        if gates: raise ValueError('Unplaced standard cells: ' + ', '.join(gates))
        self.finish_trunks()

    def place_logic(self, calls, definitions, x, *, group_size=None, group_pitch=None, clock_taps=()):
        """Bound each contiguous well by the tap rule and the actual cell widths."""
        if group_size is not None:
            for start in range(0, len(calls), group_size):
                span = sum(standard(call[-1]).width for call in calls[start:start+group_size])
                if span > self.tap_span: raise ValueError('Column logic exceeds the well-tap reach')
            self.logic_row(calls, definitions, x, tap_interval=group_size, group_pitch=group_pitch)
            return
        start = span = 0
        for i, call in enumerate(calls):
            width = standard(call[-1]).width
            if width > self.tap_span: raise ValueError(f'{call[-1]} exceeds the well-tap reach')
            if span + width > self.tap_span:
                group = calls[start:i]
                self.logic_row(group, definitions, x, tap_interval=len(group), clock_taps=clock_taps)
                start, span = i, 0
            span += width
        group = calls[start:]
        self.logic_row(group, definitions, x, tap_interval=len(group), clock_taps=clock_taps)


def view_tokens(source, *, verilog=False):
    """Scan generated view tokens, keeping quoted text opaque to the audit."""
    atom = re.compile(r'[\w$]+|[^\s]' if verilog else r'[^\s;#"]+|;')
    offset = 0
    while offset < len(source):
        char = source[offset]
        if char.isspace():
            offset += 1
        elif source.startswith('//' if verilog else '#', offset):
            end = source.find('\n', offset)
            offset = len(source) if end < 0 else end + 1
        elif verilog and source.startswith('/*', offset):
            end = source.find('*/', offset + 2)
            if end < 0:
                raise Regression('Expected one complete Verilog module: unterminated block comment')
            offset = end + 2
        elif char == '"':
            start = offset
            offset += 1
            while offset < len(source) and source[offset] != '"':
                offset += 2 if source[offset] == '\\' else 1
            if offset >= len(source):
                raise Regression('Unterminated quoted string in generated view')
            offset += 1
            yield source[start:offset]
        elif verilog and char == '\\':
            start = offset
            while offset < len(source) and not source[offset].isspace():
                offset += 1
            yield source[start:offset]
        else:
            token = atom.match(source, offset)
            yield token[0]
            offset = token.end()


def lef_interface_matches(abstract, master, ports):
    """Check the ordered structure of a generated single-macro LEF."""
    keywords = {'UNITS', 'MACRO', 'PIN', 'DIRECTION', 'PORT', 'OBS', 'END'}
    statements = {'VERSION', 'BUSBITCHARS', 'DIVIDERCHAR', 'DATABASE', 'CLASS', 'ORIGIN', 'SIZE',
                  'USE', 'LAYER', 'RECT', 'ANTENNAGATEAREA', 'ANTENNADIFFAREA'}
    clause_operands = {'MACRO': 1, 'PIN': 1, 'DIRECTION': 2, 'END': 1}
    tokens = list(view_tokens(abstract))
    remaining = iter(tokens)
    structure = []
    in_statement = False
    for token in remaining:
        if in_statement:
            if token.upper() in keywords:
                return False
            in_statement = token != ';'
        elif token in statements:
            in_statement = True
        else:
            bare_end = token == 'END' and structure and structure[-1] in ('PORT', 'OBS')
            structure.append(token)
            if not bare_end and token in clause_operands:
                structure.extend(islice(remaining, clause_operands[token]))
    pins = ''.join(rf'PIN {re.escape(pin)} DIRECTION {direction} ; (?:PORT END )*END {re.escape(pin)} '
                   for pin, direction in ports)
    pattern = (rf'(?:UNITS END UNITS )?MACRO {re.escape(master)} {pins}'
               rf'(?:OBS END )?END {re.escape(master)} END LIBRARY')
    return tokens[-2:] == ['END', 'LIBRARY'] and re.fullmatch(pattern, ' '.join(structure)) is not None


def audit_terminals(contract, text, abstract, *models):
    """Compare terminal names and directions across the generated views."""
    master = contract.data['master']
    _, cdl_ports, _ = subcircuits(text)[0][master.lower()]
    expected = [(pin, port['direction'].upper()) for port in contract.data['ports_in_order']
                for pin in contract.port_bits[port['name']]]
    if tuple(cdl_ports) != contract.terminals or not lef_interface_matches(abstract, master, expected):
        raise Regression(f'{master}: CDL or LEF interface differs from the contract')
    for model in models:
        tokens = list(view_tokens(model, verilog=True))
        module = re.fullmatch(r'(?:\( \* blackbox \* \) )?module (\w+) \( ([^()]*) \) ;(?: .*)? endmodule',
                              ' '.join(tokens), re.S)
        if (module is None or module[1] != master or tokens[-1] != 'endmodule' or '`' in tokens
                or [token for token in tokens if token in ('module', 'endmodule')] != ['module', 'endmodule']):
            raise Regression(f'{master}: expected one complete Verilog module')
        actual = []
        for declaration in module[2].split(' , '):
            port = re.fullmatch(r'(input|output|inout)(?: reg)?(?: \[ (\d+) : (\d+) \])? (\w+)', declaration)
            if port is None:
                raise Regression(f'{master}: invalid Verilog port declaration')
            direction, left, right, name = port.groups()
            if left is not None and int(left) < int(right):
                raise Regression(f'{master}: ascending Verilog port range')
            pins = (name,) if left is None else tuple(
                f'{name}[{i}]' for i in range(int(left), int(right)-1, -1))
            actual.extend((pin, direction.upper()) for pin in pins)
        if actual != expected: raise Regression(f'{master}: Verilog interface differs from the contract')

def measure_layout(gds, core):
    import klayout.db as db

    layout = db.Layout()
    layout.read(str(gds))
    top = layout.top_cell()
    if top.name != core.contract.data['master']: raise Regression('GDS master differs from contract')
    outline, = top.shapes(layout.find_layer(*OUTLINE_LAYER)).each()
    bounds = outline.box
    instances = list(top.each_inst())
    array, = (inst for inst in instances if inst.cell.name == core.array.master)
    if array.trans != db.Trans(*core.array_origin): raise Regression('GDS array origin differs from placement')
    # GDS reading may order instances differently. Compare the full set of
    # translations and reflections with multiplicity.
    expected = []
    for p in core.array.placements:
        mx, my = p.column % 2, p.row % 2
        expected.append(str(db.Trans(2*mx, mx != my, *p.point(0, 0))))
    sites = list(array.cell.each_inst())
    if (any(inst.cell.name != 'SITE' or inst.is_regular_array() for inst in sites)
            or sorted(str(inst.trans) for inst in sites) != sorted(expected)):
        raise Regression('GDS storage instances differ from mirrored site placements')
    site = layout.cell('SITE')
    rectangles = []
    for index in layout.layer_indexes():
        layer = layout.get_info(index)
        for shape in site.shapes(index).each():
            if not shape.is_box(): raise Regression('GDS storage tile contains a non-rectangle')
            box = shape.box
            rectangles.append((layer.layer, layer.datatype, box.left, box.bottom, box.right, box.top))
    physical_tile = digest(canonical(sorted(rectangles)))
    if physical_tile != check_tile(core.array.site):
        raise Regression('GDS storage tile differs from the shipped site')
    return dict(outline_dbu=[bounds.left, bounds.bottom, bounds.right, bounds.top],
                area_dbu2=bounds.area(), site_sha256=physical_tile, sites=len(sites),
                layout_instances=len(instances), tap_cells=sum(i.cell.name == 'TAPCELL_X1' for i in instances))

def cdl_counts(text, master):
    flat, ignored = flatten(text, master)
    _, _, calls = subcircuits(text)[0][master.lower()]
    cards = flat.splitlines()[1:-1]
    if ignored or any(not card.startswith('M') for card in cards):
        raise Regression(f'{master}: expected an entirely MOS-based CDL')
    transistors = sum(int(next((v[2:] for v in card.split()[6:] if v.upper().startswith('M=')), '1'))
                      for card in cards)
    return dict(transistors=transistors, cdl_instances=len(calls),
                column_instances=sum(call[-1] == 'SRAM_COLUMN' for call in calls))

def frozen_fingerprints(gds, text, abstract, contract):
    master = contract.data['master']
    values = (digest(gds.read_bytes()), digest(text.encode()), digest(abstract.encode()), contract.sha256)
    if values != FROZEN_MEMBERS[master][:len(FROZEN_FIELDS)] or values[-1] != schema.CATALOG_CONTRACT_SHA256[master]:
        raise Regression(f'{master}: shipped view or contract SHA-256 differs from the catalog')
    return dict(zip(FROZEN_FIELDS, values, strict=True))

def shipped_under_mirrored_default(contract):
    with TemporaryDirectory(prefix='tiled-sram-mirror-') as name, PROCESS_SETTINGS, clean_standard_cache():
        gds = Path(name)/'core.gds'
        build = stdcells.build

        def migrated_build(name, **kwargs):
            # The original build binds its default at definition time.
            kwargs.setdefault('rail_profile', rail.DEFAULT_RAIL_PROFILE)
            return build(name, **kwargs)

        with ExitStack() as stack:
            stack.enter_context(patch.object(rail, 'DEFAULT_RAIL_PROFILE', 'mirrored_70nm'))
            for module in (stdcells, layout, schematic):
                stack.enter_context(patch.object(module, 'build', migrated_build))
            core = Core(contract, selected=(5, 5))
            check_tile(core.array.site)
            core.write_gds(gds)
            text = render(contract)
            abstract = lef.generate(gds, outline_layer=OUTLINE_LAYER, contract=contract,
                                    selected=(5, 5))
        try:
            return frozen_fingerprints(gds, text, abstract, contract)
        except Regression as exc:
            raise Regression(
                f"{contract.data['master']}: shipped views changed under the mirrored rail default") from exc

def emit_member(directory, shape):
    words, bits = shape
    contract = macro_contract(words, bits)
    shipped = shape in SHIPPED
    if shipped:
        core = Core(contract, selected=(5, 5))
        check_tile(core.array.site)
        text = render(contract)
        render_model = verilog.render
    else:
        text = render_tiled_cdl(contract)
        core = TiledCore(contract, text)
        render_model = verilog._render

    gds = directory/'core.gds'
    core.write_gds(gds)
    with gds.open('rb') as stream:
        os.fchmod(stream.fileno(), 0o600)
        os.fsync(stream.fileno())
        gds_sha256 = digest(stream.read())
    abstract = lef.generate(gds, outline_layer=OUTLINE_LAYER, contract=contract, cdl=text,
                            selected=(5, 5) if shipped else None)
    behavior = render_model(contract, blackbox=False)
    blackbox = render_model(contract, blackbox=True)
    audit_terminals(contract, text, abstract, behavior, blackbox)
    catalog = None
    if shipped:
        catalog = frozen_fingerprints(gds, text, abstract, contract)
        if catalog != shipped_under_mirrored_default(contract):
            raise Regression('Shipped views depend on the default rail profile')

    files = {'core.cdl': text.encode(), 'macro.lef': abstract.encode(), 'macro.v': behavior.encode(),
             'macro_bb.v': blackbox.encode(), 'contract.json': contract.raw,
             'contract.sha256': (contract.sha256 + '\n').encode('ascii')}
    for name, raw in files.items():
        write_private_file(directory/name, raw)
    master = contract.data['master']
    record = dict(shape=list(shape), contract_sha256=contract.sha256, artifacts={'core.gds': gds_sha256,
            **{name: digest(raw) for name, raw in files.items()}}, geometry=measure_layout(gds, core),
        counts=cdl_counts(text, master), catalog=catalog, terminals=list(contract.terminals))
    return core, record

def check_areas(members):
    areas = {tuple(record['shape']): record['geometry']['area_dbu2'] for record in members.values()}
    for sequence in (SHIPPED + ((16, 4), (32, 4)), ((16, 4), (16, 8)), ((32, 4), (32, 8))):
        selected = [areas[shape] for shape in sequence if shape in areas]
        if any(a >= b for a, b in zip(selected, selected[1:])):
            raise Regression(f'Macro area does not increase for supported sizes in {sequence}')

def native_rules(doc):
    return {rule['id']: drc_deck.rule_severity(rule) for rule in drc_deck.output_rules(doc)}

@contextmanager
def native_environment():
    extra = {'QT_QPA_PLATFORM': 'offscreen', 'RUBYOPT': '--disable-gems'}
    keys = (*extra, 'OMP_NUM_THREADS', 'OMP_THREAD_LIMIT', 'OPENBLAS_NUM_THREADS', 'MKL_NUM_THREADS')
    with PROCESS_SETTINGS:
        env = single_thread_env(extra=extra)
        with patch.dict(os.environ, {key: env[key] for key in keys}):
            yield

class NativeChecks:
    """Run the pinned, audited decks in an invocation-owned working directory."""
    def __init__(self, work, pdk=None, *, need_drc, need_lvs):
        self.work = work
        self.application = executable('klayout')
        self.pdk = lvs.selected_kit() if pdk is None else pdk
        if self.pdk is not None:
            self.pdk = safe_path(self.pdk)
            if need_lvs:
                installed = lvs_deck.load_tech(self.pdk/'tech')
                expected = lvs_deck.load_tech()
                api = safe_path(self.pdk/'libs.tech/klayout/lvs/zpdk45_lvs.rb')
                if installed != expected or api.read_text() != lvs_deck.render_api(expected):
                    raise ValueError('Installed LVS deck or technology differs from the current kit')
        if need_drc:
            self.doc = drc_tech(drc_deck.load_tech())
            if self.pdk is None:
                generated, _ = drc.deck(work)
                self.deck = generated.read_bytes()
            else:
                self.deck = safe_path(self.pdk/'libs.tech/klayout/drc/zpdk45.drc').read_bytes()
                expected = drc_deck.render(drc_deck.load_tech())['drc/zpdk45.drc'].encode()
                if self.deck != expected:
                    raise ValueError('Installed DRC deck differs from the current technology')
            version = drc.invoke([self.application, '-b', '-v']).stdout.strip()
            pin = validate_manifest()['tools']['klayout']['version']
            check_version(version, f'KLayout {pin}')

    def run_drc(self, gds, core, *, control=False):
        master = core.contract.data['master']
        script, report = self.work/'macro.drc', self.work/'macro.lyrdb'
        script.write_bytes(self.deck + rail_drc(core).encode())
        report.unlink(missing_ok=True)
        drc.invoke([self.application, '-b', '-r', str(script), '-rd', f'input={gds}', '-rd', f'report={report}'])
        counts, warnings = drc.report_counts(report, self.doc)
        drc.report_complete(report, script, self.doc)
        markers = {name: counts[name] for name in native_rules(self.doc)}
        errors = sum(n for name, n in markers.items() if name not in warnings)
        status = int(errors > 0)
        if status != int(control):
            violations = {name: n for name, n in markers.items() if n and name not in warnings}
            raise Regression(f'{master}: unexpected DRC verdict {status}, errors {violations}')
        print(f'{master} DRC: {errors} errors, {sum(counts[name] for name in warnings)} warnings', file=sys.stderr)
        return dict(status=status, report_complete=True, non_density_errors=errors,
                    metal1_protrusions=markers[RAIL_PROTRUSION], markers=markers)

    def run_lvs(self, gds, reference, master, transistors, *, control=False):
        import klayout.db as db
        report = self.work/'macro.lvsdb'
        report.unlink(missing_ok=True)
        status = lvs.run_mixed(gds, reference, report, self.application, master, kit=self.pdk)
        if status != int(control):
            raise Regression(f'{master}: unexpected {lvs.lvs_message("match" if status == 0 else "mismatch")}')
        if control: return dict(status=1, verdict='LVS: mismatch')
        database = db.LayoutVsSchematic()
        database.read(str(report))
        circuit = database.netlist().top_circuit()
        devices = list(circuit.each_device())
        # KLayout combines parallel MOS cards and retains their multiplicity.
        drawn = sum(device.parameter('M') for device in devices)
        if drawn != transistors or any(d.device_class().name not in ('nfet_core', 'pfet_core') for d in devices):
            raise Regression(f'{master}: extracted MOS inventory differs from the {transistors} CDL transistors')
        return dict(status=0, verdict='LVS: match', transistors=int(drawn), extracted_devices=len(devices))

def swapped_address(text):
    """Reverse A3 only at the two polarities entering the four bank qualifiers."""
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if line.startswith('Xqualify_ACCESS_B'):
            lines[i] = ' '.join({'A3_Q': 'A3_B', 'A3_B': 'A3_Q'}.get(word, word) for word in line.split())
    return '\n'.join([*lines, ''])

def inject_spacing_fault(path, target, tech):
    import klayout.db as db
    layout = db.Layout()
    layout.read(str(path))
    top = layout.top_cell()
    layer = tech.layers['metal1']
    drawing = top.shapes(layout.layer(layer['gds_layer'], layer['purposes']['drawing']))
    width = int(tech.value('width', 'metal1'))
    gap = int(tech.value('space', 'metal1') - tech.grid)
    bounds = top.bbox()
    x, y = bounds.left, bounds.top + 2*width
    for left in (x, x+width+gap):
        drawing.insert(db.Box(left, y, left+width, y+4*width))
    options = db.SaveLayoutOptions()
    options.gds2_write_timestamps = False
    layout.write(str(target), options)

def expect_tile_refusal(tech):
    site = Site(tech)
    rectangle = site.rectangles[0]
    site.rectangles[0] = replace(rectangle, x2=rectangle.x2 + int(tech.grid))
    try:
        check_tile(site)
    except Regression:
        return 1
    raise Regression('The bitcell invariance control was accepted')

@contextmanager
def new_output(path):
    path = safe_path(path)
    with stage_output(path) as stage:
        # stage_output locks the parent and also performs a no-replace rename.
        if os.path.lexists(stage.parent/path.name): raise FileExistsError(f'Output already exists: {path.name}')
        yield stage

def read_record(directory):
    raw = read_file(directory, 'receipt.json', limit=RECEIPT_LIMIT, private=True)
    record = parse_json(raw)
    fields(record, ('schema', 'kind', 'options', 'members', 'controls', 'receipt_sha256'), 'receipt')
    if integer(record['schema']) != SCHEMA: raise ValueError('Unsupported receipt schema')
    checksum = record.pop('receipt_sha256')
    if checksum != digest(canonical(record)) or raw != canonical({**record, 'receipt_sha256': checksum}):
        raise ValueError('Receipt is not canonical or its SHA-256 differs')
    return record

def hardening_probes(work):
    results = {}

    def publish(path):
        with new_output(path) as stage:
            write_private_file(stage/'receipt.json', b'unchanged\n')

    existing = work/'existing'
    publish(existing)
    results['existing_output'] = require_refusal(lambda: publish(existing), FileExistsError)
    if (existing/'receipt.json').read_bytes() != b'unchanged\n': raise Regression('Existing receipt changed')
    alias = work/'alias'
    alias.symlink_to(existing, target_is_directory=True)
    results['symlink'] = require_refusal(lambda: verify(alias/'..'/existing.name))

    malformed = work/'malformed'
    make_private_directory(malformed)
    record = dict(schema=True, kind='capture', options={}, members={}, controls=None)
    malformed_inputs = {'duplicate_key': b'{"schema":1,"schema":1}\n', 'nonfinite_nan': b'{"schema":NaN}\n',
        'nonfinite_infinity': b'{"schema":Infinity}\n', 'nonfinite_overflow': b'{"schema":1e999}\n',
        'boolean_integer': canonical({**record, 'receipt_sha256': digest(canonical(record))})}
    for name, raw in malformed_inputs.items():
        file = malformed/'receipt.json'
        write_private_file(file, raw)
        results[name] = require_refusal(lambda: verify(malformed))
        file.unlink()

    parent = work/'parent'
    parent.mkdir(mode=0o700)
    destination = parent/'receipt'
    parent.chmod(0o777)
    results['world_writable'] = require_refusal(lambda: publish(destination))
    parent.chmod(0o775)
    group = grp.getgrgid(parent.stat().st_gid)
    shared = SimpleNamespace(gr_mem=[*group.gr_mem, 'another_group_member'])
    with patch.object(grp, 'getgrgid', return_value=shared):
        results['shared_group'] = require_refusal(lambda: publish(destination))
    publish(destination)  # Actual sole-member user group, with group write enabled.
    with receipt_directory(destination) as fd:
        if read_file(fd, 'receipt.json', limit=RECEIPT_LIMIT, private=True) != b'unchanged\n':
            raise Regression('Private output could not be read under a user-private group')
    results['user_private_group'] = 0

    parent.chmod(0o700)
    with patch.object(os, 'geteuid', return_value=parent.stat().st_uid + 1):
        results['foreign_owned'] = require_refusal(lambda: publish(parent/'foreign'))
    # A named owner entry exercises the named-ACL rule even in a namespace with only one mapped UID.
    entries = ((1, 7, 0xffffffff), (2, 4, parent.stat().st_uid),
               (4, 0, 0xffffffff), (16, 4, 0xffffffff), (32, 0, 0xffffffff))
    acl = struct.pack('<I', 2) + b''.join(struct.pack('<HHI', *entry) for entry in entries)
    os.setxattr(parent, 'system.posix_acl_access', acl)
    results['posix_acl'] = require_refusal(lambda: publish(parent/'acl'))
    if (destination/'receipt.json').read_bytes() != b'unchanged\n':
        raise Regression('Hardening controls changed the original receipt')
    return results

def run_negative_controls(native, work, nominal):
    core, directory, record = nominal
    reference = directory/'core.cdl'
    wrong = work/'swapped.cdl'
    wrong.write_text(swapped_address(reference.read_text()))
    fault = work/'fault.gds'
    gds = directory/'core.gds'
    inject_spacing_fault(gds, fault, core.tech)
    master = core.contract.data['master']
    bad_shapes = ((12, 4), (16, 3), (64, 32), (True, 4))
    return dict(swapped_address_bit=native.run_lvs(gds, wrong, master, record['counts']['transistors'], control=True),
                injected_drc_fault=native.run_drc(fault, core, control=True),
                tampered_bitcell_tile=expect_tile_refusal(core.tech),
                unsupported_shape_refusal={str(shape): require_refusal(lambda: macro_contract(*shape))
                                           for shape in bad_shapes}, hardening_probes=hardening_probes(work))

def selected_shapes(sizes):
    selection = []
    for words, bits in sizes:
        macro_contract(words, bits)
        selection.append((words, bits))
    if not selection or len(set(selection)) != len(selection):
        raise ValueError('Specify at least one size with no duplicates')
    return tuple(shape for shape in SHAPES if shape in selection)

def _publish(out, sizes, kind, *, run_drc, run_lvs, run_controls, pdk):
    options = dict(drc=run_drc, lvs=run_lvs, controls=run_controls)
    if any(type(value) is not bool for value in options.values()):
        raise ValueError('Native check options must be booleans')
    if pdk is not None:
        normalized_pdk = safe_path(pdk)
        if not Path(pdk).is_dir() or not normalized_pdk.is_dir():
            raise ValueError(f'PDK path must be an existing directory: {pdk}')
        pdk = normalized_pdk
        out = safe_path(out)
        if out.is_relative_to(pdk) or pdk.is_relative_to(out):
            raise ValueError('Output and PDK paths overlap')

    import klayout.db as db

    pin = validate_manifest()['tools']['klayout']['version']
    check_version(db.__version__, pin)
    with new_output(out) as stage:
        # Native processes cannot inherit the staging parent's procfs descriptor.
        root = stage.resolve()
        members = root if kind == 'compile' else root/'members'
        if kind == 'capture': make_private_directory(members)
        records, compiled = {}, {}
        for words, bits in sizes:
            master = f'ZPDK45_SRAM_{words}X{bits}'
            directory = root if kind == 'compile' else members/master
            if kind == 'capture': make_private_directory(directory)
            core, record = emit_member(directory, (words, bits))
            records[master] = {**record, 'drc': None, 'lvs': None}
            compiled[words, bits] = core, directory, record
            sync_directory(directory)
        check_areas(records)
        controls = None
        if any(options.values()):
            with TemporaryDirectory(prefix='native-', dir=root) as temporary, native_environment():
                work = Path(temporary)
                native = NativeChecks(work, pdk, need_drc=run_drc or run_controls, need_lvs=run_lvs or run_controls)
                for core, directory, record in compiled.values():
                    master = core.contract.data['master']
                    gds, cdl_path = directory/'core.gds', directory/'core.cdl'
                    if run_drc: records[master]['drc'] = native.run_drc(gds, core)
                    if run_lvs:
                        records[master]['lvs'] = native.run_lvs(gds, cdl_path, master, record['counts']['transistors'])
                if run_controls:
                    nominal = compiled.get((16, 4))
                    if nominal is None:
                        directory = work/'control-member'
                        make_private_directory(directory)
                        core, record = emit_member(directory, (16, 4))
                        nominal = core, directory, record
                    core, directory, record = nominal
                    gds = directory/'core.gds'
                    if not run_drc or (16, 4) not in compiled: native.run_drc(gds, core)
                    if not run_lvs or (16, 4) not in compiled:
                        native.run_lvs(gds, directory/'core.cdl', core.contract.data['master'],
                                       record['counts']['transistors'])
                    controls = run_negative_controls(native, work, nominal)
                    validate_control_results(controls, native_rules(native.doc))
        record = dict(schema=SCHEMA, kind=kind, options=options, members=records, controls=controls)
        write_receipt(stage, record)
        sync_directory(members)
    return record

def compile(words, bits, out, *, run_drc=False, run_lvs=False, run_controls=False, pdk=None):
    """Compile one macro and atomically publish its private views and receipt."""
    return _publish(out, selected_shapes(((words, bits),)), 'compile',
                    run_drc=run_drc, run_lvs=run_lvs, run_controls=run_controls, pdk=pdk)

def capture(out, sizes=SHAPES, *, run_drc=False, run_lvs=False, run_controls=False, pdk=None):
    """Compile selected macros and atomically publish the requested evidence."""
    return _publish(out, selected_shapes(sizes), 'capture',
                    run_drc=run_drc, run_lvs=run_lvs, run_controls=run_controls, pdk=pdk)

def validate_drc_result(result, rules, status):
    fields(result, ('status', 'report_complete', 'non_density_errors', 'metal1_protrusions', 'markers'), 'DRC result')
    markers = result['markers']
    fields(markers, rules, 'DRC categories')
    for count in markers.values():
        integer(count)
    errors = sum(n for name, n in markers.items() if rules[name] != 'warning')
    if (result['report_complete'] is not True or integer(result['status']) != status
            or integer(result['non_density_errors']) != errors or int(errors > 0) != status
            or integer(result['metal1_protrusions']) != markers[RAIL_PROTRUSION]):
        raise ValueError('DRC result or totals disagree')

def validate_lvs_result(result, expected):
    fields(result, ('status', 'verdict', 'transistors', 'extracted_devices'), 'LVS result')
    if (integer(result['status']) != 0 or result['verdict'] != 'LVS: match' or integer(
            result['transistors']) != expected or integer(result['extracted_devices'], minimum=1) > expected):
        raise ValueError('LVS result or MOS count disagrees')

def validate_control_results(result, rules):
    fields(result, CONTROL_NAMES, 'controls')
    if canonical(result['swapped_address_bit']) != canonical(dict(status=1, verdict='LVS: mismatch')):
        raise ValueError('Address swap did not produce an LVS mismatch')
    fault = result['injected_drc_fault']
    validate_drc_result(fault, rules, 1)
    if fault['markers'].get('METAL1.2', 0) < 1 or fault['metal1_protrusions'] != 0:
        raise ValueError('Injected spacing fault must produce METAL1.2 without rail protrusions')
    if integer(result['tampered_bitcell_tile']) != 1:
        raise ValueError('Bitcell mutation was not detected')
    refusals = result['unsupported_shape_refusal']
    fields(refusals, ('(12, 4)', '(16, 3)', '(64, 32)', '(True, 4)'), 'unsupported shapes')
    if any(integer(status) != 2 for status in refusals.values()):
        raise ValueError('Unsupported shape was accepted')
    hardening = result['hardening_probes']
    fields(hardening, ('existing_output', 'symlink', 'duplicate_key', 'nonfinite_nan', 'nonfinite_infinity',
                       'nonfinite_overflow', 'boolean_integer', 'world_writable', 'shared_group',
                       'user_private_group', 'foreign_owned', 'posix_acl'), 'hardening probes')
    if any(integer(status) != (0 if name == 'user_private_group' else 2) for name, status in hardening.items()):
        raise ValueError('Hardening probe had an unexpected result')

def verify(path):
    """Audit the private receipt, regenerate its views and compare their exact bytes."""
    with receipt_directory(path) as fd:
        record = read_record(fd)
        kind, options, members = (record[key] for key in ('kind', 'options', 'members'))
        fields(options, ('drc', 'lvs', 'controls'), 'check options')
        if any(type(value) is not bool for value in options.values()):
            raise ValueError('Check options must be booleans')
        if kind not in ('compile', 'capture') or not isinstance(members, dict) or not members:
            raise ValueError('Invalid receipt kind or members')
        if kind == 'compile' and len(members) != 1: raise ValueError('Compile receipt must describe one macro')
        rules = native_rules(drc_tech(drc_deck.load_tech())) if options['drc'] or options['controls'] else {}
        if options['controls']: validate_control_results(record['controls'], rules)
        elif record['controls'] is not None: raise ValueError('Unexpected negative-control evidence')

        with TemporaryDirectory(prefix='tiled-sram-verify-') as name, ExitStack() as stack:
            work = Path(name)
            parent = stack.enter_context(pinned_directory(fd, 'members', private=True)) if kind == 'capture' else fd
            if kind == 'capture' and set(os.listdir(parent)) != members.keys():
                raise ValueError('Unexpected files in the members directory')
            for master, entry in members.items():
                shape = entry.get('shape') if isinstance(entry, dict) else None
                if not isinstance(shape, list) or len(shape) != 2: raise ValueError('Invalid member shape')
                contract = macro_contract(*shape)
                if master != contract.data['master']: raise ValueError('Member master differs from its shape')
                member_dir = work/master
                make_private_directory(member_dir)
                _, expected = emit_member(member_dir, tuple(shape))
                fields(entry, (*expected, 'drc', 'lvs'), 'member')
                if canonical({key: entry[key] for key in expected}) != canonical(expected):
                    raise ValueError(f'{master}: member record differs from regenerated views')
                if options['drc']: validate_drc_result(entry['drc'], rules, 0)
                elif entry['drc'] is not None: raise ValueError('Unexpected DRC evidence')
                if options['lvs']: validate_lvs_result(entry['lvs'], expected['counts']['transistors'])
                elif entry['lvs'] is not None: raise ValueError('Unexpected LVS evidence')
                with ExitStack() as item:
                    view_fd = (item.enter_context(pinned_directory(parent, master, private=True))
                               if kind == 'capture' else parent)
                    names = set(VIEWS) | ({'receipt.json'} if kind == 'compile' else set())
                    if set(os.listdir(view_fd)) != names:
                        raise ValueError(f'{master}: unexpected or missing views')
                    for filename in VIEWS:
                        raw = read_file(view_fd, filename, limit=ARTIFACT_LIMIT, private=True)
                        if digest(raw) != expected['artifacts'][filename]:
                            raise ValueError(f'{master}: {filename} differs from regenerated view')
            if kind == 'capture' and set(os.listdir(fd)) != {'members', 'receipt.json'}:
                raise ValueError('Unexpected files in the capture directory')
        check_areas(members)
    return record

def parse_size(text):
    size = re.fullmatch(r'([1-9][0-9]*)[xX]([1-9][0-9]*)', text)
    if size is None: raise ValueError(f'Invalid SRAM size {text!r}; use WORDSxBITS')
    words, bits = map(int, size.groups())
    macro_contract(words, bits)
    return words, bits

def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    actions = parser.add_subparsers(dest='action', required=True)
    for action in ('compile', 'capture'):
        generate = actions.add_parser(action, allow_abbrev=False)
        generate.add_argument('--out', required=True, type=Path)
        generate.add_argument('--pdk', type=Path, help='installed kit directory for optional DRC and LVS checks')
        generate.add_argument('--run-drc', action='store_true')
        generate.add_argument('--run-lvs', action='store_true')
        generate.add_argument('--run-controls', action='store_true')
        if action == 'compile': generate.add_argument('--size', required=True, metavar='WORDSxBITS')
        else:
            generate.add_argument('--sizes', metavar='WORDSxBITS,...', help='default: all supported sizes')
    offline = actions.add_parser('verify', allow_abbrev=False)
    offline.add_argument('--receipt', required=True, type=Path, help='directory containing receipt.json')
    args = parser.parse_args(argv)
    try:
        if args.action == 'verify': verify(args.receipt)
        else:
            options = dict(run_drc=args.run_drc, run_lvs=args.run_lvs, run_controls=args.run_controls, pdk=args.pdk)
            if args.action == 'compile': compile(*parse_size(args.size), args.out, **options)
            else:
                sizes = SHAPES if args.sizes is None else tuple(map(parse_size, args.sizes.split(',')))
                capture(args.out, sizes, **options)
    except Regression as error:
        print(f'SRAM verification failed: {error}', file=sys.stderr)
        return 1
    except (drc.CLIError, ImportError, OSError, ParseError, RuntimeError, ValueError) as error:
        print(f'SRAM compiler refused: {error}', file=sys.stderr)
        return 2
    return 0

if __name__ == '__main__': sys.exit(main())
