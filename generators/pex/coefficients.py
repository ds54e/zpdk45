"""Geometry-keyed electrostatic coefficients; numerical settings are project values.

All process dimensions come from tech. An environment has a lower reference
plane and optionally an upper plane, with the intervening stack represented by
horizontal dielectric bands. Coefficients are F/m, lengths are nm. A pair's
plane correction is P-S; its mutual is minus the Maxwell off-diagonal.
"""
from __future__ import annotations
from dataclasses import dataclass, asdict
import hashlib
import itertools
import json
import math
from pathlib import Path

from generators.pex.rules import ROOT, EPSILON_0_F_PER_M, positive

WIDTH_FACTORS = (1, 2, 4, 8, 16, 32, 64)
SETTINGS = dict(resolution=24, extent=32)
INPUTS = ('generators/pex/field_solver.py', 'generators/pex/coefficients.py',
          'generators/pex/section_store.py')



@dataclass(frozen=True)
class Environment:
    thickness: float
    height: float
    upper: float | None
    # Bands have z measured from the lower plane; last band continues upward.
    bands: tuple

    def __post_init__(self):
        positive(self.thickness,'conductor thickness')
        positive(self.height,'lower gap')
        if self.upper is not None: positive(self.upper,'upper gap')
        end=0
        for low,high,epsilon in self.bands:
            if low!=end or high<=low:
                raise ValueError('Dielectric bands must be contiguous and increasing')
            positive(epsilon,'dielectric permittivity')
            end=high
        required=self.height+self.thickness+(self.upper or 0)
        if end!=required:
            raise ValueError('Dielectric bands must reach the upper conductor or open continuation')

    @property
    def key(self):
        return hashlib.sha256(json.dumps(asdict(self), sort_keys=True).encode()).hexdigest()[:24]

    @property
    def horizon(self):
        return max(self.thickness, self.height if self.upper is None
                   else min(self.height, self.upper))

    def electrical_distance(self, low, high):
        return sum(max(0, min(high, b)-max(low, a))/eps
                   for a,b,eps in self.bands)

    def plates(self, width):
        lower = EPSILON_0_F_PER_M*width/self.electrical_distance(0,self.height)
        upper = (0. if self.upper is None else EPSILON_0_F_PER_M*width/
                 self.electrical_distance(self.height+self.thickness,
                                          self.height+self.thickness+self.upper))
        return [lower,upper]


def inventory(root=ROOT):
    """Return environment identities and axes, without importing numerical tools."""
    stack=json.loads((Path(root)/'tech/stack.json').read_text())
    rules=json.loads((Path(root)/'tech/rules.json').read_text())['rules']
    rows=stack['rows']; conductors=[r for r in rows if r['type']=='conductor']
    oxide=stack['field_oxide_reference']
    for name in ('depth_nm','eps_r'):
        provenance=oxide[name]['provenance']
        if provenance.get('class')!='PROJECT_VALUE' or not provenance.get('justification') or not provenance.get('decision'):
            raise ValueError('Field oxide reference requires recorded project provenance')
    depth=positive(oxide['depth_nm']['value'],'field depth')
    oxide_eps=positive(oxide['eps_r']['value'],'field permittivity')
    grid=next(r['value']/1000 for r in rules if r['id']=='GRID.1')
    mapping={}; geometries={}
    for i,wire in enumerate(conductors):
        layer=wire['name']; bottom=wire['bottom_nm']['value']; top=wire['top_nm']['value']
        minimum=next(r['value'] for r in rules if r['id']==layer.upper()+'.1')
        spacing=max(r['value'] for r in rules if r['kind']=='space' and layer in r.get('layers',[]))
        for lower in [None]+conductors[:i]:
            lo=-depth if lower is None else lower['top_nm']['value']
            for upper in [None]+conductors[i+1:]:
                # A finite anchor above the last stack row describes continuation,
                # not a physical passivation thickness.
                hi=rows[-1]['top_nm']['value'] if upper is None else upper['bottom_nm']['value']
                bands=[]
                if lo<0: bands.append((0,-lo,oxide_eps))
                for row in rows:
                    a=max(lo,row['bottom_nm']['value']); b=min(hi,row['top_nm']['value'])
                    if b>a:
                        eps=positive(row['eps_r']['value'],row['name']+'.eps_r')
                        if bands and bands[-1][2]==eps and bands[-1][1]==a-lo:
                            bands[-1]=(bands[-1][0],b-lo,eps)
                        else: bands.append((a-lo,b-lo,eps))
                # Remove the arbitrary height of equal-epsilon upper continuation
                # from the identity: only interfaces affect a section's field.
                if upper is None:
                    bands[-1]=(bands[-1][0],top-lo,bands[-1][2])
                env=Environment(top-bottom,bottom-lo,None if upper is None else hi-top,tuple(bands))
                key=env.key
                entry=geometries.setdefault(key,dict(environment=asdict(env),widths=[]))
                entry['widths']=sorted(set(entry['widths'])|{minimum*f for f in WIDTH_FACTORS})
                cutoff=math.ceil(32*env.horizon/grid)*grid
                mapping['/'.join((layer,'substrate' if lower is None else lower['name'],
                                   'open' if upper is None else upper['name']))]=dict(
                    key=key,minimum_width=minimum,minimum_spacing=spacing,cutoff=cutoff)
    return mapping,geometries


