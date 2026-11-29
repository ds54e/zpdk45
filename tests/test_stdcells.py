# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Pure-Python architecture, range and circuit checks (no KLayout needed)."""
from dataclasses import asdict, replace
from fractions import Fraction
import itertools
import json
from pathlib import Path
import random
import tempfile
import unittest

from generators.digital.stdcells import architecture
from generators.digital.stdcells.generate import NAMES, abut, build, cdl, negative, topology
from generators.klayout.netlist_ref import parse
from generators.pcells.tapvia import Inputs, ROOT


def assert_device_structure(case, cell, *, inputs=None):
    """Check paired gate columns, drawn gate length and implant enclosure."""
    if not cell.devices:
        return
    i = Inputs() if inputs is None else inputs
    active = [r for r in cell.rectangles if r.layer == i.layers['active']['gds_layer']]
    poly = [r for r in cell.rectangles if r.layer == i.layers['poly']['gds_layer']]
    expected_length = i.rule('POLY.1')
    columns = {y: set() for y in sorted({a.y1 for a in active})}
    for a, p in itertools.product(active, poly):
        if a.x1 < p.x1 < p.x2 < a.x2 and p.y1 < a.y1 < a.y2 < p.y2:
            length = p.x2 - p.x1
            case.assertEqual(length, expected_length,
                             f'{cell.name} drawn gate length is {length} dbu, '
                             f'expected {expected_length} dbu')
            columns[a.y1].add(p.x1)
    case.assertEqual(len(columns), 2)
    lower, upper = columns.values()
    case.assertEqual(lower, upper)
    case.assertEqual(len(lower), len(cell.devices)//2)
    margin = i.rule('IMPLANT.1')
    for a in active:
        layer = 'nimplant' if a.y1 < cell.height/2 else 'pimplant'
        case.assertTrue(any(r.x1 <= a.x1-margin and r.x2 >= a.x2+margin
                            and r.y1 <= a.y1-margin and r.y2 >= a.y2+margin
                            for r in cell.rectangles if r.layer == i.layers[layer]['gds_layer']))


class StdCells(unittest.TestCase):





    def test_standalone_logic_has_no_tap_and_setup_result_is_inconclusive(self):
        i=Inputs()
        def tap_active(cell):
            active=[r for r in cell.rectangles if r.layer==i.layers['active']['gds_layer']]
            poly=[r for r in cell.rectangles if r.layer==i.layers['poly']['gds_layer']]
            self.assertTrue(active)
            return [a for a in active if not any(
                max(a.x1,p.x1)<min(a.x2,p.x2) and max(a.y1,p.y1)<min(a.y2,p.y2)
                for p in poly)]
        for name in ('INV_X1','NAND2_X1','DFF_X1'):
            with self.subTest(cell=name):
                self.assertEqual(tap_active(build(name)),[],
                                 'Bare logic active must all be poly-crossed device active')
                self.assertEqual(len(tap_active(abut(build(name)))),2,
                                 'The abutting tap cell must add n-well and p-well tap active')



    def assert_implant_contact_clearance(self, cell, *, inputs=None):
        i = Inputs() if inputs is None else inputs
        margin = i.rule('IMPLANT.2')
        implants=[r for r in cell.rectangles
                  if r.layer in (i.layers['nimplant']['gds_layer'],
                                 i.layers['pimplant']['gds_layer'])]
        contacts=[r for r in cell.rectangles if r.layer==i.layers['contact']['gds_layer']]
        for implant,contact in itertools.product(implants,contacts):
            enclosed=(implant.x1+margin<=contact.x1 and contact.x2<=implant.x2-margin
                      and implant.y1+margin<=contact.y1 and contact.y2<=implant.y2-margin)
            dx=max(implant.x1-contact.x2,contact.x1-implant.x2,0)
            dy=max(implant.y1-contact.y2,contact.y1-implant.y2,0)
            self.assertTrue(enclosed or dx*dx+dy*dy>=margin*margin,
                            'Contact must be enclosed by or separated from implant by IMPLANT.2')

    def assert_field_poly_clearance(self, cell, *, inputs=None):
        i = Inputs() if inputs is None else inputs
        margin = i.rule('POLY.5')
        active=[r for r in cell.rectangles if r.layer==i.layers['active']['gds_layer']]
        poly=[r for r in cell.rectangles if r.layer==i.layers['poly']['gds_layer']]
        for a,p in itertools.product(active,poly):
            if max(a.x1,p.x1)<min(a.x2,p.x2) and max(a.y1,p.y1)<min(a.y2,p.y2):
                continue  # This rectangle includes an intended channel.
            dx=max(a.x1-p.x2,p.x1-a.x2,0)
            dy=max(a.y1-p.y2,p.y1-a.y2,0)
            self.assertGreaterEqual(dx*dx+dy*dy,margin*margin,'POLY.5 field branch clearance')

    def test_field_poly_clearance_negative(self):
        i=Inputs(); cell=build('DFF_X1')
        active=[r for r in cell.rectangles if r.layer==i.layers['active']['gds_layer']]
        p_bottom=max(r.y1 for r in active)
        branch=next(r for r in cell.rectangles if r.layer==i.layers['poly']['gds_layer']
                    and r.y2==p_bottom-i.rule('POLY.5'))
        # Restore the extra 20 nm of the first metal1-only DFF attempt.
        broken=replace(cell,rectangles=tuple(replace(r,y2=r.y2+8*int(i.grid))
                                            if r is branch else r for r in cell.rectangles))
        self.assert_field_poly_clearance(cell)
        with self.assertRaisesRegex(AssertionError,'POLY.5'):
            self.assert_field_poly_clearance(broken)

    def assert_cell_routing_layers(self, cell, *, inputs=None, routing_layers=None):
        i = Inputs() if inputs is None else inputs
        if routing_layers is None:
            routing_layers = architecture.load()['routing_layers']
        self.assertEqual(routing_layers,['metal1'])
        forbidden={entry['gds_layer'] for name,entry in i.layers.items()
                   if name.startswith('via') or (name.startswith('metal') and name!='metal1')}
        self.assertFalse(any(r.layer in forbidden for r in cell.rectangles+cell.pins),
                         'Cell uses a routing layer above metal1')
        self.assertFalse(any(layer in forbidden for layer,_,_,_,_ in cell.labels))

    def test_metal1_only_cells_and_abutments(self):
        for name in NAMES:
            self.assert_cell_routing_layers(build(name))
            self.assert_cell_routing_layers(abut(build(name)))

    def test_metal1_only_negative(self):
        i=Inputs(); cell=abut(build('INV_X1'))
        injected=i.rectangle('metal2',(0,0,i.rule('METAL2.1'),i.rule('METAL2.1')))
        with self.assertRaisesRegex(AssertionError,'above metal1'):
            self.assert_cell_routing_layers(replace(cell,rectangles=cell.rectangles+(injected,)))

    def test_shared_gate_columns(self):
        i=Inputs()
        for name,count in [('INV_X1',1),('NAND2_X1',2),('DFF_X1',9)]:
            cell=build(name)
            active=[r for r in cell.rectangles if r.layer==i.layers['active']['gds_layer']]
            poly=[r for r in cell.rectangles if r.layer==i.layers['poly']['gds_layer']]
            columns=[]
            for band in (min(r.y1 for r in active),max(r.y1 for r in active)):
                columns.append({p.x1 for a in active if a.y1==band for p in poly
                                if a.x1<p.x1<p.x2<a.x2 and p.y1<a.y1 and p.y2>a.y2})
            self.assertEqual(columns[0],columns[1])
            self.assertEqual(len(columns[0]),count)
            self.assertTrue(all(x*i.dbu_nm % architecture.load()['gate_pitch_nm']==0
                                for x in columns[0]))
            if name=='NAND2_X1':
                a,b=sorted(columns[0])
                self.assertEqual((b-a)*i.dbu_nm,architecture.load()['gate_pitch_nm'])

    def test_drawn_gate_length_controls(self):
        i = Inputs()
        cell = build('INV_X1')
        assert_device_structure(self, cell, inputs=i)
        active = [r for r in cell.rectangles if r.layer == i.layers['active']['gds_layer']]
        gate = next(r for r in cell.rectangles if r.layer == i.layers['poly']['gds_layer']
                    and all(a.x1 < r.x1 < r.x2 < a.x2 and r.y1 < a.y1 < a.y2 < r.y2
                            for a in active))
        expected = i.rule('POLY.1')
        for delta in (int(i.grid), -int(i.grid)):
            with self.subTest(delta=delta):
                broken = replace(cell, rectangles=tuple(
                    replace(r, x2=r.x2 + delta) if r is gate else r for r in cell.rectangles))
                measured = gate.x2 - gate.x1 + delta
                diagnostic = f'{cell.name} drawn gate length is {measured} dbu, expected {expected} dbu'
                with self.assertRaisesRegex(AssertionError, diagnostic):
                    assert_device_structure(self, broken, inputs=i)

    def test_architecture_and_stale_data(self):
        a=architecture.load()
        self.assertEqual(a['gate_pitch_nm'],190)
        self.assertEqual(a['gate_pitch_grid_steps'],76)
        self.assertEqual(a['row_height_nm'],1400)
        self.assertEqual(a['contact_to_gate_nm'],37.5)
        self.assertEqual(a['opposite_active_gap_nm'],335)
        self.assertEqual(a['sd_metal_width_nm'],65)
        self.assertEqual(a['sd_metal_end_enclosure_nm'],35)
        # Deliberately alter a source rule: a stale copied architecture refuses.
        with tempfile.TemporaryDirectory() as d:
            root=Path(d); (root/'tech').mkdir()
            for p in (ROOT/'tech').glob('*.json'):
                (root/'tech'/p.name).write_bytes(p.read_bytes())
            path=root/'tech/rules.json'; doc=json.loads(path.read_text())
            next(r for r in doc['rules'] if r['id']=='POLY.2')['value']+=5
            path.write_text(json.dumps(doc))
            self.assertEqual(architecture.derive(root)['gate_pitch_nm'],195)
            with self.assertRaises(ValueError): architecture.load(root)

    def test_deterministic_grid_and_bounds(self):
        i=Inputs(); grid=int(i.grid)
        for name in NAMES:
            c=build(name)
            self.assertEqual(c.canonical_bytes(),build(name).canonical_bytes())
            self.assertEqual(c.height,2800)
            self.assertEqual(c.width % 380,0)
            for r in c.rectangles+c.pins:
                self.assertTrue(all(v%grid==0 for v in (r.x1,r.y1,r.x2,r.y2)))
                self.assertTrue(0<=r.x1<r.x2<=c.width)
                self.assertTrue(0<=r.y1<r.y2<=c.height)
            self.assertTrue(all(x%grid==y%grid==0 for _,_,_,x,y in c.labels))
            self.assertTrue(all(r.layer==11 and r.datatype==2 for r in c.pins))
            self.assertEqual(abut(c).width,c.width+build('TAPCELL_X1').width)

    def test_template_full_range(self):
        rng=random.Random(790045)
        points=set(itertools.product((115,250),repeat=2))
        # Every supported grid point on each W axis, plus seeded joint points.
        points.update((115+k*2.5,200) for k in range(55))
        points.update((200,115+k*2.5) for k in range(55))
        points.update((rng.randrange(46,101)*2.5,rng.randrange(46,101)*2.5) for _ in range(24))
        for name in NAMES:
            for wn,wp in sorted(points):
                c=build(name,Wn=wn,Wp=wp)
                assert_device_structure(self, c)
                self.assert_implant_contact_clearance(c)
                self.assert_field_poly_clearance(c)
                self.assert_cell_routing_layers(c)
                self.assertEqual(c.canonical_bytes(),build(name,Wn=wn,Wp=wp).canonical_bytes())
                if c.devices:
                    parse(cdl(c),name)
                    i=Inputs(); margin=i.rule('IMPLANT.1')
                    active=[r for r in c.rectangles if r.layer==i.layers['active']['gds_layer']]
                    for a in active:
                        layer='nimplant' if a.y1<1400 else 'pimplant'
                        implant=[r for r in c.rectangles if r.layer==i.layers[layer]['gds_layer']]
                        self.assertTrue(any(r.x1<=a.x1-margin and r.x2>=a.x2+margin
                                            and r.y1<=a.y1-margin and r.y2>=a.y2+margin
                                            for r in implant),'Implant must enclose every active gate at all W points')

    def test_implant_contact_clearance_negative(self):
        # Restore the old nMOS gate contact at 540 nm: only 20 nm above
        # the implant, below IMPLANT.2. Exercise the range checker itself.
        i=Inputs(); cell=build('INV_X1')
        implant=next(r for r in cell.rectangles if r.layer==i.layers['nimplant']['gds_layer'])
        contact=next(r for r in cell.rectangles
                     if r.layer==i.layers['contact']['gds_layer'] and r.y1>implant.y2)
        bottom=implant.y2+i.rule('IMPLANT.2')-2*i.grid
        broken=replace(cell,rectangles=tuple(
            replace(r,y1=int(bottom),y2=int(bottom+r.y2-r.y1)) if r is contact else r
            for r in cell.rectangles))
        self.assert_implant_contact_clearance(cell)
        with self.assertRaisesRegex(AssertionError,'IMPLANT.2'):
            self.assert_implant_contact_clearance(broken)

    def test_fail_closed_contract_and_envelope(self):
        for key in ('Wn','Wp'):
            for value in (87.5,90,112.5,252.5,20000,20002.5,116,True,float('nan'),float('inf')):
                with self.subTest(key=key,value=value), self.assertRaises(ValueError):
                    build('INV_X1',**{key:value})
        for length in (47.5,52.5,20000,20002.5,51,True):
            with self.assertRaises(ValueError): build('INV_X1',L=length)
        for pitch in (187.5,192.5,190.1,True,'190'):
            with self.assertRaises(ValueError): build('NAND2_X1',pitch=pitch)
        with self.assertRaises(ValueError): build('UNKNOWN')

    def test_cdl_nets_and_device_counts(self):
        for name,count in [('INV_X1',2),('NAND2_X1',4),('DFF_X1',18)]:
            c=build(name); spec,ignored=parse(cdl(c),name)
            self.assertEqual(len(spec['devices']),count)
            self.assertEqual(ignored,[])
            nets={n for row in c.devices for n in row[2:6]}
            self.assertEqual(nets,{text for _,_,text,_,_ in c.labels})
            self.assertEqual(cdl(c).count('.subckt '),1)
        # Exact template topology is independently checked below, rather than
        # comparing two outputs of the same generator.
        ports,rows=topology('DFF_X1')
        self.assertEqual(ports,('D','CLK','Q','VDD','VSS'))
        self.assertEqual(len(rows),18)

    def test_switch_level_logic_and_dff_hold(self):
        def settle(rows,values,old=None):
            nets=sorted({n for row in rows for n in row[2:]}-values.keys()-{'VDD','VSS'})
            candidates=[]
            for bits in itertools.product((0,1),repeat=len(nets)):
                state=dict(zip(nets,bits),**values,VDD=1,VSS=0)
                if 'CLK' in values:
                    held='Q' if values['CLK']==0 else 'MF'
                    if state[held]!=(old or {}).get(held,0): continue
                if all(state[d]==state[src] for _,pol,d,g,src in rows
                       if state[g]==(1 if pol=='n' else 0)):
                    candidates.append(state)
            self.assertTrue(candidates,'No stable switch state')
            # A NAND internal series node can float when both nMOS are off.
            # Require the observable output to agree across every stable state.
            out='Q' if 'CLK' in values else 'Y'
            self.assertEqual(len({c[out] for c in candidates}),1)
            return candidates[0]
        for a,b in itertools.product((0,1),repeat=2):
            self.assertEqual(settle(topology('INV_X1')[1],{'A':a})['Y'],1-a)
            self.assertEqual(settle(topology('NAND2_X1')[1],{'A':a,'B':b})['Y'],1-(a&b))
        rows=topology('DFF_X1')[1]
        state={}
        for data in (0,1,0,0,1,1,0):
            state=settle(rows,{'CLK':0,'D':data},state)
            state=settle(rows,{'CLK':1,'D':data},state)
            self.assertEqual(state['Q'],data)
            state=settle(rows,{'CLK':1,'D':1-data},state)
            self.assertEqual(state['Q'],data)

    def test_controls_are_local(self):
        nand=abut(build('NAND2_X1'))
        broken=negative(nand,'missing_drain')
        self.assertEqual(len(broken.rectangles),len(nand.rectangles)-1)
        changed=negative(nand,'poly_spacing')
        diff=[(a,b) for a,b in zip(nand.rectangles,changed.rectangles) if a!=b]
        self.assertEqual(len(diff),1)
        self.assertEqual(diff[0][0].x1-diff[0][1].x1,5)
        self.assertEqual(changed.labels,nand.labels)
        dff=abut(build('DFF_X1'))
        m1=negative(dff,'m1_spacing')
        self.assertEqual(m1.rectangles[:-1],dff.rectangles)
        self.assertEqual(m1.rectangles[-1].x2,-125)






class C1Cells(unittest.TestCase):
    assert_implant_contact_clearance = StdCells.assert_implant_contact_clearance
    assert_field_poly_clearance = StdCells.assert_field_poly_clearance
    assert_cell_routing_layers = StdCells.assert_cell_routing_layers

    def test_c1_inventory_topology_and_truth_tables(self):
        from generators.digital.stdcells.generate import C1_NAMES, FILLERS
        self.assertEqual(NAMES, ('INV_X1','NAND2_X1','DFF_X1','TAPCELL_X1'))
        self.assertEqual(len(C1_NAMES), 8)
        functions = {'NOR2_X1':lambda a,b: not(a or b),
                     'AOI21_X1':lambda a1,a2,b: not((a1 and a2) or b),
                     'OAI21_X1':lambda a1,a2,b: not((a1 or a2) and b)}
        for name, function in functions.items():
            ports, rows = topology(name)
            for bits in itertools.product((0,1), repeat=len(ports)-3):
                fixed = dict(zip(ports[:-3], bits), VDD=1, VSS=0)
                nets = sorted({n for r in rows for n in r[2:]} - fixed.keys())
                states = []
                for internal in itertools.product((0,1), repeat=len(nets)):
                    values = dict(fixed, **dict(zip(nets, internal)))
                    if all(values[d]==values[src] for _,pol,d,g,src in rows
                           if values[g] == (pol=='n')):
                        states.append(values['Y'])
                self.assertTrue(states)
                self.assertEqual(set(states), {int(function(*bits))})
        for name in C1_NAMES:
            cell = build(name); ports, rows = topology(name)
            self.assertEqual(cdl(cell).count('.subckt '), 1)
            self.assertEqual([(d[0], 'n' if d[1]=='nfet_core' else 'p', *d[2:5])
                              for d in cell.devices], list(rows))
            self.assertEqual(cdl(cell).splitlines()[1].split()[2:], list(ports))
            if name in FILLERS:
                self.assertEqual(cell.width, int(name[-1])*380)
                self.assertEqual((cell.devices, ports), ((), ('VDD','VSS')))
                allowed = {Inputs().layers[l]['gds_layer'] for l in
                           ('metal1','nwell','pwell','nimplant','pimplant')}
                self.assertTrue(all(r.layer in allowed for r in cell.rectangles))
                self.assertEqual(len(cell.pins), 2)
            else:
                parse(cdl(cell), name)
        for name in ('TIEHI','TIELO'):
            ports, rows = topology(name)
            self.assertEqual(ports, ('Y','VDD','VSS'))
            self.assertTrue(all(r[3] not in ('VDD','VSS') for r in rows))
            self.assertEqual(sum(d==g for _,_,d,g,_ in rows), 1)
            diode = next(r for r in rows if r[2]==r[3])
            self.assertEqual((diode[1],diode[4]), ('n','VSS') if name=='TIEHI' else ('p','VDD'))
            self.assertEqual(rows[0][3],rows[1][3])

    def assert_c1_geometry(self, wn, wp):
        from generators.digital.stdcells.generate import C1_NAMES
        from generators.digital.stdcells.lef import generate
        from test_cell_lef import check_lef
        cells = tuple(build(n,Wn=wn,Wp=wp) for n in C1_NAMES[:5])
        for cell in cells:
            assert_device_structure(self, cell)
            self.assert_implant_contact_clearance(cell)
            self.assert_field_poly_clearance(cell)
            self.assert_cell_routing_layers(cell)
            self.assertEqual(cell.canonical_bytes(),build(cell.name,Wn=wn,Wp=wp).canonical_bytes())
            i=Inputs()
            active=[r for r in cell.rectangles if r.layer==i.layers['active']['gds_layer']]
            poly=[r for r in cell.rectangles if r.layer==i.layers['poly']['gds_layer']]
            for area in active:
                gates=[r for r in poly if max(r.x1,area.x1)<min(r.x2,area.x2)
                       and r.y1<area.y1<area.y2<r.y2]
                self.assertEqual(len(gates),1)
                self.assertEqual(sum(r.x1==gates[0].x1 for r in poly
                                     if r.y1<min(a.y1 for a in active)
                                     and r.y2>max(a.y2 for a in active)),1)
            self.assertTrue(all(0<=r.x1<r.x2<=cell.width and 0<=r.y1<r.y2<=cell.height
                                and all(v%i.grid==0 for v in (r.x1,r.y1,r.x2,r.y2))
                                for r in cell.rectangles+cell.pins))
        check_lef(generate(cells),cells)

    def test_c1_full_template_envelope(self):
        rng = random.Random(1200045)
        axis = [Fraction(115)+Fraction(5,2)*j for j in range(55)]
        points = set(itertools.product((115,250), repeat=2))
        points.update((w,200) for w in axis); points.update((200,w) for w in axis)
        points.update((rng.choice(axis),rng.choice(axis)) for _ in range(32))
        for wn,wp in sorted(points):
            self.assert_c1_geometry(wn,wp)

    def test_c1_default_corners_and_invalid_parameters(self):
        from generators.digital.stdcells.generate import C1_NAMES
        for wn,wp in sorted(set(itertools.product((115,250),repeat=2)) | {(200,200)}):
            self.assert_c1_geometry(wn,wp)
        for name in C1_NAMES:
            for key in ('Wn','Wp'):
                for bad in (112.5,252.5,116,True,float('nan'),float('inf')):
                    with self.assertRaises(ValueError): build(name,**{key:bad})
            with self.assertRaises(ValueError): build(name,L=52.5)



class C2Cells(unittest.TestCase):
    assert_implant_contact_clearance = StdCells.assert_implant_contact_clearance
    assert_field_poly_clearance = StdCells.assert_field_poly_clearance
    assert_cell_routing_layers = StdCells.assert_cell_routing_layers

    def test_c2_topology_truth_tables_and_static_outputs(self):
        from generators.digital.stdcells.generate import C2_NAMES
        functions = {'BUF_X1':lambda a:a, 'AND2_X1':lambda a,b:a and b,
                     'OR2_X1':lambda a,b:a or b, 'XOR2_X1':lambda a,b:a ^ b,
                     'MUX2_X1':lambda a,b,s:b if s else a}
        self.assertEqual(C2_NAMES, tuple(functions))
        for name, function in functions.items():
            ports, rows = topology(name)
            self.assertEqual(len(rows)%2, 0)
            for n,p in zip(rows[::2],rows[1::2]):
                self.assertEqual((n[1],p[1],n[3]), ('n','p',p[3]))
            # Enumerate every consistent switch state, including floating series
            # nodes. Y must have exactly one supply path and no input path.
            for bits in itertools.product((0,1),repeat=len(ports)-3):
                fixed=dict(zip(ports[:-3],bits),VDD=1,VSS=0)
                nets=sorted({n for r in rows for n in r[2:]}-fixed.keys())
                states=[]
                for internal in itertools.product((0,1),repeat=len(nets)):
                    values=dict(fixed,**dict(zip(nets,internal)))
                    on=[(d,s) for _,pol,d,g,s in rows if values[g]==(pol=='n')]
                    if not all(values[d]==values[s] for d,s in on): continue
                    reached={'Y'}
                    while True:
                        more={b for a,b in on+[(s,d) for d,s in on] if a in reached}
                        if more<=reached: break
                        reached |= more
                    expected=int(function(*bits))
                    self.assertEqual(reached & {'VDD','VSS'}, {'VDD' if expected else 'VSS'})
                    self.assertFalse(reached & fixed.keys()-{'VDD','VSS'})
                    states.append(values['Y'])
                self.assertTrue(states)
                self.assertEqual(set(states),{int(function(*bits))})
            cell=build(name)
            self.assertEqual([(d[0],'n' if d[1]=='nfet_core' else 'p',*d[2:5])
                              for d in cell.devices], rows)
            self.assertEqual({n for d in cell.devices for n in d[2:6]},
                             {text for _,_,text,_,_ in cell.labels})
            parse(cdl(cell),name)

    def assert_c2_geometry(self, wn, wp):
        from generators.digital.stdcells.generate import C2_NAMES
        from generators.digital.stdcells.lef import generate
        from test_cell_lef import check_lef
        cells=tuple(build(n,Wn=wn,Wp=wp) for n in C2_NAMES)
        for c in cells:
            self.assert_implant_contact_clearance(c)
            self.assert_field_poly_clearance(c)
            self.assert_cell_routing_layers(c)
            self.assertEqual(c.canonical_bytes(),build(c.name,Wn=wn,Wp=wp).canonical_bytes())
            i=Inputs()
            self.assertTrue(all(0<=r.x1<r.x2<=c.width and 0<=r.y1<r.y2<=c.height
                                and all(v%i.grid==0 for v in (r.x1,r.y1,r.x2,r.y2))
                                for r in c.rectangles+c.pins))
            active=[r for r in c.rectangles if r.layer==i.layers['active']['gds_layer']]
            poly=[r for r in c.rectangles if r.layer==i.layers['poly']['gds_layer']]
            columns=[]
            for y in sorted({a.y1 for a in active}):
                columns.append({p.x1 for a in active if a.y1==y for p in poly
                                if a.x1<p.x1<p.x2<a.x2 and p.y1<a.y1<a.y2<p.y2})
            self.assertEqual(columns[0],columns[1])
            self.assertEqual(len(columns[0]),len(c.devices)//2)
            for a in active:
                layer='nimplant' if a.y1<c.height/2 else 'pimplant'
                margin=i.rule('IMPLANT.1')
                self.assertTrue(any(r.x1<=a.x1-margin and r.x2>=a.x2+margin
                                    and r.y1<=a.y1-margin and r.y2>=a.y2+margin
                                    for r in c.rectangles if r.layer==i.layers[layer]['gds_layer']))
            parse(cdl(c),c.name)
        check_lef(generate(cells),cells)

    def test_c2_full_template_envelope(self):
        rng=random.Random(1210045)
        axis=[Fraction(115)+Fraction(5,2)*j for j in range(55)]
        points=set(itertools.product((115,250),repeat=2))
        points.update((w,200) for w in axis); points.update((200,w) for w in axis)
        points.update((rng.choice(axis),rng.choice(axis)) for _ in range(32))
        for wn,wp in sorted(points):
            self.assert_c2_geometry(wn,wp)

    def test_c2_default_corners_and_invalid_parameters(self):
        from generators.digital.stdcells.generate import C2_NAMES
        for wn,wp in sorted(set(itertools.product((115,250),repeat=2)) | {(200,200)}):
            self.assert_c2_geometry(wn,wp)
        for name in C2_NAMES:
            for key in ('Wn','Wp'):
                for bad in (87.5,112.5,252.5,20002.5,116,True,float('nan'),float('inf')):
                    with self.assertRaises(ValueError): build(name,**{key:bad})
            for length in (47.5,52.5,51,True):
                with self.assertRaises(ValueError): build(name,L=length)
            for pitch in (187.5,192.5,190.1,True):
                with self.assertRaises(ValueError): build(name,pitch=pitch)



class C3Cells(unittest.TestCase):
    assert_implant_contact_clearance = StdCells.assert_implant_contact_clearance
    assert_field_poly_clearance = StdCells.assert_field_poly_clearance
    assert_cell_routing_layers = StdCells.assert_cell_routing_layers

    def test_c3_topology_truth_tables_and_static_outputs(self):
        from generators.digital.stdcells.generate import C3_NAMES
        functions = {'NAND3_X1':lambda a,b,c:not(a and b and c),
                     'NOR3_X1':lambda a,b,c:not(a or b or c),
                     'AOI22_X1':lambda a1,a2,b1,b2:not((a1 and a2) or (b1 and b2)),
                     'OAI22_X1':lambda a1,a2,b1,b2:not((a1 or a2) and (b1 or b2))}
        self.assertEqual(C3_NAMES, tuple(functions))
        for name, function in functions.items():
            ports, rows = topology(name)
            self.assertEqual(len(rows)%2, 0)
            for n,p in zip(rows[::2],rows[1::2]):
                self.assertEqual((n[1],p[1],n[3]), ('n','p',p[3]))
            # Enumerate every consistent switch state, including floating series
            # nodes. Y must have exactly one supply path and no input path.
            for bits in itertools.product((0,1),repeat=len(ports)-3):
                fixed=dict(zip(ports[:-3],bits),VDD=1,VSS=0)
                nets=sorted({n for r in rows for n in r[2:]}-fixed.keys())
                states=[]
                for internal in itertools.product((0,1),repeat=len(nets)):
                    values=dict(fixed,**dict(zip(nets,internal)))
                    on=[(d,s) for _,pol,d,g,s in rows if values[g]==(pol=='n')]
                    if not all(values[d]==values[s] for d,s in on): continue
                    reached={'Y'}
                    while True:
                        more={b for a,b in on+[(s,d) for d,s in on] if a in reached}
                        if more<=reached: break
                        reached |= more
                    expected=int(function(*bits))
                    self.assertEqual(reached & {'VDD','VSS'}, {'VDD' if expected else 'VSS'})
                    self.assertFalse(reached & fixed.keys()-{'VDD','VSS'})
                    states.append(values['Y'])
                self.assertTrue(states)
                self.assertEqual(set(states),{int(function(*bits))})
            cell=build(name)
            self.assertEqual([(d[0],'n' if d[1]=='nfet_core' else 'p',*d[2:5])
                              for d in cell.devices], rows)
            self.assertEqual({n for d in cell.devices for n in d[2:6]},
                             {text for _,_,text,_,_ in cell.labels})
            parse(cdl(cell),name)

    def assert_c3_geometry(self, wn, wp):
        from generators.digital.stdcells.generate import C3_NAMES
        from generators.digital.stdcells.lef import generate
        from test_cell_lef import check_lef
        cells=tuple(build(n,Wn=wn,Wp=wp) for n in C3_NAMES)
        for c in cells:
            self.assert_implant_contact_clearance(c)
            self.assert_field_poly_clearance(c)
            self.assert_cell_routing_layers(c)
            self.assertEqual(c.canonical_bytes(),build(c.name,Wn=wn,Wp=wp).canonical_bytes())
            i=Inputs()
            self.assertTrue(all(0<=r.x1<r.x2<=c.width and 0<=r.y1<r.y2<=c.height
                                and all(v%i.grid==0 for v in (r.x1,r.y1,r.x2,r.y2))
                                for r in c.rectangles+c.pins))
            active=[r for r in c.rectangles if r.layer==i.layers['active']['gds_layer']]
            poly=[r for r in c.rectangles if r.layer==i.layers['poly']['gds_layer']]
            columns=[]
            for y in sorted({a.y1 for a in active}):
                columns.append({p.x1 for a in active if a.y1==y for p in poly
                                if a.x1<p.x1<p.x2<a.x2 and p.y1<a.y1<a.y2<p.y2})
            self.assertEqual(columns[0],columns[1])
            self.assertEqual(len(columns[0]),len(c.devices)//2)
            for a in active:
                layer='nimplant' if a.y1<c.height/2 else 'pimplant'
                margin=i.rule('IMPLANT.1')
                self.assertTrue(any(r.x1<=a.x1-margin and r.x2>=a.x2+margin
                                    and r.y1<=a.y1-margin and r.y2>=a.y2+margin
                                    for r in c.rectangles if r.layer==i.layers[layer]['gds_layer']))
            parse(cdl(c),c.name)
        check_lef(generate(cells),cells)

    def test_c3_full_template_envelope(self):
        rng=random.Random(1380045)
        axis=[Fraction(115)+Fraction(5,2)*j for j in range(55)]
        points=set(itertools.product((115,250),repeat=2))
        points.update((w,200) for w in axis); points.update((200,w) for w in axis)
        points.update((rng.choice(axis),rng.choice(axis)) for _ in range(32))
        for wn,wp in sorted(points):
            self.assert_c3_geometry(wn,wp)

    def test_c3_default_corners_and_invalid_parameters(self):
        from generators.digital.stdcells.generate import C3_NAMES
        for wn,wp in sorted(set(itertools.product((115,250),repeat=2)) | {(200,200)}):
            self.assert_c3_geometry(wn,wp)
        for name in C3_NAMES:
            for key in ('Wn','Wp'):
                for bad in (87.5,112.5,252.5,20002.5,116,True,float('nan'),float('inf')):
                    with self.assertRaises(ValueError): build(name,**{key:bad})
            for length in (47.5,52.5,51,True):
                with self.assertRaises(ValueError): build(name,L=length)
            for pitch in (187.5,192.5,190.1,True):
                with self.assertRaises(ValueError): build(name,pitch=pitch)



class C4Cells(unittest.TestCase):
    assert_implant_contact_clearance = StdCells.assert_implant_contact_clearance
    assert_field_poly_clearance = StdCells.assert_field_poly_clearance
    assert_cell_routing_layers = StdCells.assert_cell_routing_layers

    def test_c4_topology_truth_tables_and_static_outputs(self):
        from generators.digital.stdcells.generate import C4_NAMES
        functions = {'INV_X2':lambda a:not a, 'INV_X4':lambda a:not a,
                     'BUF_X2':lambda a:a, 'BUF_X4':lambda a:a,
                     'NAND2_X2':lambda a,b:not(a and b),
                     'NOR2_X2':lambda a,b:not(a or b)}
        self.assertEqual(C4_NAMES, tuple(functions))
        for name, function in functions.items():
            ports, rows = topology(name)
            self.assertEqual(len(rows)%2, 0)
            for n,p in zip(rows[::2],rows[1::2]):
                self.assertEqual((n[1],p[1],n[3]), ('n','p',p[3]))
            # Enumerate every consistent switch state, including floating series
            # nodes. Y must have exactly one supply path and no input path.
            for bits in itertools.product((0,1),repeat=len(ports)-3):
                fixed=dict(zip(ports[:-3],bits),VDD=1,VSS=0)
                nets=sorted({n for r in rows for n in r[2:]}-fixed.keys())
                states=[]
                for internal in itertools.product((0,1),repeat=len(nets)):
                    values=dict(fixed,**dict(zip(nets,internal)))
                    on=[(d,s) for _,pol,d,g,s in rows if values[g]==(pol=='n')]
                    if not all(values[d]==values[s] for d,s in on): continue
                    reached={'Y'}
                    while True:
                        more={b for a,b in on+[(s,d) for d,s in on] if a in reached}
                        if more<=reached: break
                        reached |= more
                    expected=int(function(*bits))
                    self.assertEqual(reached & {'VDD','VSS'}, {'VDD' if expected else 'VSS'})
                    self.assertFalse(reached & fixed.keys()-{'VDD','VSS'})
                    states.append(values['Y'])
                self.assertTrue(states)
                self.assertEqual(set(states),{int(function(*bits))})
            cell=build(name)
            self.assertEqual([(d[0],'n' if d[1]=='nfet_core' else 'p',*d[2:5])
                              for d in cell.devices], rows)
            self.assertEqual({n for d in cell.devices for n in d[2:6]},
                             {text for _,_,text,_,_ in cell.labels})
            parse(cdl(cell),name)

    def assert_c4_geometry(self, wn, wp):
        from generators.digital.stdcells.generate import C4_NAMES
        from generators.digital.stdcells.lef import generate
        from test_cell_lef import check_lef
        cells=tuple(build(n,Wn=wn,Wp=wp) for n in C4_NAMES)
        for c in cells:
            self.assert_implant_contact_clearance(c)
            self.assert_field_poly_clearance(c)
            self.assert_cell_routing_layers(c)
            self.assertEqual(c.canonical_bytes(),build(c.name,Wn=wn,Wp=wp).canonical_bytes())
            i=Inputs()
            self.assertTrue(all(0<=r.x1<r.x2<=c.width and 0<=r.y1<r.y2<=c.height
                                and all(v%i.grid==0 for v in (r.x1,r.y1,r.x2,r.y2))
                                for r in c.rectangles+c.pins))
            active=[r for r in c.rectangles if r.layer==i.layers['active']['gds_layer']]
            poly=[r for r in c.rectangles if r.layer==i.layers['poly']['gds_layer']]
            columns=[]
            for y in sorted({a.y1 for a in active}):
                columns.append({p.x1 for a in active if a.y1==y for p in poly
                                if a.x1<p.x1<p.x2<a.x2 and p.y1<a.y1<a.y2<p.y2})
            self.assertEqual(columns[0],columns[1])
            self.assertEqual(len(columns[0]),len(c.devices)//2)
            for a in active:
                layer='nimplant' if a.y1<c.height/2 else 'pimplant'
                margin=i.rule('IMPLANT.1')
                self.assertTrue(any(r.x1<=a.x1-margin and r.x2>=a.x2+margin
                                    and r.y1<=a.y1-margin and r.y2>=a.y2+margin
                                    for r in c.rectangles if r.layer==i.layers[layer]['gds_layer']))
            parse(cdl(c),c.name)
        check_lef(generate(cells),cells)

    def test_c4_full_template_envelope(self):
        rng=random.Random(1390045)
        axis=[Fraction(115)+Fraction(5,2)*j for j in range(55)]
        points=set(itertools.product((115,250),repeat=2))
        points.update((w,200) for w in axis); points.update((200,w) for w in axis)
        points.update((rng.choice(axis),rng.choice(axis)) for _ in range(32))
        for wn,wp in sorted(points):
            self.assert_c4_geometry(wn,wp)

    def test_c4_default_corners_and_invalid_parameters(self):
        from generators.digital.stdcells.generate import C4_NAMES
        for wn,wp in sorted(set(itertools.product((115,250),repeat=2)) | {(200,200)}):
            self.assert_c4_geometry(wn,wp)
        for name in C4_NAMES:
            for key in ('Wn','Wp'):
                for bad in (87.5,112.5,252.5,20002.5,116,True,float('nan'),float('inf')):
                    with self.assertRaises(ValueError): build(name,**{key:bad})
            for length in (47.5,52.5,51,True):
                with self.assertRaises(ValueError): build(name,L=length)
            for pitch in (187.5,192.5,190.1,True):
                with self.assertRaises(ValueError): build(name,pitch=pitch)



    def test_c4_drawn_fingers(self):
        import hashlib
        from collections import Counter
        from generators.digital.stdcells.generate import C1_NAMES,C2_NAMES,C3_NAMES,C4_NAMES
        from generators.digital.stdcells.lef import generate
        for name in C4_NAMES:
            base,strength=name.rsplit('_X',1)
            expected=Counter({r:1 if base=='BUF' and r[0].startswith('B0') else int(strength)
                              for r in topology(base+'_X1')[1]})
            actual=Counter((identity.split('F')[0],*rest) for identity,*rest in topology(name)[1])
            self.assertEqual(actual,expected)
            c=build(name)
            self.assertEqual(c.width//380,len(c.devices)//2*8)
            self.assertTrue(all(d[6:]==(200.0,50.0) for d in c.devices))
            self.assertTrue(all(line.endswith('NF=1 M=1') for line in cdl(c).splitlines() if line.startswith('M')))
            self.assertEqual(len({r.x1 for r in c.rectangles if r.layer==Inputs().layers['poly']['gds_layer']
                                  and r.y1<400<r.y2 and r.y1<2200<r.y2}),len(c.devices)//2)





def settle_c5(name,inputs,previous=None,rows=None):
    rows=topology(name)[1] if rows is None else rows
    nets={n for r in rows for n in r[2:]}
    values={n:None for n in nets};values.update(previous or {});values.update(inputs,VDD=1,VSS=0)
    # Settle the independently driven clock inverter before latch switches.
    clock='CLK' if name=='DFFR_X1' else 'G'
    comp='CLKB' if name=='DFFR_X1' else 'GB'
    drivers={values[s] for _,pol,d,g,s in rows
             if d==comp and g==clock and values[g]==(pol=='n') and s in ('VDD','VSS')}
    if len(drivers)!=1:raise ValueError('clock inverter has no unique supply')
    values[comp]=drivers.pop()
    for _ in range(30):
        edges=[(d,s) for _,pol,d,g,s in rows if values[g] is not None and values[g]==(pol=='n')]
        seen=set();new=dict(values)
        for n in nets:
            if n in seen:continue
            reached={n}
            while True:
                more={b for a,b in edges+[(s,d) for d,s in edges] if a in reached}
                if more<=reached:break
                reached|=more
            seen|=reached
            drives={values[x] for x in reached if x in inputs or x in ('VDD','VSS')}
            if len(drives)==1:
                for x in reached:new[x]=next(iter(drives))
            elif len(drives)>1:
                for x in reached-inputs.keys()-{'VDD','VSS'}:new[x]=None
        if new==values:break
        values=new
    else:raise ValueError('nonconvergence')
    if values['Q'] is None:raise ValueError('unknown Q')
    for output in ('Q',):
        reached={output}
        while True:
            more={b for a,b in edges+[(s,d) for d,s in edges] if a in reached}
            if more<=reached:break
            reached|=more
        if reached & {'VDD','VSS'} != {'VDD' if values[output] else 'VSS'}:
            raise ValueError('output lacks exactly one static supply')
        if reached & inputs.keys():raise ValueError('output reaches an input')
    return values

class C5Cells(unittest.TestCase):
    assert_implant_contact_clearance = StdCells.assert_implant_contact_clearance
    assert_field_poly_clearance = StdCells.assert_field_poly_clearance
    assert_cell_routing_layers = StdCells.assert_cell_routing_layers

    def test_switch_sequences_and_negative_controls(self):
        from generators.digital.stdcells.generate import C5_NAMES
        self.assertEqual(C5_NAMES,('DFFR_X1','DLH_X1','CLKBUF_X1','CLKBUF_X2'))
        # Each event settles switches derived from topology, retaining charge
        # on undriven nodes. Clock-inverter settling precedes latch evaluation;
        # this is a logical sequence check, not a timing/race simulation.
        for initial_d,reset_phase in itertools.product((0,1),repeat=2):
            state=None; expected=0; old_clock=reset_phase
            events=[(initial_d,reset_phase,0),(1-initial_d,reset_phase,1)]
            events += [(d,c,rn) for d,c,rn in (
                (1,0,1),(1,1,1),(0,1,1),(0,0,1),(1,0,1),(0,0,1),
                (0,1,1),(1,1,1),(1,0,1),(1,1,1),
                (1,0,0),(0,0,0),(1,0,1),(1,1,1),
                (1,1,0),(0,1,0),(1,1,1),(0,1,1),(0,0,1),(0,1,1))]
            for d,clock,rn in events:
                if not rn:expected=0
                elif not old_clock and clock:expected=d
                state=settle_c5('DFFR_X1',dict(D=d,CLK=clock,RN=rn),state)
                self.assertEqual(state['Q'],expected,(d,clock,rn))
                old_clock=clock
        for initial in (0,1):
            state=None; expected=initial
            for d,g in [(initial,1),(1-initial,0),(initial,0),(0,1),(1,1),(0,0),(1,0),(0,1)]:
                if g:expected=d
                state=settle_c5('DLH_X1',dict(D=d,G=g),state)
                self.assertEqual(state['Q'],expected)
        # Break reset on both storage NANDs: asynchronous reset must fail.
        rows=topology('DFFR_X1')[1]
        bad=[(i,p,d,'VDD' if g=='RN' else g,s) for i,p,d,g,s in rows]
        state=settle_c5('DFFR_X1',dict(D=1,CLK=0,RN=0))
        state=settle_c5('DFFR_X1',dict(D=1,CLK=0,RN=1),state)
        state=settle_c5('DFFR_X1',dict(D=1,CLK=1,RN=1),state)
        self.assertEqual(settle_c5('DFFR_X1',dict(D=1,CLK=1,RN=0),state,rows=bad)['Q'],1)
        # Remove both output devices: an undriven output must be refused.
        with self.assertRaisesRegex(ValueError,'static supply'):
            settle_c5('DLH_X1',dict(D=0,G=1),{'Q':0},
                      rows=[r for r in topology('DLH_X1')[1] if not r[0].startswith('L1')])
        for name in C5_NAMES:
            ports,rows=topology(name); cell=build(name)
            self.assertEqual([(d[0],'n' if d[1]=='nfet_core' else 'p',*d[2:5]) for d in cell.devices],rows)
            parse(cdl(cell),name)
            if name.startswith('CLKBUF'):
                self.assertEqual(topology(name),topology('BUF_X'+name[-1]))
                for a in (0,1):
                    # Reuse the switch solver with the buffer's Y named Q and
                    # an independent known clock inverter for its clock phase.
                    renamed=[(i,p,*('Q' if n=='Y' else n for n in (d,g,s))) for i,p,d,g,s in rows]
                    renamed += [('CN','n','GB','G','VSS'),('CP','p','GB','G','VDD')]
                    self.assertEqual(settle_c5(name,dict(A=a,G=0),rows=renamed)['Q'],a)
                self.assertTrue(all(line.endswith('NF=1 M=1') for line in cdl(cell).splitlines() if line.startswith('M')))

    def test_all_stable_switch_states_have_static_outputs(self):
        from generators.digital.stdcells.generate import C5_NAMES
        for name in C5_NAMES:
            ports,rows=topology(name)
            output='Q' if 'Q' in ports else 'Y'
            inputs=ports[:ports.index(output)]
            for bits in itertools.product((0,1),repeat=len(inputs)):
                fixed=dict(zip(inputs,bits),VDD=1,VSS=0)
                nets=sorted({n for r in rows for n in r[2:]}-fixed.keys())
                states=0
                for internal in itertools.product((0,1),repeat=len(nets)):
                    values=dict(fixed,**dict(zip(nets,internal)))
                    on=[(d,s) for _,pol,d,g,s in rows if values[g]==(pol=='n')]
                    if any(values[d]!=values[s] for d,s in on):continue
                    reached={output}
                    while True:
                        more={b for a,b in on+[(s,d) for d,s in on] if a in reached}
                        if more<=reached:break
                        reached|=more
                    self.assertEqual(reached & {'VDD','VSS'}, {'VDD' if values[output] else 'VSS'})
                    self.assertFalse(reached & set(inputs))
                    if name=='DFFR_X1' and not fixed['RN']:self.assertEqual(values[output],0)
                    if name=='DLH_X1' and fixed['G']:self.assertEqual(values[output],fixed['D'])
                    if name.startswith('CLKBUF'):self.assertEqual(values[output],fixed['A'])
                    states+=1
                self.assertGreater(states,0)

    def assert_c5_geometry(self, wn, wp):
        from generators.digital.stdcells.generate import C5_NAMES
        from generators.digital.stdcells.lef import generate
        from test_cell_lef import check_lef
        cells=tuple(build(n,Wn=wn,Wp=wp) for n in C5_NAMES)
        for c in cells:
            self.assert_implant_contact_clearance(c)
            self.assert_field_poly_clearance(c)
            self.assert_cell_routing_layers(c)
            self.assertEqual(c.canonical_bytes(),build(c.name,Wn=wn,Wp=wp).canonical_bytes())
            i=Inputs()
            self.assertTrue(all(0<=r.x1<r.x2<=c.width and 0<=r.y1<r.y2<=c.height
                                and all(v%i.grid==0 for v in (r.x1,r.y1,r.x2,r.y2))
                                for r in c.rectangles+c.pins))
            active=[r for r in c.rectangles if r.layer==i.layers['active']['gds_layer']]
            poly=[r for r in c.rectangles if r.layer==i.layers['poly']['gds_layer']]
            columns=[]
            for y in sorted({a.y1 for a in active}):
                columns.append({p.x1 for a in active if a.y1==y for p in poly
                                if a.x1<p.x1<p.x2<a.x2 and p.y1<a.y1<a.y2<p.y2})
            self.assertEqual(columns[0],columns[1])
            self.assertEqual(len(columns[0]),len(c.devices)//2)
            for a in active:
                layer='nimplant' if a.y1<c.height/2 else 'pimplant'
                margin=i.rule('IMPLANT.1')
                self.assertTrue(any(r.x1<=a.x1-margin and r.x2>=a.x2+margin
                                    and r.y1<=a.y1-margin and r.y2>=a.y2+margin
                                    for r in c.rectangles if r.layer==i.layers[layer]['gds_layer']))
            parse(cdl(c),c.name)
        check_lef(generate(cells),cells)

    def test_c5_full_template_envelope(self):
        rng=random.Random(1440045)
        axis=[Fraction(115)+Fraction(5,2)*j for j in range(55)]
        points=set(itertools.product((115,250),repeat=2))
        points.update((w,200) for w in axis); points.update((200,w) for w in axis)
        points.update((rng.choice(axis),rng.choice(axis)) for _ in range(32))
        for wn,wp in sorted(points):
            self.assert_c5_geometry(wn,wp)

    def test_c5_default_corners_and_invalid_parameters(self):
        from generators.digital.stdcells.generate import C5_NAMES
        for wn,wp in sorted(set(itertools.product((115,250),repeat=2)) | {(200,200)}):
            self.assert_c5_geometry(wn,wp)
        for name in C5_NAMES:
            for key in ('Wn','Wp'):
                for bad in (87.5,112.5,252.5,20002.5,116,True,float('nan'),float('inf')):
                    with self.assertRaises(ValueError): build(name,**{key:bad})
            for length in (47.5,52.5,51,True):
                with self.assertRaises(ValueError): build(name,L=length)
            for pitch in (187.5,192.5,190.1,True):
                with self.assertRaises(ValueError): build(name,pitch=pitch)



class C6Cells(unittest.TestCase):
    assert_implant_contact_clearance = StdCells.assert_implant_contact_clearance
    assert_field_poly_clearance = StdCells.assert_field_poly_clearance
    assert_cell_routing_layers = StdCells.assert_cell_routing_layers

    def test_c6_topology_truth_tables_and_static_outputs(self):
        from generators.digital.stdcells.generate import C6_NAMES
        functions = {'NAND4_X1':lambda a,b,c,d:not(a and b and c and d),
                     'NOR4_X1':lambda a,b,c,d:not(a or b or c or d),
                     'AND3_X1':lambda a,b,c:a and b and c,
                     'OR3_X1':lambda a,b,c:a or b or c,
                     'XNOR2_X1':lambda a,b:not(a ^ b),
                     'AOI211_X1':lambda a1,a2,b,c:not((a1 and a2) or b or c),
                     'OAI211_X1':lambda a1,a2,b,c:not((a1 or a2) and b and c)}
        self.assertEqual(C6_NAMES, tuple(functions))
        for name, function in functions.items():
            ports, rows = topology(name)
            self.assertEqual(len(rows)%2, 0)
            for n,p in zip(rows[::2],rows[1::2]):
                self.assertEqual((n[1],p[1],n[3]), ('n','p',p[3]))
            # Enumerate every consistent switch state, including floating series
            # nodes. Y must have exactly one supply path and no input path.
            for bits in itertools.product((0,1),repeat=len(ports)-3):
                fixed=dict(zip(ports[:-3],bits),VDD=1,VSS=0)
                nets=sorted({n for r in rows for n in r[2:]}-fixed.keys())
                states=[]
                for internal in itertools.product((0,1),repeat=len(nets)):
                    values=dict(fixed,**dict(zip(nets,internal)))
                    on=[(d,s) for _,pol,d,g,s in rows if values[g]==(pol=='n')]
                    if not all(values[d]==values[s] for d,s in on): continue
                    reached={'Y'}
                    while True:
                        more={b for a,b in on+[(s,d) for d,s in on] if a in reached}
                        if more<=reached: break
                        reached |= more
                    expected=int(function(*bits))
                    self.assertEqual(reached & {'VDD','VSS'}, {'VDD' if expected else 'VSS'})
                    self.assertFalse(reached & fixed.keys()-{'VDD','VSS'})
                    states.append(values['Y'])
                self.assertTrue(states)
                self.assertEqual(set(states),{int(function(*bits))})
            cell=build(name)
            self.assertEqual([(d[0],'n' if d[1]=='nfet_core' else 'p',*d[2:5])
                              for d in cell.devices], rows)
            self.assertEqual({n for d in cell.devices for n in d[2:6]},
                             {text for _,_,text,_,_ in cell.labels})
            parse(cdl(cell),name)

    def assert_c6_geometry(self, wn, wp):
        from generators.digital.stdcells.generate import C6_NAMES
        from generators.digital.stdcells.lef import generate
        from test_cell_lef import check_lef
        cells=tuple(build(n,Wn=wn,Wp=wp) for n in C6_NAMES)
        for c in cells:
            self.assert_implant_contact_clearance(c)
            self.assert_field_poly_clearance(c)
            self.assert_cell_routing_layers(c)
            self.assertEqual(c.canonical_bytes(),build(c.name,Wn=wn,Wp=wp).canonical_bytes())
            i=Inputs()
            self.assertTrue(all(0<=r.x1<r.x2<=c.width and 0<=r.y1<r.y2<=c.height
                                and all(v%i.grid==0 for v in (r.x1,r.y1,r.x2,r.y2))
                                for r in c.rectangles+c.pins))
            active=[r for r in c.rectangles if r.layer==i.layers['active']['gds_layer']]
            poly=[r for r in c.rectangles if r.layer==i.layers['poly']['gds_layer']]
            columns=[]
            for y in sorted({a.y1 for a in active}):
                columns.append({p.x1 for a in active if a.y1==y for p in poly
                                if a.x1<p.x1<p.x2<a.x2 and p.y1<a.y1<a.y2<p.y2})
            self.assertEqual(columns[0],columns[1])
            self.assertEqual(len(columns[0]),len(c.devices)//2)
            for a in active:
                layer='nimplant' if a.y1<c.height/2 else 'pimplant'
                margin=i.rule('IMPLANT.1')
                self.assertTrue(any(r.x1<=a.x1-margin and r.x2>=a.x2+margin
                                    and r.y1<=a.y1-margin and r.y2>=a.y2+margin
                                    for r in c.rectangles if r.layer==i.layers[layer]['gds_layer']))
            parse(cdl(c),c.name)
        check_lef(generate(cells),cells)

    def test_c6_full_template_envelope(self):
        rng=random.Random(2100045)
        axis=[Fraction(115)+Fraction(5,2)*j for j in range(55)]
        points=set(itertools.product((115,250),repeat=2))
        points.update((w,200) for w in axis); points.update((200,w) for w in axis)
        points.update((rng.choice(axis),rng.choice(axis)) for _ in range(32))
        for wn,wp in sorted(points-{(200,200)}):
            self.assert_c6_geometry(wn,wp)

    def test_c6_default_geometry_and_invalid_parameters(self):
        from generators.digital.stdcells.generate import C6_NAMES
        for wn,wp in sorted(set(itertools.product((115,250),repeat=2)) | {(200,200)}):
            self.assert_c6_geometry(wn,wp)
        for name in C6_NAMES:
            for key in ('Wn','Wp'):
                for bad in (87.5,112.5,252.5,20002.5,116,True,float('nan'),float('inf')):
                    with self.assertRaises(ValueError): build(name,**{key:bad})
            for length in (47.5,52.5,51,True):
                with self.assertRaises(ValueError): build(name,L=length)
            for pitch in (187.5,192.5,190.1,True):
                with self.assertRaises(ValueError): build(name,pitch=pitch)



    def test_truth_table_checker_rejects_swapped_aoi211(self):
        from unittest.mock import patch
        original=topology
        def broken(name):
            ports,rows=original(name)
            if name=='AOI211_X1':
                rows=[(i,p,d,{'A1':'B','B':'A1'}.get(g,g),s) for i,p,d,g,s in rows]
            return ports,rows
        # The positive case runs separately. Feed its identical checker the
        # same wrong-gate control queued for native LVS; it must reject it.
        with patch(__name__+'.topology',side_effect=broken):
            with self.assertRaises(AssertionError):
                self.test_c6_topology_truth_tables_and_static_outputs()
