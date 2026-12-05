# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Build the single-die example from the pin plan and the original leaf views."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from env.python_requirement import require_python

if __name__ == '__main__':
    require_python()

import argparse
from collections import Counter, defaultdict
from dataclasses import dataclass
from hashlib import file_digest
import json
import os
import resource
import subprocess
from tempfile import TemporaryDirectory
from time import monotonic
import tomllib

from generators.io import active, segmented
from generators.io.frame import CORE_METAL, PAD_METAL, Frame
from generators.klayout.netlist_ref import flatten, guarded_contracts, subcircuits
from generators.pcells import cap_mom
from generators.top.description import block_bounds, fields, name
from generators.top.routing import Routing

ROOT = Path(__file__).resolve().parents[3]
PLAN = Path(__file__).with_name('pin_plan.toml')
TOP = 'SINGLE_DIE'
PDK = ROOT/'build/pdk'
SIDES = ('north', 'east', 'south', 'west')
TURNS = dict(zip(SIDES, (0, 3, 2, 1), strict=True))
RAILS = {'CORE': ('VSSC', 'VDDC'), 'IO': ('VSSIO', 'VDDIO')}
SUPPLIES = {f'IO_{net}': (bank, net) for bank, nets in RAILS.items() for net in nets}
TRANSITIONS = {'IO_BREAK_CORE_IO': ('CORE', 'IO'), 'IO_BREAK_IO_CORE': ('IO', 'CORE')}
RAIL_NETS = ('VDDC', 'VSSC', 'VDDIO', 'VSSIO')
BLOCK_RAILS = {
    'VDDC': ('ldo.VIN', 'sram.VDD', 'controller.VDD'),
    'VSSC': ('ldo.VSS', 'sram.VSS', 'controller.VSS', 'comparator.VSS', 'local_mom.B'),
    'VDD_ANALOG': ('ldo.VOUT', 'ldo.FB', 'comparator.VDD', 'local_mom.A'),
    'CMP': ('comparator.CMP', 'controller.cmp'),
}
ANALOG_INPUTS = {'ldo.VREF', 'ldo.IBIAS', 'comparator.VIN', 'comparator.VRAMP', 'comparator.IBIAS'}
DIGITAL_OUTPUTS = {
    'sram.DOUT[0]', 'sram.DOUT[1]', 'controller.ramp_en', 'controller.done',
    *(f'controller.data[{n}]' for n in range(4)),
}
DIGITAL_INPUTS = {
    'sram.CLK', 'sram.CS', 'sram.WE', 'sram.A[0]', 'sram.A[1]', 'sram.DIN[0]', 'sram.DIN[1]',
    'controller.clk', 'controller.rst_n', 'controller.start',
}
IO_RULES = {
    'input': ('IO_IN_IO', 'IO_DOWN', 'Y', 'A', 'Y', DIGITAL_INPUTS),
    'output': ('IO_OUT_IO', 'IO_UP', 'A', 'Y', 'A', DIGITAL_OUTPUTS),
}
CORE_MOS = {'nfet_core', 'pfet_core'}
IO_MOS = {'nfet_thkox', 'pfet_thkox'}
CLAMPS = {'dio_np', 'dio_pn'}
REQUIRED_MASTER_DEVICES = {
    'LDO': CORE_MOS,
    'LOCAL_MOM': {'cap_mom'},
    'COMPARATOR': CORE_MOS,
    'ramp_ctrl': CORE_MOS,
    'ZPDK45_SRAM_4X2': CORE_MOS,
    'IO_IN_IO': IO_MOS | CLAMPS,
    'IO_OUT_IO': IO_MOS | CLAMPS,
    'IO_ANA_IO': CLAMPS,
    'IO_UP': CORE_MOS | IO_MOS,
    'IO_DOWN': CORE_MOS | {'nfet_thkox', 'res_poly'},
}


@dataclass(frozen=True)
class Slot:
    side: str
    index: int
    instance: str
    master: str
    bank: str
    pitches: int = 1
    pad: dict | None = None


