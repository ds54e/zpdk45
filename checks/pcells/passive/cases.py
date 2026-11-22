# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Pre-registered passive cases; expected sets must not follow native results.

No layout tool imports: the local suite also validates this specification.
"""
from dataclasses import replace
from fractions import Fraction
import math

from generators.pcells import cap_mom, dio_np, dio_pn, res_poly, var_nmos
from generators.pcells.passive import DiodeInputs, _diode_geometry
from generators.pcells.tapvia import ROOT
from .sampling import samples, resolved_specs

APIS = dict(dio_np=dio_np, dio_pn=dio_pn, res_poly=res_poly,
            var_nmos=var_nmos, cap_mom=cap_mom)
FAMILIES = ('diode', 'res_var', 'mom', 'mom-low', 'mom-high')
DENSITY = frozenset(('PRJ.DENSITY.1', 'PRJ.DENSITY.2'))
# Exact sets, including unavoidable entailed rules; declared before execution.
# Removing the ring's own-well implant removes every tap in the island:
# both the distance rule and the island-presence rule must then fail.
EXPECTED = {
    'C1': ['PRJ.WELL.TAP.1'], 'C2': ['PRJ.WELL.TAP.1'],
    'C3': ['PRJ.WELL.TAP.1'], 'C4': ['PRJ.WELL.TAP.1'],
    'N_dio_np_gap': ['ACTIVE.2'], 'N_dio_pn_gap': ['ACTIVE.2'],
    'N_dio_np_implant': ['PRJ.WELL.TAP.1', 'PRJ.WELL.TAP.2'],
    'N_dio_pn_implant': ['PRJ.WELL.TAP.1', 'PRJ.WELL.TAP.2'],
    'N_polyres_exit_margin': ['PRJ.POLYRES.1'],
    'N_varactor_nwell': ['ACTIVE.3', 'ACTIVE.4', 'VT.1'],
    'N_mom_metal1': ['METAL1.2'], 'N_mom_metal4': ['METAL4.2'],
}
REASONS = {
    'cause': 'Best-case separated ring; only centre reach exceeds PRJ.WELL.TAP.1. Junction area/contact, ring gap and shared well remain legal.',
    'gap': 'Only ACTIVE.2 is crossed: g-GRID.1 remains above implant spacing; metal and cut spacing remain legal.',
    'implant': 'Opposite-to-well implant on every active means no own-well tap. Implant gap, contacts and well enclosure remain legal.',
    'polyres': 'One width-edge/exit margin is PRJ.POLYRES.1-GRID.1. Contact clearance and all minimum widths remain legal.',
    'varactor': 'Absent well entails ACTIVE.4 containment, ACTIVE.3 expanded-active enclosure, and VT.1 because the retained nonempty vtg marker is outside well = nwell OR pwell. Tap reach intersects active with wells, so no tap marker is entailed.',
    'mom': 'One alternate finger moves inward by GRID.1. Only that metal spacing is crossed; widths, bus connections and cuts are unchanged. No wide tier applies to the 140 nm metal4 or 65 nm metal1 fingers.',
}


def selected(name, point, family):
    if family == 'diode': return name in ('dio_np', 'dio_pn')
    if family == 'res_var': return name in ('res_poly', 'var_nmos')
    if name != 'cap_mom': return False
    return family == 'mom' or ((point['bottom'] == 'metal1') == (family == 'mom-low'))


def all_cases(family, root=ROOT):
    if family not in FAMILIES: raise ValueError('Unknown passive job family')
    inputs = DiodeInputs(root)
    result = []
    def add(identity, name, point, geometry, kind='positive', reason=''):
        result.append(dict(case_id=identity, device=name, parameters=point, geometry=geometry,
                           kind=kind, expected=EXPECTED.get(identity, []), reason=reason))
    for name, api in APIS.items():
        for index, point in enumerate(samples(name)):
            if selected(name, point, family):
                add(f'P_{name}_{index:03d}',name,point,api(**point,root=root))
    if family == 'diode':
        high=resolved_specs('dio_np')['W'][2]; grid=inputs.grid*inputs.dbu_nm
        for index,(name,api) in enumerate((('dio_np',dio_np),('dio_pn',dio_pn))):
            for label,w,length in ((f'C{index+1}',100000,100000),
                                   (f'C{index+3}',high+grid,100000)):
                p=dict(W=w,L=length)
                base=api(W=high,L=100000,root=root)
                g=replace(base,rectangles=_diode_geometry(inputs,name,w/inputs.dbu_nm,
                                                         length/inputs.dbu_nm))
                add(label,name,p,g,'cause',REASONS['cause'])
            p=dict(W=high,L=100000); base=api(**p,root=root)
            g=replace(base,rectangles=_diode_geometry(inputs,name,high/inputs.dbu_nm,
                      Fraction(100000)/inputs.dbu_nm,
                      gap=max(inputs.rule('ACTIVE.2'),inputs.rule('IMPLANT.4'))-inputs.grid))
            add(f'N_{name}_gap',name,p,g,'negative',REASONS['gap'])
            ring=inputs.tap_layers('ptap' if name=='dio_np' else 'ntap')['implant']
            opposite=inputs.tap_layers('ntap' if name=='dio_np' else 'ptap')['implant']
            old=inputs.layers[ring]; new=inputs.layers[opposite]
            g=replace(base,rectangles=tuple(replace(r,layer=new['gds_layer'],datatype=new['purposes']['drawing'])
                      if (r.layer,r.datatype)==(old['gds_layer'],old['purposes']['drawing']) else r
                      for r in base.rectangles))
            add(f'N_{name}_implant',name,p,g,'negative',REASONS['implant'])
    if family == 'res_var':
        p=dict(W=100,L=500); base=res_poly(**p,root=root)
        layer=inputs.layers['polyres']['gds_layer']
        g=replace(base,rectangles=tuple(replace(r,y1=r.y1+inputs.grid) if r.layer==layer else r for r in base.rectangles))
        add('N_polyres_exit_margin','res_poly',p,g,'negative',REASONS['polyres'])
        p=dict(W=90,L=50,NF=2); base=var_nmos(**p,root=root)
        layer=inputs.layers['nwell']['gds_layer']
        g=replace(base,rectangles=tuple(r for r in base.rectangles if r.layer!=layer))
        add('N_varactor_nwell','var_nmos',p,g,'negative',REASONS['varactor'])
    if family.startswith('mom'):
        for metal in (1,4):
            p=dict(bottom=f'metal{metal}',top=metal+1,fingers=2,L=1000)
            if not selected('cap_mom',p,family):continue
            base=cap_mom(**p,root=root); layer=inputs.layers[f'metal{metal}']['gds_layer']
            fingers=sorted([r for r in base.rectangles if r.layer==layer
                            and r.y2-r.y1==Fraction(p['L'])/inputs.dbu_nm],key=lambda r:r.x1)
            finger=fingers[1]
            g=replace(base,rectangles=tuple(replace(r,x1=r.x1-inputs.grid,x2=r.x2-inputs.grid)
                      if r==finger else r for r in base.rectangles))
            add(f'N_mom_metal{metal}','cap_mom',p,g,'negative',REASONS['mom'])
    return result


def _integer_dbu(value, grid):
    """Encode an already-DBU coordinate without rounding or unit rescaling.

    QA mutations may leave integral Fraction objects in immutable rectangles.
    The native Box/Trans binding needs actual Python ints. Refuse nonintegral
    DBU or off-manufacturing-grid geometry rather than truncate it.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float, Fraction)):
        raise ValueError('Layout coordinate must be numeric integer DBU')
    try:
        exact = Fraction(value)
    except (ValueError, OverflowError) as error:
        raise ValueError('Layout coordinate must be finite integer DBU') from error
    if exact.denominator != 1 or exact % grid:
        raise ValueError('Layout coordinate is outside integer DBU or manufacturing grid')
    return int(exact)


