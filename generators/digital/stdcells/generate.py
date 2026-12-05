# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Deterministic rectangle/CDL templates, with no native imports until write_gds.

Shared n/p gate columns, poly connections and metal1 routing only.
First-order templates; no characterization or routing-performance claims.
"""
from dataclasses import asdict, dataclass, replace
from fractions import Fraction
import json
from pathlib import Path

from generators.pcells.tapvia import Inputs, Rectangle, ROOT, tap
from .scan import SCAN_CELL, scan_selection, scan_topology
from .architecture import load
from .rail import DEFAULT_RAIL_PROFILE, check_rail, profile_rail_width
from .junction import strip

NAMES=('INV_X1','NAND2_X1','DFF_X1','TAPCELL_X1')
C1_NAMES=('NOR2_X1','AOI21_X1','OAI21_X1','TIEHI','TIELO',
          'FILL_X1','FILL_X2','FILL_X4')
FILLERS=C1_NAMES[5:]
C2_NAMES=('BUF_X1','AND2_X1','OR2_X1','XOR2_X1','MUX2_X1')
C3_NAMES=('NAND3_X1','NOR3_X1','AOI22_X1','OAI22_X1')
C4_NAMES=('INV_X2','INV_X4','BUF_X2','BUF_X4','NAND2_X2','NOR2_X2')
C5_NAMES=('DFFR_X1','DLH_X1','CLKBUF_X1','CLKBUF_X2')
C6_NAMES=('NAND4_X1','NOR4_X1','AND3_X1','OR3_X1','XNOR2_X1',
          'AOI211_X1','OAI211_X1')

GROUPED_GATES = ('NAND2B_X1', 'NOR2B_X1', 'AOI31_X1', 'OAI31_X1',
                 'OAI221_X1', 'AOI221_X1')
SCALED_DRIVES = ('NOR4_X2', 'DFFR_X2', 'DFF_X2', 'DFF_X4',
                 'INV_X8', 'BUF_X8', 'NAND2_X4', 'NOR2_X4')
GENERIC_NAMES = (C1_NAMES+C2_NAMES+C3_NAMES+C4_NAMES+C5_NAMES+C6_NAMES
                 +GROUPED_GATES+SCALED_DRIVES+(SCAN_CELL,))
ALL_NAMES = NAMES+GENERIC_NAMES
SRAM_CLOCK_PROTOTYPE = 'CLKBUF_X4'


@dataclass(frozen=True)
class Cell:
    name: str
    width: int
    height: int
    rectangles: tuple
    labels: tuple
    pins: tuple
    devices: tuple
    drain_contacts: tuple
    junctions: tuple = ()

    def canonical_bytes(self):
        return (json.dumps(asdict(self),sort_keys=True,separators=(',',':'))+'\n').encode()


def parallel_fingers(original, count):
    """Pair by polarity, including NAND2 whose unit rows are in n,n,p,p order."""
    ns = (row for row in original if row[1] == 'n')
    ps = (row for row in original if row[1] == 'p')
    rows = []
    for nr, pr in zip(ns, ps, strict=True):
        for finger in range(count(nr)):
            rows.extend((f'{row[0]}F{finger}', *row[1:]) for row in (nr, pr))
    return rows


def drive_unit_cell(name):
    """Return the unit cell for the scaled output stages."""
    if name in SCALED_DRIVES:
        return name.rsplit('_X', 1)[0] + '_X1'
    return None


def scaled_drive(name, unit):
    strength = int(name.rsplit('_X', 1)[1])
    if unit == 'BUF_X1':
        input_fingers = strength // 4  # Keep the BUF_X4 interstage ratio.
        if input_fingers < 1:
            raise ValueError(f'{name}: buffer input stage needs at least one finger')
    ports, original = topology(unit)

    def copies(row):
        if unit.startswith('DFF') and row[0] != 'S1N':
            return 1
        if unit == 'BUF_X1' and row[0] == 'B0N':
            return input_fingers
        return strength

    return ports, parallel_fingers(original, copies)


def grouped_gate(name):
    rows = []
    if name in ('NAND2B_X1', 'NOR2B_X1'):
        inputs = ('A', 'B')
        rows = [('IN', 'n', 'AB', 'A', 'VSS'), ('IP', 'p', 'AB', 'A', 'VDD')]
        groups = (('AB', 'B'),)
    elif '31' in name:
        inputs = ('A1', 'A2', 'A3', 'B')
        groups = (inputs[:3], inputs[3:])
    else:
        inputs = ('A1', 'A2', 'B1', 'B2', 'C')
        groups = (inputs[:2], inputs[2:4], inputs[4:])

    # AOI/NAND pull down through parallel branches of series devices.
    # Their pull-up is the dual: one parallel group per stage in series.
    # OAI/NOR exchange the networks and their supply connections.
    series_polarity = 'p' if name.startswith(('OAI', 'NOR')) else 'n'
    rails = {'n': 'VSS', 'p': 'VDD'}
    for stage, gates in enumerate(groups):
        for position, gate in enumerate(gates):
            for polarity, rail in rails.items():
                if polarity == series_polarity:
                    source = rail if position == 0 else f'X{stage}_{position}'
                    drain = 'Y' if position == len(gates)-1 else f'X{stage}_{position+1}'
                else:
                    source = rail if stage == 0 else f'Z{stage}'
                    drain = 'Y' if stage == len(groups)-1 else f'Z{stage+1}'
                rows.append((polarity.upper()+gate, polarity, drain, gate, source))
    return (*inputs, 'Y', 'VDD', 'VSS'), rows


def topology(name):
    """Each tuple is (identity, polarity, D, G, S); body follows polarity."""
    if (selection := scan_selection(name)) is not None:
        return scan_topology(selection)
    if (unit := drive_unit_cell(name)) is not None:
        return scaled_drive(name, unit)
    if name in GROUPED_GATES:
        return grouped_gate(name)
    def inv(tag,a,y):
        return [(tag+'N','n',y,a,'VSS'),(tag+'P','p',y,a,'VDD')]
    def tg(tag,a,b,gn,gp):
        return [(tag+'N','n',b,gn,a),(tag+'P','p',b,gp,a)]
    if name in ('CLKBUF_X1','CLKBUF_X2', SRAM_CLOCK_PROTOTYPE):
        return topology('BUF_X'+name[-1])
    if name in ('DFFR_X1','DLH_X1'):
        def nand(tag,a,b,y):
            return [(tag+'N0','n',tag+'X',a,'VSS'),
                    (tag+'P0','p',y,a,'VDD'),
                    (tag+'N1','n',y,b,tag+'X'),
                    (tag+'P1','p',y,b,'VDD')]
        if name=='DLH_X1':
            rows=inv('C','G','GB')+tg('LI','D','S','G','GB')
            rows+=inv('L0','S','SB')+inv('L1','SB','Q')
            rows+=tg('LR','Q','S','GB','G')
            return ('D','G','Q','VDD','VSS'), rows
        rows=inv('C','CLK','CLKB')+tg('MI','D','M','CLKB','CLK')
        rows+=nand('M0','M','RN','MB')+inv('M1','MB','MF')
        rows+=tg('MR','MF','M','CLK','CLKB')
        rows+=tg('SI','MF','S','CLK','CLKB')
        rows+=nand('S0','RN','S','SB')+inv('S1','SB','Q')
        rows+=tg('SR','Q','S','CLKB','CLK')
        return ('D','CLK','RN','Q','VDD','VSS'), rows
    if name in C4_NAMES:
        base, strength = name.rsplit('_X', 1)
        ports, original = topology(base+'_X1')
        return ports, parallel_fingers(
            original, lambda row: 1 if base=='BUF' and row[0]=='B0N' else int(strength))
    if name=='INV_X1':
        return ('A','Y','VDD','VSS'), inv('I','A','Y')
    if name=='NAND2_X1':
        return ('A','B','Y','VDD','VSS'), [
            ('N0','n','NX','A','VSS'),('N1','n','Y','B','NX'),
            ('P0','p','Y','A','VDD'),('P1','p','Y','B','VDD')]
    if name=='BUF_X1':
        return ('A','Y','VDD','VSS'), inv('B0','A','AB')+inv('B1','AB','Y')
    if name in ('AND2_X1','OR2_X1'):
        # Isolated paired columns followed by a restoring inverter.
        if name=='AND2_X1':
            rows=[('N0','n','NX','A','VSS'),('P0','p','Z','A','VDD'),
                  ('N1','n','Z','B','NX'),('P1','p','Z','B','VDD')]
        else:
            rows=[('N0','n','Z','A','VSS'),('P0','p','PX','A','VDD'),
                  ('N1','n','Z','B','VSS'),('P1','p','Z','B','PX')]
        return ('A','B','Y','VDD','VSS'), rows+inv('O','Z','Y')
    if name=='XOR2_X1':
        # Complement both inputs; a full complementary CMOS stage drives Y.
        # Pull-down: A B + AB BB. Pull-up: (A || B) then (AB || BB).
        rows=inv('A','A','AB')+inv('B','B','BB')
        rows += [('N0','n','NX','A','VSS'),('P0','p','PX','A','VDD'),
                 ('N1','n','Y','B','NX'),('P1','p','PX','B','VDD'),
                 ('N2','n','NY','AB','VSS'),('P2','p','Y','AB','PX'),
                 ('N3','n','Y','BB','NY'),('P3','p','Y','BB','PX')]
        return ('A','B','Y','VDD','VSS'), rows
    if name=='MUX2_X1':
        # AOI22 of the selected data, then an output inverter. No pass gates.
        rows=inv('S','S','SB')
        rows += [('N0','n','NX','A','VSS'),('P0','p','PX','A','VDD'),
                 ('N1','n','Z','SB','NX'),('P1','p','PX','SB','VDD'),
                 ('N2','n','NY','B','VSS'),('P2','p','Z','B','PX'),
                 ('N3','n','Z','S','NY'),('P3','p','Z','S','PX')]
        return ('A','B','S','Y','VDD','VSS'), rows+inv('O','Z','Y')
    if name=='NOR2_X1':
        return ('A','B','Y','VDD','VSS'), [
            ('N0','n','Y','A','VSS'),('P0','p','PX','A','VDD'),
            ('N1','n','Y','B','VSS'),('P1','p','Y','B','PX')]
    if name=='NAND3_X1':
        return ('A','B','C','Y','VDD','VSS'), [
            ('N0','n','NX','A','VSS'),('P0','p','Y','A','VDD'),
            ('N1','n','NY','B','NX'),('P1','p','Y','B','VDD'),
            ('N2','n','Y','C','NY'),('P2','p','Y','C','VDD')]
    if name=='NOR3_X1':
        return ('A','B','C','Y','VDD','VSS'), [
            ('N0','n','Y','A','VSS'),('P0','p','PX','A','VDD'),
            ('N1','n','Y','B','VSS'),('P1','p','PY','B','PX'),
            ('N2','n','Y','C','VSS'),('P2','p','Y','C','PY')]
    if name in ('NAND4_X1','NOR4_X1'):
        nand=name=='NAND4_X1'
        series=['VSS' if nand else 'VDD','X0','X1','X2','Y']
        rows=[]
        for j,g in enumerate(('A','B','C','D')):
            rows += [(f'N{j}','n',series[j+1] if nand else 'Y',g,
                      series[j] if nand else 'VSS'),
                     (f'P{j}','p','Y' if nand else series[j+1],g,
                      'VDD' if nand else series[j])]
        return ('A','B','C','D','Y','VDD','VSS'), rows
    if name in ('AND3_X1','OR3_X1'):
        ports,rows=topology('NAND3_X1' if name=='AND3_X1' else 'NOR3_X1')
        rows=[(i,p,*('Z' if net=='Y' else net for net in (d,g,s)))
              for i,p,d,g,s in rows]
        return ports, rows+inv('O','Z','Y')
    if name=='XNOR2_X1':
        ports,rows=topology('XOR2_X1')
        # Complement B only in the final CMOS stage: A*BB + AB*B.
        rows=[(i,p,d,{'B':'BB','BB':'B'}.get(g,g) if i[0] in 'NP' else g,s)
              for i,p,d,g,s in rows]
        return ports, rows
    if name=='AOI211_X1':
        return ('A1','A2','B','C','Y','VDD','VSS'), [
            ('N0','n','NX','A1','VSS'),('P0','p','PX','A1','VDD'),
            ('N1','n','Y','A2','NX'),('P1','p','PX','A2','VDD'),
            ('N2','n','Y','B','VSS'),('P2','p','PY','B','PX'),
            ('N3','n','Y','C','VSS'),('P3','p','Y','C','PY')]
    if name=='OAI211_X1':
        return ('A1','A2','B','C','Y','VDD','VSS'), [
            ('N0','n','NX','A1','VSS'),('P0','p','PX','A1','VDD'),
            ('N1','n','NX','A2','VSS'),('P1','p','Y','A2','PX'),
            ('N2','n','NY','B','NX'),('P2','p','Y','B','VDD'),
            ('N3','n','Y','C','NY'),('P3','p','Y','C','VDD')]
    if name=='AOI22_X1':
        return ('A1','A2','B1','B2','Y','VDD','VSS'), [
            ('N0','n','NX','A1','VSS'),('P0','p','PX','A1','VDD'),
            ('N1','n','Y','A2','NX'),('P1','p','PX','A2','VDD'),
            ('N2','n','NY','B1','VSS'),('P2','p','Y','B1','PX'),
            ('N3','n','Y','B2','NY'),('P3','p','Y','B2','PX')]
    if name=='OAI22_X1':
        return ('A1','A2','B1','B2','Y','VDD','VSS'), [
            ('N0','n','NX','A1','VSS'),('P0','p','PX','A1','VDD'),
            ('N1','n','NX','A2','VSS'),('P1','p','Y','A2','PX'),
            ('N2','n','Y','B1','NX'),('P2','p','PY','B1','VDD'),
            ('N3','n','Y','B2','NX'),('P3','p','Y','B2','PY')]
    if name=='AOI21_X1':
        return ('A1','A2','B','Y','VDD','VSS'), [
            ('N0','n','NX','A1','VSS'),('P0','p','PX','A1','VDD'),
            ('N1','n','Y','A2','NX'),('P1','p','PX','A2','VDD'),
            ('N2','n','Y','B','VSS'),('P2','p','Y','B','PX')]
    if name=='OAI21_X1':
        return ('A1','A2','B','Y','VDD','VSS'), [
            ('N0','n','NX','A1','VSS'),('P0','p','PX','A1','VDD'),
            ('N1','n','NX','A2','VSS'),('P1','p','Y','A2','PX'),
            ('N2','n','Y','B','NX'),('P2','p','Y','B','VDD')]
    if name in ('TIEHI','TIELO'):
        # A diode-connected device biases the opposite-polarity output device.
        # Gates meet the internal bias net, never a supply directly.
        bias='BN' if name=='TIEHI' else 'BP'
        return ('Y','VDD','VSS'), [
            ('N0','n',bias if name=='TIEHI' else 'Y',bias,'VSS'),
            ('P0','p','Y' if name=='TIEHI' else bias,bias,'VDD')]
    if name in FILLERS:
        return ('VDD','VSS'), []
    if name=='DFF_X1':
        # Positive-edge, static master/slave. Each latch has two inverters
        # and complementary input/feedback transmission gates.
        rows=inv('C','CLK','CLKB')
        rows+=tg('MI','D','M','CLKB','CLK')
        rows+=inv('M0','M','MB')+inv('M1','MB','MF')
        rows+=tg('MR','MF','M','CLK','CLKB')
        rows+=tg('SI','MF','S','CLK','CLKB')
        rows+=inv('S0','S','SB')+inv('S1','SB','Q')
        rows+=tg('SR','Q','S','CLKB','CLK')
        return ('D','CLK','Q','VDD','VSS'), rows
    if name=='TAPCELL_X1':
        return ('VDD','VSS'), []
    raise ValueError('Unknown standard cell')


def build(name, *, Wn=200, Wp=200, L=50, pitch=190, root=ROOT, rail=None, rail_profile=DEFAULT_RAIL_PROFILE):
    arch=load(root); i=Inputs(root)
    # Check the device contracts first, even for a template-envelope refusal.
    params={}
    for polarity,w in [('n',Wn),('p',Wp)]:
        contract,p=i.parameters('nfet_core' if polarity=='n' else 'pfet_core',
                                dict(W=w,L=L,NF=1,M=1))
        if [t['name'] for t in contract['terminals']]!=['D','G','S','B']:
            raise ValueError('Unsupported MOS terminal contract')
        params[polarity]=(contract,p)
    def u(value):
        return Fraction(str(value))/i.dbu_nm
    def rule(key):
        return i.rule(key)
    step=u(arch['site_pitch_nm'])
    if (isinstance(pitch,bool) or not isinstance(pitch,(int,float,Fraction))
            or u(pitch)!=u(arch['gate_pitch_nm'])):
        raise ValueError('Only the rule-derived gate pitch is supported')
    # Deliberately bounded X1 templates, not the whole MOS PCell range.
    # 115 nm packs the contact plus implant enclosure. 250 nm reserves
    # endcaps and isolated gate access in the 1.4 um architecture.
    low=rule('CONTACT.1')+2*rule('IMPLANT.2')
    high=u(250)
    if any(not low <= p['W'] <= high for _,p in params.values()) or u(L)!=rule('POLY.1'):
        raise ValueError('Outside X1 template envelope: W=115..250 nm, L=POLY.1')
    ports,rows=topology(name)
    generic = name in GENERIC_NAMES or name == SRAM_CLOCK_PROTOTYPE
    paired = name == 'DFF_X1' or (generic and name not in FILLERS)
    height=u(arch['row_height_nm'])
    if name in FILLERS:
        width=int(name[-1])*step
    elif generic:
        width=(len(rows)//2)*8*step
    elif name=='TAPCELL_X1':
        width=3*step
    elif name=='INV_X1':
        width=4*step
    elif name=='NAND2_X1':
        width=6*step
    else:
        # Nine paired columns, with field-poly access bays between pairs.
        width=9*8*step
    shapes=[]; labels=[]; pins=[]; devices=[]; drain_contacts=[]; junctions=[]
    def add(layer,box):
        shapes.append(i.rectangle(layer,box)); return len(shapes)-1
    def label(layer,net,x,y):
        entry=i.layers[layer]
        labels.append((entry['gds_layer'],entry['purposes']['label'],net,int(x),int(y)))
    def pin(net,box):
        r=i.rectangle('metal1',box)
        pins.append(replace(r,datatype=i.layers['metal1']['purposes']['pin']))
        label('metal1',net,r.x1+i.grid,r.y1+i.grid)
    if rail is None:
        rail = profile_rail_width(rail_profile, root=root)
        geometry_rail = 2 * rail if rail_profile == 'mirrored_70nm' else rail
    else:
        if not isinstance(rail_profile, str) or rail_profile != DEFAULT_RAIL_PROFILE:
            raise ValueError('Explicit rail requires the default rail profile')
        rail = geometry_rail = check_rail(rail, root=root)
    add('metal1',(0,0,width,rail)); add('metal1',(0,height-rail,width,height))
    pin('VSS',(i.grid,0,step,rail)); pin('VDD',(i.grid,height-rail,step,height))
    # Wells are edge-to-edge and carry different potentials. Implants span
    # logic cells; the dedicated tap cell uses only tap-local implants.
    # The wider VSS rail would touch the old nMOS drain landing at 140 nm.
    # Move the lower device band only as far as METAL1.2 requires; keep
    # gate columns, bus tracks, external signal pins and cell size fixed.
    n_y=max(u(150),geometry_rail+rule('METAL1.2')+rule('METAL1.3')-rule('IMPLANT.2'))
    if paired:
        # Horizontal enclosure on lower SD cuts removes the tall landings
        # below the fixed first bus. The contact bottom clears the VSS rail.
        n_y=max(u(150),geometry_rail+rule('METAL1.2')-rule('IMPLANT.2'))
    p_y=u(1050)
    n_top=n_y+high+rule('ACTIVE.3')
    p_bottom=p_y-rule('ACTIVE.3')
    if p_bottom-n_top<rule('WELL.2'):
        raise ValueError('Insufficient opposite-potential well gap')
    add('pwell',(0,0,width,n_top)); add('nwell',(0,p_bottom,width,height))
    n_implant_top=n_y+high+rule('IMPLANT.1')
    if name=='DFF_X1' or generic:
        # Keep the second bus contact wholly inside the shifted n implant;
        # the next bus stays outside with IMPLANT.2 clearance.
        n_implant_top=max(n_implant_top,u(495)+rule('CONTACT.1')+rule('IMPLANT.2'))
    p_implant_bottom=p_y-rule('IMPLANT.1')
    if rows or name in FILLERS:
        # Implant-to-gate enclosure is independent of well-to-active enclosure.
        add('nimplant',(0,0,width,n_implant_top))
        add('pimplant',(0,p_implant_bottom,width,height))
    cut=rule('CONTACT.1'); m1=rule('METAL1.1')
    enc1=rule('METAL1.3'); pe=rule('CONTACT.5')
    length=rule('POLY.1'); border=rule('IMPLANT.2')
    contact_offset=(step-length-cut)/2

    def metal_contact(x,y,horizontal=False):
        idx=add('contact',(x,y,x+cut,y+cut))
        add('metal1',((x-enc1,y,x+cut+enc1,y+cut) if horizontal
                      else (x,y-enc1,x+m1,y+cut+enc1)))
        return idx

    def supply(x,y,net):
        end=height if net=='VDD' else 0
        add('metal1',(x,min(y-enc1,end),x+m1,max(y+cut+enc1,end)))

    def diffusion(polarity,gates,nodes,identities):
        contract,p=params[polarity]; w=p['W']
        y=n_y if polarity=='n' else p_y
        xs=[gates[0]-contact_offset-cut]+[gx+length+contact_offset for gx in gates]
        lower=(name=='DFF_X1' or generic) and polarity=='n'
        if lower:
            # Opposite horizontal enclosures need cut + 2*enclosure + space
            # between cut origins. Move both ends equally, away from the gate.
            spread=max(0,(cut+2*enc1+rule('METAL1.2')-(xs[-1]-xs[0]))/2)
            xs[0]-=spread; xs[-1]+=spread
        box=(xs[0]-border,y,xs[-1]+cut+border,y+w)
        add('active',box); add('vtg',box)
        junctions.extend(strip(box,gates,length,identities,i.dbu_nm))
        cy=y+border
        contacts=[]
        for x,net in zip(xs,nodes):
            contacts.append(metal_contact(x,cy,horizontal=lower))
            if net in ('VDD','VSS'):
                if lower:
                    add('metal1',(x,0,x+m1,cy+cut))
                else:
                    supply(x,cy,net)
        body='VSS' if polarity=='n' else 'VDD'
        for j,(gx,identity) in enumerate(zip(gates,identities)):
            gate=next(row[3] for row in rows if row[0]==identity)
            devices.append((identity,contract['spice_model'],nodes[j+1],gate,nodes[j],body,
                            float(w*i.dbu_nm),float(length*i.dbu_nm)))
        return xs,cy,contacts

    def poly_contact(x,y,net,external=False):
        add('poly',(x-pe,y-pe,x+cut+pe,y+cut+pe))
        metal_contact(x,y)
        if external: pin(net,(x,y-enc1,x+cut,y+cut+enc1))
        else: label('metal1',net,x+i.grid,y+i.grid)

    if name in ('INV_X1','NAND2_X1'):
        gx=2*step
        gates=[gx] if name=='INV_X1' else [gx,gx+step]
        ns=['VSS','Y'] if name=='INV_X1' else ['VSS','NX','Y']
        ps=['VDD','Y'] if name=='INV_X1' else ['VDD','Y','VDD']
        ids=(['IN'],['IP']) if name=='INV_X1' else (['N0','N1'],['P0','P1'])
        nx,ny,_=diffusion('n',gates,ns,ids[0])
        px,py,pc=diffusion('p',gates,ps,ids[1])
        if name=='NAND2_X1': drain_contacts.append(pc[1])
        for j,x in enumerate(gates):
            # One continuous poly column drives the nMOS and pMOS gates.
            add('poly',(x,n_y-rule('POLY.3'),x+length,p_y+params['p'][1]['W']+rule('POLY.3')))
            cy=max(u(545),n_implant_top+border) if j==0 else u(700)
            cx=gx-u(255) if j==0 else gx+u(450)
            add('poly',(min(x,cx-pe),cy-pe,max(x+length,cx+cut+pe),cy-pe+length))
            poly_contact(cx,cy,'A' if j==0 else 'B',True)
        # Output joins the right nMOS drain to the first pMOS drain. In the
        # NAND, the pMOS drain is shared; the other pMOS ends go to VDD.
        by=p_y+border-enc1-rule('METAL1.2')-m1
        for x,cy in ((nx[-1],ny),(px[1],py)):
            add('metal1',(x,min(cy-enc1,by),x+m1,max(cy+cut+enc1,by+m1)))
        add('metal1',(px[1],by,nx[-1]+m1,by+m1))
        pin('Y',(nx[-1],by,nx[-1]+m1,by+m1))
        if name=='NAND2_X1': label('metal1','NX',nx[1]+i.grid,ny+i.grid)
    elif paired:
        # Keep the static transmission-gate topology. M1 interval buses cross
        # vertical field-poly access, never upper metals. Bus intervals are
        # assigned to five tracks; unrelated nets may reuse a track only with
        # rule-derived spacing. The bays deliberately trade width for clarity.
        terminals={}
        def terminal(net,x,cy,kind):
            terminals.setdefault(net,[]).append((x,cy,kind))
        for index in range(len(rows)//2):
            nr,pr=rows[2*index:2*index+2]
            gx=(index*8+4)*step
            for polarity,row in (('n',nr),('p',pr)):
                identity,_,d,g,src=row
                xs,cy,contacts=diffusion(polarity,[gx],[src,d],[identity])
                if name in (*C4_NAMES, SRAM_CLOCK_PROTOTYPE) and polarity=='p' and d=='Y':
                    drain_contacts.append(contacts[1])
                for side,(x,net) in enumerate(zip(xs,(src,d))):
                    if net in ('VDD','VSS'): continue
                    ex=gx+(-1 if side==0 else 1)*u(450 if polarity=='n' else 600)
                    # M1 connects the diffusion contact to a field-poly cut.
                    add('metal1',(min(x,ex-enc1),cy,max(x+cut,ex+cut+enc1),cy+m1))
                    terminal(net,ex,cy,'diffusion')
                y=n_y if polarity=='n' else p_y
                if nr[3]==pr[3]:
                    if polarity=='n':
                        add('poly',(gx,n_y-rule('POLY.3'),gx+length,p_y+params['p'][1]['W']+rule('POLY.3')))
                        ex=gx-u(255)
                        # Separate RN's bus interval from the master NAND
                        # series node by METAL1.2 on the existing five tracks.
                        if name.startswith('DFFR_X') and g=='RN': ex+=2*i.grid
                        jy=n_y+high+rule('POLY.3')
                        add('poly',(ex-pe,jy,gx+length,jy+length))
                        terminal(g,ex,jy,'gate')
                else:
                    # Complementary TG gates share x at active, then separate
                    # into field-poly jogs before reaching their clock buses.
                    ex=gx+(u(130) if polarity=='n' else -u(150))
                    jy=(n_y+high+rule('POLY.3') if polarity=='n'
                        else p_y-rule('POLY.5')-length)
                    add('poly',(gx,min(y-rule('POLY.3'),jy),gx+length,
                                max(y+params[polarity][1]['W']+rule('POLY.3'),jy+length)))
                    add('poly',(min(gx,ex-pe),jy,max(gx+length,ex+cut+pe),jy+length))
                    terminal(g,ex,jy,'gate')
        # Clock tracks must sit between the two gate jogs. Reserve them first.
        tracks=[u(v) for v in (365,495,625,755,885)]
        spans={net:(min(x for x,_,_ in ts)-enc1,max(x for x,_,_ in ts)+cut+enc1)
               for net,ts in terminals.items()}
        assignment=({'CLK':2,'CLKB':3} if name.startswith(('DFF_X','DFFR_X')) else
                    {'G':2,'GB':3} if name=='DLH_X1' else {})
        if name == SCAN_CELL:
            # The selector and clock spans are disjoint. Each pair uses
            # the middle tracks between the nMOS and pMOS poly jogs.
            assignment.update(CLK=2, CLKB=3, SE=2, SEB=3)
        occupied={k:[] for k in range(len(tracks))}
        for net,k in assignment.items(): occupied[k].append(spans[net])
        for net in sorted(set(terminals)-assignment.keys(),key=lambda n:spans[n]):
            lo,hi=spans[net]
            options=[k for k in range(len(tracks)) if all(
                hi+rule('METAL1.2')<=a or b+rule('METAL1.2')<=lo for a,b in occupied[k])]
            if not options: raise ValueError('Cell metal1 interval routing does not fit')
            assignment[net]=options[0]; occupied[options[0]].append((lo,hi))
        for net,ts in terminals.items():
            by=tracks[assignment[net]]; lo,hi=spans[net]
            add('metal1',(lo,by,hi,by+cut))
            for x,cy,kind in ts:
                add('poly',(x-pe,min(cy-pe,by-pe),x+cut+pe,max(cy+(cut+pe if kind=='diffusion' else length),by+cut+pe)))
                if kind=='diffusion':
                    # Horizontal M1 enclosure at this cut; the existing SD
                    # contact retains its narrow vertical enclosure.
                    add('contact',(x,cy,x+cut,cy+cut))
                add('contact',(x,by,x+cut,by+cut))
            x=ts[0][0]
            if net in ports: pin(net,(x,by,x+cut,by+cut))
            else: label('metal1',net,x+i.grid,by+i.grid)
    elif name=='TAPCELL_X1':
        for kind,y,net in [('ptap',n_y,'VSS'),('ntap',p_y,'VDD')]:
            local=tap(kind=kind,W=200,L=200,root=root)
            body=i.tap_layers(kind)['well']; implant=i.tap_layers(kind)['implant']
            x=step
            for r in local:
                if r.layer==i.layers[body]['gds_layer']: continue
                shapes.append(replace(r,x1=int(r.x1+x),x2=int(r.x2+x),y1=int(r.y1+y),y2=int(r.y2+y)))
            metal=next(r for r in local if r.layer==i.layers['metal1']['gds_layer'])
            end=height if net=='VDD' else 0
            add('metal1',(x+metal.x1,min(y+metal.y1,end),x+metal.x2,max(y+metal.y2,end)))
    if width>u(arch['tap_distance_nm']):
        raise ValueError('Cell wider than one-sided tap reach')
    return Cell(name, int(width), int(height), tuple(shapes), tuple(labels), tuple(pins),
                tuple(devices), tuple(drain_contacts), tuple(junctions))


def cdl(cell):
    ports,_=topology(cell.name)
    terms = {identity: ' '.join(k+'='+v for k,v in zip(('AS','AD','PS','PD'), values))
             for identity,*values in cell.junctions}
    if len(terms) != len(cell.devices) or set(terms) != {d[0] for d in cell.devices}:
        raise ValueError('Missing cell junction geometry')
    lines=['* Project-written predictive template; drawn junction geometry.',f'.subckt {cell.name} '+ ' '.join(ports)]
    for identity,model,d,g,s,b,w,length in cell.devices:
        lines.append(f'M{identity} {d} {g} {s} {b} {model} W={w:g}n L={length:g}n {terms[identity]} NF=1 M=1')
    return '\n'.join(lines+[f'.ends {cell.name}',''])


def abut(cell,root=ROOT):
    """Flat cell plus a tap cell at the right boundary; rails/wells touch."""
    other=build('TAPCELL_X1',root=root); x=cell.width
    def move(r): return replace(r,x1=r.x1+x,x2=r.x2+x)
    return replace(cell,width=x+other.width,
                   rectangles=cell.rectangles+tuple(move(r) for r in other.rectangles),
                   labels=cell.labels+tuple((la,dt,t,px+x,py) for la,dt,t,px,py in other.labels),
                   pins=cell.pins+tuple(move(r) for r in other.pins))


def negative(cell,kind,root=ROOT):
    """Mutate frozen physical fixtures, bypassing public parameter validation."""
    i=Inputs(root); shapes=list(cell.rectangles)
    if kind=='poly_spacing':
        if cell.name!='NAND2_X1': raise ValueError('Expected NAND2')
        # Move the second shared n/p gate 2.5 nm left; contacts retain >=35 nm
        # clearance and stay on grid. Field-poly spacing remains >75 nm.
        layer=i.layers['poly']['gds_layer']
        active=[r for r in shapes if r.layer==i.layers['active']['gds_layer']]
        a=min(active,key=lambda r:r.y1)
        gates=sorted({r.x1 for r in shapes if r.layer==layer and r.y1<a.y1 and r.y2>a.y2 and a.x1<r.x1<a.x2})
        gx=gates[1]
        shapes=[replace(r,x1=r.x1-int(i.grid),x2=r.x2-int(i.grid))
                if r.layer==layer and r.x1==gx and r.y1<a.y1 else r for r in shapes]
    elif kind=='missing_drain':
        if cell.name not in ('NAND2_X1','INV_X4', SRAM_CLOCK_PROTOTYPE) or not cell.drain_contacts:
            raise ValueError('Expected pMOS drain contact')
        removed=cell.drain_contacts if cell.name=='NAND2_X1' else cell.drain_contacts[:1]
        shapes=[r for j,r in enumerate(shapes) if j not in removed]
    elif kind=='m1_spacing':
        # Place one isolated box 62.5 nm left of the existing DFF VSS rail.
        # It overlaps the rail in projection and changes no cut or via.
        width=i.rule('METAL1.1'); gap=i.rule('METAL1.2')-i.grid
        shapes.append(i.rectangle('metal1',(-gap-width,0,-gap,width)))
    else: raise ValueError('Unknown control')
    return replace(cell,rectangles=tuple(shapes))


def write_gds(cell,path,root=ROOT):
    import klayout.db as db
    i=Inputs(root); layout=db.Layout(); layout.dbu=float(i.dbu_nm/1000)
    top=layout.create_cell(cell.name)
    for r in cell.rectangles+cell.pins:
        top.shapes(layout.layer(r.layer,r.datatype)).insert(db.Box(r.x1,r.y1,r.x2,r.y2))
    for layer,datatype,text,x,y in cell.labels:
        top.shapes(layout.layer(layer,datatype)).insert(db.Text(text,db.Trans(x,y)))
    options=db.SaveLayoutOptions(); options.gds2_write_timestamps=False
    Path(path).parent.mkdir(parents=True,exist_ok=True)
    layout.write(str(path),options)