def validate_pad(pad, bank):
    fields(pad, 'slot name master plate domain direction', 'net target shifter')
    kind, master, plate = (pad[key] for key in ('direction', 'master', 'plate'))
    domain, net, target = pad['domain'], pad.get('net'), pad.get('target')
    if kind == 'supply':
        if master not in SUPPLIES or (bank, net) != SUPPLIES[master] or plate != net or domain != bank:
            raise ValueError(f"{pad['name']}: supply pad must feed its own rail. VDD_ANALOG is LDO-only")
    elif kind == 'open':
        if (bank, master, plate, domain, net) != ('CORE', 'IO_AUX_CORE', 'AUX', 'CORE', 'AUX'):
            raise ValueError(f"{pad['name']}: invalid intentional open")
    elif master == 'IO_ANA_IO':
        if (bank, plate, domain) != ('IO', 'ANA', 'ANALOG'):
            raise ValueError(f"{pad['name']}: invalid analog pad")
        if kind == 'sense':
            if (target, net) != ('ldo.VOUT', 'VDD_ANALOG'):
                raise ValueError(f"{pad['name']}: VDD_ANALOG sense must reach ldo.VOUT")
        elif kind != 'input' or target not in ANALOG_INPUTS or net is not None:
            raise ValueError(f"{pad['name']}: invalid analog input")
    elif kind in IO_RULES:
        pad_master, shifter, _, _, _, targets = IO_RULES[kind]
        if ((bank, domain, master, plate, pad.get('shifter')) != ('IO', 'IO', pad_master, 'PAD', shifter)
                or target not in targets or net is not None):
            raise ValueError(f"{pad['name']}: {kind} requires {pad_master}, {shifter} and a compatible core pin")
    else:
        raise ValueError(f"{pad['name']}: invalid pad direction or master")
    if (('shifter' in pad) != (master in ('IO_IN_IO', 'IO_OUT_IO'))
            or (kind in ('supply', 'open') and target is not None)):
        raise ValueError(f"{pad['name']}: unexpected shifter or target")


def ring_slots(plan):
    die = plan['die']
    width, height = die['width'], die['height']
    bank = die['northwest_bank']
    transitions = Counter()
    slots = []
    for side, count in zip(SIDES, (width, height, width, height), strict=True):
        slots.append(Slot(side, -1, f'corner_{side}', f'IO_CORNER_{bank}', bank))
        selected = {}
        for entry in plan['ring'][side]:
            index = entry['slot']
            if type(index) is not int or not 0 <= index < count-2 or index in selected:
                raise ValueError(f'{side}: invalid or duplicate slot {index}')
            selected[index] = entry
        index = 0
        while index < count-2:
            entry = selected.get(index)
            if entry is None:
                pitches = 5 if index+5 <= count-2 and not selected.keys() & set(range(index, index+5)) else 1
                slot = Slot(side, index, f'fill_{side}_{index}', f'IO_FILL_{pitches}_{bank}', bank, pitches)
            else:
                instance, master = name(entry['name']), name(entry['master'])
                if master in TRANSITIONS:
                    fields(entry, 'slot name master from to')
                    if (entry['from'], entry['to']) != TRANSITIONS[master] or entry['from'] != bank:
                        raise ValueError(f'{instance}: invalid bank transition')
                    slot = Slot(side, index, instance, master, bank)
                    bank = entry['to']
                    transitions[master] += 1
                else:
                    validate_pad(entry, bank)
                    slot = Slot(side, index, instance, master, bank, pad=entry)
            slots.append(slot)
            index += slot.pitches
    if bank != die['northwest_bank'] or transitions != Counter(TRANSITIONS.keys()):
        raise ValueError('The ring needs one breaker in each direction and must close in the original bank')
    if len({slot.instance.lower() for slot in slots}) != len(slots):
        raise ValueError('Duplicate ring instance')
    return slots


def shifted_nets(port):
    return port+'_io', port+'_core'