def placement(cases, inputs):
    """Rectangular tiles with no padding and rule-derived clearance on both axes.

    Separate axis pitches avoid enormous empty square tiles for long NF=64
    varactors. Both axes still include the full reach plus largest spacing.
    """
    bounds=[]
    for case in cases:
        rs=case['geometry'].rectangles
        bounds.append((min(r.x1 for r in rs),min(r.y1 for r in rs),
                       max(r.x2 for r in rs),max(r.y2 for r in rs)))
    maximum_x=max(x2-x1 for x1,y1,x2,y2 in bounds)
    maximum_y=max(y2-y1 for x1,y1,x2,y2 in bounds)
    spaces=[inputs.rule(r['id']) for r in inputs.rules if 'space' in r['kind'] and r['unit'] in ('nm','pm')]
    moat=inputs.rule('PRJ.WELL.TAP.1')+max(spaces)
    pitch_x=math.ceil((maximum_x+moat)/inputs.grid)*inputs.grid
    pitch_y=math.ceil((maximum_y+moat)/inputs.grid)*inputs.grid
    inset=moat//(2*inputs.grid)*inputs.grid
    # A divisor gives a complete rectangle, including density-window centres.
    columns=max(n for n in range(1,math.isqrt(len(cases))+1) if len(cases)%n==0)
    locations=[]
    for index,(case,box) in enumerate(zip(cases,bounds)):
        x,y=(index%columns)*pitch_x,(index//columns)*pitch_y
        dx,dy=x+inset-box[0],y+inset-box[1]
        locations.append(dict(case_id=case['case_id'],rule=case['case_id'],
                              expected=case['expected'],device=case['device'],kind=case['kind'],
                              parameters=case['parameters'],offset_dbu=[_integer_dbu(dx,inputs.grid),_integer_dbu(dy,inputs.grid)],
                              bbox_um=[v*inputs.dbu_nm/1000 for v in (x,y,x+pitch_x,y+pitch_y)]))
    return locations, dict(pitch_dbu=[int(pitch_x),int(pitch_y)],clearance_dbu=int(moat),columns=columns,
                           rows=len(cases)//columns,largest_cell_bbox_dbu=[int(maximum_x),int(maximum_y)])


def write_layout(cases, path, inputs):
    import klayout.db as db  # Native geometry only, construction rather than DRC.
    layout=db.Layout(); layout.dbu=float(inputs.dbu_nm/1000)
    top=layout.create_cell('PASSIVE_CASES')
    locations,tiling=placement(cases,inputs)
    for case,location in zip(cases,locations):
        cell=layout.create_cell(case['case_id'])
        for r in case['geometry'].rectangles:
            cell.shapes(layout.layer(r.layer,r.datatype)).insert(db.Box(*(_integer_dbu(v,inputs.grid) for v in (r.x1,r.y1,r.x2,r.y2))))
        top.insert(db.CellInstArray(cell.cell_index(),db.Trans(*location['offset_dbu'])))
    layout.write(str(path))
    return locations,tiling