def section_mesh(env, widths, spacing=None, resolution=24, extent=32):
    """Geometry and common mesh for a section and its isolated controls."""
    from generators.pex.field_solver import Rectangle, graded_axis
    widths=tuple(positive(w,'width') for w in widths)
    if not widths or (len(widths)>1 and spacing is None):
        raise ValueError('wire widths and pair spacing required')
    gaps=([positive(s,'spacing') for s in spacing] if isinstance(spacing,(list,tuple))
          else [positive(spacing,'spacing')]*(len(widths)-1) if spacing is not None else [])
    if len(gaps)!=len(widths)-1: raise ValueError('One spacing per adjacent pair required')
    if isinstance(resolution,bool) or not isinstance(resolution,int) or resolution<10:
        raise ValueError('resolution must be an integer at least ten')
    if not math.isfinite(extent) or extent<4: raise ValueError('extent must be at least four')
    features=list(widths)+[env.height,env.thickness]
    features.extend(gaps)
    if env.upper is not None: features.append(env.upper)
    distance=extent*max(features)
    top=env.height+env.thickness+(distance if env.upper is None else env.upper)
    bands=list(env.bands)
    bands[-1]=(bands[-1][0],top,bands[-1][2])
    span=sum(widths)+sum(gaps)
    cursor=-span/2; rects=[]
    for i,w in enumerate(widths):
        rects.append(Rectangle(f'wire{i}',cursor,env.height,cursor+w,env.height+env.thickness))
        cursor+=w+(gaps[i] if i<len(gaps) else 0)
    step=min(features+[b-a for a,b,_ in bands])/resolution
    growth=1+2/resolution
    anchors=sorted([-span/2-distance,span/2+distance]+[v for r in rects for v in (r.left,r.right)])
    gap_intervals={(a.right,b.left) for a,b in zip(rects,rects[1:])}
    x=[anchors[0]]
    for a,b in zip(anchors,anchors[1:]):
        local=graded_axis([a,b],step,growth)
        for left,right in zip(local,local[1:]):
            # Between two planes the long-distance field decays exponentially.
            # Unbounded cell grading can pollute tiny mutuals with a changing
            # discrete decay constant. Limit only cells between the wires.
            count=(max(1,math.ceil((right-left)/(top/(2*resolution))))
                   if env.upper is not None and (a,b) in gap_intervals else 1)
            x.extend(left+(right-left)*i/count if i<count else right for i in range(1,count+1))
    vertical_step=(min([env.height,env.thickness,env.upper]+[b-a for a,b,_ in bands])/resolution
                   if env.upper is not None else step)
    y=graded_axis([0,env.height,env.height+env.thickness,top]+
                  [v for a,b,_ in bands for v in (a,b)],vertical_step,growth)
    boundary={'bottom':'lower'}
    if env.upper is not None: boundary['top']='upper'
    return x,y,rects,bands,boundary