def validate_plan(plan):
    fields(plan, 'die domains decoupling supply_pad_counts open_pins internal_nets ring')
    fields(plan['die'], 'width height northwest_bank')
    if (plan['die']['northwest_bank'] not in RAILS
            or any(type(plan['die'][key]) is not int or plan['die'][key] < 3 for key in ('width', 'height'))):
        raise ValueError('Invalid die or northwest bank')
    fields(plan['domains'], 'CORE IO ANALOG')
    fields(plan['ring'], 'north east south west')
    for domain, voltage, positive, ret in (
        ('CORE', 1.0, 'VDDC', 'VSSC'), ('IO', 1.8, 'VDDIO', 'VSSIO'),
        ('ANALOG', 0.75, 'VDD_ANALOG', 'VSSC'),
    ):
        if plan['domains'].get(domain) != {'volts': voltage, 'positive': positive, 'return': ret}:
            raise ValueError(f'{domain}: voltage and rail assignment is fixed')
    if {net: tuple(pins) for net, pins in plan['internal_nets'].items()} != BLOCK_RAILS:
        raise ValueError('Internal connection changed, including the LDO-only VDD_ANALOG rail')
    decoupling = plan['decoupling']
    fields(decoupling, 'pad target cout_pf esr_ohm')
    cout, esr = decoupling['cout_pf'], decoupling['esr_ohm']
    if type(cout) not in (float, int) or not 200 <= cout < float('inf'):
        raise ValueError('LDO external COUT must be at least 200 pF')
    if type(esr) not in (float, int) or not 0.25 <= esr <= 5.0:
        raise ValueError('LDO external ESR must be 0.25 to 5.0 ohm')
    slots = ring_slots(plan)
    pads = [slot.pad for slot in slots if slot.pad]
    sense = [(pad['name'], pad.get('target')) for pad in pads if pad['direction'] == 'sense']
    if sense != [(decoupling['pad'], 'ldo.VOUT')] or decoupling['target'] != 'ldo.VOUT':
        raise ValueError('VDD_ANALOG needs exactly one IO_ANA_IO decoupling access at ldo.VOUT')
    opens = {f"{p['name']}.{p['plate']}" for p in pads if p['direction'] == 'open'}
    if opens != plan['open_pins'].keys() or any(
        not isinstance(reason, str) or not reason.strip() for reason in plan['open_pins'].values()
    ):
        raise ValueError('Each intentional open must have a reason and a reserved plate')
    targets = [pad['target'] for pad in pads if 'target' in pad and pad['direction'] != 'sense']
    if Counter(targets) != Counter(ANALOG_INPUTS | DIGITAL_INPUTS | DIGITAL_OUTPUTS):
        raise ValueError('Every subsystem signal needs one compatible pad')
    feeds = Counter(slot.master for slot in slots if slot.master in SUPPLIES)
    if feeds != plan['supply_pad_counts'] or feeds.keys() != SUPPLIES.keys() or min(feeds.values()) < 2:
        raise ValueError('The banked supply pad inventory must match the plan and include redundant feeds')
    protected = {net.lower() for net in BLOCK_RAILS | {'vddio': (), 'vssio': (), 'aux': ()}}
    if any(pad['name'].lower() in protected for pad in pads if pad['direction'] not in ('open', 'supply')):
        raise ValueError('Signal plate name collides with a reserved rail or net')
    generated = {net.lower() for pad in pads if 'shifter' in pad for net in shifted_nets(pad['name'])}
    for pad in pads:
        if pad['name'].lower() in generated:
            raise ValueError(f"{pad['name']}: pad name collides with a generated level-shifter net")
    return slots


def read_plan(path=PLAN):
    with Path(path).open('rb') as stream:
        return tomllib.load(stream)


def measured(argv, log, *, cwd=None):
    """Run one tool and record its wait4 peak RSS and elapsed wall time."""
    start = monotonic()
    with Path(log).open('w') as output, subprocess.Popen(
        list(map(str, argv)), cwd=cwd, stdout=output, stderr=subprocess.STDOUT,
        env={**os.environ, 'QT_QPA_PLATFORM': 'offscreen'},
    ) as process:
        _, status, usage = os.wait4(process.pid, 0)
        process.returncode = os.waitstatus_to_exitcode(status)
    return dict(exit=process.returncode, wall_seconds=round(monotonic()-start, 3), peak_rss_kib=usage.ru_maxrss)


