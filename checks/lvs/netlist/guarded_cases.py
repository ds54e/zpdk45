# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Connected MOS circuits compared through the public command in both forms."""
from copy import deepcopy
from decimal import Decimal

from checks.lvs.devices.fixtures import shifted, write_layout
from checks.lvs.mult import fixtures as mult
from checks.lvs.netlist.mos_cases import spice
from generators.klayout import netlist_ref
from generators.pcells import via_stack
from generators.pcells.tapvia import Inputs


def circuit(name, entries):
    """Join contacted islands using separate M3 escapes, M4 drops and M5 buses.

    Each entry is (polarity, W per finger, L, NF, M, D/G/S/B nets). Copies
    are real parallel islands, each with its own contacts and gate geometry.
    """
    inputs = Inputs()
    pitch = int(2000/inputs.dbu_nm)
    wire = int(max(inputs.rule('METAL'+str(k)+'.1') for k in (3, 4, 5)))
    shapes, endpoints, devices, escapes = [], {}, [], []
    def via(bottom, top, x, y):
        # Take the required upper portion of a contract-generated via stack.
        first = int(bottom.removeprefix('metal'))
        layers = {inputs.layers['metal'+str(k)]['gds_layer'] for k in range(first, top+1)}
        layers |= {inputs.layers['via'+str(k)]['gds_layer'] for k in range(first, top)}
        stack = via_stack(bottom='metal1', top=top, rows=1, columns=1)
        shapes.extend(shifted([r for r in stack if r.layer in layers], x, y))
    offset = 0
    for index, (kind, w, length, nf, m, nets) in enumerate(entries):
        parameters = dict(W=w, L=length, NF=nf, M=m)
        island = mult.fixture(dict(id='ISLAND', device=kind, parameters=parameters))
        dx = offset-min(r.x1 for r in island['shapes'])
        shapes.extend(shifted(island['shapes'], dx))
        right = max(r.x2 for r in island['shapes'])+dx
        for pin, (terminal, net) in enumerate(zip(('D', 'G', 'S', 'B'), nets)):
            layer, _, x, y = next(row for row in island['labels'] if row[1] == terminal)
            x += dx
            # Label positions are within the conductor, on the technology grid.
            escape = right+(pin+1)*pitch
            via(layer, 3, x, y)
            route = inputs.rectangle('metal3', (x, y, escape+wire, y+wire))
            shapes.append(route)
            escapes.append(route)
            endpoints.setdefault(net, []).append((escape, y))
        offset = right+6*pitch
        devices.append(dict(name='M'+str(index), device=kind, parameters=parameters,
                            terminals=dict(zip(('D', 'G', 'S', 'B'), nets))))
    upper = max(r.y2 for r in shapes)+2*pitch
    labels = []
    for index, (net, points) in enumerate(endpoints.items()):
        bus = upper+index*pitch
        for x, y in points:
            via('metal3', 4, x, y)
            shapes.append(inputs.rectangle('metal4', (x, y, x+wire, bus+wire)))
            via('metal4', 5, x, bus)
        left, right = min(x for x, _ in points), max(x for x, _ in points)
        shapes.append(inputs.rectangle('metal5', (left, bus, right+wire, bus+wire)))
        labels.append(('metal5', net, left+int(inputs.grid), bus+int(inputs.grid)))
    reference = dict(schema_version=2, circuit=name,
                     expected_nets=[[net] for net in endpoints], devices=devices)
    return dict(name=name, shapes=shapes, labels=labels, reference=reference, escapes=escapes)


def baselines():
    inverter = [('nfet_core', 1000, 50, 1, 1, ('Y', 'A', 'VSS', 'VSS')),
                ('pfet_core', 2000, 50, 1, 1, ('Y', 'A', 'VDD', 'VDD'))]
    mirror = [('nfet_core', 1000, 100, 1, 1, ('REF', 'REF', 'VSS', 'VSS')),
              ('nfet_core', 1000, 100, 1, 1, ('OUT', 'REF', 'VSS', 'VSS'))]
    multiplied = [('nfet_core', 1000, 100, 4, 3, ('Y', 'A', 'VSS', 'VSS')),
                  ('pfet_core', 2000, 100, 2, 2, ('Y', 'A', 'VDD', 'VDD'))]
    return [circuit(name, entries) for name, entries in
            [('INVERTER', inverter), ('MIRROR', mirror), ('COPIES', multiplied)]]