def section(env, widths, spacing=None, resolution=24, extent=32):
    """Solve one or more wires; no empirical coefficients enter the geometry."""
    from generators.pex.field_solver import solve
    return solve(*section_mesh(env,widths,spacing,resolution,extent))


def coefficients(env,widths,spacing=None,matched_isolation=False,**settings):
    """Absolute plane edge, mutual, and diagonal for auditing."""
    result=section_coefficients(env,widths,section(env,widths,spacing,**settings))
    if matched_isolation and len(widths)==2:
        from generators.pex.field_solver import solve
        x,y,rects,bands,boundaries=section_mesh(env,widths,spacing,**settings)
        result['matched_isolated_edge']=[
            isolated_edge(env,width,solve(x,y,[rect],bands,boundaries),rect.terminal)
            for rect,width in zip(rects,widths)]
    return result


def isolated_edge(env,width,control,terminal):
    wire=control.terminals.index(terminal)
    plate=env.plates(width)
    return [-float(control.matrix_F_per_m[wire,control.terminals.index(p)])-plate[k]
            if p in control.terminals else 0. for k,p in enumerate(('lower','upper'))]


def section_coefficients(env,widths,solution):
    c=solution.matrix_F_per_m; names=solution.terminals
    indices=[names.index(f'wire{i}') for i in range(len(widths))]
    edge=[]
    for i,w in zip(indices,widths):
        plate=env.plates(w)
        edge.append([-float(c[i,names.index(p)])-plate[k] if p in names else 0.
                     for k,p in enumerate(('lower','upper'))])
    mutual=0. if len(widths)==1 else -float(c[indices[0],indices[1]])
    scale=float(abs(c).max())
    result=dict(edge=edge,mutual=mutual,total=[float(c[i,i]) for i in indices],
                residual=solution.residual,reciprocity=float(abs(c-c.T).max()/scale),
                row_sum=float(abs(c.sum(axis=1)).max()/scale),unknowns=solution.unknowns)
    return result



def _wire_rule_fields(rules, rows, wells):
    conductors = {row['name'] for row in rows if row['type'] == 'conductor'}
    conductor_layers = {row['layer'] for row in rows if row['type'] == 'conductor'}
    field_ids = {name.upper()+'.1' for name in conductors}
    # Rules looked up by ID by the analog layout, MOS and tap fixtures.
    analog_ids = {'GRID.1', 'METAL1.1', 'METAL1.2', 'METAL1.3', 'METAL2.1',
                  'CONTACT.1', 'CONTACT.4', 'CONTACT.5', 'CONTACT.6', 'CONTACT.7',
                  'ACTIVE.1', 'ACTIVE.3', 'IMPLANT.1', 'IMPLANT.2', 'WELL.4',
                  'POLY.1', 'POLY.2', 'POLY.3', 'POLY.4', 'POLY.5', 'POLY.6'}
    # The fixtures place a contact and route from metal1 to metal2. Follow the
    # stack for the cut layers and their two landing layers, as via_stack does.
    route = {row['layer']: i for i, row in enumerate(rows) if row['type'] == 'conductor'}
    cuts = {'contact'}
    landings = {'metal1': {'contact'}}
    for index in range(route['metal1']+1, route['metal2'], 2):
        cut = rows[index]['via_layer']
        cuts.add(cut)
        for neighbor in (rows[index-1], rows[index+1]):
            landings.setdefault(neighbor['layer'], set()).add(cut)

    analog_widths = wells | landings.keys() | {'active'}
    result = []
    for rule in rules:
        fields = set()
        kind = rule['kind']
        names = set(rule.get('layers', []))
        relatives = set(rule.get('relative_to', []))
        if rule['id'] in field_ids:
            fields.update(('id', 'value'))
        if rule['id'] in analog_ids:
            fields.update(('id', 'unit', 'value'))
        if ((kind == 'width' and names & conductor_layers)
                or (kind in ('space', 'wide_space') and names & conductors)):
            fields.update(('kind', 'layers', 'value'))

        # Inputs.value() and Inputs.landing() resolve these by layer and
        # relative layer, so include new rules that match the same queries.
        if ((kind == 'width' and names & analog_widths and not relatives)
                or (kind in ('cut_size', 'space') and names & cuts and not relatives)
                or (kind == 'enclosure' and (('active' in names and 'contact' in relatives)
                                             or ('well' in names and 'active' in relatives)))
                or (kind in ('enclosure', 'enclosure_two_opposite_sides')
                    and any(relatives & landings.get(name, set()) for name in names))):
            fields.update(('id', 'kind', 'layers', 'unit', 'value'))
        if fields:
            selected = {key: rule[key] for key in fields if key in rule}
            selected['relative_to'] = rule.get('relative_to')
            if kind == 'wide_space' and names & conductors:
                selected['conditions'] = {'width_gt_nm': rule['conditions']['width_gt_nm']}
            result.append(selected)
    return result