def stage_local_mom(work, pdk):
    """Draw a local MOM on the regulated net. The external COUT budget stays separate."""
    from examples.analog.layout.build import Layout, write_gds as write_analog_gds

    frame = Frame(pdk)
    options = dict(bottom=CORE_METAL, top=3, fingers=8, L=1000)
    geometry = cap_mom(**options, root=pdk)
    metal = frame.inputs.layers[CORE_METAL]
    grid = int(frame.inputs.grid)
    labels = []
    for pin, (box,) in geometry.terminals.items():
        x = (box.x1+box.x2)//(2*grid)*grid
        y = (box.y1+box.y2)//(2*grid)*grid
        labels.append((metal['gds_layer'], metal['purposes']['label'], pin, x, y))
    gds, netlist = work/'local_mom.gds', work/'local_mom.cdl'
    write_analog_gds(Layout('LOCAL_MOM', geometry.rectangles, tuple(labels), (), (), ()), gds, root=pdk)
    netlist.write_text(
        f'.subckt LOCAL_MOM A B\nXCOUT A B cap_mom bottom={options["bottom"][5:]} '
        f'top={options["top"]} fingers={options["fingers"]} L={options["L"]}\n.ends LOCAL_MOM\n')
    return gds, netlist


def stage_views(work, pdk, *, controller=None):
    from examples.analog.layout import build as analog
    from checks.digital.ramp.check import HOLD_NETS

    # The released kit supplies the analog/SRAM leaf circuits. The comparator
    # GDS and banked prototypes use their existing private install entry points.
    comparator = work/'comparator.gds'
    design = analog.load('comparator')
    installed = pdk/'examples/analog/layout/comparator.json'
    layout = analog.build(design)
    if installed.read_bytes() != layout.canonical_bytes():
        raise ValueError('Installed comparator layout recipe differs from the current source')
    analog.write_gds(layout, comparator)
    segmented.emit(work/'segmented')
    active.install(work/'banked')
    timing = {}
    if controller is None:
        controller = work/'controller'
        design = ROOT/'examples/digital/ramp_ctrl'
        timing = measured([
            sys.executable, ROOT/'tools/zpdk45_flow.py', '--top', 'ramp_ctrl',
            '--verilog', design/'ramp_ctrl.v', '--sdc', design/'ramp_ctrl.sdc',
            *(arg for net in HOLD_NETS for arg in ('--hold-dont-touch', net)),
            '--pdk', pdk, '--out', controller,
        ], work/'controller.log')
        if timing['exit']:
            raise ValueError('ramp_ctrl flow failed. See controller.log')
    ldo = pdk/'examples/analog/ldo'
    sram = pdk/'libs.ref/zpdk45_sram'
    sources = {
        'LDO': (ldo/'layout/ldo.gds', ldo/'netlist/ldo.spice'),
        'COMPARATOR': (comparator, pdk/'examples/analog/netlist/comparator.spice'),
        'ZPDK45_SRAM_4X2': (sram/'gds/ZPDK45_SRAM_4X2.gds', sram/'cdl/ZPDK45_SRAM_4X2.cdl'),
        'ramp_ctrl': (controller/'merged.gds', controller/'routed.cdl'),
        'LOCAL_MOM': stage_local_mom(work, pdk),
    }
    for directory, masters in (
        (work/'segmented', segmented.catalog()),
        (work/'banked/libs.ref'/active.LIBRARY, ('IO_DOWN', 'IO_UP', 'IO_IN_IO', 'IO_OUT_IO')),
    ):
        for master in masters:
            sources[master] = (directory/'gds'/f'{master}.gds', directory/'cdl'/f'{master}.cdl')
    return sources, timing


def cdl(definitions):
    lines = []
    for master, pins, body in definitions:
        lines.append(' '.join(('.subckt', master, *pins)))
        lines.extend(' '.join(words) for words in body)
        lines.append('.ends '+master)
    return '\n'.join((*lines, ''))