def guarded(case):
    lines = spice(case).splitlines()
    models = {c['spice_model'] for c in netlist_ref.contracts()}
    for index, line in enumerate(lines):
        words = line.split()
        if words and words[0].startswith('M'):
            assert words[5] in models
            words[0] = 'X'+words[0]
            words[5] += '_x'
            lines[index] = ' '.join(words)
    return '\n'.join(lines)+'\n'


def hierarchical(text, name):
    return (text.replace('.subckt '+name+' ', '.subckt LEAF ') +
            '.subckt '+name+' '+text.splitlines()[0].split(' ', 2)[2]+'\n'+
            'Xcell '+text.splitlines()[0].split(' ', 2)[2]+' LEAF\n.ends\n')


def registered_cases():
    """Six matching flat references and six distinct guarded circuit faults."""
    cases = baselines()
    rows = []
    for case in cases:
        for form, renderer in [('direct', spice), ('guarded', guarded)]:
            rows.append((case['name'].lower()+'_'+form, case, renderer(case), 0, None))
    inv, mirror, copies = cases
    opened = dict(inv, shapes=[r for r in inv['shapes'] if r != inv['escapes'][0]])
    rows.append(('open', opened, guarded(inv), 1, None))
    for name, base, mutate in [
            ('drain_gate', mirror, lambda d: d[1]['terminals'].update(D='REF', G='OUT')),
            ('width', inv, lambda d: d[0]['parameters'].update(W=Decimal(1000)+
                Decimal(netlist_ref.namespace()['exact_nm'](netlist_ref.namespace()['MOS_SPEC']['grid_dbu'])))),
            ('nf', copies, lambda d: d[0]['parameters'].update(NF=2, W=2000)),
            ('m', copies, lambda d: d[0]['parameters'].update(M=2)),
            ('polarity', inv, lambda d: d[1].update(device='nfet_core'))]:
        changed = deepcopy(base)
        mutate(changed['reference']['devices'])
        rows.append((name, base, guarded(changed), 1, None))
    return rows


def mode_cases():
    """Direct/guarded pairs and a pin fault through hierarchy and routed LVS."""
    base = baselines()[0]
    rows = []
    for mode in ('netlist', 'routed-netlist'):
        for form, renderer in [('direct', spice), ('guarded', guarded)]:
            text = hierarchical(renderer(base), base['name'])
            rows.append((mode+'_'+form, base, text, 0, None, mode))
        changed = deepcopy(base)
        changed['reference']['devices'][0]['terminals'].update(D='A', G='Y')
        text = hierarchical(guarded(changed), base['name'])
        rows.append((mode+'_drain_gate', base, text, 1, None, mode))
    return rows


def routed_dimension_cases():
    """A grid step in either dimension is below the former relative tolerance."""
    base = circuit('DIMENSIONS', [
        ('nfet_core', 1000, 1000, 1, 1, ('Y', 'A', 'VSS', 'VSS')),
        ('pfet_core', 1000, 1000, 1, 1, ('Y', 'A', 'VDD', 'VDD'))])
    helper = netlist_ref.namespace()
    step = Decimal(helper['exact_nm'](helper['MOS_SPEC']['grid_dbu']))
    rows = []
    for form, renderer in [('direct', spice), ('guarded', guarded)]:
        rows.append(('dimensions_'+form, base, renderer(base), 0, None, 'routed-netlist'))
        for key in ('W', 'L'):
            changed = deepcopy(base)
            changed['reference']['devices'][0]['parameters'][key] += step
            rows.append(('dimensions_'+form+'_'+key, base, renderer(changed), 1, None, 'routed-netlist'))
    return rows