def identities(root=ROOT):
    """Pin the wire sweep's technology fields and the full numerical sources."""
    root = Path(root)
    stack_path, layers_path, rules_path = ('tech/stack.json', 'tech/layers.json', 'tech/rules.json')
    stack, layers, rules = (json.loads((root/path).read_bytes())
                            for path in (stack_path, layers_path, rules_path))
    # Rule lookups and the GDS reverse map need unambiguous keys even in
    # entries outside the selected fields.
    rule_ids = [rule['id'] for rule in rules['rules']]
    if len(set(rule_ids)) != len(rule_ids):
        raise ValueError('Duplicate rule ID')
    gds_pairs = [(layer['gds_layer'], datatype) for layer in layers['layers']
                 for datatype in layer['purposes'].values()]
    if len(set(gds_pairs)) != len(gds_pairs):
        raise ValueError('Duplicate GDS layer/datatype pair')
    rows = stack['rows']
    # Native extraction compares its generated resistance table with the
    # stack, including the quantity and provenance objects copied into it.
    stack_fields = {key: stack[key] for key in ('schema_version', 'z_reference',
                    'via_resistivity_ohm_nm', 'via_resistance_formula',
                    'via_resistance_exceptions', 'missing')}
    row_keys = ('name', 'type', 'layer', 'via_layer', 'thickness_nm', 'bottom_nm',
                'top_nm', 'eps_r', 'sheet_res_ohm_sq', 'via_size_nm', 'via_length_nm', 'via_res_ohm')
    stack_fields['rows'] = [{key: row[key] for key in row_keys if key in row} for row in rows]
    oxide = stack['field_oxide_reference']
    stack_fields['field_oxide_reference'] = {
        key: dict(value=oxide[key]['value'], provenance={
            name: oxide[key]['provenance'].get(name) for name in ('class', 'justification', 'decision')})
        for key in ('depth_nm', 'eps_r')}

    expressions = {row['name']: row['expression'] for row in layers['derived']
                   if row['name'] in ('well', 'implant', 'ptap', 'ntap')}
    layer_names = {row.get('layer', row.get('via_layer')) for row in rows} | {'active', 'contact', 'vtg'}
    layer_names.update(name for expression in expressions.values() for name in expression.split()[::2])
    drawings = []
    for layer in layers['layers']:
        name = layer['name']
        if name in layer_names:
            purposes = ('drawing', 'label', 'pin') if name == 'metal2' else ('drawing',)
            drawings.append(dict(name=name, gds_layer=layer['gds_layer'], purposes={
                key: layer['purposes'][key] for key in purposes if key in layer['purposes']}))
    layer_fields = dict(dbu=layers['database_unit_nm']['value'], layers=drawings, derived=expressions)
    wells = set(expressions['well'].split()[::2])
    selected = {stack_path: stack_fields, layers_path: layer_fields,
                rules_path: _wire_rule_fields(rules['rules'], rows, wells)}
    result = {name: hashlib.sha256((root/name).read_bytes()).hexdigest() for name in INPUTS}
    result.update({name: hashlib.sha256(json.dumps(fields, sort_keys=True, separators=(',', ':'),
                                                  allow_nan=False).encode()).hexdigest()
                   for name, fields in selected.items()})
    return result