def read_definitions(path, master):
    """Keep the independently drawn SRAM standard-cell family local to SRAM."""
    namespace = 'SRAM_' if master == 'ZPDK45_SRAM_4X2' else ''
    definitions, ignored = subcircuits(path.read_text())
    if master.lower() not in definitions or any(card.lower() != '.end' for card in ignored):
        raise ValueError(f'{master}: expected a self-contained leaf CDL')
    rename = {key: namespace+definition[0] for key, definition in definitions.items()
              if namespace and key != master.lower()}
    result = {}
    for key, (cell, pins, body) in sorted(definitions.items()):
        cell = rename.get(key, cell)
        new_body = []
        for words in body:
            words = list(words)
            if words[0][0].upper() == 'X':
                end = next((i for i, word in enumerate(words) if '=' in word), len(words))
                words[end-1] = rename.get(words[end-1].lower(), words[end-1])
            new_body.append(words)
        result[cell.lower()] = cell, pins, new_body
    return result, rename


def master_device_inventories(schematic, masters):
    """Count reachable primitives per top-level master and require its device classes."""
    if missing := REQUIRED_MASTER_DEVICES.keys() - masters:
        raise ValueError(f'Missing mandatory masters: {", ".join(sorted(missing))}')
    aliases = {model: contract['name'] for model, contract in guarded_contracts().items()}
    inventories = {}
    for master in sorted(masters):
        flat, _ = flatten(schematic, master)
        body = subcircuits(flat)[0][master.lower()][2]
        inventory = Counter()
        for words in body:
            end = next((i for i, word in enumerate(words) if '=' in word), len(words))
            inventory[words[end-1]] += 1
        classes = {aliases.get(model.lower(), model.lower()) for model in inventory}
        if missing := REQUIRED_MASTER_DEVICES.get(master, set()) - classes:
            raise ValueError(f'{master}: missing required device classes {", ".join(sorted(missing))}')
        inventories[master] = inventory
    return inventories


def write_gds(layout, path):
    import klayout.db as db

    options = db.SaveLayoutOptions()
    options.gds2_write_timestamps = False
    layout.write(str(path), options)


def sha(path):
    with Path(path).open('rb') as stream:
        return file_digest(stream, 'sha256').hexdigest()


class Die:
    def __init__(self, plan, sources):
        import klayout.db as db

        self.db = db
        self.frame = Frame()
        self.tech = self.frame.inputs
        self.layout = db.Layout()
        self.layout.dbu = float(self.tech.dbu_nm/1000)
        self.top = self.layout.create_cell(TOP)
        self.die = tuple(plan['die'][axis]*self.frame.pitch for axis in ('width', 'height'))
        self.sources = sources
        self.definitions = {}
        self.masters = {}
        self.instances = {}
        self.access = {}
        self.routes = Routing(self.tech, self.die)
        self.slots = validate_plan(plan)
        self.plan = plan
        self.routes_pins = defaultdict(list)
        self.bound = {}
        self.feeds = {}

    def layer(self, layer, purpose='drawing'):
        info = self.tech.layers[layer]
        return self.layout.layer(info['gds_layer'], info['purposes'][purpose])

    def um(self, n):
        return self.frame.dbu(n*1000)

    def load(self, master):
        if master not in self.masters:
            gds_path, cdl_path = self.sources[master]
            definitions, rename = read_definitions(cdl_path, master)
            for key, definition in definitions.items():
                if self.definitions.setdefault(key, definition) != definition:
                    raise ValueError(f'Conflicting schematic definition {key}')
            source = self.db.Layout()
            source.read(str(gds_path))
            original = source.top_cell()
            if original.name != master or source.dbu != self.layout.dbu:
                raise ValueError(f'{master}: unexpected source top or database unit')
            if rename:
                for cell in source.each_cell():
                    if cell.name != master:
                        cell.name = rename.get(cell.name.lower(), 'SRAM_'+cell.name)
            cell = self.layout.create_cell(master)
            cell.copy_tree(original)
            self.masters[master] = cell
        return self.masters[master]

    def place(self, instance, master, turn, x, y):
        if instance in self.instances:
            raise ValueError(f'Duplicate physical instance {instance}')
        cell = self.load(master)
        trans = self.db.Trans(turn, False, x, y)
        self.top.insert(self.db.CellInstArray(cell.cell_index(), trans))
        box = cell.bbox().transformed(trans)
        bounds = (box.left, box.bottom, box.right, box.top)
        pins = defaultdict(list)
        ports = self.definitions[master.lower()][1]
        for layer in (f'metal{n}' for n in range(1, 11)):
            for shape in cell.shapes(self.layer(layer, 'label')).each():
                if shape.is_text() and shape.text.string in ports:
                    point = trans*self.db.Point(shape.text.x, shape.text.y)
                    pins[shape.text.string].append((layer, point.x, point.y))
        if set(pins) != set(ports):
            raise ValueError(f'{master}: physical and schematic pins differ')
        for pin, labels in pins.items():
            self.access[f'{instance}.{pin}'] = sorted(labels)
        self.instances[instance] = dict(cell=master, origin=(x, y), orientation=f'R{turn*90}', bounds=bounds)
        return trans, bounds

    def label(self, net, anchor):
        layer, x, y = anchor
        self.top.shapes(self.layer(layer, 'label')).insert(self.db.Text(net, x, y))

    def bind(self, pin, net, *, route=False, anchor=None):
        if pin in self.bound:
            raise ValueError(f'{pin}: multiple logical bindings')
        self.bound[pin] = net
        labels = self.access[pin]
        for point in labels:
            self.label(net, point)
        if route:
            self.routes_pins[net].append((pin, anchor or labels[0]))

    def place_ring(self):
        pitch = self.frame.pitch
        w, h = self.die
        for slot in self.slots:
            at = (slot.index+1)*pitch
            x, y = {'north': (at, h-pitch), 'east': (w-pitch, h-at),
                    'south': (w-at, pitch), 'west': (pitch, at)}[slot.side]
            trans, _ = self.place(slot.instance, slot.master, TURNS[slot.side], x, y)
            rails = (*RAILS[slot.bank],)
            if slot.master in TRANSITIONS:
                rails += RAILS[TRANSITIONS[slot.master][1]]
            for rail in rails:
                pin = f'{slot.instance}.{rail}'
                self.bind(pin, rail)
                if slot.master in SUPPLIES and rail == slot.pad['plate']:
                    left, bottom, right, top = self.frame.plate_box
                    point = trans*self.db.Point((left+right)//2, (bottom+top)//2)
                    self.label(rail, (PAD_METAL, point.x, point.y))
                    self.feeds.setdefault(rail, pin)
            self.instances[slot.instance].update(side=slot.side, slot=slot.index)

    def place_blocks(self):
        locations = {
            'controller': ('ramp_ctrl', 3, 300, 320),
            'comparator': ('COMPARATOR', 1, 630, 169),
            'sram': ('ZPDK45_SRAM_4X2', 0, 945, 410),
            'ldo': ('LDO', 0, 740, 375),
            'local_mom': ('LOCAL_MOM', 0, 760, 375),
        }
        boxes = {}

        def place(instance, master, turn, x, y):
            _, bounds = self.place(instance, master, turn, self.um(x), self.um(y))
            block_bounds(boxes, instance, bounds, self.die, self.frame.pitch)
            boxes[instance] = bounds

        for instance, (master, turn, x, y) in locations.items():
            place(instance, master, turn, x, y)
        downs = Counter()
        ups = Counter()
        for slot in self.slots:
            if not slot.pad or 'shifter' not in slot.pad:
                continue
            master = slot.pad['shifter']
            north = slot.side == 'north'
            if master == 'IO_DOWN':
                index = downs[slot.side]
                x, y = (460+26*index, 468+9*index) if north else (680+25*index, 90+13*index)
                downs[slot.side] += 1
            else:
                index = ups[slot.side]
                x = (1010, 1050)[index] if north else (110, 150, 190, 230, 270, 360)[index]
                y = 490 if north else 95
                ups[slot.side] += 1
            place('shift_'+slot.instance, master, 0, x, y)

    def wire(self):
        for net, pins in self.plan['internal_nets'].items():
            for pin in pins:
                self.bind(pin, net, route=True)
        for rail, pin in self.feeds.items():
            anchor = next(a for a in self.access[pin] if a[0] == CORE_METAL)
            self.routes_pins[rail].append((pin, anchor))
        for slot in self.slots:
            pad = slot.pad
            if pad is None or pad['direction'] == 'supply':
                continue
            port, direction = pad.get('net', slot.instance), pad['direction']
            pin = f"{slot.instance}.{pad['plate']}"
            if direction == 'open':
                self.bind(pin, port)
                self.plate_label(slot, port)
            elif pad['master'] == 'IO_ANA_IO':
                self.bind(pin, port, route=True,
                          anchor=next(a for a in self.access[pin] if a[0] == CORE_METAL))
                if direction == 'input':
                    self.bind(pad['target'], port, route=True)
            else:
                self.bind(pin, port)
                shift = 'shift_'+slot.instance
                _, _, pad_pin, io_pin, core_pin, _ = IO_RULES[direction]
                for rail in RAIL_NETS:
                    self.bind(f'{shift}.{rail}', rail, route=True)
                io_net, core_net = shifted_nets(port)
                self.bind(f'{slot.instance}.{pad_pin}', io_net, route=True)
                self.bind(f'{shift}.{io_pin}', io_net, route=True)
                self.bind(f'{shift}.{core_pin}', core_net, route=True)
                self.bind(pad['target'], core_net, route=True)

    def plate_label(self, slot, net):
        x, y = self.instances[slot.instance]['origin']
        trans = self.db.Trans(TURNS[slot.side], False, x, y)
        left, bottom, right, top = self.frame.plate_box
        point = trans*self.db.Point((left+right)//2, (bottom+top)//2)
        self.label(net, (PAD_METAL, point.x, point.y))

    def escape(self, pin, anchor):
        layer, x, y = anchor
        instance, port = pin.split('.')
        side = self.instances[instance].get('side')
        if side in ('north', 'south'):
            # Leave the metal3 return track before changing layers.
            return x, self.um(537 if side == 'north' else 63)
        if instance.startswith('shift_'):
            # The metal1 pin reaches the shifter's lower edge. Put the
            # top-level stack outside its closely spaced metal2 internals.
            return x, y-self.um(1)*3//2
        if instance == 'controller' and port not in ('VDD', 'VSS'):
            # Stagger the cuts where the metal3 endpoints are closer than
            # the metal5 channel's via pitch.
            return x, y-self.um(1+int(x//560 % 2))
        if instance == 'controller':
            # The rotated metal4 straps run horizontally. Give each its
            # own x coordinate while keeping the cut on the strap.
            return self.um(341 if port == 'VDD' else 337), y
        if instance == 'local_mom':
            # Rise outside the capacitor marker so the extraction sees only
            # the interdigitated finger stack across its width.
            return self.um(758 if port == 'A' else 763), y
        if instance == 'ldo':
            # Spread the closely spaced metal2 terminals before rising to
            # the global vertical metal5 channels.
            x = {'VIN': self.um(738), 'VOUT': self.um(737), 'IBIAS': self.um(751)}.get(port, x)
        return x, y

    def route(self):
        vertical, horizontal = 'metal5', 'metal6'
        # End the metal5 run close to each small gate load on an output
        # shifter. The metal6 trunk then continues to its driver.
        short_tracks = dict(zip(
            ('conv_ramp_en_core', 'conv_done_core', 'conv_d0_core', 'conv_d1_core',
             'conv_d2_core', 'conv_d3_core', 'sram_do0_core', 'sram_do1_core', 'conv_clk_core'),
            (96, 98, 100, 102, 104, 106, 487, 485, 253), strict=True,
        ))
        for index, (net, members) in enumerate(sorted(self.routes_pins.items())):
            track_y = self.um(short_tracks.get(net, 180+3*index))
            xs = []
            for pin, anchor in members:
                layer, x, y = anchor
                ex, ey = self.escape(pin, anchor)
                xs.append(ex)
                if (x, y) != (ex, ey):
                    self.routes.path(net, [(x, y), (ex, ey)], [layer], (layer, layer))
                self.routes.path(net, [(ex, ey), (ex, track_y)], [vertical], (layer, horizontal))
            self.routes.path(net, [(min(xs), track_y), (max(xs), track_y)],
                             [horizontal], (horizontal, horizontal))
        for shapes in self.routes.geometry.values():
            for layer, box in shapes:
                self.top.shapes(self.layer(layer)).insert(self.db.Box(*box))

    def netlist(self):
        # Declare terminals clockwise from the northwest corner, using the
        # first plate for each repeated supply. Wiring order is independent.
        ports = dict.fromkeys(slot.pad.get('net', slot.instance) for slot in self.slots if slot.pad)
        schematic = []
        for instance, record in self.instances.items():
            master = record['cell']
            pins = self.definitions[master.lower()][1]
            schematic.append(['X'+instance, *(self.bound[f'{instance}.{pin}'] for pin in pins), master])
        return cdl([*self.definitions.values(), (TOP, ports, schematic)])

    def record(self):
        count = Counter(row['cell'] for row in self.instances.values())
        master_devices = master_device_inventories(cdl(self.definitions.values()), count.keys())
        devices = {}
        blocks = {'ldo': ['LDO', 'LOCAL_MOM'], 'sram': ['ZPDK45_SRAM_4X2'],
                  'converter': ['COMPARATOR', 'ramp_ctrl']}
        ring = sorted(set(count)-{master for masters in blocks.values() for master in masters})
        for subsystem, masters in (blocks | {'ring': ring}).items():
            inventory = Counter()
            for master in masters:
                for model, quantity in master_devices[master].items():
                    inventory[model] += quantity * count[master]
            devices[subsystem] = dict(instances=sum(count[m] for m in masters),
                                      devices=sum(inventory.values()), by_model=dict(inventory))
        return dict(name=TOP, die_dbu=self.die, dbu_um=self.layout.dbu,
                    die_um=[n*self.layout.dbu for n in self.die],
                    slots_by_side=dict(Counter(s.side for s in self.slots if s.index >= 0 for _ in range(s.pitches))),
                    supply_pad_counts={master: count[master] for master in SUPPLIES},
                    instances=dict(self.instances), instance_counts=dict(count), subsystems=devices,
                    master_devices=master_devices,
                    open_pins=self.plan['open_pins'], bound_pins=self.bound, routes=self.routes.geometry,
                    route_ends={pin: (anchor[0], *self.escape(pin, anchor))
                                for members in self.routes_pins.values() for pin, anchor in members})


def assemble(plan, sources, out):
    start = monotonic()
    die = Die(plan, sources)
    die.place_ring()
    die.place_blocks()
    die.wire()
    die.route()
    generated = die.netlist()
    record = die.record()
    out.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=out.parent, prefix='assembly-') as temporary:
        stage = Path(temporary)/'die'
        stage.mkdir()
        gds, top_cdl = stage/'top.gds', stage/'top.cdl'
        write_gds(die.layout, gds)
        top_cdl.write_text(generated)
        record['sha256'] = {path.name: sha(path) for path in (gds, top_cdl)}
        stage.rename(out)
    record['assembly_wall_seconds'] = round(monotonic()-start, 3)
    record['assembly_peak_rss_kib'] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return record


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', required=True, type=Path)
    parser.add_argument('--pdk', default=PDK, type=Path)
    parser.add_argument('--controller', type=Path, help='Reuse the routed ramp_ctrl flow outputs')
    args = parser.parse_args()
    if args.out.exists():
        parser.error('The output directory already exists')
    args.out.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=args.out.parent, prefix='views-') as directory:
        work = Path(directory)
        sources, timing = stage_views(work, args.pdk, controller=args.controller)
        stage = work/'die'
        record = assemble(read_plan(), sources, stage)
        record['controller_wait4'] = timing
        (stage/'placement.json').write_text(json.dumps(record, indent=2, allow_nan=False)+'\n')
        stage.rename(args.out)


if __name__ == '__main__':
    main()