def _solve_request(request):
    environment, widths, spacing = request
    return coefficients(environment, widths, spacing,
                        matched_isolation=len(widths)==2, **SETTINGS)


class Coefficients:
    """Run-local exact-geometry cache, with optional batched parallel solves.

    collect() records every request without solving; finish() checks the entire
    section budget before launching processes. A second geometry pass consumes
    those results. Standalone calls solve synchronously and share the same cache.
    Coordinates are exact nm values (including legal half-nm grid coordinates),
    never rounded or binned; mirrored pairs share one numerical section.
    """
    def __init__(self, root=ROOT, section_limit=5000):
        if type(section_limit) is not int or section_limit<1:
            raise ValueError('Section limit must be a positive integer')
        mapping, geometries=inventory(root)
        self.data=dict(mapping=mapping, geometries=geometries)
        self.section_limit=section_limit
        self.cache={}
        self.requests={}
        self.collecting=False
        self.seconds=0.
        self.solves=0

    def environment(self,layer,lower='substrate',upper='open'):
        try:
            item=self.data['mapping']['/'.join((layer,lower,upper))]
        except KeyError:
            raise ValueError('Unsupported field conductor environment') from None
        entry=self.data['geometries'][item['key']]
        return item,entry,Environment(**entry['environment'])

    def collect(self):
        self.collecting=True

    def _check_limit(self):
        count=len(self.requests)
        if count>self.section_limit:
            raise ValueError(f'Layout needs {count} distinct cross sections; raise --section-limit above {self.section_limit}')

    def finish(self, jobs, store=None):
        import time
        from concurrent.futures import ProcessPoolExecutor
        from checks.common import job_budget
        if type(jobs) is not int or not 1<=jobs<=6 or jobs>job_budget():
            raise ValueError('Field solves require a process count within the allocated budget and at most six')
        self._check_limit()
        missing=[key for key in self.requests if key not in self.cache]
        start=time.monotonic()
        if store is not None:
            values, solves, self.section_keys, self.section_store_bypass = store.sections(
                [self.requests[key] for key in missing], jobs)
            self.cache.update(zip(missing, values, strict=True))
        elif jobs==1:
            values=map(_solve_request,(self.requests[key] for key in missing))
            for key,value in zip(missing,values): self.cache[key]=value
        elif missing:
            with ProcessPoolExecutor(max_workers=jobs) as pool:
                for key,value in zip(missing,pool.map(_solve_request,(self.requests[key] for key in missing))):
                    self.cache[key]=value
        self.seconds+=time.monotonic()-start
        if store is None:
            solves=sum(3 if len(self.requests[key][1])==2 else 1 for key in missing)
        self.solves+=solves
        self.collecting=False

    def _value(self, env, widths, spacing):
        import time
        reverse=len(widths)==2 and widths[0]>widths[1]
        ordered=tuple(reversed(widths)) if reverse else tuple(widths)
        # Use the material and plane geometry for layout admission and lookup.
        environment=(env.thickness,env.height,env.upper,tuple(map(tuple,env.bands)))
        key=(environment,ordered,spacing)
        self.requests.setdefault(key,(env,ordered,spacing))
        if self.collecting:
            return dict(edge=[[0.,0.]]*len(widths),matched_isolated_edge=[[0.,0.]]*len(widths),mutual=0.)
        self._check_limit()
        if key not in self.cache:
            start=time.monotonic()
            self.cache[key]=_solve_request(self.requests[key])
            self.seconds+=time.monotonic()-start
            self.solves+=3 if len(widths)==2 else 1
        value=self.cache[key]
        if reverse:
            value={**value,'edge':list(reversed(value['edge'])),
                   'matched_isolated_edge':list(reversed(value['matched_isolated_edge']))}
        return value

    @staticmethod
    def _anchors(width, minimum):
        positive(width,'width')
        if width<minimum: raise ValueError('Conductor width below technology minimum')
        maximum=64*minimum
        if width<=maximum:return [(width,1.)]
        f=math.log2(width/maximum)
        return [(32*minimum,-f),(maximum,1+f)]

    def isolated(self,layer,width,lower='substrate',upper='open'):
        item,_,env=self.environment(layer,lower,upper)
        edge=[0.,0.]
        for anchor,weight in self._anchors(width,item['minimum_width']):
            value=self._value(env,[anchor],None)
            for j,v in enumerate(value['edge'][0]):edge[j]+=weight*v
        plate=env.plates(width)
        plane=[a+b for a,b in zip(edge,plate)]
        return dict(edge=edge,plane=plane,plate=plate,total=sum(plane),
                    unverified_width=width>512*item['minimum_width'])

    def pair(self,layer,width,other_width,spacing,lower='substrate',upper='open'):
        positive(spacing,'spacing')
        item,_,env=self.environment(layer,lower,upper)
        choices=[self._anchors(w,item['minimum_width']) for w in (width,other_width)]
        if spacing<item['minimum_spacing']:raise ValueError(f'{layer}: spacing below minimum')
        if spacing>item['cutoff']:return dict(delta=[[0.,0.],[0.,0.]],mutual=0.)
        delta=[[0.,0.],[0.,0.]];mutual=0.
        for (a,wa),(b,wb) in itertools.product(*choices):
            value=self._value(env,[a,b],spacing);weight=wa*wb
            for i in range(2):
                for j in range(2):
                    delta[i][j]+=weight*(value['edge'][i][j]-value['matched_isolated_edge'][i][j])
            mutual+=weight*value['mutual']
        if mutual<0:raise ValueError('Extrapolation gives negative mutual capacitance')
        return dict(delta=delta,mutual=mutual)

    def wire(self,layer,width,neighbors=(),lower='substrate',upper='open'):
        """Complete interval; clamp only the whole doubly flanked plane term."""
        if len(neighbors)>2:raise ValueError('At most one neighbour on each side is supported')
        isolated=self.isolated(layer,width,lower,upper)
        plane=list(isolated['plane']);mutual=[]
        for other,gap in neighbors:
            pair=self.pair(layer,width,other,gap,lower,upper)
            plane=[a+b for a,b in zip(plane,pair['delta'][0])]
            mutual.append(pair['mutual'])
        clamped=len(neighbors)==2 and any(v<0 for v in plane)
        if len(neighbors)==2:plane=[max(0.,v) for v in plane]
        if any(v<0 for v in plane):raise ValueError('Extrapolation gives negative plane capacitance')
        return dict(plane=plane,mutual=mutual,total=sum(plane)+sum(mutual),
                    clamped=clamped,unverified_width=isolated['unverified_width'])

    def report(self):
        return dict(distinct_sections=len(self.requests),section_solves=self.solves,
                    solve_seconds=self.seconds,section_limit=self.section_limit)


def implementation():
    functions = (inventory, Coefficients.environment, section_mesh, section, coefficients,
                 _solve_request, section_coefficients,
                 isolated_edge, Environment.plates, Environment.electrical_distance)
    return (tuple((fn, getattr(fn, '__code__', None)) for fn in functions),
            EPSILON_0_F_PER_M, tuple(sorted(SETTINGS.items())))


ORIGINAL_IMPLEMENTATION = implementation()
SOURCE_SHA256 = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
